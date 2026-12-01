"""Marker-free calibration: homography from the board's own 7x7 inner corners."""
import cv2
import numpy as np
import pytest

from vision.homography import WARP_SIZE, homography_from_board, warp

SQ = WARP_SIZE // 8
LIGHT, DARK = (200, 215, 225), (60, 100, 150)


def top_down_board() -> np.ndarray:
    """Canonical 800x800 board: a1 bottom-left and dark, as INTERFACES.md §1 has it."""
    img = np.zeros((WARP_SIZE, WARP_SIZE, 3), np.uint8)
    for rank in range(8):
        for file in range(8):
            y0 = WARP_SIZE - (rank + 1) * SQ
            img[y0:y0 + SQ, file * SQ:(file + 1) * SQ] = DARK if (file + rank) % 2 == 0 else LIGHT
    return img


def camera_view(rot90_cw: int, tilt: float = 0.06):
    """Project the board into a 1296x972 'camera' frame, with perspective, rotated so White
    ends up on a given edge. Returns (frame, white_edge)."""
    board = np.full((WARP_SIZE + 200, WARP_SIZE + 200, 3), 230, np.uint8)  # margin around the board
    board[100:-100, 100:-100] = top_down_board()
    edge = ["bottom", "left", "top", "right"][rot90_cw % 4]
    for _ in range(rot90_cw % 4):
        board = cv2.rotate(board, cv2.ROTATE_90_CLOCKWISE)
    n = board.shape[0]
    src = np.float32([[0, 0], [n, 0], [n, n], [0, n]])
    dst = np.float32([[250 + 40, 30], [1050 - 40 * tilt * 10, 50], [1080, 940], [220, 930]])
    frame = cv2.warpPerspective(board, cv2.getPerspectiveTransform(src, dst), (1296, 972), borderValue=(90, 90, 90))
    return frame, edge


@pytest.mark.parametrize("rot", [0, 1, 2, 3])
def test_recovers_board_from_any_side(rot):
    frame, edge = camera_view(rot)
    hom, msg = homography_from_board(frame, edge)
    assert hom is not None, msg
    out = warp(frame, hom).astype(int)
    ref = top_down_board().astype(int)
    m = SQ // 4  # compare square centres, away from edge blur
    for rank in range(8):
        for file in range(8):
            y0 = WARP_SIZE - (rank + 1) * SQ
            got = out[y0 + m:y0 + SQ - m, file * SQ + m:(file + 1) * SQ - m].mean(axis=(0, 1))
            want = ref[y0 + m:y0 + SQ - m, file * SQ + m:(file + 1) * SQ - m].mean(axis=(0, 1))
            assert np.abs(got - want).max() < 25, f"square {'abcdefgh'[file]}{rank + 1} misplaced (white at {edge})"


def test_wrong_side_is_caught():
    frame, _ = camera_view(1)                     # White actually on the left
    hom, msg = homography_from_board(frame, "bottom")
    assert hom is None and "colours are wrong" in msg


def test_no_board():
    hom, msg = homography_from_board(np.full((972, 1296, 3), 128, np.uint8))
    assert hom is None and "not found" in msg


def squares_match(frame, hom):
    out, ref, m = warp(frame, hom).astype(int), top_down_board().astype(int), SQ // 4
    for rank in range(8):
        for file in range(8):
            y0 = WARP_SIZE - (rank + 1) * SQ
            got = out[y0 + m:y0 + SQ - m, file * SQ + m:(file + 1) * SQ - m].mean(axis=(0, 1))
            want = ref[y0 + m:y0 + SQ - m, file * SQ + m:(file + 1) * SQ - m].mean(axis=(0, 1))
            if np.abs(got - want).max() >= 25:
                return False
    return True


@pytest.mark.parametrize("rot,corner", [(0, "bottom-left"), (1, "top-left"), (2, "top-right"), (3, "bottom-right")])
def test_a1_corner_axis_aligned(rot, corner):
    frame, _ = camera_view(rot)
    hom, msg = homography_from_board(frame, a1_corner=corner)
    assert hom is not None and squares_match(frame, hom), msg


@pytest.mark.parametrize("angle", [30, -35, 60, 125, 150, -120, -150])
def test_a1_corner_diagonal_board(angle):
    """Board turned 30-35 degrees in the picture, as on the rig (2026-11-27)."""
    board = np.full((1300, 1300, 3), 230, np.uint8)
    board[250:1050, 250:1050] = top_down_board()
    m = cv2.getRotationMatrix2D((650, 650), angle, 0.85)
    m[0, 2] += (1296 - 1300) / 2
    m[1, 2] += (972 - 1300) / 2
    frame = cv2.warpAffine(board, m, (1296, 972), borderValue=(90, 90, 90))
    a1 = m @ np.array([250 + SQ / 2, 1050 - SQ / 2, 1.0])
    corner = ("top" if a1[1] < 486 else "bottom") + "-" + ("left" if a1[0] < 648 else "right")
    hom, msg = homography_from_board(frame, a1_corner=corner)
    assert hom is not None and squares_match(frame, hom), msg
