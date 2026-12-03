"""Table-side TFT: an ST7735 under the board, on its own ESP32, told what to show over WiFi.

The backend calls `panel.post(state_update)` with every update it pushes to the HMI. A
worker thread picks the screen (display.planner) and sends it as one line
(display.screens.to_line) to the display ESP32 (firmware/display/display.ino), raw TCP :23.
The event loop never waits on the display or the network.

Env CXRA_TFT: the ESP32's host (172.20.10.12 on the hotspot), or off (default). A dead
link is retried every RETRY_S and the current screen re-sent on reconnect; the game never
waits for it.

The ESP32's push button comes back on the same socket as `BUTTON`; set `panel.on_button`
(backend/app.py routes it to the active HMI session as that state's main action).
"""
import logging
import os
import queue
import socket
import threading
import time
from collections import deque
from typing import Callable, Optional

from display.planner import Planner
from display.screens import Frame, Screen, to_line

log = logging.getLogger("cxra.display")

RETRY_S = 2.0       # reconnect interval while the ESP32 is unreachable
HEARTBEAT_S = 3.0   # re-send the current screen this often (no redraw on the ESP if unchanged)


class ScreenLink:
    """Line client for the display ESP32. send() raises OSError on any failure and drops the
    socket, so the next send() reconnects (the Panel heartbeat does that within HEARTBEAT_S).

    A reader thread per connection splits what the ESP32 sends: `BUTTON` (the push button,
    any time) goes to `on_button`; everything else is the reply to the pending send()."""

    def __init__(self, host: str, port: int = 23, timeout: float = 1.5):
        self.host, self.port, self.timeout = host, port, timeout
        self.on_button: Callable[[], None] = lambda: None
        self._sock: Optional[socket.socket] = None
        self._replies: "queue.Queue[str]" = queue.Queue()

    def send(self, line: str) -> None:
        try:
            if self._sock is None:
                self._connect()
            self._sock.sendall((line + "\n").encode())
            try:
                reply = self._replies.get(timeout=self.timeout)
            except queue.Empty:
                raise TimeoutError(f"no reply from display to {line!r}") from None
            if reply == "":
                raise ConnectionError("display closed the connection")
        except OSError:
            self.close()
            raise
        if reply != "OK":
            raise OSError(f"display replied {reply!r} to {line!r}")

    def _connect(self) -> None:
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(None)
        self._sock, self._replies = sock, queue.Queue()   # fresh queue: no stale replies
        threading.Thread(target=self._read, args=(sock, self._replies),
                         name="tft-rx", daemon=True).start()

    def _read(self, sock: socket.socket, replies: "queue.Queue[str]") -> None:
        buf = b""
        try:
            while True:
                chunk = sock.recv(256)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw, _, buf = buf.partition(b"\n")
                    line = raw.decode(errors="replace").strip()
                    if line == "BUTTON":
                        try:
                            self.on_button()
                        except Exception:
                            log.exception("TFT: button handler failed")
                    elif line:
                        replies.put(line)
        except OSError:
            pass
        replies.put("")   # wakes a waiting send(): connection gone

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self._sock.close()
            finally:
                self._sock = None


class Panel:
    """Shows planned frames through `link` (anything with send(line)/close()), honouring each
    frame's dwell: a non-urgent frame waits for the current one's dwell; an urgent one
    (CAUTION, faults) replaces it immediately. Pending frames with no dwell are superseded
    by newer ones, so the screen never lags behind the game."""

    def __init__(self, link):
        self.link = link
        self.planner = Planner()
        self._cv = threading.Condition()
        self._pending: deque[Frame] = deque()
        self._preempt = False
        self._running = False
        self._thread = None
        self._current: Optional[Frame] = None   # last frame we tried to show
        self._link_ok = True

    @property
    def on_button(self):
        return getattr(self.link, "on_button", None)

    @on_button.setter
    def on_button(self, fn: Callable[[], None]) -> None:
        """Called on the link's reader thread when the push button is pressed."""
        if hasattr(self.link, "on_button"):
            self.link.on_button = fn

    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._run, name="tft", daemon=True)
        self._thread.start()
        self._enqueue([Frame(Screen.START)])

    def post(self, update: dict) -> None:
        try:
            frames = self.planner.plan(update)
        except Exception:
            log.exception("TFT: could not plan a screen for %r", update)
            return
        self._enqueue(frames)

    def _enqueue(self, frames: list[Frame]) -> None:
        if not frames:
            return
        with self._cv:
            if frames[0].urgent:
                self._pending.clear()
                self._preempt = True
            else:
                self._pending = deque(f for f in self._pending if f.dwell > 0)
            self._pending.extend(frames)
            self._cv.notify()

    def _run(self) -> None:
        hold_until = 0.0
        resend_at = float("inf")   # heartbeat when healthy, reconnect attempt when not
        while True:
            with self._cv:
                while self._running:
                    now = time.monotonic()
                    if self._pending and (self._preempt or now >= hold_until):
                        break
                    if self._current is not None and now >= resend_at:
                        break
                    wake = resend_at if self._current is not None else float("inf")
                    if self._pending:
                        wake = min(wake, hold_until)
                    self._cv.wait(None if wake == float("inf") else max(0.0, wake - now))
                if not self._running:
                    return
                new = bool(self._pending) and (self._preempt or time.monotonic() >= hold_until)
                if new:
                    self._current = self._pending.popleft()
                    self._preempt = False
                frame = self._current
            ok = self._send(frame)
            now = time.monotonic()
            if new:
                hold_until = now + frame.dwell
            resend_at = now + (HEARTBEAT_S if ok else RETRY_S)

    def _send(self, frame: Frame) -> bool:
        try:
            self.link.send(to_line(frame))
        except OSError as e:
            if self._link_ok:   # log once per outage, not once per retry
                log.warning("TFT: display unreachable (%s); retrying every %.0fs", e, RETRY_S)
            self._link_ok = False
            return False
        if not self._link_ok:
            log.info("TFT: display back")
        self._link_ok = True
        return True

    def close(self) -> None:
        with self._cv:
            self._running = False
            self._cv.notify()
        if self._thread is not None:
            self._thread.join(timeout=3)
        self.link.close()


class NullPanel:
    on_button = None
    def start(self) -> None: ...
    def post(self, update: dict) -> None: ...
    def close(self) -> None: ...


def build_panel():
    host = os.environ.get("CXRA_TFT", "off")
    if host.lower() in ("", "off"):
        return NullPanel()
    log.info("TFT: display ESP32 at %s:23", host)
    return Panel(ScreenLink(host))
