"""Bench page (backend/bench.py): shares the game's links, never overlaps a game move."""
import asyncio

import pytest
from fastapi import HTTPException

from backend import bench
from motion.actuator import ActuatorLink
from motion.config import MotionConfig
from motion.coordinates import CoordinateTable
from motion.executor import MotionExecutor
from motion.fluidnc import FluidNCLink
from motion.transport import FakeTransport


def gantry_responder(line):
    if line == "?":
        return ["<Idle|MPos:5.000,10.000,0.000|FS:0,0|Pn:Y>"]
    if line == "$SS":
        return ["[MSG:INFO: X Axis driver test passed]", "[MSG:INFO: Y Axis driver test passed]", "ok"]
    return ["ok"]


def make_executor():
    cfg = MotionConfig(ack_timeout_s=0.5, idle_timeout_s=1.0)
    g = FakeTransport(gantry_responder)
    a = FakeTransport(lambda line: ["TOP:CLOSED", "OK"] if line == "UP" else ["OK"])
    ex = MotionExecutor(CoordinateTable.synthetic(), FluidNCLink(g, cfg), ActuatorLink(a, cfg), cfg)
    return ex, g, a


def run(coro):
    return asyncio.run(coro)


def test_start_connects_reads_drivers_and_reeds():
    async def go():
        ex, g, a = make_executor()
        await bench.start(ex)
        await asyncio.sleep(0.35)  # one gantry poll
        s = await bench.state()
        await bench.stop()
        return s

    s = run(go())
    assert s["gantry"]["connected"] and s["actuator"]["connected"]
    assert s["gantry"]["drivers"] == "ok"
    assert s["gantry"]["pn"] == "Y" and s["gantry"]["x"] == 5.0


def test_actuator_sequence_sends_game_protocol_and_tracks_top_reed():
    async def go():
        ex, g, a = make_executor()
        await bench.start(ex)
        r = await bench.actuator_seq("pick2")
        s = await bench.state()
        await bench.stop()
        return r, a.written, s

    r, written, s = run(go())
    assert written == ["UP", "DOWN 2", "MAG_ON", "UP"]
    assert s["actuator"]["top"] == "closed"
    assert "OK" in r["note"]


def test_bench_refuses_while_a_game_move_holds_the_lock():
    async def go():
        ex, g, a = make_executor()
        await bench.start(ex)
        async with ex.op_lock:  # what MotionExecutor.run holds for a whole move
            with pytest.raises(HTTPException) as err:
                await bench.actuator_seq("home")
        await bench.stop()
        return err.value, a.written

    err, written = run(go())
    assert err.status_code == 409 and "busy" in err.detail
    assert written == []  # nothing reached the actuator


def test_jog_unlocks_and_lifts_soft_limits_when_unhomed():
    async def go():
        ex, g, a = make_executor()
        await bench.start(ex)
        await bench.gantry_jog(bench.Jog(axis="x", mm=10))
        await bench.stop()
        return g.written

    written = run(go())
    assert "$/axes/x/soft_limits=false" in written
    assert "$J=G91 G21 X10.000 F1500" in written


def test_raw_rejects_anything_but_calibration_keys():
    async def go():
        ex, g, a = make_executor()
        await bench.start(ex)
        with pytest.raises(HTTPException):
            await bench.actuator_raw(bench.Raw(line="CLEAR"))
        await bench.stop()

    run(go())


def test_homed_jog_is_held_to_the_travel_range_unless_limits_are_off():
    """X has no FluidNC soft limit; the bench checks it on the Pi. Fake gantry sits at X 5."""
    async def go():
        ex, g, a = make_executor()
        ex.homed = True
        await bench.start(ex)
        with pytest.raises(HTTPException) as err:
            await bench.gantry_jog(bench.Jog(axis="x", mm=-20))   # 5 - 20 = -15 < -8
        await bench.gantry_jog(bench.Jog(axis="x", mm=-10))       # -5: the outer column, fine
        await bench.gantry_soft_limits(on=False)
        await bench.gantry_jog(bench.Jog(axis="x", mm=-20))       # exploring: allowed
        await bench.gantry_soft_limits(on=True)
        await bench.stop()
        return err.value, g.written

    err, written = run(go())
    assert err.status_code == 409 and "outside travel" in err.detail
    assert "$J=G91 G21 X-10.000 F1500" in written and "$J=G91 G21 X-20.000 F1500" in written
    assert written.count("$/axes/x/soft_limits=true") == 0   # X's firmware limit never comes back
