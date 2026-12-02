"""Bench page at /bench: reed lamps, gantry controls and actuator controls, on the game's links.

Lives inside the game server on purpose. The actuator ESP32 accepts one TCP client at a time
(a second connection kicks the first), so a separate bench process and the game cannot both
hold it. Here both pages share the backend's FluidNCLink and ActuatorLink, and
MotionExecutor.op_lock keeps a bench action and a game move from ever overlapping: a bench
button pressed mid-move gets "busy", and a game move waits for a bench action to finish.

Read-only parts (reed lamps, position, top reed, log) work at any time, including during a move.
"""
import asyncio
import logging
import time
from collections import deque
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from motion.executor import MotionExecutor
from motion.homing import HOME_POSE, Homer

log = logging.getLogger("cxra.bench")
router = APIRouter(prefix="/bench")

_motion = None
_tasks: list[asyncio.Task] = []
_log: deque = deque(maxlen=400)
_seq = 0
_state = {
    "gantry": {"connected": False, "state": None, "x": None, "y": None, "pn": "", "age": None,
               "drivers": None, "error": None},
    "actuator": {"connected": False, "top": None, "error": None},
    "busy": None,
}
_last_report = 0.0
_stop_homing = False


def _add(text: str) -> None:
    global _seq
    _seq += 1
    _log.append((_seq, time.time(), text))


def _real() -> MotionExecutor:
    if not isinstance(_motion, MotionExecutor):
        raise HTTPException(409, "motion is simulated (CXRA_MOTION=sim): nothing to drive")
    return _motion


# ---- device listeners ------------------------------------------------------------------------
def _gantry_line(line: str) -> None:
    low = line.lower()
    if "driver not detected" in low:
        _state["gantry"]["drivers"] = "NOT detected (motor power off at boot? reboot after power-on)"
    elif "driver test passed" in low and _state["gantry"]["drivers"] != "NOT detected (motor power off at boot? reboot after power-on)":
        _state["gantry"]["drivers"] = "ok"
    if line.startswith("[MSG:INFO") and "driver" not in low and "alarm" not in low:
        return  # boot chatter: keep the log readable
    _add(f"gantry < {line}")


def _actuator_line(direction: str, line: str) -> None:
    low = line.lower()
    if "top:closed" in low or "fitted, closed" in low:
        _state["actuator"]["top"] = "closed"
    elif "top:open" in low or "fitted, open" in low:
        _state["actuator"]["top"] = "open"
    elif "top switch: not fitted" in low:
        _state["actuator"]["top"] = "not fitted"
    _add(f"actuator {direction} {line}")


# ---- lifecycle -------------------------------------------------------------------------------
async def start(motion) -> None:
    global _motion
    _motion = motion
    if not isinstance(motion, MotionExecutor):
        _add("motion is simulated: bench controls are off")
        return
    motion.gantry.listeners.append(_gantry_line)
    motion.actuator.listeners.append(_actuator_line)
    await _connect_gantry()
    await _connect_actuator()
    _tasks.append(asyncio.create_task(_poll_gantry()))
    _tasks.append(asyncio.create_task(_poll_actuator()))


async def stop() -> None:
    for t in _tasks:
        t.cancel()
    _tasks.clear()


async def _connect_gantry(reconnect: bool = False) -> bool:
    g = _state["gantry"]
    if reconnect:
        try:
            await _motion.gantry.close()
        except Exception:
            pass
    try:
        await _motion.gantry.open()
        g.update(connected=True, error=None)
        _add("gantry connected")
        await _driver_check()
        return True
    except Exception as exc:
        g.update(connected=False, error=f"can't reach FluidNC: {exc}")
        _add(f"gantry: can't connect ({exc})")
        return False


async def _connect_actuator(reconnect: bool = False) -> bool:
    a = _state["actuator"]
    if reconnect:
        try:
            await _motion.actuator.close()
        except Exception:
            pass
    try:
        await _motion.actuator.open()
        a.update(connected=True, error=None)
        _add("actuator connected. Its position is unknown until the first UP")
        return True
    except Exception as exc:
        a.update(connected=False, error=f"can't reach the actuator: {exc}")
        _add(f"actuator: can't connect ({exc})")
        return False


async def _driver_check() -> None:
    _state["gantry"]["drivers"] = None
    try:
        await _motion.gantry.send("$SS")  # FluidNC's boot log: driver detection lines
    except Exception as exc:
        _add(f"driver check failed: {exc}")
        return
    if _state["gantry"]["drivers"] is None:
        _state["gantry"]["drivers"] = "unknown"


async def _poll_gantry() -> None:
    global _last_report
    g = _state["gantry"]
    while True:
        if g["connected"]:
            try:
                rep = await asyncio.wait_for(_motion.gantry.report(), 2.0)
                g.update(state=rep["state"], x=rep["mpos"][0], y=rep["mpos"][1], pn=rep["pn"], error=None)
                _last_report = time.time()
            except asyncio.TimeoutError:
                pass  # link busy (FluidNC homing holds it): keep the last reading, age shows it
            except Exception as exc:
                g["error"] = str(exc)
        await asyncio.sleep(0.25)


async def _poll_actuator() -> None:
    while True:
        if _state["actuator"]["connected"]:
            try:
                await _motion.actuator.poll()
            except Exception as exc:
                _state["actuator"]["error"] = str(exc)
        await asyncio.sleep(0.4)


# ---- bench actions: one at a time, never during a game move ----------------------------------
async def _exclusive(name: str, coro):
    m = _real()
    if m.op_lock.locked():
        coro.close()
        raise HTTPException(409, f"busy: {_state['busy'] or 'a game move'} is running")
    async with m.op_lock:
        _state["busy"] = name
        try:
            return await coro
        except HTTPException:
            raise
        except Exception as exc:
            _add(f"{name} failed: {exc}")
            raise HTTPException(500, f"{name} failed: {exc}")
        finally:
            _state["busy"] = None


def _background(name: str, coro_fn) -> dict:
    """Long actions (homing, reboot) run in the background; the page watches the log."""
    m = _real()
    if m.op_lock.locked():
        raise HTTPException(409, f"busy: {_state['busy'] or 'a game move'} is running")

    async def run():
        async with m.op_lock:
            _state["busy"] = name
            t0 = time.time()
            try:
                await coro_fn()
                _add(f"{name}: done in {time.time() - t0:.0f} s")
            except Exception as exc:
                _add(f"{name} FAILED after {time.time() - t0:.0f} s: {exc}")
            finally:
                _state["busy"] = None

    _tasks.append(asyncio.create_task(run()))
    return {"note": f"{name} started: watch the log"}


class Jog(BaseModel):
    axis: str
    mm: float
    feed: float = 1500


@router.post("/api/gantry/jog")
async def gantry_jog(j: Jog):
    axis = j.axis.upper()
    if axis not in ("X", "Y") or not (0 < abs(j.mm) <= 100):
        raise HTTPException(400, "axis X/Y, 0 < |mm| <= 100")
    m = _real()

    async def go():
        g = m.gantry
        if (await g.report())["state"] == "Alarm":
            await g.send("$X")
        if not m.homed:  # unhomed soft limits are measured from a meaningless zero
            await g.send(f"$/axes/{axis.lower()}/soft_limits=false")
        elif not _free_jog:  # X has no FluidNC soft limit: the Pi's travel range is the guard
            rep = await g.report()
            lo, hi = m.config.x_range_mm if axis == "X" else m.config.y_range_mm
            target = (rep["mpos"][0 if axis == "X" else 1]) + j.mm
            if not lo <= target <= hi:
                raise HTTPException(409, f"{axis} {target:.1f} is outside travel {lo:g}..{hi:g} "
                                         "(Limits OFF to explore past it)")
        await g.send(f"$J=G91 G21 {axis}{j.mm:.3f} F{j.feed:.0f}")
        await g.wait_idle()
        return {"note": f"jog {axis}{j.mm:+g}"}

    return await _exclusive(f"jog {axis}", go())


@router.post("/api/gantry/stop")
async def gantry_stop():
    global _stop_homing
    _stop_homing = True
    m = _real()
    await m.gantry._realtime("\x85")  # jog cancel; homing also checks the stop flag
    _add("gantry STOP")
    return {"note": "stop sent"}


@router.post("/api/gantry/home")
async def gantry_home():
    m = _real()

    async def run():
        global _stop_homing
        _stop_homing = False
        m.homed = False
        homer = Homer(m.gantry, on_event=lambda msg: _add(f"[home] {msg}"),
                      should_stop=lambda: _stop_homing)
        await homer.home_all()
        m.homed = True

    return _background("verified home", run)


@router.post("/api/gantry/park")
async def gantry_park():
    m = _real()
    if not m.homed:
        raise HTTPException(409, "not homed: Home first")

    async def go():
        await m.gantry.move_and_settle(f"G90 G21 G1 X{HOME_POSE[0]} Y{HOME_POSE[1]} F3000")
        return {"note": "at the home pose"}

    return await _exclusive("park", go())


@router.post("/api/gantry/unlock")
async def gantry_unlock():
    m = _real()

    async def go():
        await m.gantry.send("$X")
        return {"note": "unlocked ($X). Not homed: jogs only"}

    return await _exclusive("unlock", go())


_free_jog = False


@router.post("/api/gantry/soft_limits")
async def gantry_soft_limits(on: bool):
    """Travel limits for bench jogs. ON (normal): the Pi checks X and Y against MotionConfig's
    range and FluidNC checks Y (its X limit stays off, see MotionConfig.x_range_mm). OFF: no
    check at all, to explore the frame. Nothing stops the carriage at the frame: small steps.
    Game moves are always checked on the Pi, whatever this says."""
    global _free_jog
    m = _real()

    async def go():
        global _free_jog
        await m.gantry.send(f"$/axes/y/soft_limits={'true' if on else 'false'}")
        await m.gantry.send("$/axes/x/soft_limits=false")
        _free_jog = not on
        return {"note": "limits ON" if on else "limits OFF: jog in small steps"}

    return await _exclusive("soft limits", go())


@router.post("/api/gantry/reboot")
async def gantry_reboot():
    m = _real()

    async def run():
        m.homed = False
        _state["gantry"]["drivers"] = None
        _add("rebooting FluidNC...")
        await m.gantry.restart()
        _add("FluidNC back")
        await _driver_check()

    return _background("reboot FluidNC", run)


@router.post("/api/gantry/drivers")
async def gantry_drivers():
    await _exclusive("driver check", _driver_check())
    return {"note": f"drivers: {_state['gantry']['drivers']}"}


@router.post("/api/gantry/reconnect")
async def gantry_reconnect():
    ok = await _exclusive("reconnect gantry", _connect_gantry(reconnect=True))
    return {"note": "gantry connected" if ok else _state["gantry"]["error"]}


# ---- actuator -------------------------------------------------------------------------------
SEQUENCES = {
    "home": ("UP",),
    "height1": ("UP", "DOWN 1"), "height2": ("UP", "DOWN 2"), "height3": ("UP", "DOWN 3"),
    "pick1": ("UP", "DOWN 1", "MAG_ON", "UP"), "pick2": ("UP", "DOWN 2", "MAG_ON", "UP"),
    "pick3": ("UP", "DOWN 3", "MAG_ON", "UP"),
    "place1": ("UP", "DOWN 1", "MAG_OFF", "UP"), "place2": ("UP", "DOWN 2", "MAG_OFF", "UP"),
    "place3": ("UP", "DOWN 3", "MAG_OFF", "UP"),
    "mag_on": ("MAG_ON",), "mag_off": ("MAG_OFF",),
}
#: Calibration keys of actuator.ino (not ACKed; replies show in the log).
RAW = {"F", "R", "u", "d", "0", "+", "-", ".", ",", "p", "?", "HEIGHTS",
       "STORE 1", "STORE 2", "STORE 3"}


@router.post("/api/actuator/seq/{name}")
async def actuator_seq(name: str):
    if name not in SEQUENCES:
        raise HTTPException(400, f"unknown sequence {name!r}")
    m = _real()
    lines = SEQUENCES[name]

    async def go():
        t0 = time.time()
        for line in lines:
            await m.actuator.send(line)
        return {"note": f"{' → '.join(lines)}: OK in {time.time() - t0:.1f} s"}

    return await _exclusive(f"actuator {name}", go())


class Raw(BaseModel):
    line: str


@router.post("/api/actuator/raw")
async def actuator_raw(r: Raw):
    if r.line not in RAW:
        raise HTTPException(400, f"not a calibration key: {r.line!r}")
    m = _real()

    async def go():
        await m.actuator.raw(r.line)
        return {"note": f"sent {r.line}"}

    return await _exclusive(f"actuator {r.line}", go())


@router.post("/api/actuator/stop")
async def actuator_stop():
    await _real().actuator.stop()
    return {"note": "actuator stop sent"}


@router.post("/api/actuator/reconnect")
async def actuator_reconnect():
    ok = await _exclusive("reconnect actuator", _connect_actuator(reconnect=True))
    return {"note": "actuator connected" if ok else _state["actuator"]["error"]}


# ---- state + page ---------------------------------------------------------------------------
@router.get("/api/state")
async def state(since: int = 0):
    g = dict(_state["gantry"])
    g["age"] = round(time.time() - _last_report, 1) if _last_report else None
    g["homed"] = bool(isinstance(_motion, MotionExecutor) and _motion.homed)
    busy = _state["busy"]
    if busy is None and isinstance(_motion, MotionExecutor) and _motion.op_lock.locked():
        busy = "game move / homing"
    return {"sim": not isinstance(_motion, MotionExecutor), "gantry": g,
            "actuator": dict(_state["actuator"]), "busy": busy, "seq": _seq,
            "log": [(i, time.strftime("%H:%M:%S", time.localtime(t)), s) for i, t, s in _log if i > since]}


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
async def page():
    return PAGE


PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>CXRA bench</title>
<style>
:root{--bg:#f6f6f4;--card:#fff;--ink:#1d1d1b;--mute:#6b6b66;--line:#ddd;--acc:#2f6fdf;--ok:#1f9d55;--bad:#d13b3b;--warn:#c98a00}
@media (prefers-color-scheme:dark){:root{--bg:#141414;--card:#1f1f1f;--ink:#eee;--mute:#999;--line:#333}}
*{box-sizing:border-box}body{margin:0;font:15px/1.4 system-ui,sans-serif;background:var(--bg);color:var(--ink)}
header{display:flex;gap:12px;align-items:center;padding:10px 16px;border-bottom:1px solid var(--line);flex-wrap:wrap}
header h1{font-size:17px;margin:0}header a{color:var(--acc)}
#busy{margin-left:auto;font-weight:600}
main{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:12px;padding:12px}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}
h2{font-size:14px;text-transform:uppercase;letter-spacing:.04em;color:var(--mute);margin:0 0 10px}
.lamps{display:flex;gap:10px}.lamp{flex:1;text-align:center;padding:14px 6px;border-radius:10px;border:2px solid var(--line);font-weight:700;font-size:18px}
.lamp small{display:block;font-weight:400;font-size:12px;color:var(--mute)}
.lamp.on{background:var(--ok);border-color:var(--ok);color:#fff}.lamp.on small{color:#fff}
.lamp.unk{opacity:.5}
.kv{display:grid;grid-template-columns:auto 1fr;gap:2px 10px;margin-top:10px;font-size:14px}.kv b{font-weight:600}
.bad{color:var(--bad);font-weight:600}.okc{color:var(--ok);font-weight:600}.warn{color:var(--warn);font-weight:600}
.row{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px;align-items:center}
button{font:inherit;padding:9px 11px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--ink);cursor:pointer}
button.pri{background:var(--acc);border-color:var(--acc);color:#fff}button.stop{background:var(--bad);border-color:var(--bad);color:#fff;font-weight:700;width:100%;padding:12px}
button:disabled{opacity:.4;cursor:default}
.pad{display:grid;grid-template-columns:repeat(3,64px);gap:6px;justify-content:center;margin-top:8px}.pad button{padding:14px 0}
select{font:inherit;padding:7px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--ink)}
#log{grid-column:1/-1;font:12px/1.45 ui-monospace,monospace;max-height:280px;overflow:auto;white-space:pre-wrap}
#note{font-size:14px;min-height:1.4em}
.mute{color:var(--mute);font-size:13px}
</style></head><body>
<header><h1>CXRA bench</h1><a href="/" target="_blank">open the game ↗</a><span id="note"></span><span id="busy"></span></header>
<main>
<p><a href="/bench/place">Placement calibration &rarr;</a> <span class="mute">make dropped pieces land in the middle of squares</span></p>
<section><h2>Reed switches</h2>
 <div class="lamps"><div id="lx" class="lamp unk">X<small>–</small></div><div id="ly" class="lamp unk">Y<small>–</small></div><div id="lt" class="lamp unk">Actuator top<small>–</small></div></div>
 <div class="kv"><span>FluidNC</span><b id="gstate">–</b><span>Position</span><b id="gpos">–</b><span>Homed</span><b id="ghomed">–</b><span>Drivers</span><b id="gdrv">–</b><span>Links</span><b id="links">–</b></div>
 <p class="mute">Lit = closed. X/Y should light only near their home switch; the top lamp only with the actuator fully up.</p>
</section>
<section><h2>Gantry</h2>
 <button class="stop" onclick="post('/bench/api/gantry/stop')">STOP gantry</button>
 <div class="row"><span class="mute">step</span><select id="step"><option>1</option><option selected>10</option><option>50</option><option>100</option></select><span class="mute">mm</span>
  <span class="mute">feed</span><select id="feed"><option>600</option><option selected>1500</option><option>3000</option></select></div>
 <div class="pad"><span></span><button onclick="jog('Y',1)">Y+</button><span></span>
  <button onclick="jog('X',-1)">X−</button><span></span><button onclick="jog('X',1)">X+</button>
  <span></span><button onclick="jog('Y',-1)">Y−</button><span></span></div>
 <div class="row"><button class="pri" onclick="post('/bench/api/gantry/home')">Home (verified)</button><button onclick="post('/bench/api/gantry/park')">Go to home pose</button><button onclick="post('/bench/api/gantry/unlock')">Unlock ($X)</button></div>
 <div class="row"><button onclick="post('/bench/api/gantry/reboot')">Reboot FluidNC</button><button onclick="post('/bench/api/gantry/drivers')">Driver check</button><button onclick="post('/bench/api/gantry/reconnect')">Reconnect</button></div>
 <div class="row"><button onclick="post('/bench/api/gantry/soft_limits?on=false')">Limits OFF</button><button onclick="post('/bench/api/gantry/soft_limits?on=true')">Limits ON</button></div>
 <p class="mute">Home toward H8. After any motor power cycle: Reboot FluidNC, and Drivers must say ok.</p>
</section>
<section><h2>Actuator</h2>
 <button class="stop" onclick="post('/bench/api/actuator/stop')">STOP actuator</button>
 <div class="row"><button class="pri" onclick="seq('home')">Home (up to reed)</button><button onclick="seq('mag_on')">Magnet ON</button><button onclick="seq('mag_off')">Magnet OFF</button></div>
 <div class="row"><button onclick="seq('height1')">Height 1 <span class="mute">K Q</span></button><button onclick="seq('height2')">Height 2 <span class="mute">R B N</span></button><button onclick="seq('height3')">Height 3 <span class="mute">P</span></button></div>
 <div class="row"><button onclick="seq('pick1')">Pick @1</button><button onclick="seq('pick2')">Pick @2</button><button onclick="seq('pick3')">Pick @3</button></div>
 <div class="row"><button onclick="seq('place1')">Place @1</button><button onclick="seq('place2')">Place @2</button><button onclick="seq('place3')">Place @3</button></div>
 <div class="row"><span class="mute">calibrate:</span><button onclick="raw('F')">▲ nudge</button><button onclick="raw('R')">▼ nudge</button><button onclick="raw(',')">nudge shorter</button><button onclick="raw('.')">nudge longer</button></div>
 <div class="row"><button onclick="raw('STORE 1')">Save as 1</button><button onclick="raw('STORE 2')">Save as 2</button><button onclick="raw('STORE 3')">Save as 3</button><button onclick="raw('HEIGHTS')">Heights</button><button onclick="raw('p')">Status</button><button onclick="post('/bench/api/actuator/reconnect')">Reconnect</button></div>
</section>
<section id="log"></section>
</main>
<script>
let since=0;const $=id=>document.getElementById(id);
function note(t,bad){$('note').textContent=t;$('note').className=bad?'bad':''}
async function post(url,body){try{const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):null});
 const j=await r.json();note(r.ok?(j.note||'ok'):(j.detail||r.status),!r.ok)}catch(e){note(String(e),true)}}
const jog=(a,s)=>post('/bench/api/gantry/jog',{axis:a,mm:s*+$('step').value,feed:+$('feed').value});
const seq=n=>post('/bench/api/actuator/seq/'+n);const raw=l=>post('/bench/api/actuator/raw',{line:l});
function lamp(id,on,known,txt){const e=$(id);e.className='lamp'+(on?' on':'')+(known?'':' unk');e.querySelector('small').textContent=txt}
async function tick(){try{const s=await (await fetch('/bench/api/state?since='+since)).json();
 const g=s.gantry,a=s.actuator,gk=g.connected&&g.state!=null;
 lamp('lx',gk&&g.pn.includes('X'),gk,gk?(g.pn.includes('X')?'closed':'open'):'no data');
 lamp('ly',gk&&g.pn.includes('Y'),gk,gk?(g.pn.includes('Y')?'closed':'open'):'no data');
 const tk=a.connected&&(a.top=='closed'||a.top=='open');lamp('lt',a.top=='closed',tk,a.top||'unknown (press Status)');
 $('gstate').textContent=g.connected?(g.state||'…')+(g.age>2?' (stale '+g.age+' s)':''):'not connected';
 $('gstate').className=g.state=='Alarm'?'warn':'';
 $('gpos').textContent=g.x==null?'–':'X '+g.x.toFixed(2)+'  Y '+g.y.toFixed(2);
 $('ghomed').textContent=g.homed?'yes':'no';$('ghomed').className=g.homed?'okc':'warn';
 $('gdrv').textContent=g.drivers||'–';$('gdrv').className=g.drivers=='ok'?'okc':(g.drivers&&g.drivers.startsWith('NOT')?'bad':'');
 $('links').innerHTML=(g.connected?'gantry ✓':'<span class=bad>gantry ✗</span>')+'  '+(a.connected?'actuator ✓':'<span class=bad>actuator ✗</span>')+(g.error?' <span class=bad>'+g.error+'</span>':'')+(a.error?' <span class=bad>'+a.error+'</span>':'');
 $('busy').textContent=s.sim?'motion simulated':(s.busy?'busy: '+s.busy:'');
 document.querySelectorAll('button:not(.stop)').forEach(b=>b.disabled=!!s.busy||s.sim);
 const L=$('log');const atEnd=L.scrollTop+L.clientHeight>=L.scrollHeight-4;
 for(const [i,t,txt] of s.log){const d=document.createElement('div');d.textContent=t+'  '+txt;
  if(/FAIL|FAULT|ALARM|not detected|error/i.test(txt))d.className='bad';L.appendChild(d);since=i}
 while(L.childNodes.length>400)L.removeChild(L.firstChild);if(atEnd)L.scrollTop=L.scrollHeight;
}catch(e){note('backend not answering',true)}}
setInterval(tick,300);tick();
</script></body></html>"""
