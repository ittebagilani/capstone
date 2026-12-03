"""TFT screen selection + link — no hardware: the planner is pure, the Panel gets a fake link,
and ScreenLink talks to a local socket standing in for the display ESP32."""
import asyncio
import socket
import threading
import time

import chess

from backend.state import GameLoop
from display import Panel, ScreenLink
from display.planner import Planner, move_between
from display.screens import Frame, Screen, to_line


def upd(state, fen=chess.STARTING_FEN, msg="", human="white"):
    return {"type": "state_update", "board_fen": fen, "game_state": state, "message": msg,
            "difficulty": 5, "human_color": human}


def fen_after(*uci):
    b = chess.Board()
    for m in uci:
        b.push_uci(m)
    return b.fen()


def screens(frames):
    return [f.screen for f in frames]


def test_full_turn_sequence():
    p = Planner()
    assert screens(p.plan(upd("idle", msg="Start a new game"))) == [Screen.START]
    assert screens(p.plan(upd("waiting_human", msg="Your turn"))) == [Screen.HUMAN_TURN]
    assert screens(p.plan(upd("scanning", msg="Reading board..."))) == [Screen.SCANNING]

    thinking = p.plan(upd("thinking", fen_after("f2f3"), "Thinking..."))
    assert screens(thinking) == [Screen.HUMAN_MOVE, Screen.THINKING]
    assert thinking[0].text == {"move": "F2 > F3", "piece": "White pawn"}
    assert thinking[0].dwell > 0

    caution = p.plan(upd("executing", fen_after("f2f3", "e7e5"), "Hands off the board"))
    assert screens(caution) == [Screen.CAUTION] and caution[0].urgent
    verify = p.plan(upd("scanning", fen_after("f2f3", "e7e5"), "Checking the robot's move..."))
    assert verify[0].text["who"] == "ROBOT"

    back = p.plan(upd("waiting_human", fen_after("f2f3", "e7e5"), "Your turn"))
    assert screens(back) == [Screen.ROBOT_MOVE, Screen.HUMAN_TURN]
    assert back[0].text == {"move": "E7 > E5", "piece": "Black pawn"}
    # announced once only
    assert screens(p.plan(upd("waiting_human", fen_after("f2f3", "e7e5"), "Your turn"))) == [Screen.HUMAN_TURN]


def test_game_over_after_robot_mate_shows_move_then_result():
    p = Planner()
    p.plan(upd("thinking", fen_after("f2f3", "e7e5", "g2g4")))
    p.plan(upd("executing", fen_after("f2f3", "e7e5", "g2g4", "d8h4")))
    end = p.plan(upd("idle", fen_after("f2f3", "e7e5", "g2g4", "d8h4"), "Game over: CHECKMATE (0-1)"))
    assert screens(end) == [Screen.ROBOT_MOVE, Screen.GAME_END]
    assert end[0].text["piece"] == "Black queen"
    assert end[1].text == {"title": "CHECKMATE", "result": "ROBOT WINS"}


def test_game_end_texts():
    assert Planner().plan(upd("idle", msg="Game over: CHECKMATE (0-1)", human="black"))[0].text["result"] == "YOU WIN"
    draw = Planner().plan(upd("idle", msg="Game over: STALEMATE (1/2-1/2)"))[0].text
    assert draw == {"title": "STALEMATE", "result": "Game drawn"}


def test_error_then_recovery_draws_once_with_the_error_kind():
    p = Planner()
    assert p.plan(upd("error", msg="Board doesn't match any legal move")) == []
    rec = p.plan(upd("recovery", msg="Restore the board to the last known position and confirm"))
    assert screens(rec) == [Screen.FAULT] and rec[0].urgent
    assert rec[0].text["title"] == "INVALID MOVE"

    p.plan(upd("error", msg="Move failed: pickup_failed"))
    rec = p.plan(upd("recovery", msg="Restore the board to the displayed position and confirm"))
    assert rec[0].text["title"] == "MOVE FAILED" and rec[0].text["sub"] == "pickup failed"

    p.plan(upd("error", msg="Robot move didn't land as expected: e5, e7"))
    rec = p.plan(upd("recovery", msg="Fix the board to match the displayed position, then confirm"))
    assert rec[0].text == {"header": "ROBOT FAULT", "title": "CHECK BOARD", "sub": "Fix e5, e7"}


def test_setup_mismatch_lists_squares():
    rec = Planner().plan(upd("recovery", msg="Set up the starting position, then confirm (check a2, h7)"))
    assert screens(rec) == [Screen.SETUP]
    assert rec[0].text == {"title": "SET UP BOARD", "sub": "Check a2, h7"}


def test_robot_move_by_hand():
    p = Planner()
    p.plan(upd("thinking", fen_after("e2e4")))
    p.plan(upd("executing", fen_after("e2e4", "e7e5")))
    rec = p.plan(upd("recovery", fen_after("e2e4", "e7e5"), "Robot plays e7e5: pawn e7 to e5. Do it by hand, then confirm"))
    assert screens(rec) == [Screen.HAND_MOVE] and rec[0].text["move"] == "E7 > E5"
    # the hand-made move isn't announced again as a ROBOT_MOVE
    assert screens(p.plan(upd("waiting_human", fen_after("e2e4", "e7e5")))) == [Screen.HUMAN_TURN]


def test_move_descriptions():
    b = chess.Board("r3k2r/8/8/3pP3/8/8/8/R3K2R w KQkq d6 0 1")
    before = b.fen()
    b.push_uci("e5d6")
    assert move_between(before, b.fen())["piece"] == "White pawn takes pawn e.p."
    b = chess.Board("r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1")
    before = b.fen()
    b.push_uci("e1g1")
    assert move_between(before, b.fen()) == {"move": "E1 > G1", "piece": "White castles kingside"}
    b = chess.Board("8/4P3/8/8/8/8/k7/4K3 w - - 0 1")
    before = b.fen()
    b.push_uci("e7e8n")
    assert move_between(before, b.fen())["piece"] == "White pawn = knight"
    assert move_between(chess.Board().fen(), fen_after("e2e4", "e7e5")) is None   # two moves apart


def test_wire_lines():
    assert to_line(Frame(Screen.START)) == "SCREEN START"
    assert to_line(Frame(Screen.ROBOT_MOVE, {"move": "D8 > H4", "piece": "Black queen"})) == \
        "SCREEN ROBOT_MOVE|D8 > H4|Black queen"
    # empty middle fields keep their position; trailing ones are dropped; separators escaped
    assert to_line(Frame(Screen.FAULT, {"title": "X|Y", "sub": "é"})) == "SCREEN FAULT||X/Y|?"
    assert to_line(Frame(Screen.FAULT, {"header": "H"})) == "SCREEN FAULT|H"


class FakeLink:
    def __init__(self):
        self.lines = []
    def send(self, line):
        self.lines.append(line)
    def close(self):
        pass


def test_panel_urgent_preempts_dwell(monkeypatch):
    monkeypatch.setattr("display.planner.MOVE_DWELL_S", 0.3)
    link = FakeLink()
    panel = Panel(link)
    drawn = lambda: [l.split()[1].split("|")[0] for l in link.lines]
    panel.start()
    panel.post(upd("waiting_human"))
    time.sleep(0.05)
    panel.post(upd("thinking", fen_after("e2e4")))
    time.sleep(0.05)
    panel.post(upd("executing", fen_after("e2e4", "e7e5")))   # CAUTION must not wait for the dwell
    time.sleep(0.05)
    assert drawn()[-3:] == ["HUMAN_TURN", "HUMAN_MOVE", "CAUTION"]
    n = len(link.lines)
    panel.post(upd("waiting_human", fen_after("e2e4", "e7e5")))
    time.sleep(0.1)
    panel.post(upd("scanning", fen_after("e2e4", "e7e5"), "Reading board..."))  # supersedes HUMAN_TURN
    time.sleep(0.4)
    panel.close()
    assert drawn()[n:] == ["ROBOT_MOVE", "SCANNING"]


class FakeEsp:
    """Local TCP server speaking the display protocol; can be killed and restarted."""
    def __init__(self, port=0):
        self.srv = socket.create_server(("127.0.0.1", port))
        self.port = self.srv.getsockname()[1]
        self.lines = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        try:
            conn, _ = self.srv.accept()
        except OSError:
            return
        with conn:
            buf = b""
            while True:
                data = conn.recv(256)
                if not data:
                    return
                buf += data
                while b"\n" in buf:
                    line, _, buf = buf.partition(b"\n")
                    self.lines.append(line.decode())
                    conn.sendall(b"OK\n")

    def stop(self):
        self.srv.close()


def test_link_reconnects_and_resends_current_screen(monkeypatch):
    monkeypatch.setattr("display.RETRY_S", 0.1)
    monkeypatch.setattr("display.HEARTBEAT_S", 0.1)
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    panel = Panel(ScreenLink("127.0.0.1", port, timeout=0.5))
    panel.start()                       # nothing listening yet: START fails, gets retried
    panel.post(upd("waiting_human", msg="Your turn"))
    time.sleep(0.2)
    esp = FakeEsp(port)                 # ESP32 comes up late
    time.sleep(0.4)
    panel.close()
    esp.stop()
    assert esp.lines and set(esp.lines) == {"SCREEN HUMAN_TURN|WHITE"}   # current screen, plus heartbeats


class StubEngine:
    async def play(self, board):
        return next(iter(board.legal_moves))


def test_every_real_game_update_plans_without_error():
    """Feed the planner the actual updates GameLoop emits for a few turns."""
    board = chess.Board()
    physical = {"board": board.copy()}

    def scan():
        from backend.inference import board_to_squares
        return {"squares": board_to_squares(physical["board"]), "confidence": [1.0] * 64}

    async def execute(actions):
        physical["board"] = loop.board.copy()
        return {"status": "ok"}

    loop = GameLoop(board, scan, StubEngine(), execute_fn=execute, verify_robot_moves=True)
    p = Planner()

    async def run():
        out = []
        async for u in loop.new_game():
            out += p.plan(u)
        for uci in ("e2e4", "d2d4"):
            physical["board"] = loop.board.copy()
            physical["board"].push_uci(uci)
            async for u in loop.play_human_turn():
                out += p.plan(u)
        return out

    seen = screens(asyncio.run(run()))
    assert seen[:2] == [Screen.SCANNING, Screen.HUMAN_TURN]
    assert seen.count(Screen.CAUTION) == 2 and seen.count(Screen.ROBOT_MOVE) == 2
    assert seen.count(Screen.HUMAN_MOVE) == 2


def test_button_line_reaches_callback_and_replies_still_match():
    """ESP32 sends BUTTON unprompted, between replies; send() must still get its own OK."""
    srv = socket.create_server(("127.0.0.1", 0))
    port = srv.getsockname()[1]

    def esp():
        conn, _ = srv.accept()
        with conn:
            buf = b""
            while b"\n" not in buf:
                buf += conn.recv(256)
            conn.sendall(b"OK\nBUTTON\n")          # reply, then a press
            buf = b""
            while b"\n" not in buf:
                buf += conn.recv(256)
            conn.sendall(b"BUTTON\nOK\n")          # a press arriving before the reply
            time.sleep(0.2)

    threading.Thread(target=esp, daemon=True).start()
    presses = []
    link = ScreenLink("127.0.0.1", port, timeout=1.0)
    link.on_button = lambda: presses.append(1)
    link.send("SCREEN START")
    link.send("SCREEN CAUTION")
    time.sleep(0.1)
    link.close()
    srv.close()
    assert len(presses) == 2


def test_button_means_the_hmi_main_action():
    from backend.app import button_action
    from backend.state import GameState
    assert button_action(GameState.WAITING_HUMAN) == {"type": "attempt_move"}
    assert button_action(GameState.RECOVERY) == {"type": "recovery_confirm"}
    assert button_action(GameState.IDLE) == {"type": "new_game"}
    for busy in (GameState.SCANNING, GameState.THINKING, GameState.EXECUTING,
                 GameState.PAUSE_FOR_PROMOTION, GameState.ERROR):
        assert button_action(busy) is None
