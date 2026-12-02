#!/usr/bin/env python3
"""Run the backend's verified homing (motion/homing.py) from the command line.

    python gantry_tools/home.py --host 172.20.10.10            # Y then X, like the backend
    python gantry_tools/home.py --host 172.20.10.10 --axis Y   # one axis
    python gantry_tools/home.py --host 172.20.10.10 --debug    # every line to/from FluidNC

Owns the FluidNC link: stop the backend and the bench pages first.
"""
import argparse
import asyncio
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from motion.fluidnc import FluidNCLink, GantryError
from motion.homing import AXES, Homer
from motion.transport import SerialLineTransport, TelnetLineTransport


async def main(args) -> int:
    transport = TelnetLineTransport(args.host) if args.host else SerialLineTransport(args.port)
    link = FluidNCLink(transport)
    await link.open()
    t0 = time.monotonic()
    homer = Homer(link, on_event=lambda m: print(f"{time.monotonic() - t0:6.1f}s  {m}", flush=True))
    try:
        if args.axis:
            await homer.home_axis(args.axis)
        else:
            await homer.home_all()
    except GantryError as exc:
        print(f"FAILED: {exc}")
        return 1
    finally:
        rep = await link.report()
        print(f"end: {rep}")
        await link.close()
    return 0


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", help="FluidNC over WiFi, e.g. 172.20.10.10")
    p.add_argument("--port", help="FluidNC over USB serial")
    p.add_argument("--axis", choices=AXES)
    p.add_argument("--debug", action="store_true", help="log every line to/from FluidNC")
    a = p.parse_args()
    if not (a.host or a.port):
        p.error("--host or --port")
    logging.basicConfig(level=logging.DEBUG if a.debug else logging.WARNING,
                        format="%(asctime)s.%(msecs)03d %(name)s %(message)s", datefmt="%H:%M:%S")
    sys.exit(asyncio.run(main(a)))
