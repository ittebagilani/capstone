#!/usr/bin/env python3
"""Homing and reed-switch bench page for the gantry.

    python gantry_tools/homing_ui.py [--host 172.20.10.10 | --port /dev/serial/...] [--http-port 8002]

Open http://<pi-ip>:8002 on a phone or laptop. Shows both reed switches live, jogs the head
(hold a button to move, release to stop), homes all / Y only / X only, and records the exact
position every time a switch turns on or off. Those edges, drawn on a map of the travel area,
show where each reed actually sees the carriage magnet (firmware/gantry/README.md: each reed
only sees the magnet near one position of the *other* axis).

Owns the FluidNC link: stop the backend, calibrate_ui.py and any `gantry.py term` first.
Starts even when the ESP32 is off and keeps reconnecting, so it can be left open while
powering up. Edges are appended to logs/homing_edges.jsonl.

Board orientation (Alex's frame): home is next to H8, +X runs toward the a-file, +Y toward
rank 1. The map draws home top-left.
"""
import argparse
import json
import queue
import socket
import sys
import threading
import time
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import asyncio

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

import gantry
from motion.fluidnc import FluidNCLink
from motion.homing import Homer
from motion.transport import TransportError

ROOT = Path(__file__).resolve().parent.parent
EDGE_LOG = ROOT / "logs" / "homing_edges.jsonl"
COORDS = ROOT / "firmware" / "coordinates.json"
#: Soft-limit ranges from firmware/gantry/config.yaml (mpos_mm .. mpos_mm + max_travel_mm).
SOFT_X, SOFT_Y = (5.0, 455.0), (10.0, 330.0)
POLL_S = 0.12          # status query period: at 120 mm/min that is ~0.25 mm between samples
HOLD_JOG_MM = 200      # max distance of one hold-to-jog; releasing the button cancels it

ALARMS = {
    "1": "hard limit hit",
    "2": "target beyond soft limits",
    "3": "reset while moving: position lost, home again",
    "6": "homing reset/aborted",
    "8": "homing: switch still closed after pull-off (pull-off too short, or the reed stays on)",
    "9": "homing: switch never closed within travel (magnet missed the reed)",
    "14": "homing: switch closed before homing started (stale reading, or head parked on it)",
}
ERRORS = {
    "8": "not allowed in Alarm: press Unlock (or Home)",
    "9": "locked in Alarm: press Unlock (or Home)",
    "15": "jog past soft limits: at the edge of travel",
}


class Link:
    """One FluidNC connection, USB or WiFi. A reader thread owns all input; status reports
    update `self.st`, everything else goes to the log and to whoever awaits an `ok`."""

    def __init__(self, host: str | None, port: str | None):
        self.host, self.port = host, port
        self.dev = None
        self.wlock = threading.Lock()      # writes from poller, HTTP handlers, homing thread
        self.clock = threading.Lock()      # one line command in flight at a time
        self.replies: queue.Queue[str] = queue.Queue()
        self.connected = False
        self.last_status_t = 0.0
        self.st = {"state": "disconnected", "x": None, "y": None, "pn": ""}
        self.homed_axes: set[str] = set()  # from FluidNC's [MSG:Homed:X] / $H ok
        #: Runtime soft-limit state per axis: True (config default), False (turned off here
        #: for unhomed jogging), None (unknown, e.g. after a reconnect).
        self.soft: dict[str, bool | None] = {"X": None, "Y": None}
        self.busy = ""                     # e.g. "$HY" while a homing cycle runs
        self.driver_faults: set[str] = set()   # axes whose TMC failed the boot test ($SS)
        #: While the verified homing runs it owns the link: every incoming line is copied to
        #: `tap`, the page's own `?` polling pauses (its replies would be read as the homing's),
        #: and `stop_flag` is how STOP reaches it.
        self.tap: queue.Queue | None = None
        self.stop_flag = False
        self.seq = 0
        self.log: deque = deque(maxlen=300)    # (seq, t, text)
        self.edges: deque = deque(maxlen=500)  # dicts
        self.trace: deque = deque(maxlen=6000) # (seq, x, y, pn)
        self._last_trace = None

    # ---- transport -------------------------------------------------------------------
    def _open(self):
        if self.host:
            h, _, p = self.host.partition(":")
            s = socket.create_connection((h, int(p) if p else 23), timeout=3)
            s.settimeout(0.1)
            return s
        try:
            path = gantry.find_port(self.port)
        except SystemExit as exc:
            raise OSError(str(exc))
        return gantry.open_serial(path)

    def _read(self) -> bytes:
        if isinstance(self.dev, socket.socket):
            try:
                data = self.dev.recv(4096)
            except socket.timeout:
                return b""
            if not data:
                raise ConnectionError("FluidNC closed the connection")
            return data
        return self.dev.read(4096)

    def write(self, data: bytes) -> None:
        with self.wlock:
            if not self.connected:
                raise HTTPException(503, "not connected to FluidNC")
            try:
                if isinstance(self.dev, socket.socket):
                    self.dev.sendall(data)
                else:
                    self.dev.write(data)
            except OSError as exc:
                self._drop(f"write failed: {exc}")
                raise HTTPException(503, f"write failed: {exc}")

    def _drop(self, why: str) -> None:
        if self.connected:
            self.note(f"[link] disconnected: {why}")
        self.connected = False
        self.homed_axes.clear()
        self.soft = {"X": None, "Y": None}
        self.st = {"state": "disconnected", "x": None, "y": None, "pn": ""}
        try:
            self.dev.close()
        except Exception:
            pass

    # ---- threads ---------------------------------------------------------------------
    def start(self) -> None:
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._poller, daemon=True).start()

    def _reader(self) -> None:
        target = self.host or self.port or "USB"
        warned = False
        while True:
            if not self.connected:
                try:
                    self.dev = self._open()
                except OSError as exc:
                    if not warned:
                        self.note(f"[link] can't reach FluidNC at {target}: {exc}. Retrying every 3 s.")
                        warned = True
                    time.sleep(3)
                    continue
                warned = False
                self.connected = True
                self.last_status_t = time.monotonic()
                self.note(f"[link] connected to {target}")
                buf = b""
                # Boot log: a TMC5160 that was unpowered at boot never gets configured and
                # silently ignores steps while FluidNC counts them (rig, 2026-12-01).
                if not WATCH_ONLY:
                    threading.Timer(0.5, self._boot_check).start()
            try:
                chunk = self._read()
            except (OSError, ConnectionError) as exc:
                self._drop(str(exc))
                time.sleep(1)
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode(errors="replace").strip()
                if line:
                    self._handle(line)
            if b"<" in buf and buf.rstrip().endswith(b">"):   # status reports may lack \n
                self._handle(buf.decode(errors="replace").strip())
                buf = b""

    def _boot_check(self) -> None:
        try:
            self.write(b"$SS\n")
        except HTTPException:
            pass

    def _poller(self) -> None:
        while True:
            time.sleep(POLL_S)
            if not self.connected or self.tap is not None:
                continue
            try:
                self.write(b"?")
            except HTTPException:
                continue
            if time.monotonic() - self.last_status_t > 3:
                # Homing over WiFi can starve status replies for seconds; that is not a fault.
                self.st["state"] = "no reply" if not self.busy else self.st["state"]

    # ---- input -----------------------------------------------------------------------
    def note(self, text: str) -> None:
        self.seq += 1
        self.log.append((self.seq, time.time(), text))

    def _handle(self, line: str) -> None:
        if self.tap is not None:
            self.tap.put(line)
        if line.startswith("<") and line.endswith(">"):
            self._status(line)
            return
        if line in ("ok",) or line.startswith(("error", "ALARM")):
            self.replies.put(line)
        if line.startswith("[MSG:Homed:"):
            self.homed_axes.update(c for c in line[len("[MSG:Homed:"):] if c in "XY")
        if line.startswith("ALARM:"):
            self.homed_axes.clear()
            code = line.split(":", 1)[1]
            line += f"   ({ALARMS.get(code, 'see FluidNC alarm codes')})"
        elif line.startswith("error:"):
            code = line.split(":", 1)[1]
            if code in ERRORS:
                line += f"   ({ERRORS[code]})"
        elif "RST" in line or "Grbl" in line or "FluidNC" in line and "ver" in line.lower():
            self.homed_axes.clear()
            self.soft = {"X": None, "Y": None}
        if " Axis " in line and ("driver not detected" in line or "driver test passed" in line):
            axis = line.split(" Axis ")[0].split()[-1]     # "[MSG:ERR: X Axis TMC ..." -> "X"
            (self.driver_faults.discard if "passed" in line else self.driver_faults.add)(axis)
        if line != "ok":
            self.note(line)

    def _status(self, line: str) -> None:
        self.last_status_t = time.monotonic()
        fields = line.strip("<>").split("|")
        st = {"state": fields[0], "x": None, "y": None, "pn": ""}
        for f in fields[1:]:
            if f.startswith(("MPos:", "WPos:")):
                x, y, *_ = f[5:].split(",")
                st["x"], st["y"] = float(x), float(y)
            elif f.startswith("Pn:"):
                st["pn"] = "".join(c for c in f[3:] if c in "XY")
        if st["state"].startswith("Home") and st["x"] is not None:
            # During a homing cycle FluidNC reports CoreXY *motor* positions (A = x+y,
            # B = x-y), not x/y. Rig data 2026-12-01: A+B constant through $HY, A-B = 20
            # (y = 10) through $HX. Convert so edges and the map stay in x/y.
            a, b = st["x"], st["y"]
            st["x"], st["y"] = (a + b) / 2, (a - b) / 2
        prev = self.st
        self.st = st
        if st["x"] is None:
            return
        for axis in "XY":
            was, now = axis in (prev.get("pn") or ""), axis in st["pn"]
            if was != now and prev.get("x") is not None:
                self._edge(axis, now, prev, st)
        last = self._last_trace
        if (last is None or last[3] != st["pn"]
                or abs(last[1] - st["x"]) + abs(last[2] - st["y"]) >= 0.4):
            self.seq += 1
            self._last_trace = (self.seq, st["x"], st["y"], st["pn"])
            self.trace.append(self._last_trace)

    def _edge(self, axis: str, on: bool, prev: dict, st: dict) -> None:
        e = {"t": time.time(), "switch": axis, "edge": "on" if on else "off",
             "x": st["x"], "y": st["y"], "from_x": prev["x"], "from_y": prev["y"],
             "state": st["state"], "homed": axis in self.homed_axes,
             "during": self.busy or ("homing" if st["state"].startswith("Home") else "jog")}
        self.edges.append(e)
        self.note(f"[edge] {axis} reed {'ON ' if on else 'OFF'} at X {st['x']:.2f}  Y {st['y']:.2f}"
                  f"  (was X {prev['x']:.2f} Y {prev['y']:.2f}, {e['during']})")
        try:
            EDGE_LOG.parent.mkdir(parents=True, exist_ok=True)
            with EDGE_LOG.open("a") as f:
                f.write(json.dumps(e) + "\n")
        except OSError:
            pass

    # ---- commands --------------------------------------------------------------------
    def command(self, line: str, timeout: float = 4.0) -> str:
        """Send one line, return FluidNC's `ok` / `error:n` / `ALARM:n`."""
        if self.tap is not None:
            raise HTTPException(409, "verified homing is running: wait, or press STOP")
        if not self.clock.acquire(timeout=1):
            raise HTTPException(409, f"busy ({self.busy or 'another command'})")
        try:
            while not self.replies.empty():
                self.replies.get_nowait()
            self.note(f"> {line}")
            self.write(line.encode() + b"\n")
            try:
                return self.replies.get(timeout=timeout)
            except queue.Empty:
                return "no reply"
        finally:
            self.clock.release()

    def set_soft(self, axis: str, on: bool) -> None:
        r = self.command(f"$/axes/{axis.lower()}/soft_limits={'true' if on else 'false'}")
        if r == "ok":
            self.soft[axis] = on
            self.note(f"[soft limits] {axis} {'on (homed)' if on else 'off: unhomed, nothing stops the head at the frame'}")
        else:
            raise HTTPException(409, f"FluidNC refused soft_limits for {axis}: {r}")

    def prepare_jog(self, dx: float, dy: float) -> None:
        """Make an unhomed jog possible: unlock an Alarm, and drop soft limits on any moving
        axis that isn't homed (its coordinates are wherever FluidNC booted, so the limits
        would clip real moves)."""
        if self.busy:
            raise HTTPException(409, f"wait: {self.busy} is running")
        if self.st["state"].startswith("Alarm"):
            r = self.command("$X")
            if r != "ok":
                raise HTTPException(409, f"unlock refused: {r}")
        for ax, d in (("X", dx), ("Y", dy)):
            if d and ax not in self.homed_axes and self.soft[ax] is not False:
                self.set_soft(ax, False)

    def home(self, line: str) -> None:
        if self.busy:
            raise HTTPException(409, f"already running {self.busy}")
        self.busy = line

        def run():
            t0 = time.monotonic()
            try:
                r = self.command(line, timeout=150)
                ok = r == "ok"
                if ok:
                    self.homed_axes.update("XY" if line == "$H" else line[2:])
                    for ax in sorted(self.homed_axes):   # homed: soft limits mean something again
                        if self.soft[ax] is not True:
                            self.set_soft(ax, True)
                self.note(f"[home] {line} {'finished' if ok else 'FAILED: ' + r} after {time.monotonic() - t0:.1f} s")
            except HTTPException as exc:
                self.note(f"[home] {line} not sent: {exc.detail}")
            finally:
                self.busy = ""

        threading.Thread(target=run, daemon=True).start()


class TapTransport:
    """motion's LineTransport over the page's own connection, so the backend's homing code
    (motion/homing.py) runs here unchanged while the lamps and the edge map stay live."""

    def __init__(self, link: "Link"):
        self.link = link

    async def open(self) -> None:
        deadline = time.monotonic() + 45
        while not self.link.connected:            # after a FluidNC reboot: wait for reconnect
            if time.monotonic() > deadline:
                raise TransportError("FluidNC did not reconnect")
            await asyncio.sleep(0.3)
        await asyncio.sleep(2.0)                  # let the page's boot check ($SS) finish
        self.link.tap = queue.Queue()

    async def close(self) -> None:
        self.link.tap = None

    async def write_line(self, line: str) -> None:
        if self.link.tap is None:
            raise TransportError("link not open")
        data = b"?" if line == "?" else line.encode() + b"\n"   # `?` is real-time: no newline
        try:
            self.link.write(data)
        except HTTPException as exc:
            raise TransportError(str(exc.detail))

    async def write_realtime(self, ch: str) -> None:
        if self.link.tap is None:
            raise TransportError("link not open")
        try:
            self.link.write(ch.encode("latin-1"))
        except HTTPException as exc:
            raise TransportError(str(exc.detail))

    async def read_line(self, timeout: float) -> str:
        q = self.link.tap
        if q is None:
            raise TransportError("link not open")
        try:
            return await asyncio.to_thread(q.get, True, timeout)
        except queue.Empty:
            raise asyncio.TimeoutError from None


def run_verified_home(lk: "Link") -> None:
    if lk.busy:
        raise HTTPException(409, f"already running {lk.busy}")
    lk.busy, lk.stop_flag = "verified home", False

    async def go():
        fl = FluidNCLink(TapTransport(lk))
        await fl.open()
        try:
            return await Homer(fl, on_event=lambda m: lk.note(f"[home] {m}"),
                               should_stop=lambda: lk.stop_flag).home_all()
        finally:
            await fl.close()

    def thread():
        t0 = time.monotonic()
        try:
            res = asyncio.run(go())
            lk.homed_axes = {"X", "Y"}
            lk.soft = {"X": True, "Y": True}
            lk.note(f"[home] DONE in {time.monotonic() - t0:.0f} s. Switch at 0 within "
                    + ", ".join(f"{a} {v:+.2f} mm" for a, v in res.items()))
        except Exception as exc:
            lk.homed_axes.clear()
            lk.soft = {"X": None, "Y": None}
            lk.note(f"[home] FAILED after {time.monotonic() - t0:.0f} s: {exc}")
        finally:
            lk.tap = None
            lk.busy = ""

    threading.Thread(target=thread, daemon=True).start()


link: Link
app = FastAPI()


class Cmd(BaseModel):
    kind: str
    dx: float = 0
    dy: float = 0
    feed: float = 300
    line: str = ""


def hold_distance(sx: int, sy: int) -> tuple[float, float]:
    """Hold-to-jog target. When homed, stop short of the soft limits: FluidNC rejects a jog
    whose end is outside them instead of truncating it."""
    d = HOLD_JOG_MM
    st = link.st
    if st["x"] is not None:
        for ax, s, pos, (lo, hi) in (("X", sx, st["x"], SOFT_X), ("Y", sy, st["y"], SOFT_Y)):
            if ax not in link.homed_axes or link.soft[ax] is False:
                continue
            if s > 0:
                d = min(d, hi - 0.5 - pos)
            elif s < 0:
                d = min(d, pos - (lo + 0.5))
    d = max(d, 0.0)
    return sx * d, sy * d


WATCH_ONLY = False   # --watch: lamps/map only, runs beside the game backend


@app.post("/api/cmd")
def api_cmd(c: Cmd):
    if WATCH_ONLY:
        raise HTTPException(403, "watch-only mode (the game backend controls the gantry)")
    k = c.kind
    feed = max(10.0, min(c.feed, 3000.0))
    if k == "verified_home":
        run_verified_home(link)
        return {"ok": True, "note": "verified homing started: watch the console"}
    if k in ("$H", "$HX", "$HY"):
        link.home(k)
        return {"ok": True, "note": f"{k} started"}
    if k == "jog_step":
        if abs(c.dx) > 50 or abs(c.dy) > 50:
            raise HTTPException(400, "step too large")
        link.prepare_jog(c.dx, c.dy)
        return {"reply": link.command(f"$J=G91 G21 X{c.dx:.3f} Y{c.dy:.3f} F{feed:.0f}")}
    if k == "jog_hold":
        link.prepare_jog(c.dx, c.dy)
        dx, dy = hold_distance(int(c.dx), int(c.dy))
        if dx == 0 and dy == 0:
            return {"reply": "at soft limit"}
        return {"reply": link.command(f"$J=G91 G21 X{dx:.3f} Y{dy:.3f} F{feed:.0f}")}
    if k == "jog_cancel":
        link.write(b"\x85")
        return {"ok": True}
    if k == "stop":
        link.stop_flag = True
        link.write(b"\x85")
        link.write(b"\x18")
        link.homed_axes.clear()
        link.note("[stop] jog cancel + reset sent: FluidNC is unhomed now")
        return {"ok": True, "note": "stopped; FluidNC is unhomed"}
    if k == "hold":
        link.write(b"!")
        return {"ok": True}
    if k == "resume":
        link.write(b"~")
        return {"ok": True}
    if k == "reset":
        link.write(b"\x18")
        link.homed_axes.clear()
        return {"ok": True, "note": "reset; unhomed"}
    if k == "unlock":
        return {"reply": link.command("$X")}
    if k == "restart":
        link.homed_axes.clear()
        link.write(b"\x18")
        time.sleep(0.5)
        link.write(b"$Bye\n")
        return {"ok": True, "note": "rebooting FluidNC; the page reconnects by itself"}
    if k == "raw":
        line = c.line.strip()
        if not line:
            raise HTTPException(400, "empty command")
        return {"reply": link.command(line, timeout=10)}
    if k == "clear_edges":
        link.edges.clear()
        link.trace.clear()
        link._last_trace = None
        return {"ok": True}
    raise HTTPException(400, f"unknown command {k!r}")


@app.get("/api/state")
def api_state(log_since: int = 0, trace_since: int = 0):
    return {
        "connected": link.connected, "target": link.host or link.port or "USB",
        **link.st, "homed": "".join(sorted(link.homed_axes)),
        "soft_off": "".join(a for a in "XY" if link.soft[a] is False), "busy": link.busy, "driver_fault": ", ".join(sorted(link.driver_faults)),
        "age": round(time.monotonic() - link.last_status_t, 1) if link.connected else None,
        "log": [l for l in link.log if l[0] > log_since],
        "trace": [p for p in link.trace if p[0] > trace_since],
        "edges": list(link.edges),
        "trace_reset": bool(link.trace) and link.trace[0][0] > trace_since + 1 and trace_since > 0,
    }


@app.get("/api/layout")
def api_layout():
    out = {"soft_x": SOFT_X, "soft_y": SOFT_Y, "board": None, "park": None, "graveyard": []}
    try:
        d = json.loads(COORDS.read_text())
        c = d["coordinates"]
        out["board"] = {k: c[k] for k in ("a1", "h1", "h8", "a8")}
        out["square"] = d.get("square_size_mm")
        out["park"] = d.get("park")
        out["graveyard"] = list(d.get("graveyard", {}).values())
    except (OSError, ValueError, KeyError):
        pass
    return out


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Gantry Homing</title>
<style>
:root{--bg:#f5f5f2;--card:#fff;--ink:#1c1c1a;--mute:#6d6d67;--line:#dcdcd6;--acc:#2f6fdb;--ok:#1f8a4c;--bad:#c23b2b;--x:#d97706;--y:#2563eb;--xy:#9333ea;--dot:#b9b9b2}
@media (prefers-color-scheme:dark){:root{--bg:#151514;--card:#1f1f1e;--ink:#ececea;--mute:#9a9a94;--line:#343432;--acc:#6b9bff;--ok:#4cc27e;--bad:#ff6b5b;--x:#f59e0b;--y:#60a5fa;--xy:#c084fc;--dot:#4a4a46}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.4 system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:14px;display:grid;grid-template-columns:minmax(0,420px) minmax(0,1fr);gap:12px}
@media (max-width:820px){main{grid-template-columns:1fr}}
h1{font-size:17px;margin:0}.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;margin-bottom:12px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.sp{justify-content:space-between}
button{font:inherit;padding:9px 12px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--ink);cursor:pointer;touch-action:none;user-select:none;-webkit-user-select:none}
button:active{filter:brightness(.92)}button.pri{background:var(--acc);border-color:var(--acc);color:#fff}
button.stop{background:var(--bad);border-color:var(--bad);color:#fff;font-weight:700;padding:12px 18px}
.pos{font:600 22px ui-monospace,monospace}.mute{color:var(--mute);font-size:13px}.bad{color:var(--bad)}.ok{color:var(--ok)}
.lamps{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px}
.lamp{border:2px solid var(--line);border-radius:10px;padding:10px;text-align:center;font-weight:600;transition:background .08s}
.lamp small{display:block;font-weight:400;color:var(--mute)}
.lamp.on.X{background:var(--x);border-color:var(--x);color:#fff}.lamp.on.Y{background:var(--y);border-color:var(--y);color:#fff}
.lamp.on small{color:#fff}
.pad{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-top:8px}.pad button{padding:16px 4px;font-weight:600}
.pad button.held{background:var(--acc);color:#fff;border-color:var(--acc)}
select,input{font:inherit;padding:7px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--ink)}
table{width:100%;border-collapse:collapse;font-size:13px}td,th{padding:4px;border-top:1px solid var(--line);text-align:left}th{color:var(--mute);font-weight:500}
td.num{font-family:ui-monospace,monospace}
#log{font:12px/1.35 ui-monospace,monospace;height:220px;overflow:auto;white-space:pre-wrap;background:var(--bg);border-radius:6px;padding:6px}
svg{width:100%;height:auto;display:block;background:var(--bg);border-radius:8px}
.key{display:inline-block;width:10px;height:10px;border-radius:50%;margin:0 4px 0 10px;vertical-align:middle}
#banner{display:none;padding:10px;border-radius:8px;margin-bottom:10px;background:var(--bad);color:#fff}
</style></head><body><main>
<div>
 <div class="card">
  <div class="row sp"><h1>Gantry homing</h1><button class="stop" onclick="cmd('stop')">STOP</button></div>
  <div id="banner"></div>
  <div id="drv" class="card" style="display:none;background:var(--bad);color:#fff;border:0"></div>
  <div class="pos" id="pos">X –  Y –</div>
  <div id="state" class="mute">connecting…</div>
  <div class="lamps">
   <div class="lamp X" id="lampX">X reed<small id="lx">open</small></div>
   <div class="lamp Y" id="lampY">Y reed<small id="ly">open</small></div>
  </div>
 </div>

 <div class="card"><b>Home</b>
  <div class="row" style="margin-top:8px">
   <button class="pri" onclick="cmd('verified_home')">Home (verified, sketch logic)</button>
  </div>
  <div class="mute" style="margin-top:6px">Y then X like Alex's sketch: step in, stop and re-read the switch, back off until it opens,
   re-approach to prove it's real (false triggers are skipped), then FluidNC zeroes from 2 mm away and the zero is checked. Progress in the console. About 1–2 min.</div>
  <div class="row" style="margin-top:10px"><span class="mute">FluidNC's own:</span>
   <button onclick="cmd('$H')">$H</button>
   <button onclick="cmd('$HY')">$HY</button><button onclick="cmd('$HX')">$HX</button>
  </div>
  <div class="row" style="margin-top:8px">
   <button onclick="cmd('unlock')">Unlock ($X)</button><button onclick="cmd('hold')">Feed hold</button>
   <button onclick="cmd('resume')">Resume</button><button onclick="cmd('reset')">Reset</button>
   <button onclick="if(confirm('Reboot FluidNC?'))cmd('restart')">Reboot FluidNC</button>
  </div>
 </div>

 <div class="card"><div class="row sp"><b>Jog</b>
   <label class="mute"><input type="checkbox" id="stepmode"> step mode</label></div>
  <div class="row" style="margin-top:6px">
   <span class="mute">Speed</span><select id="feed"><option>60</option><option selected>120</option><option>300</option><option>600</option><option>1200</option><option>2400</option></select><span class="mute">mm/min</span>
   <span class="mute" id="steplbl" style="display:none">Step</span><select id="step" style="display:none"><option>0.1</option><option>0.5</option><option selected>1</option><option>5</option><option>10</option><option>25</option></select>
  </div>
  <div class="pad" id="pad"></div>
  <div class="mute" style="margin-top:6px" id="jhint">Hold a button to move, release to stop. Go slowly (60–120 mm/min) across a switch to get a sharp edge position.</div>
  <div class="mute" style="margin-top:6px">No homing needed: jogging unlocks FluidNC and turns soft limits off on any unhomed axis.
   <b>Nothing then stops the head at the frame except you</b> – the reed switches only act during homing. Homing an axis turns its soft limits back on.</div>
 </div>

 <div class="card"><b>Console</b>
  <div id="log" style="margin-top:6px"></div>
  <div class="row" style="margin-top:6px"><input id="raw" placeholder="raw FluidNC line, e.g. $Limits  $SS  $CD" style="flex:1" onkeydown="if(event.key==='Enter')sendRaw()"><button onclick="sendRaw()">Send</button></div>
 </div>
</div>

<div>
 <div class="card"><div class="row sp"><b>Reed switch map</b><button onclick="cmd('clear_edges')">Clear map</button></div>
  <div class="mute" style="margin:4px 0 8px">Every status sample since the page started, coloured by which reed read closed. Rings mark the exact on/off edges. Home is top-left; board outline from coordinates.json.
   <span class="key" style="background:var(--dot)"></span>none<span class="key" style="background:var(--x)"></span>X<span class="key" style="background:var(--y)"></span>Y<span class="key" style="background:var(--xy)"></span>both</div>
  <svg id="map" viewBox="-20 -20 500 380"></svg>
 </div>
 <div class="card"><b>Switch edges</b> <span class="mute">(also in logs/homing_edges.jsonl)</span>
  <table style="margin-top:6px"><thead><tr><th>time</th><th>reed</th><th>edge</th><th>X</th><th>Y</th><th>during</th></tr></thead><tbody id="edges"></tbody></table>
 </div>
</div>
</main><script>
const $=id=>document.getElementById(id);
let logSeq=0,traceSeq=0,layout=null,trace=[],st={};
const DIRS=[[-1,-1,'↖'],[0,-1,'−Y<br><span class="mute">toward rank 8</span>'],[1,-1,'↗'],
 [-1,0,'−X<br><span class="mute">toward h-file</span>'],[0,0,''],[1,0,'+X<br><span class="mute">toward a-file</span>'],
 [-1,1,'↙'],[0,1,'+Y<br><span class="mute">toward rank 1</span>'],[1,1,'↘']];
$('pad').innerHTML=DIRS.map(([x,y,l])=>x||y?`<button data-x="${x}" data-y="${y}">${l}</button>`:'<span></span>').join('');
$('stepmode').onchange=()=>{const s=$('stepmode').checked;$('step').style.display=$('steplbl').style.display=s?'':'none';
 $('jhint').textContent=s?'Each tap moves one step.':'Hold a button to move, release to stop. Go slowly (60–120 mm/min) across a switch to get a sharp edge position.'};
let held=null;
for(const b of $('pad').querySelectorAll('button')){
 const x=+b.dataset.x,y=+b.dataset.y;
 b.addEventListener('pointerdown',e=>{e.preventDefault();b.setPointerCapture(e.pointerId);
  if($('stepmode').checked){const s=+$('step').value;cmd('jog_step',{dx:x*s,dy:y*s});return}
  held=b;b.classList.add('held');cmd('jog_hold',{dx:x,dy:y})});
 const up=()=>{if(held!==b)return;held=null;b.classList.remove('held');cmd('jog_cancel')};
 b.addEventListener('pointerup',up);b.addEventListener('pointercancel',up);b.addEventListener('lostpointercapture',up);
}
window.addEventListener('blur',()=>{if(held){held.classList.remove('held');held=null;cmd('jog_cancel')}});
async function cmd(kind,extra){
 try{const r=await fetch('/api/cmd',{method:'POST',headers:{'content-type':'application/json'},
   body:JSON.stringify({kind,feed:+$('feed').value,...(extra||{})})});
  const j=await r.json();if(!r.ok)banner(j.detail||'error');
  else if(j.reply&&j.reply!=='ok')banner('FluidNC: '+j.reply);
  else banner(null);
  poll();return j}catch(e){banner(String(e))}}
function sendRaw(){const v=$('raw').value;if(v){cmd('raw',{line:v});$('raw').value=''}}
function banner(t){const b=$('banner');b.style.display=t?'block':'none';b.textContent=t||''}
function f(v){return v==null?'–':v.toFixed(2)}
function lamp(ax,on){$('lamp'+ax).classList.toggle('on',on);$('l'+ax.toLowerCase()).textContent=on?'TRIGGERED':'open'}
async function poll(){
 let s;try{s=await (await fetch(`/api/state?log_since=${logSeq}&trace_since=${traceSeq}`)).json()}catch(e){$('state').textContent='page lost the Pi';return}
 $('drv').style.display=s.driver_fault?'block':'none';
 $('drv').innerHTML=s.driver_fault?`<b>Motors won't move:</b> TMC5160 driver not detected on ${s.driver_fault}.<br>Motor power was off when FluidNC booted. Turn the motor supply on, then press <b>Reboot FluidNC</b>.`:'';
 st=s;$('pos').textContent=`X ${f(s.x)}  Y ${f(s.y)}`;
 let t=s.connected?s.state:`not connected (${s.target}) – power the gantry ESP32 / check the hotspot`;
 if(s.connected){t+=s.homed==='XY'?'  · homed':s.homed?`  · only ${s.homed} homed`:'  · not homed (position is relative to boot)';
  if(s.soft_off)t+=`  · soft limits OFF on ${s.soft_off}`;if(s.busy)t+=`  · running ${s.busy}`;if(s.age>1)t+=`  · last status ${s.age}s ago`}
 $('state').textContent=t;$('state').className=(!s.connected||String(s.state).startsWith('Alarm'))?'bad':'mute';
 lamp('X',(s.pn||'').includes('X'));lamp('Y',(s.pn||'').includes('Y'));
 if(s.log.length){const L=$('log'),stick=L.scrollTop+L.clientHeight>=L.scrollHeight-4;
  for(const [q,ts,txt] of s.log){const d=document.createElement('div');d.textContent=new Date(ts*1000).toLocaleTimeString()+'  '+txt;
   if(/ALARM|error|FAIL|disconnected/.test(txt))d.className='bad';else if(txt.startsWith('[edge]'))d.style.fontWeight='600';L.appendChild(d);logSeq=q}
  while(L.childNodes.length>400)L.removeChild(L.firstChild);if(stick)L.scrollTop=L.scrollHeight}
 if(s.trace_reset||(!s.trace.length&&!s.edges.length&&trace.length))trace=[];
 for(const p of s.trace){trace.push(p);traceSeq=p[0]}if(trace.length>6000)trace=trace.slice(-6000);
 $('edges').innerHTML=s.edges.slice(-40).reverse().map(e=>`<tr><td>${new Date(e.t*1000).toLocaleTimeString()}</td><td><b style="color:var(--${e.switch.toLowerCase()})">${e.switch}</b></td><td>${e.edge}</td><td class="num">${e.x.toFixed(2)}</td><td class="num">${e.y.toFixed(2)}</td><td>${e.during}${e.homed?'':' <span class="mute">(unhomed)</span>'}</td></tr>`).join('')||'<tr><td colspan="6" class="mute">no switch edges yet – jog across a switch</td></tr>';
 draw(s)}
function col(pn){return pn.includes('X')&&pn.includes('Y')?'var(--xy)':pn.includes('X')?'var(--x)':pn.includes('Y')?'var(--y)':'var(--dot)'}
function draw(s){
 let g='';
 if(layout){const [x0,x1]=layout.soft_x,[y0,y1]=layout.soft_y;
  g+=`<rect x="${x0}" y="${y0}" width="${x1-x0}" height="${y1-y0}" fill="none" stroke="var(--line)" stroke-dasharray="4 4"/>`;
  g+=`<text x="${x0}" y="${y1+14}" font-size="10" fill="var(--mute)">soft limits X ${x0}–${x1}, Y ${y0}–${y1}</text>`;
  if(layout.board){const b=layout.board,h=(layout.square||35)/2;
   const xs=[b.a1[0],b.h1[0],b.h8[0],b.a8[0]],ys=[b.a1[1],b.h1[1],b.h8[1],b.a8[1]];
   const L=Math.min(...xs)-h,R=Math.max(...xs)+h,T=Math.min(...ys)-h,B=Math.max(...ys)+h;
   g+=`<rect x="${L}" y="${T}" width="${R-L}" height="${B-T}" fill="none" stroke="var(--mute)" opacity=".5"/>`;
   for(const [n,p] of Object.entries(b))g+=`<text x="${p[0]}" y="${p[1]+4}" font-size="11" text-anchor="middle" fill="var(--mute)">${n}</text>`}
  for(const p of layout.graveyard)g+=`<rect x="${p[0]-3}" y="${p[1]-3}" width="6" height="6" fill="none" stroke="var(--line)"/>`;
  if(layout.park)g+=`<circle cx="${layout.park[0]}" cy="${layout.park[1]}" r="4" fill="none" stroke="var(--ok)" stroke-width="1.5"/><text x="${layout.park[0]+7}" y="${layout.park[1]+12}" font-size="10" fill="var(--ok)">park</text>`}
 g+=`<line x1="0" y1="0" x2="460" y2="0" stroke="var(--line)"/><line x1="0" y1="0" x2="0" y2="340" stroke="var(--line)"/><text x="3" y="-6" font-size="10" fill="var(--mute)">0,0 (home)</text><text x="440" y="-6" font-size="10" fill="var(--mute)">+X →</text><text x="-16" y="340" font-size="10" fill="var(--mute)">+Y</text>`;
 for(const p of trace)g+=`<circle cx="${p[1]}" cy="${p[2]}" r="${p[3]?1.8:1}" fill="${col(p[3])}"/>`;
 for(const e of s.edges){const c=`var(--${e.switch.toLowerCase()})`;
  g+=`<circle cx="${e.x}" cy="${e.y}" r="5" fill="${e.edge==='on'?c:'none'}" fill-opacity=".35" stroke="${c}" stroke-width="1.5"/>`}
 if(s.x!=null)g+=`<g stroke="var(--bad)" stroke-width="1.5"><line x1="${s.x-8}" y1="${s.y}" x2="${s.x+8}" y2="${s.y}"/><line x1="${s.x}" y1="${s.y-8}" x2="${s.x}" y2="${s.y+8}"/></g>`;
 $('map').innerHTML=g}
fetch('/api/layout').then(r=>r.json()).then(j=>{layout=j});
poll();setInterval(poll,250);
</script></body></html>"""


@app.get("/", response_class=HTMLResponse)
def page():
    return PAGE


def main() -> int:
    global link
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", help="gantry serial device (default: the only one connected)")
    p.add_argument("--host", help="FluidNC over WiFi, e.g. 172.20.10.10")
    p.add_argument("--http-port", type=int, default=8002)
    p.add_argument("--watch", action="store_true",
                   help="read-only: only status queries, every button refused. Safe beside the game backend")
    args = p.parse_args()
    global WATCH_ONLY
    WATCH_ONLY = args.watch
    link = Link(args.host, args.port)
    link.start()
    print(f"open http://<pi-ip>:{args.http_port}  (Ctrl-C to quit)")
    uvicorn.run(app, host="0.0.0.0", port=args.http_port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
