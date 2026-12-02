"""Pi-side homing (motion/homing.py) against a simulated FluidNC + reed switches.

Models what the rig showed on 2026-12-01: reeds with hysteresis (Y ~10 mm), noise blips, a
false trigger that holds for a moment far from the switch (`$HX` "found" X at 124), a reading
stuck closed until FluidNC reboots, and FluidNC's own `$H<axis>` failing.
"""
import asyncio
import re

import pytest

import motion.fluidnc as fluidnc
from motion.fluidnc import FluidNCLink, GantryError
from motion.homing import HomingConfig, Homer

PULLOFF = {"X": 5.0, "Y": 10.0}        # firmware/gantry/config.yaml: mpos_mm = pulloff_mm
IDX = {"X": 0, "Y": 1}


class Machine:
    """Physical head position, FluidNC's frame (MPos = phys - off), and two reed switches.

    A reed closes when the head reaches `trig` moving toward home and opens again only at
    `trig + hyst` (hysteresis). `stuck`, `blips` and `false_zones` add the rig's fake readings.
    """

    def __init__(self, phys=(200.0, 150.0), trig=(30.0, 20.0), hyst=(1.5, 9.5)):
        self.phys = list(phys)
        self.off = list(phys)                       # fresh boot: MPos 0,0 wherever the head is
        self.trig = dict(zip("XY", trig))
        self.hyst = dict(zip("XY", hyst))
        self.closed = {a: self.phys[IDX[a]] <= self.trig[a] for a in "XY"}
        self.state = "Alarm"
        self.homed: set[str] = set()
        self.soft = {"X": True, "Y": True}
        self.stuck: set[str] = set()                # reads closed until $Bye
        self.stuck_after_reboot: set[str] = set()
        self.blips: list[tuple[str, float]] = []    # one report reads closed near this phys pos
        self.false_zones: list[tuple[str, float, float]] = []  # reads closed inside, until left
        self.fluidnc_fail = {"X": 0, "Y": 0}        # next N $H<axis> answer ALARM:9
        self.zero_error = {"X": 0.0, "Y": 0.0}      # FluidNC sets its zero this far off
        self.silent_polls = 0                       # `?` unanswered right after a $H<axis>
        self.min_phys = list(phys)
        self.written: list[str] = []
        self.out: list[str] = []

    # -- physics ---------------------------------------------------------------------------
    def move(self, axis: str, to_phys: float) -> None:
        i = IDX[axis]
        was = self.phys[i]
        self.phys[i] = to_phys
        self.min_phys[i] = min(self.min_phys[i], to_phys)
        if to_phys <= self.trig[axis]:
            self.closed[axis] = True
        elif to_phys >= self.trig[axis] + self.hyst[axis]:
            self.closed[axis] = False
        # a false zone disappears once the head has been in it and left (rig: OFF after pull-off)
        self.false_zones = [z for z in self.false_zones
                            if not (z[0] == axis and z[1] <= was <= z[2] and not z[1] <= to_phys <= z[2])]

    def reads_closed(self, axis: str) -> bool:
        p = self.phys[IDX[axis]]
        for b in list(self.blips):
            if b[0] == axis and abs(b[1] - p) < 2.1:
                self.blips.remove(b)
                return True
        return (self.closed[axis] or axis in self.stuck
                or any(z[0] == axis and z[1] <= p <= z[2] for z in self.false_zones))

    def mpos(self, axis: str) -> float:
        return self.phys[IDX[axis]] - self.off[IDX[axis]]

    # -- FluidNC ---------------------------------------------------------------------------
    def fluidnc_home(self, axis: str) -> list[str]:
        if self.reads_closed(axis):
            self.move(axis, self.phys[IDX[axis]] + PULLOFF[axis])     # pre-pull-off
            if self.reads_closed(axis):
                return ["ALARM:8"]
        if self.fluidnc_fail[axis]:
            self.fluidnc_fail[axis] -= 1
            return ["ALARM:9"]
        self.move(axis, self.trig[axis])                              # seek + slow approach
        self.move(axis, self.trig[axis] + PULLOFF[axis])              # pull-off
        if self.reads_closed(axis):
            return ["ALARM:8"]
        self.off[IDX[axis]] = self.trig[axis] + self.zero_error[axis]  # MPos 0 = trigger point
        self.homed.add(axis)
        self.state = "Idle" if self.homed == {"X", "Y"} else "Alarm"
        self.silent_polls = self.silent_polls
        return [f"[MSG:Homed:{axis}]", "ok"]

    async def open(self):
        pass

    async def close(self):
        pass

    async def write_realtime(self, ch: str) -> None:
        await self._handle(ch)

    async def write_line(self, line: str) -> None:
        await self._handle(line)
        if line in ("?", "\x18"):
            self.out.append("ok")       # real FluidNC answers the trailing empty line with `ok`

    async def _handle(self, line: str) -> None:
        self.written.append(line)
        if line == "?":
            if self.silent_polls:
                self.silent_polls -= 1
                return
            pn = "".join(a for a in "XY" if self.reads_closed(a))
            self.out.append(f"<{self.state}|MPos:{self.mpos('X'):.3f},{self.mpos('Y'):.3f},0.000|FS:0,0"
                            + (f"|Pn:{pn}" if pn else "") + ">")
        elif line == "\x18":
            self.state = "Alarm"
            self.out.append("Grbl 4.1 [FluidNC]")
        elif line == "$Bye":                         # reboot: frame resets, stuck readings clear
            self.off = list(self.phys)
            self.homed.clear()
            self.state = "Alarm"
            self.stuck = set(self.stuck_after_reboot)
            self.soft = {"X": True, "Y": True}
        elif line == "$X":
            self.state = "Idle" if self.state == "Alarm" else self.state
            self.out.append("ok")
        elif m := re.fullmatch(r"\$/axes/([xy])/soft_limits=(true|false)", line):
            self.soft[m[1].upper()] = m[2] == "true"
            self.out.append("ok")
        elif m := re.fullmatch(r"\$H([XY])", line):
            self.out += self.fluidnc_home(m[1])
        elif line.startswith("$J=G91"):
            if self.state == "Alarm":
                self.out.append("error:8")
                return
            for ax, d in re.findall(r"([XY])(-?[\d.]+)", line):
                self.move(ax, self.phys[IDX[ax]] + float(d))
            self.out.append("ok")
        else:
            self.out.append("ok")

    async def read_line(self, timeout):
        if not self.out:
            raise asyncio.TimeoutError
        return self.out.pop(0)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(fluidnc.asyncio, "sleep", lambda s: real_sleep(0))


async def home(m: Machine, events=None):
    link = FluidNCLink(m)
    await link.open()
    homer = Homer(link, on_event=(events.append if events is not None else None))
    return await homer.home_all()


def assert_homed(m: Machine) -> None:
    assert m.homed == {"X", "Y"} and m.state == "Idle"
    assert m.mpos("X") == pytest.approx(PULLOFF["X"], abs=0.01)
    assert m.mpos("Y") == pytest.approx(PULLOFF["Y"], abs=0.01)
    assert m.soft == {"X": False, "Y": True}  # X is checked on the Pi (MotionConfig.x_range_mm)
    for a in "XY":   # never overran a switch by more than one seek step (frame is past that)
        assert m.min_phys[IDX[a]] >= m.trig[a] - HomingConfig().seek_step_mm - 1e-6


@pytest.mark.asyncio
async def test_clean_homing_y_then_x_and_zero_on_the_switch():
    m = Machine()
    res = await home(m)
    assert_homed(m)
    assert m.written.index("$HY") < m.written.index("$HX")
    assert all(abs(v) <= 0.5 for v in res.values())


@pytest.mark.asyncio
async def test_single_blip_during_seek_is_ignored():
    m = Machine()
    m.blips.append(("X", 124.0))
    events = []
    await home(m, events)
    assert_homed(m)
    assert any("ignored" in e for e in events)


@pytest.mark.asyncio
async def test_false_trigger_that_holds_is_rejected_by_the_re_approach():
    """The rig's `$HX` failure: X read closed at 124 for a while, 94 mm from the switch."""
    m = Machine()
    m.false_zones.append(("X", 121.0, 125.0))
    events = []
    await home(m, events)
    assert_homed(m)
    assert any("did not repeat" in e for e in events)
    assert m.written.count("$HX") == 1


@pytest.mark.asyncio
async def test_stale_reading_reboots_fluidnc_once_then_homes():
    m = Machine()
    m.stuck.add("X")
    await home(m)
    assert_homed(m)
    assert m.written.count("$Bye") == 1


@pytest.mark.asyncio
async def test_stale_reading_that_survives_every_reboot_raises():
    m = Machine()
    m.stuck.add("X")
    m.stuck_after_reboot.add("X")
    with pytest.raises(GantryError, match="stale"):
        await home(m)
    assert m.written.count("$Bye") == HomingConfig().max_reboots


@pytest.mark.asyncio
async def test_switch_never_found_raises_after_bounded_travel():
    m = Machine(trig=(-10_000.0, 20.0))
    with pytest.raises(GantryError, match="not found"):
        await home(m)
    assert 200.0 - m.min_phys[0] <= HomingConfig().max_seek("X") + HomingConfig().seek_step_mm


@pytest.mark.asyncio
async def test_starting_on_both_switches_backs_off_first():
    m = Machine(phys=(29.0, 25.0))      # X inside its zone, Y inside its hysteresis band
    m.closed["Y"] = True
    await home(m)
    assert_homed(m)


@pytest.mark.asyncio
async def test_fluidnc_homing_failure_is_retried_from_the_start_once():
    m = Machine()
    m.fluidnc_fail["X"] = 1
    await home(m)
    assert_homed(m)
    assert m.written.count("$HX") == 2


@pytest.mark.asyncio
async def test_fluidnc_homing_failing_twice_raises():
    m = Machine()
    m.fluidnc_fail["X"] = 5
    with pytest.raises(GantryError):
        await home(m)


@pytest.mark.asyncio
async def test_fluidnc_zero_away_from_the_switch_is_caught():
    m = Machine()
    m.zero_error["X"] = 4.0             # FluidNC zeroed X on a false trigger 4 mm early
    with pytest.raises(GantryError, match="zero is off"):
        await home(m)


@pytest.mark.asyncio
async def test_unanswered_status_after_fluidnc_homing_is_busy_not_failure():
    from motion.config import MotionConfig

    class Silent(Machine):
        def fluidnc_home(self, axis):
            out = super().fluidnc_home(axis)
            self.silent_polls = 3          # like the rig over WiFi, 2026-11-30
            return out

    m = Silent()
    link = FluidNCLink(m, MotionConfig(ack_timeout_s=0.01))
    await link.open()
    await Homer(link).home_all()
    assert_homed(m)


@pytest.mark.asyncio
async def test_link_home_runs_the_verified_procedure_even_when_idle():
    """Unlocking ($X) leaves FluidNC Idle without homing; home() must not trust Idle."""
    m = Machine()
    m.state = "Idle"
    link = FluidNCLink(m)
    await link.open()
    await link.home()
    assert_homed(m)


@pytest.mark.asyncio
async def test_status_query_does_not_leave_a_stray_ok_for_the_next_command():
    """Rig, 2026-12-01: `?\\n` made FluidNC answer the empty line with `ok`; the next send()
    took it as its acknowledgement, so `$HY` "finished" instantly and the homing check ran
    while FluidNC was still homing. A command FluidNC hasn't acknowledged must not return."""
    from motion.config import MotionConfig

    class Busy(Machine):
        async def _handle(self, line):
            if line == "$HY":
                self.written.append(line)       # homing: no `ok` until it ends (never, here)
                return
            await super()._handle(line)

    m = Busy()
    link = FluidNCLink(m, MotionConfig(ack_timeout_s=0.05))
    await link.open()
    await link.status()
    await link.report()
    with pytest.raises(GantryError, match="no `ok`"):
        await link.send("$HY")


@pytest.mark.asyncio
async def test_link_home_skips_when_still_at_the_home_pose():
    m = Machine()
    await home(m)
    n = len(m.written)
    link = FluidNCLink(m)
    await link.open()
    assert await link.home() == {}
    assert not any(w.startswith(("$J", "$H")) for w in m.written[n:])


@pytest.mark.asyncio
async def test_link_home_rehomes_after_a_jog_or_reboot():
    m = Machine()
    await home(m)
    m.move("X", m.phys[0] + 20)               # jogged away
    link = FluidNCLink(m)
    await link.open()
    await link.home()
    assert_homed(m)
