#!/usr/bin/env python3
"""Live camera preview in a browser, for aiming the camera at the board.

    PYTHONPATH=. python scripts/camera_preview.py [--http-port 8002]

Open http://<pi-ip>:8002 on any device on the same network. Rotate buttons turn the
picture (display only, nothing is saved). Detected ArUco markers are outlined with their
ID; all four (0-3) visible means the board can be warped. Uses vision.camera.open_camera,
so the framing matches exactly what scan() will see.

Only one program can use the camera: stop this (Ctrl-C) before running scan_once,
calibration, or the backend with CXRA_VISION=real.
"""
import argparse
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cv2
import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, StreamingResponse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gantry_tools"))
import gantry as fluidnc  # gantry_tools/gantry.py: connect/send_line/wait_idle/status
from motion.coordinates import CoordinateTable
from vision.camera import SETTINGS_PATH, lock_settings, open_camera
from vision import lighting
from vision.classifier import classify, vote
from vision.geometry import camera_pose, lean_offsets
from vision.homography import load_homography
from vision.reference import load_reference, save_reference
from vision.homography import A1_CORNERS, DETECTOR, WHITE_EDGES, homography_from_board, save_homography, warp
from vision.homography import draw_grid as board_grid  # this file has its own draw_grid (screen overlay)

FAST = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}

app = FastAPI()
state = {"rotation": 0.0, "grid": False, "jpeg": b"", "markers": [], "fps": 0.0, "raw": None, "check": b""}


def rotate(frame, deg: float):
    """Clockwise by `deg`, canvas enlarged so no corner of the camera frame is cut off."""
    deg = deg % 360
    if deg == 0:
        return frame
    if deg in FAST:
        return cv2.rotate(frame, FAST[deg])
    h, w = frame.shape[:2]
    m = cv2.getRotationMatrix2D((w / 2, h / 2), -deg, 1.0)  # OpenCV angles are counter-clockwise
    c, s = abs(m[0, 0]), abs(m[0, 1])
    nw, nh = int(h * s + w * c), int(h * c + w * s)
    m[0, 2] += nw / 2 - w / 2
    m[1, 2] += nh / 2 - h / 2
    return cv2.warpAffine(frame, m, (nw, nh), flags=cv2.INTER_LINEAR, borderValue=(40, 40, 40))


def draw_grid(frame, step: int = 60) -> None:
    h, w = frame.shape[:2]
    for x in range(w // 2 % step, w, step):
        cv2.line(frame, (x, 0), (x, h), (255, 255, 255), 1)
    for y in range(h // 2 % step, h, step):
        cv2.line(frame, (0, y), (w, y), (255, 255, 255), 1)
cond = threading.Condition()


def capture_loop(picam2) -> None:
    state["picam2"] = picam2
    last = time.monotonic()
    while True:
        frame = picam2.capture_array()  # RGB888 from picamera2 is BGR in memory, as OpenCV expects
        state["raw"] = frame.copy()     # unrotated, no overlays: what calibration and scan() see
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        corners, ids, _ = DETECTOR.detectMarkers(gray)
        found = sorted(int(i) for i in ids.flatten()) if ids is not None else []
        if ids is not None:
            cv2.aruco.drawDetectedMarkers(frame, corners, ids, (0, 255, 0))
        h, w = frame.shape[:2]
        cv2.drawMarker(frame, (w // 2, h // 2), (0, 200, 255), cv2.MARKER_CROSS, 40, 2)
        frame = rotate(frame, state["rotation"])
        if state["grid"]:  # drawn after rotating, so it stays square to the screen
            draw_grid(frame)
        ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
        now = time.monotonic()
        with cond:
            state.update(jpeg=buf.tobytes(), markers=found, fps=round(1 / max(now - last, 1e-3), 1))
            cond.notify_all()
        last = now


def mjpeg():
    while True:
        with cond:
            cond.wait(timeout=2)
            jpeg = state["jpeg"]
        yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"


@app.get("/stream")
def stream():
    return StreamingResponse(mjpeg(), media_type="multipart/x-mixed-replace; boundary=frame")


@app.get("/api/status")
def status():
    return {"rotation": state["rotation"], "grid": state["grid"], "markers": state["markers"], "fps": state["fps"]}


@app.post("/api/rotate")
def set_rotation(deg: float):
    state["rotation"] = round(deg % 360, 2)
    return status()


@app.post("/api/calibrate")
def calibrate(white: str = "bottom", a1: str = ""):
    """Marker-free calibration from the live frame; saves vision/calibration.json.
    `a1` (frame corner nearest a1) takes precedence over `white` (edge White sits on)."""
    if state["raw"] is None:
        return {"ok": False, "message": "no frame yet"}
    if white not in WHITE_EDGES or (a1 and a1 not in A1_CORNERS):
        return {"ok": False, "message": f"white must be one of {WHITE_EDGES}, a1 one of {A1_CORNERS}"}
    for _ in range(12):  # a few consecutive frames: one can catch a hand or a flicker
        frame = state["raw"]
        hom, msg = homography_from_board(frame, white, a1 or None)
        if hom is not None or "colours are wrong" in msg:
            break
        time.sleep(0.1)
    if hom is None:
        return {"ok": False, "message": msg}
    save_homography(hom)
    check = board_grid(warp(frame, hom))
    for f in range(8):
        cv2.putText(check, "abcdefgh"[f] + "1", (f * 100 + 5, 792), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)
    state["check"] = cv2.imencode(".jpg", check)[1].tobytes()
    return {"ok": True, "message": msg + ". Saved vision/calibration.json"}


@app.get("/raw.png")
def raw_png():
    """Latest unrotated frame without overlays, lossless: for diagnosing calibration."""
    from fastapi.responses import Response
    return Response(cv2.imencode(".png", state["raw"])[1].tobytes(), media_type="image/png")


@app.get("/check.jpg")
def check_image():
    from fastapi.responses import Response
    return Response(state["check"], media_type="image/jpeg")


@app.post("/api/grid")
def set_grid(on: bool):
    state["grid"] = on
    return status()


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Camera Preview</title>
<style>
:root{--bg:#f6f6f4;--ink:#1d1d1b;--mute:#6b6b66;--line:#ddd;--card:#fff;--ok:#1f8a4c;--bad:#c23b2b}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--ink:#ececea;--mute:#9a9a95;--line:#353533;--card:#20201f;--ok:#4cc27e;--bad:#ff6b5b}}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.4 system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:16px}
img{width:100%;height:auto;border-radius:8px;border:1px solid var(--line);background:#000}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:10px 0}
button{font:inherit;padding:8px 14px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--ink);cursor:pointer}
button.on{outline:2px solid var(--ink)}.ok{color:var(--ok);font-weight:600}.bad{color:var(--bad);font-weight:600}.mute{color:var(--mute)}
</style></head><body><main>
<div class="row"><b>Rotate</b>
 <input id="sl" type="range" min="-180" max="180" step="0.5" value="0" style="flex:1;min-width:180px">
 <input id="num" type="number" min="-180" max="180" step="0.1" value="0" style="width:80px;font:inherit;padding:6px"> °</div>
<div class="row">
 <button data-d="-5">-5°</button><button data-d="-1">-1°</button><button data-d="-0.5">-0.5°</button>
 <button data-d="0.5">+0.5°</button><button data-d="1">+1°</button><button data-d="5">+5°</button>
 <span class="mute">|</span>
 <button data-r="0">0°</button><button data-r="90">90°</button><button data-r="180">180°</button><button data-r="-90">270°</button>
 <span class="mute">|</span><label><input id="grid" type="checkbox"> grid</label>
 <span id="st" class="mute">connecting...</span></div>
<img src="/stream" alt="live camera">
<div class="row"><b>Calibrate from board</b> <span class="mute">(no markers needed; take the pieces off first)</span></div>
<div class="row">In the camera picture (rotation 0°), a1 is nearest the
 <select id="a1" style="font:inherit;padding:6px"><option>bottom-left</option><option>bottom-right</option><option>top-left</option><option>top-right</option></select>
 corner
 <button id="cal">Calibrate</button> <span id="calmsg" class="mute"></span></div>
<img id="check" alt="" style="display:none;max-width:520px">

<h3 style="margin:22px 0 6px">Reference and test scan</h3>
<div class="row"><input id="lightname" value="default" size="12" title="lighting profile name, e.g. lamps, daylight, dim"><button id="ref">Capture empty reference</button>
 <span class="mute">board empty, gantry head out of view</span> <span id="refmsg" class="mute"></span></div>
<div class="row"><button id="scan">Test scan</button> <span id="scanmsg" class="mute"></span></div>
<div class="row" style="align-items:flex-start">
 <img id="refimg" alt="" style="display:none;max-width:380px"><img id="scanimg" alt="" style="display:none;max-width:520px">
 <pre id="scanrows" style="font-size:18px;line-height:1.25;margin:0"></pre></div>

<h3 style="margin:22px 0 6px">Gantry</h3>
<div class="row"><span id="gst" class="mute">connecting...</span>
 <button id="ghome">Home</button><button id="grestart">Restart gantry</button><button id="gstop" style="background:#c23b2b;color:#fff;border-color:#c23b2b">STOP</button></div>
<div class="row"><span class="mute">Step</span>
 <select id="gstep" style="font:inherit;padding:6px"><option>1</option><option>5</option><option selected>10</option><option>25</option><option>50</option></select> mm
 <button data-gx="-1" data-gy="0">-X</button><button data-gx="1" data-gy="0">+X</button>
 <button data-gx="0" data-gy="-1">-Y</button><button data-gx="0" data-gy="1">+Y</button>
 <span class="mute">|</span> Go to <input id="gto" value="e4" size="9" style="font:inherit;padding:6px"> <button id="ggo">Go</button>
 <span class="mute">square, slot (white_3) or x,y mm</span></div>
<div id="gmsg" class="mute"></div>
<p class="mute">After calibrating, check the image: the green grid must sit on the squares, a1 bottom-left and dark.<br>Keyboard: ← / → turn 0.1°, hold Shift for 1°. Rotation is display only (nothing saved).
Orange cross = image centre. Aim for the whole board inside the frame with a little margin.</p>
</main><script>
const sl=document.getElementById('sl'),num=document.getElementById('num'),gr=document.getElementById('grid');
let angle=0,timer=null;
function norm(a){a=((a%360)+360)%360;return a>180?a-360:a}
function show(a){sl.value=a;num.value=(+a).toFixed(1)}
function send(a){angle=norm(+a);show(angle);clearTimeout(timer);
 timer=setTimeout(()=>fetch('/api/rotate?deg='+angle,{method:'POST'}),60)}
sl.oninput=()=>send(sl.value);num.onchange=()=>send(num.value);
document.querySelectorAll('button[data-d]').forEach(b=>b.onclick=()=>send(angle+ +b.dataset.d));
document.querySelectorAll('button[data-r]').forEach(b=>b.onclick=()=>send(+b.dataset.r));
gr.onchange=()=>fetch('/api/grid?on='+gr.checked,{method:'POST'});
document.addEventListener('keydown',e=>{if(e.target.tagName==='INPUT')return;
 if(e.key==='ArrowLeft')send(angle-(e.shiftKey?1:0.1));if(e.key==='ArrowRight')send(angle+(e.shiftKey?1:0.1))});
document.getElementById('cal').onclick=async()=>{const m=document.getElementById('calmsg');m.textContent='working...';
 const r=await (await fetch('/api/calibrate?a1='+document.getElementById('a1').value,{method:'POST'})).json();
 m.textContent=r.message;m.className=r.ok?'ok':'bad';
 const c=document.getElementById('check');if(r.ok){c.src='/check.jpg?'+Date.now();c.style.display='block'}};
document.getElementById('ref').onclick=async()=>{const m=document.getElementById('refmsg');m.textContent='capturing...';
 const r=await (await fetch('/api/reference?name='+encodeURIComponent(document.getElementById('lightname').value),{method:'POST'})).json();m.textContent=r.message;m.className=r.ok?'ok':'bad';
 if(r.ok){const i=document.getElementById('refimg');i.src='/img/reference.jpg?'+Date.now();i.style.display='block'}};
document.getElementById('scan').onclick=async()=>{const m=document.getElementById('scanmsg');m.textContent='scanning...';
 const r=await (await fetch('/api/scan',{method:'POST'})).json();
 if(!r.ok){m.textContent=r.message;m.className='bad';return}
 m.className='ok';m.textContent=`white ${r.white}, black ${r.black}, lowest confidence ${r.min_confidence}`+(r.low_confidence.length?` | below 0.90: ${r.low_confidence.join(' ')}`:'');
 document.getElementById('scanrows').textContent=r.rows.map((row,k)=>`${8-k} ${row}`).join('\\n')+'\\n  abcdefgh';
 const i=document.getElementById('scanimg');i.src='/img/scan.jpg?'+Date.now();i.style.display='block'};
let gbusy=false;
async function gact(url){if(gbusy)return;gbusy=true;const m=document.getElementById('gmsg');m.textContent='moving...';m.className='mute';
 try{const r=await fetch(url,{method:'POST'});const j=await r.json();
  if(!r.ok){m.textContent=j.detail||'error';m.className='bad'}else{m.textContent=j.note||'done'}}catch(e){m.textContent=String(e);m.className='bad'}
 finally{gbusy=false;gpoll()}}
document.querySelectorAll('button[data-gx]').forEach(b=>b.onclick=()=>{const s=+document.getElementById('gstep').value;
 gact(`/api/g/jog?dx=${b.dataset.gx*s}&dy=${b.dataset.gy*s}`)});
document.getElementById('ghome').onclick=()=>gact('/api/g/home');
document.getElementById('grestart').onclick=()=>gact('/api/g/restart');
document.getElementById('gstop').onclick=()=>gact('/api/g/stop');
document.getElementById('ggo').onclick=()=>gact('/api/g/goto?target='+encodeURIComponent(document.getElementById('gto').value));
async function gpoll(){if(gbusy)return;try{const s=await (await fetch('/api/g/status')).json();
 const pos=s.x!=null?`X ${s.x.toFixed(1)}  Y ${s.y.toFixed(1)}`:'';
 document.getElementById('gst').innerHTML=`<b>${s.state}</b> ${pos}${s.pn?' | switch: '+s.pn:''}${String(s.state).startsWith('Alarm')?' <span class="bad">press Home</span>':''}`}catch(e){}}
gpoll();setInterval(gpoll,1500);
let first=true;
async function poll(){try{const s=await (await fetch('/api/status')).json();
 if(first){angle=norm(s.rotation);show(angle);gr.checked=s.grid;first=false}
 const m=s.markers,all=[0,1,2,3].every(i=>m.includes(i));
 document.getElementById('st').innerHTML=`markers: <span class="${all?'ok':'bad'}">${m.length?m.join(', '):'none'}</span>${all?' (all four)':''} &nbsp; <span class="mute">${s.fps} fps</span>`}catch(e){}}
poll();setInterval(poll,1000);
</script></body></html>"""


# ---- empty-board reference and test scan ---------------------------------------------------
IMAGES = {"reference": b"", "scan": b""}


def _recent_frames(n: int, gap: float = 0.07) -> list:
    frames, last = [], None
    deadline = time.monotonic() + n * gap * 4 + 2
    while len(frames) < n and time.monotonic() < deadline:
        f = state["raw"]
        if f is not None and f is not last:
            frames.append(f.copy())
            last = f
        time.sleep(gap)
    return frames


@app.post("/api/reference")
def capture_reference(name: str = "default"):
    """Average 8 frames, warp with the saved calibration, save as the empty reference and as
    lighting profile `name` (vision/lighting.py; same name overwrites). Board must be EMPTY
    and the gantry head out of view. One per lighting condition the game should cope with."""
    hom = load_homography()
    if hom is None:
        return {"ok": False, "message": "calibrate first (no vision/calibration.json)"}
    # Re-measure with auto settings on the empty board, then freeze them: every later scan
    # (this page and the game's scan()) uses exactly these values. See vision/camera.py.
    picam2 = state["picam2"]
    if SETTINGS_PATH.exists():
        SETTINGS_PATH.unlink()
    picam2.set_controls({"AeEnable": True, "AwbEnable": True})
    time.sleep(2.0)
    saved = lock_settings(picam2)
    time.sleep(0.5)
    frames = _recent_frames(8)
    if not frames:
        return {"ok": False, "message": "no camera frames"}
    import numpy as np
    mean = np.mean([f.astype(np.float32) for f in frames], axis=0).round().astype(np.uint8)
    warped = warp(mean, hom)
    save_reference(warped)
    lighting.save_profile(name, warped, saved, hom)
    IMAGES["reference"] = cv2.imencode(".jpg", warped)[1].tobytes()
    return {"ok": True, "message": f"saved lighting profile '{lighting.safe_name(name)}' from {len(frames)} frames; camera settings locked "
            f"(exposure {saved['ExposureTime']} us, gain {saved['AnalogueGain']:.2f})"}


@app.post("/api/scan")
def test_scan():
    """Same as scan(): 3 frames, classify each against the reference, majority vote."""
    hom, ref = load_homography(), load_reference()
    if hom is None or ref is None:
        return {"ok": False, "message": "calibrate and capture the empty reference first"}
    frames = _recent_frames(3)
    warped = [warp(f, hom) for f in frames]
    offsets = lean_offsets(camera_pose(hom))  # same parallax correction as scan()
    squares, conf = vote([classify(w, ref, offsets) for w in warped])
    img = warped[-1].copy()
    for i, (lab, c) in enumerate(zip(squares, conf)):
        file, rank = i % 8, i // 8
        x, y = file * 100, 800 - (rank + 1) * 100
        colour = (0, 200, 0) if c >= 0.9 else (0, 165, 255) if c >= 0.7 else (0, 0, 255)
        if lab != "empty":
            cv2.putText(img, "W" if lab == "white" else "B", (x + 34, y + 64), cv2.FONT_HERSHEY_SIMPLEX, 1.6, (0, 0, 0), 7)
            cv2.putText(img, "W" if lab == "white" else "B", (x + 34, y + 64), cv2.FONT_HERSHEY_SIMPLEX, 1.6, (255, 255, 255), 3)
        cv2.rectangle(img, (x + 3, y + 3), (x + 97, y + 97), colour, 2)
        cv2.putText(img, f"{c:.2f}", (x + 6, y + 94), cv2.FONT_HERSHEY_SIMPLEX, 0.45, colour, 1)
    IMAGES["scan"] = cv2.imencode(".jpg", img)[1].tobytes()
    rows = ["".join({"empty": ".", "white": "W", "black": "B"}[squares[r * 8 + f]] for f in range(8)) for r in range(7, -1, -1)]
    low = [f"{'abcdefgh'[i % 8]}{i // 8 + 1}" for i, c in enumerate(conf) if c < 0.9]
    return {"ok": True, "rows": rows, "white": squares.count("white"), "black": squares.count("black"),
            "low_confidence": low, "min_confidence": round(min(conf), 2)}


@app.get("/img/{name}.jpg")
def image(name: str):
    from fastapi.responses import Response
    return Response(IMAGES.get(name, b""), media_type="image/jpeg")


# ---- gantry panel (only when started with --gantry) -------------------------------------
GANTRY = {"link": None, "lock": threading.Lock()}
JOG_FEED = 1200  # mm/min: brisk enough to reposition, slow enough to watch


def _gstatus() -> dict:
    line = fluidnc.status(GANTRY["link"], 1.0) or ""
    fields = line.strip("<>").split("|") if line else ["no reply"]
    out = {"state": fields[0], "x": None, "y": None, "pn": ""}
    for f in fields[1:]:
        if f.startswith("MPos:"):
            x, y, *_ = f[5:].split(",")
            out["x"], out["y"] = float(x), float(y)
        elif f.startswith("Pn:"):
            out["pn"] = f[3:]
    return out


def _send(line: str, timeout: float) -> tuple[bool, list[str]]:
    """Send one line, collect replies until ok / error / ALARM. Returns (ok, replies)."""
    link = GANTRY["link"]
    link.write(line.encode() + b"\n")
    end, replies = time.monotonic() + timeout, []
    while (reply := fluidnc.read_line(link, end)) is not None:
        if reply.strip():
            replies.append(reply.strip())
        if reply.strip() == "ok":
            return True, replies
        if reply.startswith(("error", "ALARM")):
            return False, replies
    replies.append(f"(no reply within {timeout:.0f}s)")
    return False, replies


def _grun(*lines: str, timeout: float = 15) -> dict:
    from fastapi import HTTPException
    if GANTRY["link"] is None:
        raise HTTPException(409, "gantry not connected (start with --gantry 172.20.10.10)")
    with GANTRY["lock"]:
        for line in lines:
            ok, replies = _send(line, timeout)
            if not ok:
                why = " | ".join(r for r in replies if r != "ok")[-300:]
                raise HTTPException(409, f"'{line}' failed: {why}. If homing failed, press Restart gantry, then Home.")
        fluidnc.wait_idle(GANTRY["link"], 180)
        return _gstatus()


@app.get("/api/g/status")
def g_status():
    if GANTRY["link"] is None:
        return {"state": "not connected"}
    if not GANTRY["lock"].acquire(timeout=0.3):
        return {"state": "busy"}
    try:
        return _gstatus()
    finally:
        GANTRY["lock"].release()


@app.post("/api/g/home")
def g_home():
    # Some alarms (soft limit, aborted move) refuse even $H until a soft reset ("Reset to
    # continue"). Ctrl-X first clears that; homing then re-establishes position anyway.
    link = GANTRY["link"]
    if link is not None:
        with GANTRY["lock"]:
            link.write(b"\x18")
            time.sleep(1.0)
            fluidnc.settle(link)
    return _grun("$H", timeout=180)


@app.post("/api/g/jog")
def g_jog(dx: float = 0, dy: float = 0):
    from fastapi import HTTPException
    if abs(dx) > 100 or abs(dy) > 100:
        raise HTTPException(400, "jog step too large")
    return _grun(f"G91 G1 X{dx:.3f} Y{dy:.3f} F{JOG_FEED}", "G90")


@app.post("/api/g/goto")
def g_goto(target: str):
    """A square ('e4'), a graveyard slot ('white_3') or 'x,y' in mm."""
    from fastapi import HTTPException
    target = target.strip().lower()
    if "," in target:
        x, y = (float(v) for v in target.split(","))
    else:
        table = CoordinateTable.load()
        try:
            x, y = table.square(target)
        except Exception:
            try:
                x, y = table.graveyard_slot(target)
            except Exception:
                raise HTTPException(404, f"unknown square or slot {target!r}")
    return _grun(f"G90 G1 X{x:.3f} Y{y:.3f} F{JOG_FEED}")


@app.post("/api/g/restart")
def g_restart():
    """Reboot FluidNC (clears stuck alarms and stale switch states), then reconnect."""
    import subprocess
    host = GANTRY.get("host")
    if not host:
        return {"note": "restart only works over WiFi (--gantry <ip>)"}
    with GANTRY["lock"]:
        link = GANTRY["link"]
        try:
            link.write(b"\x18")
            time.sleep(1.0)
            link.write(b"$Bye\n")
            time.sleep(0.5)
            link.close()
        except OSError:
            pass
        GANTRY["link"] = None
        deadline = time.monotonic() + 40
        went_down = False
        while time.monotonic() < deadline:
            up = subprocess.call(["ping", "-c", "1", "-W", "1", host], stdout=subprocess.DEVNULL) == 0
            went_down = went_down or not up
            if went_down and up:
                break
            time.sleep(0.5)
        time.sleep(2.0)
        GANTRY["link"] = fluidnc.connect(host=host)
    return {"note": "gantry restarted: press Home"}


@app.post("/api/g/stop")
def g_stop():
    link = GANTRY["link"]
    if link is not None:
        link.write(b"!")
        link.write(b"\x18")
    return {"note": "stopped and reset: FluidNC is unhomed, press Home"}


@app.get("/", response_class=HTMLResponse)
def page():
    return PAGE


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--http-port", type=int, default=8002)
    p.add_argument("--gantry", help="FluidNC host (e.g. 172.20.10.10) or serial port: adds the gantry panel")
    args = p.parse_args()
    if args.gantry:
        g = args.gantry
        if g.startswith("/dev/"):
            GANTRY["link"] = fluidnc.connect(port=g, host=None)
        else:
            GANTRY["link"], GANTRY["host"] = fluidnc.connect(host=g), g
    picam2 = open_camera()
    threading.Thread(target=capture_loop, args=(picam2,), daemon=True).start()
    print(f"open http://<pi-ip>:{args.http_port}  (Ctrl-C to quit)")
    uvicorn.run(app, host="0.0.0.0", port=args.http_port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
