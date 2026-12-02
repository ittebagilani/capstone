"""Where a black piece sits on a square, from one warped frame: for calibrating where the
gantry drops pieces (backend/placement.py). Not part of scan().

The measurement that matters is a *difference*: the same piece on the same square before and
after a human nudges it to the centre. Both readings share the camera's lean (parallax), the
piece's shadow and the board's lighting, so those cancel and the difference is how far the
gantry missed. Absolute positions here are only good to a few mm.

Use a black piece: on this board (pale and tan squares) a white piece barely differs from the
light squares, and its outline is too faint to locate.
"""
import cv2
import numpy as np

from vision.homography import WARP_SIZE
from vision.squares import CELL

#: A pixel is "piece" when it is darker than this fraction of the empty board at that spot.
DARK = 0.6
#: Smallest blob counted as a piece (px at 100 px/square). A pawn top is ~700.
MIN_AREA = 250


def locate_dark_piece(warped: np.ndarray, ref: np.ndarray, square: int,
                      reach: float = 1.0) -> tuple[float, float, int] | None:
    """(x, y, area) in warp pixels of the largest dark blob within `reach` squares of the
    square's centre, or None. x grows toward the h-file, y toward rank 1 (image rows)."""
    lum = lambda im: im.astype(np.float32) @ np.float32([0.114, 0.587, 0.299])
    live_l, ref_l = lum(warped), lum(ref)
    live_l *= np.median(ref_l) / max(float(np.median(live_l)), 1.0)  # exposure drift

    file, rank = square % 8, square // 8
    cx, cy = (file + 0.5) * CELL, (7.5 - rank) * CELL
    half = int(CELL * (0.5 + reach))
    x0, x1 = max(0, int(cx) - half), min(WARP_SIZE, int(cx) + half)
    y0, y1 = max(0, int(cy) - half), min(WARP_SIZE, int(cy) + half)

    mask = (live_l[y0:y1, x0:x1] < DARK * ref_l[y0:y1, x0:x1]).astype(np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    n, labels, stats, centroids = cv2.connectedComponentsWithStats(mask)
    if n <= 1:
        return None
    # Nearest sizeable blob to the square's centre: a neighbouring piece can be in reach too.
    best = None
    for k in range(1, n):
        area = int(stats[k, cv2.CC_STAT_AREA])
        if area < MIN_AREA:
            continue
        x, y = centroids[k][0] + x0, centroids[k][1] + y0
        d = (x - cx) ** 2 + (y - cy) ** 2
        if best is None or d < best[0]:
            best = (d, float(x), float(y), area)
    if best is None or best[0] > (0.75 * CELL) ** 2:  # nothing on this square: a neighbour's
        return None
    return best[1:]
