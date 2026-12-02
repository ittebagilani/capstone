"""FluidNC link: send a line, wait for `ok`, then poll `?` until the machine reports Idle.

The wait-for-Idle is the load-bearing part (CLAUDE.md §3.4, INTERFACES.md §4). FluidNC
answers `ok` when it has *accepted* a G-code line into its planner buffer, not when the
machine has finished moving. Sending `DOWN` on `ok` lowers the magnet into a moving board.
The only correct completion signal is the real-time status report going Idle — and never a
fixed `sleep()`, which silently breaks the first time acceleration is retuned.
"""
import asyncio
import logging
import re

from motion.config import MotionConfig
from motion.transport import LineTransport, TransportError

log = logging.getLogger("cxra.motion.gantry")

#: `<Idle|MPos:0.000,0.000,0.000|FS:0,0>` — the state is everything up to the first `|`.
STATUS_RE = re.compile(r"^<([A-Za-z]+)[:|>]")

#: States that mean the machine is not going to become Idle on its own.
HALTED_STATES = {"Alarm", "Door", "Sleep"}


def _link_down(exc: BaseException) -> bool:
    """A dead connection (WiFi drop, ESP32 reconnect, unplugged cable), as opposed to FluidNC
    answering badly. Timeouts are excluded: those are converted to GantryError where they
    happen and mean the machine itself didn't respond in time."""
    return isinstance(exc, (ConnectionError, TransportError, OSError)) and not isinstance(exc, TimeoutError)


class GantryError(RuntimeError):
    """FluidNC rejected a line, alarmed, or stopped answering."""

    def __init__(self, message: str, code: str = "gantry_fault"):
        super().__init__(message)
        #: Short machine-readable reason for the `move_complete` envelope (INTERFACES.md §3).
        self.code = code


class FluidNCLink:
    def __init__(self, transport: LineTransport, config: MotionConfig | None = None):
        self.transport = transport
        self.config = config or MotionConfig()
        self._lock = asyncio.Lock()
        #: Callbacks `(line)` for FluidNC's non-status output (`[MSG:...]`, `ALARM:n`, `error:n`):
        #: the bench page's log and its driver check read them.
        self.listeners: list = []

    def _note(self, line: str) -> None:
        for cb in self.listeners:
            try:
                cb(line)
            except Exception:
                log.exception("gantry listener failed")

    async def open(self) -> None:
        await self.transport.open()
        # FluidNC greets with a banner on connect; drain it so the first `ok` isn't misread.
        await self._drain()

    async def close(self) -> None:
        await self.transport.close()

    async def _reconnect(self) -> None:
        try:
            await self.transport.close()
        except Exception:
            pass
        await self.transport.open()
        await self._drain()

    async def _with_reconnect(self, what: str, op):
        """Run `op()`; if the link turns out to be dead, reconnect once and run it again.

        Safe because everything sent through here is idempotent: unit/mode lines, absolute
        `G90 G1` moves to a fixed point, and `?`. Resending lands in the same place. This is
        a link repair, not a fault retry: alarms, rejections and timeouts are GantryErrors
        and still stop the move (the "no auto-retry" decision, INTERFACES.md).
        Over WiFi the one long-lived telnet socket can die between moves; without this,
        every later move fails with "Connection reset by peer" (seen 2026-11-25).
        """
        try:
            return await op()
        except Exception as exc:
            if not _link_down(exc):
                raise
            log.warning("gantry link lost during %s (%s); reconnecting once", what, exc)
        await self._reconnect()
        return await op()

    async def _realtime(self, ch: str) -> None:
        """`?` / Ctrl-X without a newline. `?\\n` makes FluidNC answer the empty line with an
        extra `ok`, which the next send() then takes as its own acknowledgement: commands
        "complete" before FluidNC starts them (rig, 2026-12-01: `$HY` returned at once).
        Transports without write_realtime (test fakes) fall back to write_line."""
        write = getattr(self.transport, "write_realtime", None)
        if write is not None:
            await write(ch)
        else:
            await self.transport.write_line(ch)

    async def _drain(self) -> None:
        while True:
            try:
                line = await self.transport.read_line(0.2)
            except (asyncio.TimeoutError, TimeoutError):
                return
            log.debug("gantry banner: %s", line)
            self._note(line)

    async def send(self, line: str) -> None:
        """Write one line and block until FluidNC acknowledges it with `ok`.

        Push messages (`<...>` status, `[...]` feedback) can arrive at any moment and are
        skipped — only `ok` and `error:N` end the wait.
        """
        async def op():
            log.debug("gantry > %s", line)
            await self.transport.write_line(line)
            await self._await_ok(line)

        async with self._lock:
            await self._with_reconnect(repr(line), op)

    async def _await_ok(self, sent: str, timeout: float | None = None) -> None:
        timeout = self.config.ack_timeout_s if timeout is None else timeout
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise GantryError(f"no `ok` for {sent!r} within {timeout}s", "gantry_timeout")
            try:
                reply = await self.transport.read_line(remaining)
            except (asyncio.TimeoutError, TimeoutError):
                raise GantryError(f"no `ok` for {sent!r} within {timeout}s", "gantry_timeout") from None
            log.debug("gantry < %s", reply)
            if not reply.startswith("<") and reply != "ok":
                self._note(reply)
            if reply == "ok":
                return
            if reply.startswith("error:"):
                raise GantryError(f"FluidNC rejected {sent!r}: {reply}", "gcode_rejected")
            if reply.startswith("ALARM:"):
                raise GantryError(f"alarm while running {sent!r}: {reply}", "limit_switch_fault")
            # `<...>` status and `[...]` feedback are unsolicited; keep waiting.

    async def status(self) -> str:
        """One real-time status query. `?` is a real-time command — no newline, no `ok`."""
        async def op():
            await self._realtime("?")
            deadline = asyncio.get_running_loop().time() + self.config.ack_timeout_s
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise GantryError("no status report from FluidNC", "gantry_timeout")
                try:
                    reply = await self.transport.read_line(remaining)
                except (asyncio.TimeoutError, TimeoutError):
                    raise GantryError("no status report from FluidNC", "gantry_timeout") from None
                match = STATUS_RE.match(reply)
                if match:
                    return match.group(1)

        async with self._lock:
            return await self._with_reconnect("status query", op)

    async def wait_idle(self) -> None:
        """Block until the machine has actually finished moving."""
        deadline = asyncio.get_running_loop().time() + self.config.idle_timeout_s
        while True:
            state = await self.status()
            if state == "Idle":
                return
            if state in HALTED_STATES:
                raise GantryError(
                    f"gantry is in {state} and will not complete the move",
                    "limit_switch_fault" if state == "Alarm" else "gantry_fault",
                )
            if asyncio.get_running_loop().time() > deadline:
                raise GantryError(
                    f"gantry still {state} after {self.config.idle_timeout_s}s", "gantry_timeout"
                )
            await asyncio.sleep(self.config.idle_poll_interval_s)

    async def move_and_settle(self, gcode: str) -> None:
        """Send one move and return only once the machine is physically stopped."""
        await self.send(gcode)
        await self.wait_idle()

    async def report(self) -> dict:
        """Full status: {"state", "mpos": (x, y), "pn": switches reading triggered, e.g. "XY"}."""
        async with self._lock:
            await self._realtime("?")
            deadline = asyncio.get_running_loop().time() + self.config.ack_timeout_s
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise GantryError("no status report from FluidNC", "gantry_timeout")
                try:
                    reply = await self.transport.read_line(remaining)
                except (asyncio.TimeoutError, TimeoutError):
                    raise GantryError("no status report from FluidNC", "gantry_timeout") from None
                if STATUS_RE.match(reply):
                    log.debug("gantry < %s", reply)
                    break
                log.debug("gantry < %s (while waiting for status)", reply)
                if reply != "ok":
                    self._note(reply)
        fields = reply.strip("<>").split("|")
        out = {"state": fields[0].split(":")[0], "mpos": (0.0, 0.0), "pn": ""}
        for f in fields[1:]:
            if f.startswith("MPos:"):
                x, y, *_ = f[5:].split(",")
                out["mpos"] = (float(x), float(y))
            elif f.startswith("Pn:"):
                out["pn"] = f[3:]
        return out

    async def home(self) -> dict:
        """Home Y then X with the sketch's verified procedure (motion/homing.py), every time.

        No longer skipped when FluidNC is Idle: unlocking (`$X`, as the bench pages do to jog)
        also leaves it Idle, at a position that was never homed. The old skip existed because
        re-homing from the park spot kept failing with plain `$H`; the verified procedure
        starts from a closed switch the way the sketch did (back off until open first).

        Never moves the other axis first. Rig, 2026-11-30: a move-off step to X 30 put the
        head where the carriage magnet misses the Y reed, so Y homing ran into the frame.
        """
        from motion.homing import HOME_POSE, Homer  # homing imports this module

        rep = await self.report()
        x, y = rep["mpos"]
        if rep["state"] == "Idle" and abs(x - HOME_POSE[0]) <= 1.5 and abs(y - HOME_POSE[1]) <= 1.5:
            # Still where a successful home left it, this power-on: a reboot or reset puts
            # FluidNC in Alarm at 0,0, and an unhomed `$X` + jog can't land on exactly 5,10.
            # Reed readings are NOT the test: they read closed falsely (rig, 2026-12-01).
            log.info("already homed (Idle at X%.2f Y%.2f): skipping homing", x, y)
            return {}
        return await Homer(self).home_all()

    async def home_axis(self, axis: str) -> None:
        """FluidNC's own `$H<axis>`. Used by motion/homing.py for the final zero only, from
        ~2 mm outside a switch the Pi has already verified."""
        line = f"$H{axis}"
        async with self._lock:
            await self.transport.write_line(line)
            # FluidNC only answers `ok` once the homing cycle has finished, which is far
            # longer than a normal line ack: a 5 s ack timeout would fail every time.
            await self._await_ok(line, timeout=self.config.home_timeout_s)
        await self._wait_homed()

    async def _wait_homed(self) -> None:
        """Poll until the homing cycle has ended. Idle, or Alarm after a single-axis `$H<axis>`
        (FluidNC stays locked until every axis is homed; a *failed* cycle answers `ALARM:n`
        instead of `ok`, which _await_ok already raised). A status query can go unanswered
        for seconds while homing runs (WiFi, 2026-11-30): that means busy, not failed."""
        deadline = asyncio.get_running_loop().time() + self.config.home_timeout_s
        while True:
            try:
                state = await self.status()
            except GantryError as exc:
                if exc.code != "gantry_timeout":
                    raise
                state = None  # no reply yet: homing still running
            if state in ("Idle", "Alarm"):
                return
            if state in HALTED_STATES:
                raise GantryError(f"homing ended in {state}", "limit_switch_fault")
            if asyncio.get_running_loop().time() > deadline:
                raise GantryError(f"homing not finished after {self.config.home_timeout_s}s", "gantry_timeout")
            await asyncio.sleep(0.5)

    async def restart(self, boot_s: float = 6.0) -> None:
        """Reboot FluidNC (`$Bye`) and reconnect. Clears stuck alarms and stale switch states."""
        async with self._lock:
            await self._realtime("\x18")
            await asyncio.sleep(1.0)
            await self.transport.write_line("$Bye")
            await asyncio.sleep(0.5)
            try:
                await self.transport.close()
            except Exception:
                pass
            await asyncio.sleep(boot_s)
            last = None
            for _ in range(10):  # WiFi needs a few seconds to rejoin after boot
                try:
                    await self.transport.open()
                    break
                except OSError as exc:
                    last = exc
                    await asyncio.sleep(2.0)
            else:
                raise GantryError(f"FluidNC did not come back after restart: {last}", "gantry_timeout")
            await self._drain()

    async def unlock(self) -> None:
        """`$X`. Clears an alarm. Only after a human has confirmed the board is clear."""
        await self.send("$X")
