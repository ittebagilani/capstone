"""Reference-diff classifier on synthetic warped boards: uneven lighting (like the real rig,
dimmer toward the h-file) plus an exposure change between the reference and the live frame."""
import chess
import cv2
import numpy as np

from vision.classifier import BLACK, EMPTY, WHITE, classify, vote
from vision.homography import WARP_SIZE
from vision.squares import CELL

LIGHT, DARK = (200, 215, 210), (110, 160, 115)  # BGR: cream and green, as printed
WHITE_PIECE, BLACK_PIECE = (235, 238, 240), (35, 35, 40)


def _lighting() -> np.ndarray:
    """Falls from 1.0 at the a-file to 0.6 at the h-file."""
    return np.tile(np.linspace(1.0, 0.6, WARP_SIZE, dtype=np.float32), (WARP_SIZE, 1))[..., None]


def _render(pieces: dict[str, tuple[int, int, int]]) -> np.ndarray:
    img = np.zeros((WARP_SIZE, WARP_SIZE, 3), dtype=np.float32)
    for i in range(64):
        f, r = i % 8, i // 8
        y0, x0 = (7 - r) * CELL, f * CELL
        img[y0:y0 + CELL, x0:x0 + CELL] = DARK if (f + r) % 2 == 0 else LIGHT
    for name, colour in pieces.items():
        sq = chess.parse_square(name)
        centre = (chess.square_file(sq) * CELL + CELL // 2, (7 - chess.square_rank(sq)) * CELL + CELL // 2)
        cv2.circle(img, centre, int(CELL * 0.35), colour, -1)
    return img * _lighting()


def test_empty_board_is_all_empty_and_confident():
    ref = _render({}).astype(np.uint8)
    squares, confidence = classify(ref, ref)
    assert squares == [EMPTY] * 64
    assert min(confidence) == 1.0


def test_pieces_on_both_square_colours_under_uneven_light():
    # White and black on light and dark squares, at the bright a-file and the dim h-file.
    pieces = {"a1": WHITE_PIECE, "b1": WHITE_PIECE, "g1": WHITE_PIECE, "h1": WHITE_PIECE,
              "a8": BLACK_PIECE, "b8": BLACK_PIECE, "g8": BLACK_PIECE, "h8": BLACK_PIECE}
    ref = _render({}).astype(np.uint8)
    live = np.clip(_render(pieces) * 1.15, 0, 255).astype(np.uint8)  # auto-exposure drifted

    squares, _ = classify(live, ref)
    expected = [EMPTY] * 64
    for name, colour in pieces.items():
        expected[chess.parse_square(name)] = WHITE if colour == WHITE_PIECE else BLACK
    assert squares == expected


def test_vote_majority_and_disagreement_lowers_confidence():
    a = ([WHITE] + [EMPTY] * 63, [0.9] + [1.0] * 63)
    b = ([EMPTY] * 64, [0.8] + [1.0] * 63)
    squares, confidence = vote([a, a, b])
    assert squares[0] == WHITE
    assert confidence[0] == (0.9 + 0.9) / 3
    assert confidence[1:] == [1.0] * 63


def test_shadow_on_empty_light_square_is_empty_not_white():
    """Rig, 2026-11-30: a tall piece's shadow darkened the empty light square d7 by ~15%, and
    the classifier called it a white piece, leaving the game stuck in RECOVERY. A white piece
    brightens part of its square; a shadow only darkens it."""
    ref = _render({})
    live = _render({"e4": WHITE_PIECE, "c5": BLACK_PIECE})
    sq = chess.D7                                          # empty light square (d7)
    y0, x0 = (7 - chess.square_rank(sq)) * CELL, chess.square_file(sq) * CELL
    live[y0:y0 + CELL, x0:x0 + CELL] *= 0.82               # shadow over the whole square
    squares, _ = classify(live.round().astype(np.uint8), ref.round().astype(np.uint8))
    assert squares[sq] == EMPTY
    assert squares[chess.E4] == WHITE and squares[chess.C5] == BLACK


def test_parallax_offsets_find_a_piece_leaning_out_of_its_square():
    """Rig, 2026-12-02: with the camera over ~c7, tall back-rank pieces image half a square
    toward rank 1 — out of the centre crop. Drawn here as a crown displaced 55 px downward
    from d2 (toward d1): centre-sampling misses d2 and calls the empty d1 white; sampling
    with the crop shifted the way geometry.lean_offsets shifts it reads d2 correctly."""
    from vision.geometry import CameraPose, lean_offsets

    ref = _render({})
    live = _render({})
    sq = chess.D2
    cx, cy = chess.square_file(sq) * CELL + CELL // 2, (7 - chess.square_rank(sq)) * CELL + CELL // 2
    cv2.circle(live, (cx, cy + 55), int(CELL * 0.35), WHITE_PIECE, -1)  # crown leaning toward d1
    live, ref = live.round().astype(np.uint8), ref.round().astype(np.uint8)

    plain, _ = classify(live, ref)
    pose = CameraPose(nadir_mm=(2.5 * 35, 6.5 * 35), height_mm=650)  # camera over c7
    offsets = lean_offsets(pose, lift_mm=50)
    assert 35 < offsets[sq][1] < 50  # d2's crop moves down the image, toward rank 1
    shifted, _ = classify(live, ref, offsets)
    assert shifted[sq] == WHITE and shifted[chess.D1] == EMPTY
    assert plain[sq] != WHITE or plain[chess.D1] != EMPTY  # what went wrong before


def test_black_pawn_with_pale_shadow_and_bright_nut_on_light_square_is_black():
    """Rig, 2026-12-02 evening: a black pawn on light d5 read empty. Its pale shadow and steel
    nut filled most of the changed pixels, the median sat on the old cut, it went down the
    white branch and the shadow rule called it empty. Its darkest pixels are still black."""
    ref = _render({})
    live = _render({})
    sq = chess.D5
    cx, cy = chess.square_file(sq) * CELL + CELL // 2, (7 - chess.square_rank(sq)) * CELL + CELL // 2
    shadow = np.zeros(live.shape[:2], np.uint8)
    cv2.circle(shadow, (cx, cy), int(CELL * 0.48), 1, -1)
    live[shadow == 1] *= 0.70                                        # pale shadow, most of the square
    cv2.circle(live, (cx, cy), int(CELL * 0.22), BLACK_PIECE, -1)    # small dark body
    cv2.circle(live, (cx, cy), int(CELL * 0.08), (230, 230, 235), -1)  # bright nut on top
    squares, _ = classify(live.round().astype(np.uint8), ref.round().astype(np.uint8))
    assert squares[sq] == BLACK


def test_scattered_grain_speckle_on_empty_dark_square_is_empty():
    """Rig, 2026-12-02 evening: wood grain on dark f2 flickered past PIXEL_DIFF in scattered
    dots over ~28% of the square and it read as a white piece. A piece is one solid blob."""
    ref = _render({})
    live = _render({"e4": WHITE_PIECE, "c5": BLACK_PIECE})
    sq = chess.F2
    y0, x0 = (7 - chess.square_rank(sq)) * CELL, chess.square_file(sq) * CELL
    rng = np.random.default_rng(0)
    dots = rng.random((CELL, CELL)) < 0.35                       # isolated single-pixel specks
    patch = live[y0:y0 + CELL, x0:x0 + CELL]
    patch[dots] = np.clip(patch[dots] + 60, 0, 255)              # bright grain glints
    squares, _ = classify(live.round().astype(np.uint8), ref.round().astype(np.uint8))
    assert squares[sq] == EMPTY
    assert squares[chess.E4] == WHITE and squares[chess.C5] == BLACK
