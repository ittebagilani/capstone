"""Placement calibration at /bench/place: make the gantry drop pieces in the middle of squares.

The four-corner calibration (gantry_tools/calibrate_ui.py) marks where the *head* looks centred.
The magnet's pick-up point isn't exactly there, so dropped pieces land a few mm off: one
offset, the same on every square. This page measures it with the camera and folds it into the
corners, so all 96 points (64 squares + 32 graveyard slots) inherit it.

Per corner square, with a BLACK piece on it:
  Pick & drop  the gantry picks the piece up and puts it down on the same square, then parks
  Before       camera finds the piece where the gantry left it
  (nudge)      you slide it to the centre of the square by hand
  After        camera finds it again; after - before = how far the gantry missed
Apply moves each measured corner by its miss (an unmeasured corner and the graveyard marks by
the average), rebuilds coordinates.json (old one backed up), and the running game uses it at
once. Any other square (e4) can be measured the same way to check, without applying.

Same links and lock as /bench: nothing here runs during a game move.
"""
import json
import os
import shutil
import time
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse

import chess

from backend import bench
from motion.calibration import CORNERS, table_from_marks
from motion.coordinates import DEFAULT_TABLE_PATH, CoordinateTable, GraveyardAllocator

router = APIRouter(prefix="/bench/place")

ROOT = Path(__file__).resolve().parent.parent
MARKS_FILE = ROOT / "logs" / "calibration_marks.json"  # same file calibrate_ui.py keeps
MAX_MISS_MM = 20.0  # bigger than this is a mis-detection, not a calibration error

#: square -> {"before": (x, y) px, "after": (x, y) px}
_meas: dict[str, dict] = {}
_last_backup: Optional[Path] = None


def _vision():
    if os.environ.get("CXRA_VISION", "fake").lower() != "real":
        raise HTTPException(409, "needs the camera: run the server with CXRA_VISION=real")
    import vision.live  # Pi only
    return vision.live


def _square(name: str) -> int:
    try:
        return chess.parse_square(name.lower())
    except ValueError:
        raise HTTPException(400, f"not a square: {name!r}")


def _miss(sq: str) -> Optional[dict]:
    """How far the gantry missed on `sq`, if both snapshots exist: board mm (x toward the
    h-file, y toward rank 8) and the gantry mm to add to that square's target."""
    m = _meas.get(sq)
    if not m or "before" not in m or "after" not in m:
        return None
    from vision.geometry import PIECE_LIFT_MM, SQUARE_MM, camera_pose
    from vision.homography import WARP_SIZE, load_homography
    px_per_mm = WARP_SIZE / 8 / SQUARE_MM
    pose = camera_pose(load_homography())
    # A piece's image is its body, magnified by the lean: undo that for the mean body height.
    shrink = (pose.height_mm - PIECE_LIFT_MM) / pose.height_mm
    dx = (m["after"][0] - m["before"][0]) / px_per_mm * shrink   # toward h-file
    dy = -(m["after"][1] - m["before"][1]) / px_per_mm * shrink  # image y down = toward rank 1
    # Board squares -> gantry mm via the table's own axes: handles the frame's orientation
    # (H8 near home, +X toward the a-file) without assuming it.
    t = bench._real().table
    a1, h1, a8 = (t.square(s) for s in ("a1", "h1", "a8"))
    per_file = ((h1[0] - a1[0]) / 7, (h1[1] - a1[1]) / 7)
    per_rank = ((a8[0] - a1[0]) / 7, (a8[1] - a1[1]) / 7)
    f, r = dx / SQUARE_MM, dy / SQUARE_MM
    gx, gy = f * per_file[0] + r * per_rank[0], f * per_file[1] + r * per_rank[1]
    return {"board_mm": [round(dx, 2), round(dy, 2)], "gantry_mm": [round(gx, 2), round(gy, 2)],
            "miss_mm": round((dx * dx + dy * dy) ** 0.5, 2)}


def _base_marks() -> dict:
    """Corner marks the current coordinates.json was built from. The marks file when it
    agrees with the table (it's what calibrate_ui saved), else the table's recorded corners."""
    data = json.loads(DEFAULT_TABLE_PATH.read_text())
    corners = (data.get("calibration") or {}).get("corners_mm") or {
        c: data["coordinates"][c] for c in CORNERS}
    try:
        marks = json.loads(MARKS_FILE.read_text())
        if all(c in marks and max(abs(a - b) for a, b in zip(marks[c], corners[c])) < 0.01 for c in CORNERS):
            return marks
    except (OSError, ValueError):
        pass
    return {c: list(corners[c]) for c in CORNERS}


@router.post("/api/pickdrop/{name}")
async def pickdrop(name: str, piece: str = "p"):
    sq = chess.square_name(_square(name))
    if piece not in "kqrbnp" or len(piece) != 1:
        raise HTTPException(400, "piece must be one of k q r b n p")
    m = bench._real()
    if not m.homed:
        raise HTTPException(409, "not homed: Home on /bench first")
    if m.op_lock.locked():
        raise HTTPException(409, f"busy: {bench._state['busy'] or 'a game move'} is running")
    bench._state["busy"] = f"pick & drop {sq}"
    try:  # execute() takes op_lock itself
        result = await m.execute([{"action": "pick_up", "square": sq, "piece": piece},
                                  {"action": "place", "square": sq}])
    finally:
        bench._state["busy"] = None
    if result.get("status") != "ok":
        raise HTTPException(500, f"pick & drop failed: {result.get('detail') or result.get('error')}")
    _meas.pop(sq, None)  # the piece moved: old snapshots are void
    bench._add(f"placement: picked and dropped on {sq} ({piece}); take Before")
    return {"note": f"dropped on {sq}. Now Before (don't touch the piece yet)"}


@router.post("/api/snapshot/{name}/{phase}")
async def snapshot(name: str, phase: str):
    if phase not in ("before", "after"):
        raise HTTPException(400, "phase is before or after")
    idx = _square(name)
    sq = chess.square_name(idx)
    m = bench._real()
    if m.op_lock.locked():
        raise HTTPException(409, "gantry busy: wait until it has parked")
    import asyncio
    from vision.placement import locate_dark_piece
    live = _vision()
    warped, ref = await asyncio.to_thread(live.capture_warped)
    found = locate_dark_piece(warped, ref, idx)
    if found is None:
        raise HTTPException(404, f"no black piece found on {sq}: use a black piece, hands clear")
    if phase == "after" and "before" not in _meas.get(sq, {}):
        raise HTTPException(409, f"take Before on {sq} first")
    _meas.setdefault(sq, {})[phase] = (found[0], found[1])
    out = {"square": sq, "phase": phase, "px": [round(found[0], 1), round(found[1], 1)], "area": found[2]}
    miss = _miss(sq)
    if miss:
        if miss["miss_mm"] > MAX_MISS_MM:
            _meas[sq].pop("after")
            raise HTTPException(409, f"{sq}: {miss['miss_mm']} mm apart — a mis-detection, not a miss. "
                                     "Retake After (one piece, hands clear)")
        out["miss"] = miss
        bench._add(f"placement: {sq} missed by {miss['miss_mm']} mm "
                   f"(board {miss['board_mm']}, gantry correction {miss['gantry_mm']})")
    return out


@router.post("/api/clear/{name}")
async def clear(name: str):
    _meas.pop(chess.square_name(_square(name)), None)
    return {"note": "cleared"}


@router.get("/api/state")
async def state():
    rows = {sq: {"before": m.get("before"), "after": m.get("after"), "miss": _miss(sq)}
            for sq, m in _meas.items()}
    return {"measurements": rows, "backup": str(_last_backup) if _last_backup else None}


@router.post("/api/apply")
async def apply():
    global _last_backup
    m = bench._real()
    misses = {c: _miss(c) for c in CORNERS}
    misses = {c: v["gantry_mm"] for c, v in misses.items() if v}
    if not misses:
        raise HTTPException(400, "measure at least one corner (a1, h1, a8, h8) first")
    mean = [sum(v[i] for v in misses.values()) / len(misses) for i in (0, 1)]
    base = _base_marks()
    marks = {c: [round(base[c][i] + misses.get(c, mean)[i], 3) for i in (0, 1)] for c in CORNERS}
    marks["slots"] = {s: [round(v[0] + mean[0], 3), round(v[1] + mean[1], 3)]
                      for s, v in base.get("slots", {}).items()}
    old = json.loads(DEFAULT_TABLE_PATH.read_text())
    try:
        data, notes = table_from_marks(
            marks, old.get("park"),
            method="bilinear from four corner centres (calibrate_ui), corrected by camera-measured drops")
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    data["calibration"]["placement_corrections_mm"] = {
        c: misses.get(c, mean) for c in CORNERS} | {"measured": sorted(misses)}

    async def go():
        global _last_backup
        backup = DEFAULT_TABLE_PATH.with_name(f"coordinates.{time.strftime('%Y%m%d-%H%M%S')}.json")
        shutil.copy2(DEFAULT_TABLE_PATH, backup)
        DEFAULT_TABLE_PATH.write_text(json.dumps(data, indent=2) + "\n")
        MARKS_FILE.parent.mkdir(parents=True, exist_ok=True)
        MARKS_FILE.write_text(json.dumps(marks, indent=2))
        m.table = CoordinateTable.load(DEFAULT_TABLE_PATH)
        m.allocator = GraveyardAllocator(m.table)
        _last_backup = backup
        for c in CORNERS:
            _meas.pop(c, None)
        bench._add(f"placement: applied {misses} (unmeasured corners {mean}); backup {backup.name}")
        return backup

    backup = await bench._exclusive("apply placement", go())
    used = ", ".join(f"{c} {v[0]:+.1f},{v[1]:+.1f}" for c, v in misses.items())
    unmeasured = [c for c in CORNERS if c not in misses]
    return {"note": f"Applied ({used} mm)"
                    + (f"; {', '.join(unmeasured)} moved by the average {mean[0]:+.1f},{mean[1]:+.1f}" if unmeasured else "")
                    + f". Old table saved as {backup.name}. Check with e4.",
            "warnings": notes}


@router.post("/api/undo")
async def undo():
    global _last_backup
    if _last_backup is None or not _last_backup.exists():
        raise HTTPException(409, "nothing to undo in this server session")
    m = bench._real()

    async def go():
        shutil.copy2(_last_backup, DEFAULT_TABLE_PATH)
        m.table = CoordinateTable.load(DEFAULT_TABLE_PATH)
        m.allocator = GraveyardAllocator(m.table)
        bench._add(f"placement: restored {_last_backup.name}")

    await bench._exclusive("undo placement", go())
    name, _last_backup = _last_backup.name, None
    return {"note": f"restored {name}"}


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
async def page():
    return PAGE


PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>CXRA placement calibration</title>
<style>
:root{--bg:#f6f6f4;--card:#fff;--ink:#1d1d1b;--mute:#6b6b66;--line:#ddd;--acc:#2f6fdf;--ok:#1f9d55;--bad:#d13b3b}
@media (prefers-color-scheme:dark){:root{--bg:#141414;--card:#1f1f1f;--ink:#eee;--mute:#999;--line:#333}}
*{box-sizing:border-box}body{margin:0;font:15px/1.4 system-ui,sans-serif;background:var(--bg);color:var(--ink)}
main{max-width:640px;margin:0 auto;padding:14px}section{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;margin-bottom:12px}
h1{font-size:18px;margin:0 0 10px}h2{font-size:15px;margin:0 0 8px}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
button,select{font:inherit;padding:10px 12px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--ink)}
button.pri{background:var(--acc);border-color:var(--acc);color:#fff}button:disabled{opacity:.4}
.mute{color:var(--mute);font-size:13px}table{width:100%;border-collapse:collapse}td,th{padding:6px 4px;border-top:1px solid var(--line);text-align:left}
td.num{font-family:ui-monospace,monospace}.ok{color:var(--ok)}.bad{color:var(--bad)}#msg{min-height:1.4em;font-weight:600}
ol{margin:0;padding-left:20px}
</style></head><body><main>
<h1>Placement calibration <a class="mute" href="/bench">&larr; bench</a></h1>
<section><h2>Steps, per square</h2><ol class="mute">
<li>Put a <b>black</b> piece on the square, roughly centred.</li>
<li><b>Pick &amp; drop</b> — the gantry lifts it, puts it back, parks.</li>
<li><b>Before</b> — don't touch it yet.</li>
<li>Slide the piece to the exact centre of the square.</li>
<li><b>After</b> — shows the miss. Do a1, h1, a8, h8, then <b>Apply</b>. Check on e4 (don't Apply for e4).</li>
</ol></section>
<section><div class="row">
<select id="sq"><option>a1</option><option>h1</option><option>a8</option><option>h8</option><option>e4</option><option>d5</option></select>
<select id="pc"><option value="p">pawn</option><option value="n">knight / bishop / rook</option><option value="q">queen / king</option></select>
<button class="pri" onclick="act('pickdrop')">Pick &amp; drop</button>
<button onclick="act('before')">Before</button><button onclick="act('after')">After</button>
<button onclick="act('clear')">Clear</button>
</div><div id="msg" class="mute" style="margin-top:8px"></div></section>
<section><h2>Measurements</h2><table><thead><tr><th>square</th><th>miss</th><th>board mm (→h, →8)</th><th>gantry correction mm</th></tr></thead>
<tbody id="rows"></tbody></table>
<div class="row" style="margin-top:10px"><button class="pri" onclick="apply_()">Apply corner corrections</button><button onclick="undo()">Undo last apply</button></div>
<div id="amsg" class="mute" style="margin-top:6px"></div></section>
<script>
const $=id=>document.getElementById(id);
async function post(url){const r=await fetch(url,{method:'POST'});let j={};try{j=await r.json()}catch(e){}
 if(!r.ok)throw new Error(j.detail||r.statusText);return j}
async function act(what){const sq=$('sq').value;$('msg').textContent='…';$('msg').className='mute';
 try{let j;if(what==='pickdrop')j=await post(`/bench/place/api/pickdrop/${sq}?piece=${$('pc').value}`);
  else if(what==='clear')j=await post(`/bench/place/api/clear/${sq}`);
  else j=await post(`/bench/place/api/snapshot/${sq}/${what}`);
  $('msg').textContent=j.note||(j.miss?`${sq}: missed by ${j.miss.miss_mm} mm`:`${sq} ${what}: piece at ${j.px}`);$('msg').className='ok'}
 catch(e){$('msg').textContent=e.message;$('msg').className='bad'}refresh()}
async function apply_(){if(!confirm('Rewrite coordinates.json from the measured corners? (old one is backed up)'))return;
 try{const j=await post('/bench/place/api/apply');$('amsg').textContent=j.note+(j.warnings.length?' — '+j.warnings.join('; '):'');$('amsg').className='ok'}
 catch(e){$('amsg').textContent=e.message;$('amsg').className='bad'}refresh()}
async function undo(){try{const j=await post('/bench/place/api/undo');$('amsg').textContent=j.note;$('amsg').className='ok'}
 catch(e){$('amsg').textContent=e.message;$('amsg').className='bad'}}
async function refresh(){const s=await (await fetch('/bench/place/api/state')).json();
 $('rows').innerHTML=Object.entries(s.measurements).map(([sq,m])=>`<tr><td>${sq}</td><td class="num ${m.miss?(m.miss.miss_mm<1.5?'ok':'bad'):''}">${m.miss?m.miss.miss_mm+' mm':(m.before?'need After':'need Before')}</td>
 <td class="num">${m.miss?m.miss.board_mm.join(', '):''}</td><td class="num">${m.miss?m.miss.gantry_mm.join(', '):''}</td></tr>`).join('')||'<tr><td colspan=4 class="mute">none yet</td></tr>'}
refresh();
</script></main></body></html>"""
