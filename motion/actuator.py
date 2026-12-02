"""Actuator link: one command per line, one ACK before the next. No fire-and-forget.

Command set and protocol: INTERFACES.md §4. The actuator ACKs every command with `OK` or
`FAULT:<reason>`. `<reason>` is passed straight through to the `move_complete` envelope and
onto the frontend, so Akil's fault strings become the error strings the operator reads.
"""
import asyncio
import logging

from motion.config import MotionConfig
from motion.transport import LineTransport

log = logging.getLogger("cxra.motion.actuator")

VALID_COMMANDS = frozenset({"DOWN", "MAG_ON", "UP", "MAG_OFF", "DROP"})
#: `DOWN <n>` picks one of the actuator's calibrated heights (firmware/actuator/README.md).
HEIGHT_CLASSES = frozenset({"1", "2", "3"})


def is_valid_command(command: str) -> bool:
    verb, _, arg = command.partition(" ")
    if verb not in VALID_COMMANDS:
        return False
    return arg == "" or (verb == "DOWN" and arg in HEIGHT_CLASSES)


class ActuatorFault(RuntimeError):
    """The actuator answered `FAULT:<reason>`, or didn't answer at all."""

    def __init__(self, message: str, code: str = "actuator_fault"):
        super().__init__(message)
        self.code = code


class ActuatorLink:
    def __init__(self, transport: LineTransport, config: MotionConfig | None = None):
        self.transport = transport
        self.config = config or MotionConfig()
        self._lock = asyncio.Lock()
        #: Best-effort mirror of magnet state, for logging and post-fault triage. Not trusted
        #: for control — the actuator is authoritative.
        self.magnet_on = False
        #: Callbacks `(direction, line)` for every line sent (">") or received ("<"). The bench
        #: page (backend/bench.py) uses them for its log and the top-reed lamp.
        self.listeners: list = []

    def _note(self, direction: str, line: str) -> None:
        for cb in self.listeners:
            try:
                cb(direction, line)
            except Exception:
                log.exception("actuator listener failed")

    async def open(self) -> None:
        await self.transport.open()

    async def close(self) -> None:
        await self.transport.close()

    async def send(self, command: str) -> None:
        if not is_valid_command(command):
            raise ActuatorFault(f"unknown actuator command {command!r}", "invalid_command")
        async with self._lock:
            log.debug("actuator > %s", command)
            self._note(">", command)
            await self.transport.write_line(command)
            await self._await_ack(command)
        if command == "MAG_ON":
            self.magnet_on = True
        elif command in ("MAG_OFF", "DROP"):
            self.magnet_on = False

    async def _await_ack(self, command: str) -> None:
        deadline = asyncio.get_running_loop().time() + self.config.actuator_timeout_s
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise ActuatorFault(f"no ACK for {command} within {self.config.actuator_timeout_s}s", "actuator_timeout")
            try:
                reply = await self.transport.read_line(remaining)
            except (asyncio.TimeoutError, TimeoutError):
                raise ActuatorFault(
                    f"no ACK for {command} within {self.config.actuator_timeout_s}s", "actuator_timeout"
                ) from None
            log.debug("actuator < %s", reply)
            self._note("<", reply)
            if reply == "OK":
                return
            if reply.startswith("FAULT:"):
                reason = reply.split(":", 1)[1].strip() or "unknown"
                raise ActuatorFault(f"{command} faulted: {reason}", reason)
            # Anything else is the sketch's own debug chatter; ignore and keep waiting.

    # ---- bench helpers (backend/bench.py). Not used by a game move. ------------------------
    async def raw(self, line: str, listen_s: float = 0.8) -> list[str]:
        """Send a calibration/debug line (nudge, STORE n, HEIGHTS...) that is not ACKed, and
        collect whatever the sketch prints for `listen_s`."""
        async with self._lock:
            self._note(">", line)
            await self.transport.write_line(line)
            return await self._collect(listen_s)

    async def poll(self) -> None:
        """Pick up unsolicited lines (TOP:CLOSED / TOP:open) while nothing else is talking."""
        if self._lock.locked():
            return
        async with self._lock:
            await self._collect(0.05)

    async def stop(self) -> None:
        """`s`: stop the servo now. Deliberately not under the lock, so it works mid-command;
        a running command then answers FAULT:stopped."""
        self._note(">", "s")
        await self.transport.write_line("s")

    async def _collect(self, listen_s: float) -> list[str]:
        out: list[str] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + listen_s
        while (remaining := deadline - loop.time()) > 0:
            try:
                line = await self.transport.read_line(remaining)
            except (asyncio.TimeoutError, TimeoutError):
                break
            self._note("<", line)
            out.append(line)
        return out
