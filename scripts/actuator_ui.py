#!/usr/bin/env python3
"""Actuator test page: Home, three heights, small calibration controls.

    python scripts/actuator_ui.py --host 172.20.10.11     # over WiFi
    python scripts/actuator_ui.py --port /dev/ttyUSB1     # over USB
    python scripts/actuator_ui.py --sim                   # no hardware: fake ESP32, try the page

Then open http://<pi-ip>:8002. The buttons send exactly what the backend sends during a game
(UP, DOWN n, MAG_ON, MAG_OFF), so if this works, the game will too.
Only one program can hold the link: stop the backend, and close `nc` / Serial Monitor.
"""
import argparse
import queue
import re
import sys
import threading
import time
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse

import actuator

app = FastAPI()
link = None
link_args: dict = {}
link_lock = threading.Lock()
send_lock = threading.Lock()
log: deque[tuple[int, str]] = deque(maxlen=300)
log_seq = 0
acks: "queue.Queue[str]" = queue.Queue()
PROTOCOL_TIMEOUT_S = 20


#: Top reed as last reported: "closed", "open", "not fitted" or None (unknown yet).
top_state: str | None = None


def note_top(line: str) -> None:
    """Firmware prints TOP:CLOSED / TOP:open on every debounced change, and the status reply
    has 'top switch: fitted, CLOSED|open' or 'not fitted'."""
    global top_state
    low = line.lower()
    if "top:closed" in low or "fitted, closed" in low:
        top_state = "closed"
    elif "top:open" in low or "fitted, open" in low:
        top_state = "open"
    elif "top switch: not fitted" in low:
        top_state = "not fitted"


def add_log(text: str) -> None:
    global log_seq
    log_seq += 1
    log.append((log_seq, text))


def reconnect(reason: str) -> None:
    """The ESP32 rebooted or WiFi blipped: drop the dead socket and dial again until it answers."""
    global link
    with link_lock:
        add_log(f"!! link lost ({reason}); reconnecting...")
        try:
            link.close()
        except Exception:
            pass
        while True:
            try:
                link = actuator.NetLink(*link_args["net"]) if "net" in link_args else actuator.connect(**link_args)
                break
            except (OSError, SystemExit) as exc:
                time.sleep(2)
        add_log("!! reconnected. If the ESP32 rebooted, its position is unknown: press Home first.")


def reader() -> None:
    """Every line from the ESP32 goes to the log; OK / FAULT also wake whoever is waiting."""
    buf = b""
    while True:
        try:
            chunk = link.read(256)
        except Exception as exc:
            acks.put("FAULT:link_lost")  # wake a waiting command instead of letting it time out
            reconnect(str(exc))
            buf = b""
            continue
        buf += chunk
        while b"\n" in buf:
            raw, buf = buf.split(b"\n", 1)
            line = raw.decode(errors="replace").strip()
            if not line:
                continue
            add_log(f"< {line}")
            note_top(line)
            if line == "OK" or line.startswith("FAULT:"):
                acks.put(line)


def write(line: str) -> None:
    add_log(f"> {line}")
    try:
        link.write((line + "\n").encode())
    except OSError as exc:
        reconnect(str(exc))
        add_log(f"> {line}  (resent)")
        link.write((line + "\n").encode())


def command(line: str) -> str:
    """Protocol command: send, block until the ESP32 says the motion finished."""
    while not acks.empty():
        acks.get_nowait()  # stale acks from typed junk
    write(line)
    try:
        reply = acks.get(timeout=PROTOCOL_TIMEOUT_S)
    except queue.Empty:
        raise HTTPException(504, f"no reply to {line} in {PROTOCOL_TIMEOUT_S}s")
    if reply != "OK":
        raise HTTPException(409, f"{line}: {reply}")
    return reply


def protocol(*lines: str) -> dict:
    if not send_lock.acquire(blocking=False):
        raise HTTPException(409, "busy: previous command still running")
    try:
        t0 = time.time()
        for line in lines:
            command(line)
        return {"note": f"{' → '.join(lines)}: OK in {time.time() - t0:.1f}s"}
    finally:
        send_lock.release()


@app.post("/api/home")
def api_home():
    return protocol("UP")


@app.post("/api/height/{n}")
def api_height(n: int):
    if n not in (1, 2, 3):
        raise HTTPException(400, "height is 1, 2 or 3")
    return protocol("UP", f"DOWN {n}")  # DOWN only works from the top, same as in a game


@app.post("/api/pick/{n}")
def api_pick(n: int):
    """Full grab at height n: what the robot does on a pick_up."""
    return protocol("UP", f"DOWN {n}", "MAG_ON", "UP")


@app.post("/api/release/{n}")
def api_release(n: int):
    return protocol("UP", f"DOWN {n}", "MAG_OFF", "UP")


KEYS = set("FRud0+-.,[]mnp?")


@app.post("/api/key/{key}")
def api_key(key: str):
    """Calibration keys and STORE: fire and forget, replies show up in the log."""
    if (key not in KEYS and key not in ("STORE 1", "STORE 2", "STORE 3", "HEIGHTS", "CLEAR")
            and not re.fullmatch(r"MARGIN \d{1,4}", key)):
        raise HTTPException(400, f"unknown key {key!r}")
    if send_lock.locked():
        raise HTTPException(409, "busy: wait for the running command, or Stop")
    write(key)
    return {"note": f"sent {key}"}


@app.post("/api/stop")
def api_stop():
    write("s")  # no lock: must work mid-command. A running command answers FAULT:stopped.
    return {"note": "stop sent"}


@app.get("/api/log")
def api_log(since: int = 0):
    return {"seq": log_seq, "lines": [t for i, t in log if i > since], "top": top_state}


# ---- fake ESP32 for --sim -----------------------------------------------------------------

class SimLink:
    """Just enough of actuator.ino to exercise the page: timed moves, heights, faults."""

    def __init__(self):
        self.out = b""
        self.lock = threading.Lock()
        self.heights = {1: 900, 2: 1300, 3: 1700}
        self.pos, self.known = 0, False

    def _say(self, text: str, delay: float = 0.0):
        def go():
            time.sleep(delay)
            with self.lock:
                self.out += (text + "\n").encode()
        threading.Thread(target=go, daemon=True).start()

    def write(self, data: bytes):
        line = data.decode().strip()
        verb, _, arg = line.partition(" ")
        if verb == "UP":
            travel = 0 if (self.known and self.pos == 0) else (self.pos or max(self.heights.values())) + 300
            self.pos, self.known = 0, True
            self._say("OK", travel / 1000)
        elif verb == "DOWN":
            n = int(arg or 1)
            if not self.known or self.pos:
                self._say("FAULT:not_raised")
            else:
                self.pos = self.heights[n]
                self._say("OK", self.pos / 1000)
        elif verb in ("MAG_ON", "MAG_OFF", "DROP"):
            self._say("OK", 0.15)
        elif verb == "STORE":
            self.heights[int(arg)] = self.pos or 1000
            self._say(f"Stored height {arg} = {self.heights[int(arg)]} ms")
        elif line in ("p", "HEIGHTS", "?"):
            self._say("Heights (ms down from top):  " + "  ".join(f"{k}={v}" for k, v in self.heights.items()))
        elif line == "0":
            self.pos, self.known = 0, True
            self._say("Counters zeroed. This is the top.")
        else:
            self._say(f"(sim) {line}")

    def read(self, n: int) -> bytes:
        time.sleep(0.02)
        with self.lock:
            chunk, self.out = self.out[:n], self.out[n:]
        return chunk


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Actuator Test</title>
<style>
:root{--bg:#f6f6f4;--card:#fff;--ink:#1d1d1b;--mute:#6b6b66;--line:#ddd;--acc:#2f6fdb;--ok:#1f8a4c;--bad:#c23b2b}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--card:#20201f;--ink:#ececea;--mute:#9a9a95;--line:#353533;--acc:#6b9bff;--ok:#4cc27e;--bad:#ff6b5b}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.4 system-ui,sans-serif}
main{max-width:560px;margin:0 auto;padding:16px}
h1{font-size:18px;margin:0 0 12px}.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;margin-bottom:12px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:8px}
button{font:inherit;padding:10px 12px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--ink);cursor:pointer}
button.big{padding:18px 6px;font-weight:600}button.pri{background:var(--acc);border-color:var(--acc);color:#fff}
button.stop{background:var(--bad);border-color:var(--bad);color:#fff;font-weight:600;width:100%;padding:14px}
button.sm{padding:7px 8px;font-size:13px}button:disabled{opacity:.4}
.mute{color:var(--mute);font-size:13px}.ok{color:var(--ok)}.bad{color:var(--bad)}
#msg{min-height:1.4em;margin-top:8px}
#log{font:12px/1.35 ui-monospace,monospace;height:220px;overflow:auto;white-space:pre-wrap;background:var(--bg);border-radius:8px;padding:8px;margin-top:8px}
</style></head><body><main>
<h1>Actuator test</h1>

<div class="card">
 <button class="stop" onclick="stopNow()">STOP</button>
 <button class="big pri" style="width:100%;margin-top:8px" onclick="act('/api/home')">Home (all the way up)</button>
 <div class="grid">
  <button class="big" onclick="act('/api/height/1')">Height 1<br><span class="mute">K Q</span></button>
  <button class="big" onclick="act('/api/height/2')">Height 2<br><span class="mute">R B N</span></button>
  <button class="big" onclick="act('/api/height/3')">Height 3<br><span class="mute">pawn</span></button>
 </div>
 <div class="mute" style="margin-top:6px">Each height goes Home first, then down, exactly like a game move.</div>
 <div id="msg" class="mute"></div>
</div>

<div class="card"><b>Grab test</b>
 <div class="grid">
  <button class="sm" onclick="act('/api/pick/1')">Pick @1</button><button class="sm" onclick="act('/api/pick/2')">Pick @2</button><button class="sm" onclick="act('/api/pick/3')">Pick @3</button>
  <button class="sm" onclick="act('/api/release/1')">Place @1</button><button class="sm" onclick="act('/api/release/2')">Place @2</button><button class="sm" onclick="act('/api/release/3')">Place @3</button>
 </div>
 <div class="mute" style="margin-top:6px">Pick = down, magnet on, up. Place = down, magnet off, up.</div>
</div>

<div class="card"><b>Fine controls</b> <span class="mute">(calibration)</span>
 <div class="grid">
  <div id="toplamp" style="grid-column:1/-1;padding:10px;border-radius:8px;border:2px solid #888;text-align:center;font-weight:600;margin-bottom:6px">Top reed: unknown (press Status)</div>
  <button class="sm" onclick="key('F')">▲ nudge</button><button class="sm" onclick="key('u')">▲ run</button><button class="sm" onclick="key('0')">Set top here</button>
  <button class="sm" onclick="key('R')">▼ nudge</button><button class="sm" onclick="key('d')">▼ run</button><button class="sm" onclick="key('p')">Status</button>
  <button class="sm" onclick="key(',')">nudge shorter</button><button class="sm" onclick="key('.')">nudge longer</button><button class="sm" onclick="key('HEIGHTS')">Heights</button>
  <button class="sm" onclick="key('m')">Magnet ON</button><button class="sm" onclick="key('n')">Magnet OFF</button><button class="sm" onclick="if(confirm('Forget all three stored heights?'))key('CLEAR')">Clear heights</button>
  <span class="mute">UP margin (ms past the top on Home)</span><input id="margin" type="number" min="0" max="3000" value="300" style="width:80px"><button class="sm" onclick="key('MARGIN '+document.getElementById('margin').value)">Set margin</button>
  <button class="sm" onclick="store(1)">Save as 1</button><button class="sm" onclick="store(2)">Save as 2</button><button class="sm" onclick="store(3)">Save as 3</button>
 </div>
 <div class="mute" style="margin-top:6px">To set a height: ▲ run, STOP, Set top here. Then ▼ until the magnet touches that piece's crown, Save as n.
 "run" keeps going until STOP (15 s max).</div>
</div>

<div class="card"><b>ESP32 log</b><div id="log"></div></div>
</main><script>
let busy=false,since=0;
function msg(t,bad){const m=document.getElementById('msg');m.textContent=t;m.className=bad?'bad':'mute'}
function lock(on){busy=on;document.querySelectorAll('button:not(.stop)').forEach(b=>b.disabled=on)}
async function post(url){const r=await fetch(url,{method:'POST'});const t=await r.text();let j;try{j=JSON.parse(t)}catch(e){throw new Error(r.status+': '+t.slice(0,120))}if(!r.ok)throw new Error(j.detail||r.status);return j}
async function act(url){if(busy)return;lock(true);msg('moving...');
 try{msg((await post(url)).note)}catch(e){msg(e.message,true)}finally{lock(false)}}
async function key(k){try{await post('/api/key/'+encodeURIComponent(k))}catch(e){msg(e.message,true)}}
async function store(n){if(confirm('Save the current depth as height '+n+'?'))key('STORE '+n)}
async function stopNow(){try{msg((await post('/api/stop')).note)}catch(e){msg(e.message,true)}}
function topLamp(t){const el=document.getElementById('toplamp');if(!el)return;
 const m={closed:['Top reed: CLOSED (at the top)','#1f8a4c','#fff'],open:['Top reed: open','transparent',''],
  'not fitted':['Top reed: not fitted in this firmware','transparent','']}[t]||['Top reed: unknown (press Status)','transparent',''];
 el.textContent=m[0];el.style.background=m[1];el.style.color=m[2];el.style.borderColor=t==='closed'?'#1f8a4c':'#888'}
async function poll(){try{const j=await (await fetch('/api/log?since='+since)).json();since=j.seq;topLamp(j.top);
 if(j.lines.length){const el=document.getElementById('log');el.textContent+=j.lines.join('\\n')+'\\n';el.scrollTop=el.scrollHeight}}catch(e){}}
setInterval(poll,300);
</script></body></html>"""


@app.get("/", response_class=HTMLResponse)
def page():
    return PAGE


def main() -> int:
    global link
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", help="USB serial device (default: the only one connected)")
    p.add_argument("--host", help="WiFi, e.g. 172.20.10.11")
    p.add_argument("--sim", action="store_true", help="fake ESP32, no hardware")
    p.add_argument("--http-port", type=int, default=8002)
    args = p.parse_args()
    if args.host:
        h, _, prt = args.host.partition(":")
        link_args["net"] = (h, int(prt) if prt else 23)
    else:
        link_args.update(port=args.port, host=None)
    link = SimLink() if args.sim else actuator.connect(args.port, args.host)
    threading.Thread(target=reader, daemon=True).start()
    if not args.sim:
        time.sleep(0.3)
        write("?")  # show the stored heights in the log on startup
    print(f"open http://<pi-ip>:{args.http_port}  (Ctrl-C to quit)")
    uvicorn.run(app, host="0.0.0.0", port=args.http_port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
