"""Cycle every screen on the display ESP32, without running a game.

  PYTHONPATH=. python scripts/tft_demo.py 172.20.10.12        # over WiFi, 2 s each
  PYTHONPATH=. python scripts/tft_demo.py --button           # table push button steps through them
  PYTHONPATH=. python scripts/tft_demo.py --print             # just print the lines
Stop the game server first (or run it without CXRA_TFT): the ESP32 takes one client.
Same lines work by hand: `nc 172.20.10.12 23`, then e.g. `SCREEN ROBOT_MOVE|D8 > H4|Black queen`.
"""
import argparse
import threading
import time

from display import ScreenLink
from display.screens import Frame, Screen, to_line

SAMPLES = [
    Frame(Screen.START),
    Frame(Screen.HUMAN_TURN, {"human": "WHITE"}),
    Frame(Screen.SCANNING, {"who": "PLAYER", "sub": "Checking board..."}),
    Frame(Screen.HUMAN_MOVE, {"move": "G2 > G4", "piece": "White pawn"}),
    Frame(Screen.THINKING, {"robot": "BLACK"}),
    Frame(Screen.CAUTION),
    Frame(Screen.SCANNING, {"who": "ROBOT", "sub": "Checking robot move..."}),
    Frame(Screen.ROBOT_MOVE, {"move": "D8 > H4", "piece": "Black queen"}),
    Frame(Screen.HAND_MOVE, {"move": "F6 > D5", "piece": "Black knight takes pawn"}),
    Frame(Screen.PROMOTION),
    Frame(Screen.FAULT, {"header": "MOVE ERROR", "title": "INVALID MOVE", "sub": "Restore the board"}),
    Frame(Screen.FAULT, {"header": "ROBOT FAULT", "title": "MOVE FAILED", "sub": "pickup failed"}),
    Frame(Screen.SETUP, {"title": "SET UP BOARD", "sub": "Check a2, h7"}),
    Frame(Screen.GAME_END, {"title": "CHECKMATE", "result": "ROBOT WINS"}),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("host", nargs="?", default="172.20.10.12")
    ap.add_argument("--print", action="store_true", help="print the lines, send nothing")
    ap.add_argument("--hold", type=float, default=2.0)
    ap.add_argument("--button", action="store_true", help="next screen on each button press")
    args = ap.parse_args()

    if args.button:
        return button_mode(args.host)

    link = None if args.print else ScreenLink(args.host)
    try:
        for f in SAMPLES:
            line = to_line(f)
            print(line)
            if link:
                link.send(line)
                time.sleep(args.hold)
    finally:
        if link:
            link.close()


def button_mode(host: str) -> None:
    link = ScreenLink(host)
    pressed = threading.Event()
    link.on_button = pressed.set
    i = 0
    print("Press the table button to step through the screens (Ctrl-C to quit).")
    try:
        while True:
            line = to_line(SAMPLES[i])
            try:
                link.send(line)
                print(f"[{i + 1}/{len(SAMPLES)}] {line}")
            except OSError as e:
                print(f"display unreachable ({e}); retrying")
                time.sleep(2)
                continue
            # wait for a press; re-send every 3 s so the link (and the ESP's screen) stays alive
            while not pressed.wait(3.0):
                try:
                    link.send(line)
                except OSError:
                    break
            if pressed.is_set():
                pressed.clear()
                i = (i + 1) % len(SAMPLES)
    except KeyboardInterrupt:
        pass
    finally:
        link.close()


if __name__ == "__main__":
    main()
