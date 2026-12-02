"""Cycle every screen on the display ESP32, without running a game.

  PYTHONPATH=. python scripts/tft_demo.py 172.20.10.12        # over WiFi, 2 s each
  PYTHONPATH=. python scripts/tft_demo.py --print             # just print the lines
Same lines work by hand: `nc 172.20.10.12 23`, then e.g. `SCREEN ROBOT_MOVE|D8 > H4|Black queen`.
"""
import argparse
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
    args = ap.parse_args()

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


if __name__ == "__main__":
    main()
