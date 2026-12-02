"""Slice the warped 800x800 top-down board into 64 square crops, a1-row-major (CLAUDE.md §4.0).

This is the one place camera row/column order becomes board order. In the warped image a1 is
bottom-left and image y grows downward, so rank 1 is the bottom row of pixels.
"""
import numpy as np

from vision.homography import WARP_SIZE

CELL = WARP_SIZE // 8

# Fraction of each cell kept around its centre. The outer band is where calibration error,
# paper seams and neighbouring pieces' overhang land; the piece crown sits in the middle.
INNER = 0.6


def square_slices(index: int, inner: float = INNER,
                  offset: tuple[int, int] = (0, 0)) -> tuple[slice, slice]:
    """(rows, cols) slices into the warped image for square `index` (0=a1 .. 63=h8).
    `offset` (dx, dy) px moves the crop off the square's centre (parallax, vision/geometry.py);
    it is clamped so the crop stays inside the warped image."""
    file, rank = index % 8, index // 8
    margin = int(CELL * (1 - inner) / 2)
    size = CELL - 2 * margin
    y0 = min(max((7 - rank) * CELL + margin + offset[1], 0), WARP_SIZE - size)
    x0 = min(max(file * CELL + margin + offset[0], 0), WARP_SIZE - size)
    return slice(y0, y0 + size), slice(x0, x0 + size)


def slice_squares(warped: np.ndarray, inner: float = INNER,
                  offsets: list[tuple[int, int]] | None = None) -> list[np.ndarray]:
    """64 crops, index 0 = a1, 7 = h1, 8 = a2, ... 63 = h8."""
    return [warped[square_slices(i, inner, offsets[i] if offsets else (0, 0))] for i in range(64)]
