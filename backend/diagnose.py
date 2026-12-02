"""Plain-language explanations for scans that don't fit the stored position.

Read-only over the stored board and the scan's 64 labels/confidences (CLAUDE.md §3.1/§3.3):
nothing here changes state or looks inside vision. Two questions get answered:

  explain_no_match()  the human's move scan matched no legal move. Was it an illegal move
                      (and why: wrong piece pattern, king left in check, ...) or a misread
                      (which squares, and what the camera thinks is there)?
  describe_mismatch() a scan that should equal a known position (setup, restore, robot move)
                      doesn't. Square by square: what should be there, what the camera sees.

Each returns (message, problem squares). The squares go to the HMI to highlight.
"""
import chess

from backend.inference import EMPTY, board_to_squares

#: Squares the camera read below this are called out as "unsure". Same number the retry
#: rule uses (backend/state.py CONFIDENCE_THRESHOLD), kept separate to avoid an import cycle.
UNSURE = 0.90
#: A legal move this many squares away from the scan is offered as "did you mean".
NEAR_MISS = 2


def _piece(board: chess.Board, sq: int) -> str:
    """'a white knight' / 'empty'."""
    p = board.piece_at(sq)
    return f"a {'white' if p.color else 'black'} {chess.piece_name(p.piece_type)}" if p else "empty"


def _seen(label: str) -> str:
    return "empty" if label == EMPTY else f"a {label} piece"


def _move_text(board: chess.Board, move: chess.Move) -> str:
    """'knight b1-d2', 'pawn e5xd6 (en passant)', 'castle kingside'."""
    if board.is_castling(move):
        return "castle " + ("kingside" if board.is_kingside_castling(move) else "queenside")
    name = chess.piece_name(board.piece_type_at(move.from_square))
    sep = "x" if board.is_capture(move) else "-"
    text = f"{name} {chess.square_name(move.from_square)}{sep}{chess.square_name(move.to_square)}"
    if board.is_en_passant(move):
        text += " (en passant)"
    if move.promotion:
        text += f" promoting to {chess.piece_name(move.promotion)}"
    return text


def _attackers_text(board: chess.Board, color: chess.Color, sq: int) -> str:
    """'the bishop on b4' / 'the bishop on b4 and the queen on h4'."""
    names = [f"the {chess.piece_name(board.piece_type_at(a))} on {chess.square_name(a)}"
             for a in board.attackers(color, sq)]
    return " and ".join(names) or "an enemy piece"


def _unsure(confidence: list[float] | None, squares) -> str:
    if not confidence:
        return ""
    low = [f"{chess.square_name(s)} {confidence[s]:.2f}" for s in squares if confidence[s] < UNSURE]
    return f" Camera was unsure about: {', '.join(low)}." if low else ""


def _why_illegal(board: chess.Board, move: chess.Move) -> str:
    """Reason a from->to the camera saw isn't a legal move. `move` is not in legal_moves."""
    us = board.turn
    piece = board.piece_at(move.from_square)
    name = chess.piece_name(piece.piece_type)
    frm, to = chess.square_name(move.from_square), chess.square_name(move.to_square)
    king = board.king(us)

    if move in board.pseudo_legal_moves or (
            move.promotion is None and chess.Move(move.from_square, move.to_square, chess.QUEEN)
            in board.pseudo_legal_moves):
        # The piece can move like that; it's illegal only because of the king.
        if board.is_check():
            return (f"the {name} can go {frm}-{to}, but you are in check from "
                    f"{_attackers_text(board, not us, king)} and that move doesn't get you out of it")
        after = board.copy(stack=False)
        after.push(move if move in board.pseudo_legal_moves else
                   chess.Move(move.from_square, move.to_square, chess.QUEEN))
        k = after.king(us)
        if piece.piece_type == chess.KING:
            return f"the king can't go to {to}: it would be in check from {_attackers_text(after, not us, k)}"
        return (f"the {name} on {frm} is pinned: moving it would put your king in check from "
                f"{_attackers_text(after, not us, k)}")

    if piece.piece_type == chess.KING and abs(chess.square_file(move.to_square)
                                              - chess.square_file(move.from_square)) == 2:
        side = "kingside" if move.to_square > move.from_square else "queenside"
        if not board.has_castling_rights(us):
            return f"can't castle {side}: the king or that rook has already moved"
        if board.is_check():
            return f"can't castle out of check (check from {_attackers_text(board, not us, king)})"
        return f"can't castle {side} right now: a square in between is occupied or attacked"

    dest = sorted({chess.square_name(m.to_square) for m in board.legal_moves
                   if m.from_square == move.from_square})
    reach = f"it can go to {', '.join(dest)}" if dest else "it has no legal moves"
    target = board.piece_at(move.to_square)
    if target is not None and target.color == us:
        return f"{to} already has your own {chess.piece_name(target.piece_type)} on it ({name} on {frm}: {reach})"
    return f"a {name} can't move {frm}-{to} ({reach})"


def explain_no_match(prev: list[str], observed: list[str], board: chess.Board,
                     confidence: list[float] | None = None,
                     matches: list[chess.Move] | None = None) -> tuple[str, list[str]]:
    """Why the human-move scan matched no legal move (or, with `matches`, more than one).
    `prev` is the stored position's occupancy, `board` the stored position (not modified)."""
    us = board.turn
    us_label = "white" if us == chess.WHITE else "black"
    them_label = "black" if us == chess.WHITE else "white"
    changed = [s for s in chess.SQUARES if prev[s] != observed[s]]
    names = [chess.square_name(s) for s in changed]

    if matches:  # genuine ambiguity: several different legal moves fit the scan
        opts = " or ".join(_move_text(board, m) for m in matches)
        return f"The camera's view fits more than one move ({opts}). Which one did you play?", names

    # Squares where the opponent's pieces changed: the human never legitimately vacates or
    # recolours one except by capturing (their piece then reads as ours) or en passant.
    their_vacated = [s for s in changed if prev[s] == them_label and observed[s] == EMPTY]
    their_appeared = [s for s in changed if observed[s] == them_label]
    vacated = [s for s in changed if prev[s] == us_label and observed[s] != us_label]
    arrived = [s for s in changed if observed[s] == us_label]

    # The closest legal moves: the scan is "this move, plus a few misread squares".
    scored = []
    for m in board.legal_moves:
        board.push(m)
        predicted = board_to_squares(board)
        board.pop()
        diff = [s for s in chess.SQUARES if predicted[s] != observed[s]]
        scored.append((len(diff), m, diff, predicted))
    scored.sort(key=lambda t: t[0])
    best = scored[0][0] if scored else 99
    near = [t for t in scored if t[0] == best and best <= NEAR_MISS]
    unsure = _unsure(confidence, changed)

    def misread(sq: int, should: str) -> str:
        return f"{chess.square_name(sq)} should be {should}, camera sees {_seen(observed[sq])}"

    def should_be(label: str) -> str:
        return "empty" if label == EMPTY else f"a {label} piece"

    # 1. A clean single from->to by our colour that isn't legal: say why. Other changed
    #    squares (an opponent piece reading empty, say) are listed as probable misreads.
    if len(vacated) == 1 and len(arrived) == 1 and not their_appeared:
        frm, to = vacated[0], arrived[0]
        move = chess.Move(frm, to)
        if board.piece_type_at(frm) == chess.PAWN and chess.square_rank(to) in (0, 7):
            move = chess.Move(frm, to, chess.QUEEN)
        if move not in board.legal_moves and board.piece_at(frm) is not None:
            extra = [s for s in changed if s not in (frm, to)]
            also = (" Also check " + "; ".join(misread(s, should_be(prev[s])) for s in extra) + "."
                    if extra else "")
            return (f"Illegal move: {_why_illegal(board, move)}. Put the "
                    f"{chess.piece_name(board.piece_type_at(frm))} back on {chess.square_name(frm)}."
                    f"{also}{unsure}"), names

    parts = [f"{chess.square_name(s)} was {_piece(board, s)}, camera sees {_seen(observed[s])}"
             for s in changed]
    if len(parts) > 6:
        parts = parts[:6] + [f"and {len(parts) - 6} more"]

    # 2. Far too much changed for any move: something over the board, or the light changed.
    if len(changed) > 4 and not near:
        return (f"{len(changed)} squares changed at once — {'; '.join(parts)}. Usually a hand, "
                f"shadow or lighting change over the board, not a move.{unsure}"), names

    # 3. Their pieces touched in a way no move of ours explains.
    if their_appeared and not near:
        sq = ", ".join(chess.square_name(s) for s in their_appeared)
        return (f"The camera sees a {them_label} piece on {sq} where there wasn't one. You play "
                f"{us_label}; only the robot moves {them_label} pieces.{unsure}"), names

    # 4. One legal move away, give or take a misread square or two.
    if near:
        def line(m, diff, predicted):
            # Hypothetical: what the board would look like after m, vs what the camera sees.
            wrong = "; ".join(f"{chess.square_name(s)} would be {should_be(predicted[s])}"
                              f" but the camera sees {_seen(observed[s])}" for s in diff)
            return _move_text(board, m) + (f" (if so, {wrong})" if wrong else "")
        if len(near) == 1 and not near[0][2]:
            return (f"The board now reads as {_move_text(board, near[0][1])}, which is legal — "
                    f"the earlier read was off. Confirm again.{unsure}"), names
        if len(near) == 1:
            _, m, diff, predicted = near[0]
            fix = ", ".join(chess.square_name(s) for s in diff)
            names = sorted(set(names) | {chess.square_name(s) for s in diff})
            return (f"Looks like {line(m, diff, predicted)}. If that's your move, check {fix} "
                    f"(piece centred, nothing leaning over it) and confirm.{unsure}"), names
        options = " or ".join(line(m, d, pr) for _, m, d, pr in near[:3])
        squares = sorted({chess.square_name(s) for t in near[:3] for s in t[2]} | set(names))
        seen = "; ".join(f"{chess.square_name(s)} {('now empty' if observed[s] == EMPTY else 'now ' + _seen(observed[s]))}"
                         for s in changed)
        return (f"Can't tell which move you made. Camera sees: {seen}. Closest legal moves: "
                f"{options}.{unsure}"), squares

    # 5. Nothing close: describe the raw change.
    if not changed:
        return "No change seen on the board.", []
    if len(changed) == 1:
        sq = changed[0]
        name = chess.square_name(sq)
        if observed[sq] == EMPTY:
            return (f"{name} should have {_piece(board, sq)}, but the camera sees the square empty. "
                    f"If the piece is there, the camera is missing it: centre it on {name} and "
                    f"confirm.{unsure}"), names
        return (f"{name} should be {_piece(board, sq)}, but the camera sees {_seen(observed[sq])} there. "
                f"If that's wrong, something (a shadow, a piece leaning over it) is fooling the "
                f"camera.{unsure}"), names
    return f"Not a legal move: {'; '.join(parts)}.{unsure}", names


def describe_mismatch(board: chess.Board, observed: list[str],
                      confidence: list[float] | None = None) -> tuple[str, list[str]]:
    """Square-by-square difference between the stored position and a scan of it."""
    expected = board_to_squares(board)
    wrong = [s for s in chess.SQUARES if expected[s] != observed[s]]
    if not wrong:
        return "", []
    parts = []
    for s in wrong:
        want = _piece(board, s)
        conf = f" ({confidence[s]:.2f})" if confidence and confidence[s] < UNSURE else ""
        parts.append(f"{chess.square_name(s)} should be {want}, camera sees {_seen(observed[s])}{conf}")
    if len(wrong) > 6:
        parts = parts[:6] + [f"and {len(wrong) - 6} more"]
    return "; ".join(parts), [chess.square_name(s) for s in wrong]
