"""GameLoop scenario tests: castling, promotion, checkmate (Itteba Phase 1, Aug 22-24
acceptance: "full game vs Stockfish ... including a castle and a promotion, ending in
checkmate"). Each scenario is exercised from a constructed position rather than as one
hand-scripted 40-move game — naturally reaching all three in one line isn't practical to
hand-verify, and the state machine's behavior doesn't depend on how the position arose.

Uses a deterministic stub in place of Stockfish so these stay fast and don't depend on the
Stockfish binary being on PATH; backend/engine.py itself is exercised in test_engine.py.
"""
import json

import chess
import pytest

from backend.fake_vision import FakeVision
from backend.state import GameLoop, GameState


class FirstLegalMoveEngine:
    """Deterministic engine stand-in: always plays the first legal move."""

    async def play(self, board: chess.Board, think_time: float = 0.0) -> chess.Move:
        return next(iter(board.legal_moves))


async def drain(agen):
    return [update async for update in agen]


def vision_after(board: chess.Board, uci: str) -> FakeVision:
    """FakeVision reporting `board` with `uci` already played, without mutating `board`."""
    after = board.copy()
    after.push(chess.Move.from_uci(uci))
    return FakeVision(after)


@pytest.mark.asyncio
async def test_human_castles():
    board = chess.Board("rnbqk2r/pppp1ppp/5n2/2b1p3/2B1P3/5N2/PPPP1PPP/RNBQK2R w KQkq - 4 4")
    vision = vision_after(board, "e1g1")
    loop = GameLoop(board, vision.scan, FirstLegalMoveEngine())

    updates = await drain(loop.play_human_turn())

    assert board.piece_at(chess.G1).piece_type == chess.KING
    assert board.piece_at(chess.F1).piece_type == chess.ROOK
    assert [u["game_state"] for u in updates][:2] == [
        GameState.SCANNING.value,
        GameState.THINKING.value,
    ]


@pytest.mark.asyncio
async def test_human_promotes_and_resolves_choice():
    board = chess.Board("8/4P1k1/8/8/8/8/6K1/8 w - - 0 1")
    vision = vision_after(board, "e7e8q")
    loop = GameLoop(board, vision.scan, FirstLegalMoveEngine())

    updates = await drain(loop.play_human_turn())
    assert updates[-1]["game_state"] == GameState.PAUSE_FOR_PROMOTION.value
    assert board.piece_at(chess.E7).piece_type == chess.PAWN  # not yet applied

    updates = await drain(loop.resolve_promotion("q"))
    assert board.piece_at(chess.E8).piece_type == chess.QUEEN
    assert updates[0]["game_state"] == GameState.THINKING.value


@pytest.mark.asyncio
async def test_checkmate_ends_the_game_without_calling_engine():
    # One ply before fool's mate: black to move, Qd8-h4 is checkmate.
    board = chess.Board("rnbqkbnr/pppp1ppp/8/4p3/6P1/5P2/PPPPP2P/RNBQKBNR b KQkq g3 0 2")
    vision = vision_after(board, "d8h4")

    class EngineShouldNotBeCalled:
        async def play(self, *_args, **_kwargs):
            raise AssertionError("engine.play() must not be called after checkmate")

    loop = GameLoop(board, vision.scan, EngineShouldNotBeCalled())
    updates = await drain(loop.play_human_turn())

    assert board.is_checkmate()
    assert updates[-1]["game_state"] == GameState.IDLE.value
    assert "CHECKMATE" in updates[-1]["message"]


@pytest.mark.asyncio
async def test_gantry_failure_routes_to_recovery():
    """A move the gantry couldn't finish leaves the physical board out of sync with the
    stored position, so it takes the same RECOVERY path as an unreadable scan."""
    board = chess.Board()
    vision = vision_after(board, "e2e4")

    async def failing_execute(actions):
        return {"type": "move_complete", "move_id": "m1", "status": "error", "error": "pickup_failed"}

    loop = GameLoop(board, vision.scan, FirstLegalMoveEngine(), execute_fn=failing_execute)
    updates = await drain(loop.play_human_turn())

    assert [u["game_state"] for u in updates][-2:] == [
        GameState.ERROR.value,
        GameState.RECOVERY.value,
    ]
    assert "pickup_failed" in updates[-2]["message"]


@pytest.mark.asyncio
async def test_every_engine_move_of_a_game_compiles_to_gcode():
    """The decomposition and the compiler are the two halves of one contract; run them
    together over a whole game so a mismatch can't hide in a rare move type."""
    from motion.executor import SimulatedExecutor

    board = chess.Board()
    motion = SimulatedExecutor()
    loop = GameLoop(board, FakeVision(board).scan, FirstLegalMoveEngine(), execute_fn=motion.execute)

    for _ in range(40):
        if board.is_game_over():
            break
        human = next(iter(board.legal_moves))
        if human.promotion:  # promotion is a human action, not a gantry action
            break
        loop.scan_fn = vision_after(board, human.uci()).scan
        updates = await drain(loop.play_human_turn())
        assert updates[-1]["game_state"] != GameState.RECOVERY.value

    assert motion.programs
    for program in motion.programs:
        assert program.gcode[:2] == ("G21", "G90")
        assert program.checksum


@pytest.mark.asyncio
async def test_robot_move_that_didnt_land_routes_to_recovery(tmp_path):
    """The gantry acked, but the camera still sees the pre-move board: a dropped piece must
    stop the game now, not surface next turn as an "illegal" human move."""
    board = chess.Board()
    physical = vision_after(board, "e2e4")  # never updated with the robot's reply
    log = tmp_path / "scans.jsonl"
    loop = GameLoop(board, physical.scan, FirstLegalMoveEngine(),
                    verify_robot_moves=True, scan_log=log)

    updates = await drain(loop.play_human_turn())

    assert [u["game_state"] for u in updates][-2:] == [GameState.ERROR.value, GameState.RECOVERY.value]
    assert "didn't land" in updates[-2]["message"]

    # Human fixes the board to the displayed position and confirms.
    physical.set_board(board.copy())
    updates = await drain(loop.retry_scan())
    assert updates[-1]["game_state"] == GameState.WAITING_HUMAN.value

    purposes = [json.loads(line).get("purpose") for line in log.read_text().splitlines()]
    assert {"human_move", "verify_robot"} <= set(purposes)


@pytest.mark.asyncio
async def test_new_game_waits_for_correct_setup():
    board = chess.Board()
    physical = FakeVision(chess.Board("8/8/8/8/8/8/8/4K2k w - - 0 1"))  # pieces not set up
    loop = GameLoop(board, physical.scan, FirstLegalMoveEngine())

    updates = await drain(loop.new_game(chess.WHITE))
    assert updates[-1]["game_state"] == GameState.RECOVERY.value

    physical.set_board(chess.Board())
    updates = await drain(loop.retry_scan())
    assert updates[-1]["game_state"] == GameState.WAITING_HUMAN.value


@pytest.mark.asyncio
async def test_confirm_after_recovery_tolerates_flicker(monkeypatch):
    """Rig, 2026-11-30: pieces restored correctly, but b3/f3 flickered as white on some scans,
    so every confirm went straight back to RECOVERY. The restore check must re-scan and
    accept the first scan that matches the stored position exactly."""
    from backend.inference import board_to_squares

    monkeypatch.setattr("backend.state.MATCH_WINDOW_S", 2.0)
    board = chess.Board()
    good = board_to_squares(board)
    flicker = list(good)
    flicker[chess.F3] = "white"                                  # an empty light square misread
    frames = iter([flicker, flicker, good])
    scans = lambda: {"squares": next(frames, good), "confidence": [0.7] * 64, "scan_id": "x"}
    loop = GameLoop(board, scans, FirstLegalMoveEngine())
    loop.state = GameState.RECOVERY
    updates = await drain(loop.retry_scan())
    assert loop.state == GameState.WAITING_HUMAN
    assert updates[-1]["message"] == "Your turn"


@pytest.mark.asyncio
async def test_restore_check_never_accepts_a_wrong_board():
    from backend.inference import board_to_squares

    board = chess.Board()
    wrong = board_to_squares(board)
    wrong[chess.F3] = "white"
    loop = GameLoop(board, lambda: {"squares": wrong, "confidence": [1.0] * 64, "scan_id": "x"}, FirstLegalMoveEngine())
    loop.state = GameState.RECOVERY
    await drain(loop.retry_scan())
    assert loop.state in (GameState.RECOVERY, GameState.ERROR)


@pytest.mark.asyncio
async def test_robot_move_by_hand_asks_then_confirm_checks_the_board(monkeypatch):
    """No actuator yet (CXRA_ACTUATOR=sim): the gantry runs the move, the human makes it."""
    monkeypatch.setattr("backend.state.MATCH_WINDOW_S", 0.2)
    board = chess.Board()
    physical = vision_after(board, "e2e4")
    loop = GameLoop(board, physical.scan, FirstLegalMoveEngine(),
                    verify_robot_moves=True, robot_moves_by_hand=True)

    updates = await drain(loop.play_human_turn())
    last = updates[-1]
    assert last["game_state"] == GameState.RECOVERY.value
    assert "by hand" in last["message"] and "didn't land" not in " ".join(u["message"] for u in updates)
    assert GameState.ERROR.value not in [u["game_state"] for u in updates]

    # Confirm before moving the piece: still the robot's move to make.
    updates = await drain(loop.retry_scan())
    assert updates[-1]["game_state"] == GameState.RECOVERY.value   # not accepted

    physical.set_board(board.copy())          # human makes the robot's move
    updates = await drain(loop.retry_scan())
    assert updates[-1]["game_state"] == GameState.WAITING_HUMAN.value


@pytest.mark.asyncio
async def test_hand_instructions_name_captures():
    board = chess.Board("rnbqkbnr/ppp1pppp/8/3p4/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2")
    loop = GameLoop(board, lambda: None, FirstLegalMoveEngine())
    text = loop._describe_for_hand(chess.Move.from_uci("e4d5"))
    assert text == "take the pawn on d5 off, then move the pawn e4 to d5"
    castle = chess.Board("r3k2r/8/8/8/8/8/8/R3K2R b KQkq - 0 1")
    loop = GameLoop(castle, lambda: None, FirstLegalMoveEngine())
    assert loop._describe_for_hand(chess.Move.from_uci("e8g8")) == "castle: king e8 to g8, rook h8 to f8"


@pytest.mark.asyncio
async def test_robot_mate_by_hand_ends_the_game_after_confirm():
    # Fool's mate: white plays g2g4, the "engine" (black) mates with d8h4.
    class Mate:
        async def play(self, board, think_time=0.0):
            return chess.Move.from_uci("d8h4")

    board = chess.Board("rnbqkbnr/pppp1ppp/8/4p3/5P2/8/PPPPP1PP/RNBQKBNR w KQkq - 0 2")
    physical = vision_after(board, "g2g4")
    loop = GameLoop(board, physical.scan, Mate(), verify_robot_moves=True, robot_moves_by_hand=True)
    updates = await drain(loop.play_human_turn())
    assert updates[-1]["game_state"] == GameState.RECOVERY.value
    physical.set_board(board.copy())
    updates = await drain(loop.retry_scan())
    assert updates[-1]["game_state"] == GameState.IDLE.value and "Game over" in updates[-1]["message"]


@pytest.mark.asyncio
async def test_illegal_move_recovery_says_exactly_what_is_wrong():
    """The HMI shows the RECOVERY message (it replaces ERROR in the same tick), so the
    explanation and the squares to outline must be on it, not only on ERROR."""
    board = chess.Board()
    seen = board.copy()
    seen.remove_piece_at(chess.G1)
    seen.set_piece_at(chess.G3, chess.Piece(chess.KNIGHT, chess.WHITE))  # not a knight move
    loop = GameLoop(board, FakeVision(seen).scan, FirstLegalMoveEngine())

    updates = await drain(loop.play_human_turn())
    recovery = updates[-1]
    assert recovery["game_state"] == GameState.RECOVERY.value
    assert "knight can't move g1-g3" in recovery["message"] and "f3, h3" in recovery["message"]
    assert recovery["problem_squares"] == ["g1", "g3"]


@pytest.mark.asyncio
async def test_motion_fault_detail_reaches_the_hmi():
    board = chess.Board()
    vision = vision_after(board, "e2e4")

    async def failing_execute(actions):
        return {"type": "move_complete", "move_id": "m1", "status": "error", "error": "pickup_failed",
                "detail": "MAG_ON faulted: pickup_failed (step 4/9: actuator MAG_ON, grip e7)"}

    loop = GameLoop(board, vision.scan, FirstLegalMoveEngine(), execute_fn=failing_execute)
    updates = await drain(loop.play_human_turn())
    assert "grip e7" in updates[-2]["message"] and "grip e7" in updates[-1]["message"]
    assert updates[-1]["problem_squares"]  # the squares the failed move touched
