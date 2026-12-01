"""Pi-side homing: Alex's ChessGantryBoard.ino algorithm, driven through stock FluidNC.

Why (rig, 2026-12-01). FluidNC's built-in `$H` acts on the first switch change it registers and
uses a fixed pull-off. On this machine the reed inputs pick up electrical noise, and FluidNC
then reports a switch closed that is not: during `$HX` it "found" X 120 mm from the switch
(ALARM:9 when the slow re-approach found nothing), and twice a reading stuck closed until
FluidNC was rebooted. The sketch homed reliably because it stopped and re-read the pin for
20 ms before believing it, backed off until the switch actually opened, and re-approached.

This module is that logic on the Pi, using FluidNC only for short jogs and its status report:

  1. seek     step toward home; after every step stop and re-read the switch (a blip is ignored)
  2. release  step away until it reads open, then a little more; never opening = stale reading
  3. verify   creep back: a real switch closes again where it was found, a false one doesn't,
              and seeking simply continues from there
  4. zero     FluidNC's own `$H<axis>` from ~2 mm outside the verified switch, so machine
              coordinates and soft limits stay FluidNC-native and it is exposed for a few mm only
  5. check    creep onto the switch in FluidNC's new frame: it must close at 0 (= trigger point)

Not a guarantee: the Pi sees FluidNC's report of the pin, not the pin. What it does guarantee is
that an unverified trigger is never accepted as home; failing that, it raises GantryError.
"""
import asyncio
import logging
from dataclasses import dataclass
from typing import Callable, Optional

from motion.fluidnc import HALTED_STATES, GantryError

log = logging.getLogger("cxra.motion.homing")

AXES = ("Y", "X")  # the sketch's order: Y first. The X reed only sees its magnet near Y home.


@dataclass(frozen=True)
class HomingConfig:
    #: Seek: step size and feed. Each step ends in a stop and a re-read, like the sketch, so a
    #: real switch is overrun by at most one step (the frame is >4.5 mm past the trigger point:
    #: FluidNC's 30 mm/s seek overshot that far without hitting it).
    seek_step_mm: float = 4.0
    seek_feed: float = 900.0
    #: Maximum seek per axis before giving up (configured travel + margin).
    max_seek_mm: tuple[tuple[str, float], ...] = (("X", 470.0), ("Y", 345.0))
    #: Release / verify / check steps. Precision only matters in the final check.
    release_step_mm: float = 1.0
    release_max_mm: float = 40.0   # the sketch's MAX_RELEASE_STEPS (3000 steps = 37.5 mm)
    clearance_mm: float = 2.0      # the sketch's BACKOFF_STEPS (160 steps = 2 mm)
    verify_step_mm: float = 1.0
    check_step_mm: float = 0.5
    small_feed: float = 300.0
    #: A reading counts only if this many consecutive status reports agree (the sketch: 20 ms).
    confirm_reads: int = 3
    confirm_gap_s: float = 0.03
    #: Max |trigger| in FluidNC's frame after its `$H<axis>` (0 = trigger point by config).
    check_tolerance_mm: float = 1.5
    max_false_triggers: int = 6
    axis_attempts: int = 2
    #: Absolute tolerance for "the jog has arrived".
    arrive_tol_mm: float = 0.05

    def max_seek(self, axis: str) -> float:
        return dict(self.max_seek_mm)[axis]


class StaleSwitch(GantryError):
    """A switch stayed closed over a distance no real reed zone spans."""

    def __init__(self, message: str):
        super().__init__(message, "limit_switch_fault")


class Homer:
    """Runs the procedure on a FluidNCLink (or anything with send/report/restart/home_axis)."""

    def __init__(self, link, config: Optional[HomingConfig] = None,
                 on_event: Optional[Callable[[str], None]] = None,
                 should_stop: Optional[Callable[[], bool]] = None):
        self.link = link
        self.cfg = config or HomingConfig()
        self.on_event = on_event
        self.should_stop = should_stop or (lambda: False)
        self.results: dict[str, float] = {}

    def _say(self, msg: str) -> None:
        log.info(msg)
        if self.on_event:
            self.on_event(msg)

    # ---- primitives ----------------------------------------------------------------------
    @staticmethod
    def _pos(rep: dict, axis: str) -> float:
        return rep["mpos"][0 if axis == "X" else 1]

    async def _report(self) -> dict:
        if self.should_stop():
            raise GantryError("homing stopped by user", "stopped")
        return await self.link.report()

    async def _unlock_if_alarm(self) -> None:
        if (await self._report())["state"] == "Alarm":
            await self.link.send("$X")

    async def _soft(self, axis: str, on: bool) -> None:
        await self.link.send(f"$/axes/{axis.lower()}/soft_limits={'true' if on else 'false'}")

    async def _jog(self, axis: str, d: float, feed: float) -> dict:
        """Relative jog, then wait until FluidNC is Idle *at the target*. Checking the position,
        not just Idle, closes the race where `?` answers before the jog has started."""
        start = self._pos(await self._report(), axis)
        await self.link.send(f"$J=G91 G21 {axis}{d:.3f} F{feed:.0f}")
        target = start + d
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.link.config.idle_timeout_s
        while True:
            rep = await self._report()
            if rep["state"] == "Idle" and abs(self._pos(rep, axis) - target) <= self.cfg.arrive_tol_mm:
                return rep
            if rep["state"] in HALTED_STATES:
                raise GantryError(f"{axis} jog ended in {rep['state']}", "limit_switch_fault")
            if loop.time() > deadline:
                raise GantryError(f"{axis} jog to {target:.2f} not finished", "gantry_timeout")
            await asyncio.sleep(self.link.config.idle_poll_interval_s)

    async def _reads(self, axis: str, want: bool) -> tuple[bool, dict]:
        """True if `confirm_reads` consecutive reports all show the switch in state `want`."""
        rep = None
        for i in range(self.cfg.confirm_reads):
            if i:
                await asyncio.sleep(self.cfg.confirm_gap_s)
            rep = await self._report()
            if (axis in rep["pn"]) != want:
                return False, rep
        return True, rep

    # ---- phases --------------------------------------------------------------------------
    async def _seek(self, axis: str) -> float:
        ok, rep = await self._reads(axis, True)
        if ok:
            self._say(f"{axis}: switch already closed at {self._pos(rep, axis):.2f}")
            return self._pos(rep, axis)
        travelled = 0.0
        while travelled < self.cfg.max_seek(axis):
            rep = await self._jog(axis, -self.cfg.seek_step_mm, self.cfg.seek_feed)
            travelled += self.cfg.seek_step_mm
            if axis in rep["pn"]:
                ok, rep = await self._reads(axis, True)
                if ok:
                    self._say(f"{axis}: switch closed at {self._pos(rep, axis):.2f} (seek)")
                    return self._pos(rep, axis)
                self._say(f"{axis}: blip at {self._pos(rep, axis):.2f} ignored (did not hold)")
        raise GantryError(f"{axis} switch not found within {self.cfg.max_seek(axis):.0f} mm of travel",
                          "limit_switch_fault")

    async def _release(self, axis: str) -> float:
        moved = 0.0
        while True:
            ok, rep = await self._reads(axis, False)
            if ok:
                return self._pos(rep, axis)
            if moved >= self.cfg.release_max_mm:
                raise StaleSwitch(f"{axis} switch still reads closed after backing off "
                                  f"{moved:.0f} mm: stale FluidNC reading")
            await self._jog(axis, self.cfg.release_step_mm, self.cfg.small_feed)
            moved += self.cfg.release_step_mm

    async def _approach(self, axis: str, step: float, stop_at: float) -> Optional[float]:
        """Creep toward home; return where the switch closes (held), or None at `stop_at`."""
        while True:
            closed, rep = await self._reads(axis, True)
            if closed:
                return self._pos(rep, axis)
            if self._pos(rep, axis) - step < stop_at - 1e-6:
                return None
            await self._jog(axis, -step, self.cfg.small_feed)

    async def _back_off(self, axis: str) -> None:
        await self._release(axis)
        await self._jog(axis, self.cfg.clearance_mm, self.cfg.small_feed)

    async def _find_verified(self, axis: str) -> float:
        """Steps 1-3: return a switch position that closed twice, from the same side."""
        for _ in range(self.cfg.max_false_triggers + 1):
            found = await self._seek(axis)
            await self._back_off(axis)
            again = await self._approach(axis, self.cfg.verify_step_mm,
                                         stop_at=found - self.cfg.verify_step_mm)
            if again is not None:
                self._say(f"{axis}: verified, closes again at {again:.2f}")
                return again
            self._say(f"{axis}: trigger at {found:.2f} did not repeat: false, seeking on")
        raise GantryError(f"{axis}: {self.cfg.max_false_triggers} false triggers in a row",
                          "limit_switch_fault")

    async def home_axis(self, axis: str) -> float:
        """Home one axis; returns where the switch closes in FluidNC's homed frame (~0)."""
        for attempt in range(1, self.cfg.axis_attempts + 1):
            await self._unlock_if_alarm()
            await self._soft(axis, False)          # unhomed: soft limits would clip real moves
            await self._find_verified(axis)
            await self._back_off(axis)
            self._say(f"{axis}: FluidNC $H{axis} from {self.cfg.clearance_mm:.0f} mm outside the switch")
            try:
                await self.link.home_axis(axis)
            except GantryError as exc:
                if attempt == self.cfg.axis_attempts or exc.code == "stopped":
                    raise
                self._say(f"{axis}: FluidNC homing failed ({exc}); again from the start")
                continue
            # Step 5: FluidNC's zero must sit on the switch.
            await self._unlock_if_alarm()             # FluidNC stays in Alarm until all axes home
            home_pos = self._pos(await self._report(), axis)
            await self._soft(axis, False)             # the check goes below the soft-limit minimum
            at = await self._approach(axis, self.cfg.check_step_mm,
                                      stop_at=-self.cfg.check_tolerance_mm - self.cfg.check_step_mm)
            await self._release(axis)
            rep = await self._report()
            await self._jog(axis, home_pos - self._pos(rep, axis), self.cfg.small_feed)
            await self._soft(axis, True)
            if at is not None and abs(at) <= self.cfg.check_tolerance_mm:
                self._say(f"{axis}: homed. Switch closes at {at:+.2f} in the homed frame")
                self.results[axis] = at
                return at
            where = "did not close" if at is None else f"closed at {at:+.2f}"
            msg = f"{axis}: FluidNC zero is off: switch {where} (expected 0 ± {self.cfg.check_tolerance_mm})"
            if attempt == self.cfg.axis_attempts:
                raise GantryError(msg, "limit_switch_fault")
            self._say(msg + "; again from the start")
        raise AssertionError("unreachable")

    async def home_all(self) -> dict[str, float]:
        """Y then X. One FluidNC reboot is allowed, for a stale reading; then a fault is raised."""
        rebooted = False
        while True:
            try:
                for axis in AXES:
                    await self.home_axis(axis)
                rep = await self._report()
                self._say(f"homed: {rep['state']} at X {rep['mpos'][0]:.2f} Y {rep['mpos'][1]:.2f}")
                return dict(self.results)
            except StaleSwitch as exc:
                if rebooted:
                    raise
                self._say(f"{exc}; rebooting FluidNC (no motion) and starting over")
                await self.link.restart()
                rebooted = True
                self.results.clear()
