#!/usr/bin/env python3
"""Actuator ESP32 from the Pi: set up the compiler, flash the sketch, send commands.

    python scripts/actuator.py setup                 # once: arduino-cli + ESP32 core (~500 MB)
    python scripts/actuator.py flash [--port ...]    # compile firmware/actuator and upload over USB
    python scripts/actuator.py send '?' UP 'DOWN 2'  # one-shot lines, prints the replies
    python scripts/actuator.py --host 172.20.10.11 send UP

Flashing needs USB. Once the sketch is on, WiFi works (--host). See firmware/actuator/README.md.
"""
import argparse
import glob
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKETCH = ROOT / "firmware" / "actuator"
CLI_URL = "https://downloads.arduino.cc/arduino-cli/arduino-cli_latest_Linux_ARM64.tar.gz"
ESP32_INDEX = "https://espressif.github.io/arduino-esp32/package_esp32_index.json"
FQBN = "esp32:esp32:esp32"  # "ESP32 Dev Module". Change if Akil's board is an S3/C3.
LOCAL_BIN = Path.home() / ".local" / "bin"
PROTOCOL = ("DOWN", "UP", "MAG_ON", "MAG_OFF", "DROP")


def arduino_cli() -> str | None:
    return shutil.which("arduino-cli") or (str(LOCAL_BIN / "arduino-cli") if (LOCAL_BIN / "arduino-cli").exists() else None)


def run_cli(*args: str) -> None:
    cli = arduino_cli()
    if not cli:
        sys.exit("arduino-cli not found. Run: python scripts/actuator.py setup")
    cmd = [cli, *args, "--additional-urls", ESP32_INDEX]
    print("$", " ".join(cmd))
    if subprocess.call(cmd) != 0:
        sys.exit("arduino-cli failed (see above)")


def cmd_setup(args) -> int:
    if not arduino_cli():
        print(f"downloading arduino-cli -> {LOCAL_BIN}")
        LOCAL_BIN.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "cli.tgz"
            urllib.request.urlretrieve(CLI_URL, archive)
            with tarfile.open(archive) as tar:
                tar.extract("arduino-cli", LOCAL_BIN, filter="data")
        os.chmod(LOCAL_BIN / "arduino-cli", 0o755)
    run_cli("core", "update-index")
    run_cli("core", "install", "esp32:esp32")
    print("ready. Next: python scripts/actuator.py flash")
    return 0


def find_port(port: str | None) -> str:
    if port:
        return port
    found = sorted(glob.glob("/dev/serial/by-id/*")) or sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))
    if not found:
        sys.exit("no USB serial device found. Is the actuator ESP32 plugged into the Pi?")
    if len(found) > 1:
        sys.exit("several serial devices (the gantry too?); pick the actuator with --port:\n  " + "\n  ".join(found))
    return found[0]


def cmd_flash(args) -> int:
    if not (SKETCH / "secrets.h").exists():
        print(f"WARNING: {SKETCH / 'secrets.h'} missing -> USB-only build, no WiFi.\n"
              f"  cp {SKETCH / 'secrets.example.h'} {SKETCH / 'secrets.h'}  and set the hotspot password.")
        if not args.yes and input("flash USB-only anyway? [y/N] ").strip().lower() != "y":
            return 1
    port = find_port(args.port)
    print(f"flashing {SKETCH.name} to {port} ({FQBN}). Close any serial monitor / UI on that port first.")
    run_cli("compile", "--fqbn", FQBN, "--upload", "-p", port, str(SKETCH))
    print("done. Check it booted: python scripts/actuator.py send '?'")
    return 0


# ---- link (shared with actuator_ui.py) --------------------------------------------------

class NetLink:
    """Raw TCP :23 with read(n)/write(b)/close(). Unlike gantry.SocketPort, a closed socket
    raises ConnectionError instead of looking like a quiet line, so callers can reconnect."""

    def __init__(self, host: str, port: int = 23):
        import socket

        self._sock = socket.create_connection((host, port), timeout=5)
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock.settimeout(0.1)

    def read(self, size: int = 1) -> bytes:
        import socket

        try:
            data = self._sock.recv(size)
        except socket.timeout:
            return b""
        if not data:
            raise ConnectionError("actuator closed the connection (rebooted, or another client took over)")
        return data

    def write(self, data: bytes) -> int:
        self._sock.sendall(data)
        return len(data)

    def close(self) -> None:
        self._sock.close()

def connect(port: str | None = None, host: str | None = None):
    """USB serial or WiFi (raw TCP :23). Returns something with read(n)/write(b)/close()."""
    if host:
        h, _, p = host.partition(":")
        try:
            return NetLink(h, int(p) if p else 23)
        except OSError as exc:
            sys.exit(f"can't reach the actuator at {h}:{p or 23} ({exc.strerror or exc}). Flashed with secrets.h, "
                     f"and the Pi on hotspot `itteba`?")
    import serial

    s = serial.Serial(find_port(port), 115200, timeout=0.1)
    time.sleep(2.0)  # opening the port reboots the ESP32; it ignores input while booting
    return s


def read_lines(s, seconds: float):
    buf, end = b"", time.time() + seconds
    while time.time() < end:
        buf += s.read(256)
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            yield line.decode(errors="replace").strip()


def cmd_send(args) -> int:
    s = connect(args.port, args.host)
    for _ in read_lines(s, 0.3):
        pass  # boot banner
    for line in args.lines:
        print(f"> {line}")
        s.write((line + "\n").encode())
        protocol = line.split(" ")[0].upper() in PROTOCOL
        for reply in read_lines(s, 20 if protocol else 0.5):
            print(f"  {reply}")
            if protocol and (reply == "OK" or reply.startswith("FAULT:")):
                break
    s.close()
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", help="serial device (default: the only one connected)")
    p.add_argument("--host", help="WiFi instead of USB, e.g. 172.20.10.11 (send only)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup").set_defaults(fn=cmd_setup)
    f = sub.add_parser("flash")
    f.add_argument("-y", "--yes", action="store_true")
    f.set_defaults(fn=cmd_flash)
    sd = sub.add_parser("send")
    sd.add_argument("lines", nargs="+")
    sd.set_defaults(fn=cmd_send)
    args = p.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
