"""TFT screens and their wire format. The ESP32 (firmware/display/display.ino) draws them.

One line per screen:  SCREEN <NAME>|field|field...   answered with OK.
Field order per screen is FIELDS below; the sketch reads them positionally, so changing an
order here is a firmware change too.
"""
from dataclasses import dataclass, field
from enum import Enum


class Screen(str, Enum):
    START = "start"
    HUMAN_TURN = "human_turn"
    SCANNING = "scanning"
    HUMAN_MOVE = "human_move"
    THINKING = "thinking"
    CAUTION = "caution"
    ROBOT_MOVE = "robot_move"
    HAND_MOVE = "hand_move"      # no actuator: human makes the robot's move by hand
    PROMOTION = "promotion"
    FAULT = "fault"              # invalid move, motion fault, robot move didn't land
    SETUP = "setup"              # start position / restored board doesn't match
    GAME_END = "game_end"


FIELDS: dict[Screen, tuple[str, ...]] = {
    Screen.START: (),
    Screen.HUMAN_TURN: ("human",),
    Screen.SCANNING: ("who", "sub"),
    Screen.HUMAN_MOVE: ("move", "piece"),
    Screen.THINKING: ("robot",),
    Screen.CAUTION: (),
    Screen.ROBOT_MOVE: ("move", "piece"),
    Screen.HAND_MOVE: ("move", "piece"),
    Screen.PROMOTION: (),
    Screen.FAULT: ("header", "title", "sub"),
    Screen.SETUP: ("title", "sub"),
    Screen.GAME_END: ("title", "result"),
}


@dataclass
class Frame:
    screen: Screen
    text: dict = field(default_factory=dict)
    dwell: float = 0.0       # minimum seconds on screen before a non-urgent frame replaces it
    urgent: bool = False     # replaces whatever is showing immediately (safety / errors)


def _clean(s) -> str:
    """ASCII only (Adafruit's built-in font), no field separators or line breaks."""
    s = str(s).replace("|", "/").replace("\n", " ").replace("\r", " ")
    return s.encode("ascii", "replace").decode()


def to_line(frame: Frame) -> str:
    parts = [frame.screen.name] + [_clean(frame.text.get(k, "")) for k in FIELDS[frame.screen]]
    while len(parts) > 1 and parts[-1] == "":
        parts.pop()
    return "SCREEN " + "|".join(parts)
