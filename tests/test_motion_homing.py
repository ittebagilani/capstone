"""Homing behaviour on the rig (2026-11-30): skip when already homed, never move the head before
homing (a move-off to X 30 made the Y reed miss the magnet and the head hit the frame),
restart FluidNC to clear a stale "closed" reading, and never retry automatically."""
import asyncio
import re

import pytest

import motion.fluidnc as fluidnc
from motion.fluidnc import FluidNCLink


class FakeFluidNC:
    """Tracks position; `pn` is computed by `switch_fn(x, y, booted)` unless frozen."""

    def __init__(self, x=9.0, y=16.0, state="Alarm", switch_fn=None, stale_until_reboot=False):
        self.x, self.y, self.state = x, y, state
        self.switch_fn = switch_fn or (lambda x, y: ("X" if x < 12 else "") + ("Y" if y < 18 else ""))
        self.stale = self.switch_fn(x, y) if stale_until_reboot else None
        self.written, self.out, self.opens, self.rel = [], [], 0, False

    @property
    def pn(self):
        return self.stale if self.stale is not None else self.switch_fn(self.x, self.y)

    async def open(self):
        self.opens += 1

    async def close(self):
        pass

    async def write_line(self, line):
        self.written.append(line)
        if line == "?":
            self.out.append(f"<{self.state}|MPos:{self.x:.3f},{self.y:.3f},0.000|FS:0,0" + (f"|Pn:{self.pn}" if self.pn else "") + ">")
        elif line == "\x18":
            self.out += ["ALARM:3", "Grbl 4.1 [FluidNC]"]
        elif line == "$X":
            self.state = "Idle"; self.out.append("ok")
        elif line == "$Bye":
            # A reboot forgets position and clears stale readings; the head doesn't move.
            # (This fake uses one x/y for both, so the numbers are left alone.)
            self.state = "Alarm"; self.stale = None
        elif line == "$H":
            if self.pn:
                self.out.append("ALARM:8")
            else:
                self.x, self.y, self.state = 8.0, 15.0, "Idle"; self.out.append("ok")
        else:
            for ax, v in re.findall(r"([XY])(-?[\d.]+)", line):
                setattr(self, ax.lower(), float(v))
            self.out.append("ok")

    async def read_line(self, timeout):
        if not self.out:
            raise asyncio.TimeoutError
        return self.out.pop(0)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(fluidnc.asyncio, "sleep", lambda s: real_sleep(0))


async def run(fake):
    link = FluidNCLink(fake)
    await link.open()
    await link.home()
    return fake


@pytest.mark.asyncio
async def test_already_homed_skips_homing():
    fake = await run(FakeFluidNC(x=9.0, y=16.0, state="Idle", switch_fn=lambda x, y: ""))
    assert "$H" not in fake.written and not any(w.startswith("G") for w in fake.written)


@pytest.mark.asyncio
async def test_unhomed_with_switches_open_homes_without_moving_first():
    fake = await run(FakeFluidNC(x=150, y=150, state="Alarm"))
    assert "$H" in fake.written and not any(w.startswith("G") for w in fake.written)
    assert (fake.x, fake.y, fake.state) == (8.0, 15.0, "Idle")


@pytest.mark.asyncio
async def test_closed_switch_before_homing_restarts_then_homes_without_moving():
    fake = FakeFluidNC(x=40.0, y=40.0, state="Alarm", switch_fn=lambda x, y: "", stale_until_reboot=False)
    fake.stale = "X"                                            # frozen reading from a failed homing
    await run(fake)
    assert fake.written.index("$Bye") < fake.written.index("$H")
    assert not any(w.startswith("G") for w in fake.written) and fake.state == "Idle"


@pytest.mark.asyncio
async def test_failed_homing_is_not_retried():
    from motion.fluidnc import GantryError

    fake = FakeFluidNC(x=150, y=150, state="Alarm", switch_fn=lambda x, y: "")
    real = fake.write_line

    async def fail_h(line):
        if line == "$H":
            fake.written.append(line); fake.out.append("ALARM:9"); return
        await real(line)
    fake.write_line = fail_h
    with pytest.raises(GantryError):
        await run(fake)
    assert fake.written.count("$H") == 1 and "$Bye" not in fake.written


@pytest.mark.asyncio
async def test_unanswered_status_during_homing_is_busy_not_failure():
    class SlowHoming(FakeFluidNC):
        def __init__(self):
            super().__init__(x=150, y=150)
            self.silent_polls = 3

        async def write_line(self, line):
            if line == "$H":
                self.written.append(line); self.out.append("ok"); self.state = "Home"  # ok arrives early
                return
            if line == "?" and self.state == "Home":
                self.written.append(line)
                if self.silent_polls:
                    self.silent_polls -= 1                    # no reply at all, like the rig
                else:
                    self.x, self.y, self.state = 8.0, 15.0, "Idle"
                    self.out.append("<Idle|MPos:8.000,15.000,0.000|FS:0,0>")
                return
            await super().write_line(line)

    from motion.config import MotionConfig

    fake = SlowHoming()
    link = FluidNCLink(fake, MotionConfig(ack_timeout_s=0.01))
    await link.open()
    await link.home()
    assert fake.state == "Idle"


