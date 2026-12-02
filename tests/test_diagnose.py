"""Plain-language explanations for scans that don't fit (backend/diagnose.py). Positions and
misreads are the ones from the rig's logs, 2026-12-02."""
import chess

from backend.diagnose import describe_mismatch, explain_no_match
from backend.inference import EMPTY, WHITE, board_to_squares


def _scan_after(board: chess.Board, uci: str, misreads: dict[str, str] | None = None) -> list[str]:
    """Occupancy the camera would report after `uci` (pushed on a copy), plus misreads."""
    b = board.copy()
    b.push(chess.Move.from_uci(uci))
    squares = board_to_squares(b)
    for name, label in (misreads or {}).items():
        squares[chess.parse_square(name)] = label
    return squares


def _explain(board, observed, conf=None):
    return explain_no_match(board_to_squares(board), observed, board, conf)


def test_impossible_piece_move_names_the_piece_and_its_real_options():
    board = chess.Board("rnb1kbnr/1p1ppppp/pqp5/8/3PP3/2N5/PPP2PPP/R1BQKBNR w KQkq - 0 1")
    observed = board_to_squares(board)
    observed[chess.C3], observed[chess.A5] = EMPTY, WHITE
    msg, squares = _explain(board, observed)
    assert "knight can't move c3-a5" in msg and "a4" in msg and "b5" in msg
    assert "back on c3" in msg and set(squares) == {"c3", "a5"}


def test_king_into_check_names_the_attacker_and_lists_other_misreads():
    board = chess.Board("rnbqk1nr/ppp1pp1p/6pb/3p4/3P3P/8/PPP1PPP1/RN1QKBNR w KQkq - 0 1")
    observed = board_to_squares(board)
    observed[chess.E1], observed[chess.D2], observed[chess.D5] = EMPTY, WHITE, EMPTY
    msg, _ = _explain(board, observed, [1.0] * 35 + [0.86] + [1.0] * 28)
    assert "king can't go to d2" in msg and "bishop on h6" in msg
    assert "d5 should be a black piece, camera sees empty" in msg
    assert "unsure about: d5 0.86" in msg


def test_pinned_piece():
    board = chess.Board("4k3/4r3/8/8/8/8/4N3/4K3 w - - 0 1")
    msg, _ = _explain(board, _scan_after_illegal(board, "e2", "c3"))
    assert "pinned" in msg and "rook on e7" in msg


def _scan_after_illegal(board, frm, to):
    observed = board_to_squares(board)
    observed[chess.parse_square(frm)], observed[chess.parse_square(to)] = EMPTY, WHITE
    return observed


def test_vacated_square_still_reading_occupied_lists_both_candidates():
    """Rig: Qd2 or Nd2 played, the piece's old square kept reading white (parallax)."""
    board = chess.Board("rnbqk1nr/pppppp1p/6pb/8/3P4/8/PPP1PPPP/RN1QKBNR w KQkq - 0 1")
    observed = board_to_squares(board)
    observed[chess.D2] = WHITE
    msg, squares = _explain(board, observed)
    assert msg.startswith("Can't tell which move you made")
    assert "Camera sees: d2 now a white piece" in msg
    assert "queen d1-d2 (if so, d1 would be empty but the camera sees a white piece)" in msg
    assert "knight b1-d2" in msg and {"b1", "d1", "d2"} <= set(squares)


def test_legal_move_plus_one_misread_says_which_square_to_fix():
    board = chess.Board("rnbqk1nr/ppp1pp1p/6pb/3p4/3P3P/8/PPP1PPP1/RN1QKBNR w KQkq - 0 1")
    msg, squares = _explain(board, _scan_after(board, "e2e4", {"d5": EMPTY}))
    assert msg.startswith("Looks like pawn e2-e4 (if so, d5 would be a black piece but the camera sees empty)")
    assert "check d5" in msg and "d5" in squares


def test_single_square_vanishing():
    board = chess.Board()
    observed = board_to_squares(board)
    observed[chess.C7] = EMPTY
    msg, _ = _explain(board, observed)
    assert msg.startswith("c7 should have a black pawn, but the camera sees the square empty")


def test_many_squares_blames_something_over_the_board():
    board = chess.Board()
    observed = [EMPTY] * 16 + board_to_squares(board)[16:]
    msg, _ = _explain(board, observed)
    assert "16 squares changed at once" in msg and "and 10 more" in msg and "hand" in msg


def test_ambiguous_lists_the_candidates():
    board = chess.Board()
    msg, _ = explain_no_match(board_to_squares(board), board_to_squares(board), board, None,
                              [chess.Move.from_uci("g1f3"), chess.Move.from_uci("g1h3")])
    assert "knight g1-f3 or knight g1-h3" in msg


def test_describe_mismatch_square_by_square():
    board = chess.Board()
    observed = board_to_squares(board)
    observed[chess.E2], observed[chess.E4] = EMPTY, WHITE
    conf = [1.0] * 64
    conf[chess.E4] = 0.6
    msg, squares = describe_mismatch(board, observed, conf)
    assert msg == ("e2 should be a white pawn, camera sees empty; "
                   "e4 should be empty, camera sees a white piece (0.60)")
    assert squares == ["e2", "e4"]
