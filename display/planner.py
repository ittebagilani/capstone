"""state_update (INTERFACES.md §6) -> which TFT screen(s) the display ESP32 should show.

Reads only the state_update dict the frontend gets — no reach into GameLoop — so the wire
contract is unchanged. The move just played is recovered by diffing successive FENs against
the legal moves (each update differs from the previous one by at most one move).
"""
import re
from typing import Optional

import chess

from display.screens import Frame, Screen

MOVE_DWELL_S = 2.0   # same as the sketch's HUMAN_MOVE / ROBOT_MOVE hold


def describe(board: chess.Board, move: chess.Move) -> dict:
    """{"move": "E2 > E4", "piece": "White pawn"} for the move about to be played on `board`."""
    piece = board.piece_at(move.from_square)
    who = f"{'White' if piece.color else 'Black'} {chess.piece_name(piece.piece_type)}"
    text = {"move": f"{chess.square_name(move.from_square).upper()} > "
                    f"{chess.square_name(move.to_square).upper()}"}
    if board.is_castling(move):
        side = "kingside" if board.is_kingside_castling(move) else "queenside"
        text["piece"] = f"{who.split()[0]} castles {side}"
    elif board.is_en_passant(move):
        text["piece"] = f"{who} takes pawn e.p."
    elif board.is_capture(move):
        text["piece"] = f"{who} takes {chess.piece_name(board.piece_at(move.to_square).piece_type)}"
    else:
        text["piece"] = who
    if move.promotion:
        text["piece"] += f" = {chess.piece_name(move.promotion)}"
    return text


def move_between(prev_fen: Optional[str], fen: str) -> Optional[dict]:
    if prev_fen is None:
        return None
    prev, new = chess.Board(prev_fen), chess.Board(fen)
    if prev.board_fen() == new.board_fen():
        return None
    for move in prev.legal_moves:
        after = prev.copy(stack=False)
        after.push(move)
        if after.board_fen() == new.board_fen() and after.turn == new.turn:
            return describe(prev, move)
    return None   # not one move apart: new game reset


class Planner:
    def __init__(self):
        self.prev_fen: Optional[str] = None
        self.robot_move: Optional[dict] = None   # robot's move, announced once it lands
        self.last_error: Optional[str] = None    # ERROR message, shown with the RECOVERY after it

    def plan(self, u: dict) -> list[Frame]:
        state, msg = u.get("game_state", "idle"), u.get("message", "")
        human = u.get("human_color", "white").upper()
        robot = "BLACK" if human == "WHITE" else "WHITE"
        moved = move_between(self.prev_fen, u["board_fen"])
        self.prev_fen = u["board_fen"]

        if state == "executing":
            if moved:
                self.robot_move = moved
            return [Frame(Screen.CAUTION, urgent=True)]

        if state == "thinking":
            frames = [Frame(Screen.HUMAN_MOVE, moved, dwell=MOVE_DWELL_S)] if moved else []
            return frames + [Frame(Screen.THINKING, {"robot": robot})]

        if state == "waiting_human":
            return self._announce_robot_move() + [Frame(Screen.HUMAN_TURN, {"human": human})]

        if state == "scanning":
            if "robot" in msg.lower():
                return [Frame(Screen.SCANNING, {"who": "ROBOT", "sub": "Checking robot move..."})]
            sub = "Checking setup..." if msg.startswith("Checking the board") else "Checking board..."
            return [Frame(Screen.SCANNING, {"who": "PLAYER", "sub": sub})]

        if state == "error":
            # RECOVERY follows in the same tick; drawing this would only flicker.
            self.last_error = msg
            return []

        if state == "recovery":
            error, self.last_error = self.last_error, None
            return [self._recovery_frame(msg, error)]

        if state == "pause_for_promotion":
            return [Frame(Screen.PROMOTION, urgent=True)]

        # idle
        if msg.startswith("Game over"):
            return self._announce_robot_move() + [Frame(Screen.GAME_END, _game_end_text(msg, human))]
        self.robot_move = None
        return [Frame(Screen.START)]

    def _announce_robot_move(self) -> list[Frame]:
        if self.robot_move is None:
            return []
        move, self.robot_move = self.robot_move, None
        return [Frame(Screen.ROBOT_MOVE, move, dwell=MOVE_DWELL_S)]

    def _recovery_frame(self, msg: str, error: Optional[str]) -> Frame:
        if msg.startswith("Robot plays"):
            move, self.robot_move = self.robot_move or {"move": msg.split(":")[0][12:].upper()}, None
            return Frame(Screen.HAND_MOVE, move, urgent=True)
        if error and error.startswith("Move failed"):
            reason = error.split(":", 1)[1].split(" — ")[0].strip().replace("_", " ")  # code only
            return Frame(Screen.FAULT, {"header": "ROBOT FAULT", "title": "MOVE FAILED",
                                        "sub": reason}, urgent=True)
        if error and error.startswith("Robot move didn't land"):
            squares = error.split(":", 1)[1].strip()
            return Frame(Screen.FAULT, {"header": "ROBOT FAULT", "title": "CHECK BOARD",
                                        "sub": f"Fix {squares}"}, urgent=True)
        if error:
            return Frame(Screen.FAULT, {"header": "MOVE ERROR", "title": "INVALID MOVE",
                                        "sub": "Restore the board"}, urgent=True)
        squares = re.search(r"\(check ([^)]*)\)", msg)
        title = "SET UP BOARD" if msg.startswith("Set up") else "FIX BOARD"
        sub = f"Check {squares.group(1)}" if squares else "Board doesn't match"
        return Frame(Screen.SETUP, {"title": title, "sub": sub}, urgent=True)


def _game_end_text(msg: str, human: str) -> dict:
    m = re.match(r"Game over: (\w+) \(([^)]*)\)", msg)
    termination, result = (m.group(1), m.group(2)) if m else ("", "")
    if result in ("1-0", "0-1"):
        human_won = (result == "1-0") == (human == "WHITE")
        title = "CHECKMATE" if termination == "CHECKMATE" else termination.replace("_", " ")
        return {"title": title, "result": "YOU WIN" if human_won else "ROBOT WINS"}
    title = "STALEMATE" if termination == "STALEMATE" else "DRAW"
    return {"title": title, "result": "Game drawn"}
