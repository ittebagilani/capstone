"""ArUco corner detection -> homography -> warp to a canonical top-down board image
(CLAUDE.md §7.1-7.2). Compute once at calibration and cache to disk — never recompute per
frame, so a hand passing over a marker mid-game can't break the read.
"""
import json
from pathlib import Path
from typing import Callable

import cv2
import cv2.aruco as aruco
import numpy as np

DICT = aruco.getPredefinedDictionary(aruco.DICT_4X4_50)
DETECTOR = aruco.ArucoDetector(DICT, aruco.DetectorParameters())

WARP_SIZE = 800  # -> 100px/square, CLAUDE.md §7.2
CALIBRATION_PATH = Path(__file__).parent / "calibration.json"

# Physical marker centres in board-square units: origin at a1's outer corner, x toward the
# h-file, y toward rank 8. Each marker sits beside the board (ID0=a1, ID1=h1, ID2=h8, ID3=a8),
# half a square clear of the edge so a piece on a1 can't occlude it. Expressed in squares, not
# mm, so the same warp works for 40mm and 48mm boards. generate_board.py prints from these.
MARKER_CENTERS_SQ = {0: (-1.0, 0.5), 1: (9.0, 0.5), 2: (9.0, 7.5), 3: (-1.0, 7.5)}
MARKER_SIZE_SQ = 0.75  # black area; the white quiet zone fills the rest of a 1-square tile

# Where each marker centre lands in the warped image. Markers sit outside the board, so these
# fall outside 0..WARP_SIZE — that's what keeps the inner 800x800 exactly the 64 squares.
# a1 is bottom-left (INTERFACES.md §1); image y grows downward.
_SQ_PX = WARP_SIZE / 8
DEST_CORNERS = {i: (x * _SQ_PX, WARP_SIZE - y * _SQ_PX) for i, (x, y) in MARKER_CENTERS_SQ.items()}


def detect_markers(frame: np.ndarray) -> dict[int, tuple[float, float]]:
    """{marker_id: (center_x, center_y)} for every detected ID 0-3 marker in `frame`."""
    corners, ids, _ = DETECTOR.detectMarkers(frame)
    centers = {}
    if ids is None:
        return centers
    for marker_corners, marker_id in zip(corners, ids.flatten()):
        if int(marker_id) in DEST_CORNERS:
            centers[int(marker_id)] = tuple(marker_corners[0].mean(axis=0))
    return centers


def compute_homography(centers: dict[int, tuple[float, float]]) -> np.ndarray | None:
    """Needs all 4 marker IDs present. Returns the 3x3 homography, or None if incomplete."""
    if set(centers) != {0, 1, 2, 3}:
        return None
    src = np.array([centers[i] for i in range(4)], dtype=np.float32)
    dst = np.array([DEST_CORNERS[i] for i in range(4)], dtype=np.float32)
    homography, _ = cv2.findHomography(src, dst)
    return homography


#: Where the edge of the board nearest White appears in the camera frame.
WHITE_EDGES = ("bottom", "top", "left", "right")
#: Corner of the camera frame that a1 is nearest. Unambiguous at any board angle, unlike
#: WHITE_EDGES, which is ambiguous when the board sits diagonally in the picture.
A1_CORNERS = ("bottom-left", "bottom-right", "top-left", "top-right")


def homography_from_board(frame: np.ndarray, white_edge: str = "bottom",
                          a1_corner: str | None = None) -> tuple[np.ndarray | None, str]:
    """Homography from the board's own 7x7 grid of inner corners: no ArUco markers needed.

    The squares themselves are the calibration target: 49 points instead of 4 markers. Run it
    on an EMPTY board: with the pieces set up, the pawns and back ranks hide the corners
    between ranks 1-2 and 7-8 and detection only sometimes succeeds. The pattern alone can't
    tell a1 from h8, so `white_edge` says which side of the camera frame White sits on.
    Alternatively `a1_corner` names the frame corner a1 is nearest (takes precedence; use it
    when the board is diagonal). The square colours are then checked (a1 is dark) to catch a
    wrong setting.
    Returns (homography or None, message).
    """
    if white_edge not in WHITE_EDGES:
        raise ValueError(f"white_edge must be one of {WHITE_EDGES}")
    if a1_corner is not None and a1_corner not in A1_CORNERS:
        raise ValueError(f"a1_corner must be one of {A1_CORNERS}")
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    # ACCURACY refines corners but rejects some real boards outright (the laser-cut board at
    # this camera height, 2026-11-30); fall back to the plain exhaustive search, then default.
    found = False
    for flags in (cv2.CALIB_CB_EXHAUSTIVE | cv2.CALIB_CB_ACCURACY, cv2.CALIB_CB_EXHAUSTIVE,
                  cv2.CALIB_CB_EXHAUSTIVE | cv2.CALIB_CB_NORMALIZE_IMAGE, 0):
        found, corners = cv2.findChessboardCornersSB(gray, (7, 7), flags=flags)
        if found:
            break
    if not found:
        return None, "board grid not found: clear the pieces off the board, and check the whole board is in view and evenly lit"
    grid = corners.reshape(7, 7, 2)
    h, w = gray.shape
    if a1_corner:
        target = {"bottom-left": (0, h), "bottom-right": (w, h), "top-left": (0, 0), "top-right": (w, 0)}[a1_corner]
        probe = (_SQ_PX / 2, WARP_SIZE - _SQ_PX / 2)       # a1's centre in the warp
        side = f"a1 at the {a1_corner}"
    else:
        target = {"bottom": (w / 2, h), "top": (w / 2, 0), "left": (0, h / 2), "right": (w, h / 2)}[white_edge]
        probe = (WARP_SIZE / 2, WARP_SIZE)                  # middle of the rank-1 edge
        side = f"White at the {white_edge}"
    # cand[r][c] is assigned to the inner corner at board (x=c+1, y=7-r) squares: row 0 nearest
    # rank 8, column 0 nearest the a-file.
    dst = np.array([((c + 1) * _SQ_PX, WARP_SIZE - (7 - r) * _SQ_PX) for r in range(7) for c in range(7)], np.float32)
    best = None
    for base in (grid, grid.transpose(1, 0, 2)):  # the detector may report the grid mirrored
        for k in range(4):
            cand = np.rot90(base, k)
            to_h = cand[3, 4] - cand[3, 3]     # one square toward the h-file, in image px
            to_8 = cand[2, 3] - cand[3, 3]     # one square toward rank 8
            if to_h[0] * to_8[1] - to_h[1] * to_8[0] >= 0:
                continue                        # mirrored: a camera above the board never sees that
            hom, _ = cv2.findHomography(cand.reshape(-1, 2).astype(np.float32), dst)
            if hom is None:
                continue
            p = cv2.perspectiveTransform(np.array([[probe]], np.float32), np.linalg.inv(hom))[0, 0]
            dist = float(np.hypot(p[0] - target[0], p[1] - target[1]))
            if best is None or dist < best[0]:
                best = (dist, hom)
    if best is None:
        return None, "board grid found but its orientation could not be resolved"
    hom = best[1]
    # Sanity check: dark squares (a1 is dark) darker than light ones, on the centre 4 ranks
    # where pieces rarely stand at calibration time.
    warped = cv2.cvtColor(warp(frame, hom), cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else warp(frame, hom)
    s = int(_SQ_PX)
    dark, light = [], []
    for rank in range(2, 6):
        for file in range(8):
            y0 = WARP_SIZE - (rank + 1) * s
            patch = warped[y0 + s // 4: y0 + 3 * s // 4, file * s + s // 4: file * s + 3 * s // 4]
            (dark if (file + rank) % 2 == 0 else light).append(float(patch.mean()))
    if np.mean(dark) >= np.mean(light):
        hint = ("check which corner a1 is in (a1 is the dark corner square on White's left)" if a1_corner else
                f"try {'left or right' if white_edge in ('bottom', 'top') else 'top or bottom'}")
        return None, f"grid found, but with {side} the colours are wrong (a1 must be dark): {hint}."
    return hom, f"calibrated from 49 board corners, {side}"


def warp(frame: np.ndarray, homography: np.ndarray) -> np.ndarray:
    return cv2.warpPerspective(frame, homography, (WARP_SIZE, WARP_SIZE))


def draw_grid(img: np.ndarray) -> np.ndarray:
    """8x8 grid overlay for visually checking a warp lines up with the real board squares."""
    step = WARP_SIZE // 8
    out = img.copy()
    for i in range(9):
        cv2.line(out, (i * step, 0), (i * step, WARP_SIZE), (0, 255, 0), 1)
        cv2.line(out, (0, i * step), (WARP_SIZE, i * step), (0, 255, 0), 1)
    return out


def save_homography(homography: np.ndarray) -> None:
    CALIBRATION_PATH.write_text(json.dumps({"homography": homography.tolist()}))


def load_homography() -> np.ndarray | None:
    if not CALIBRATION_PATH.exists():
        return None
    data = json.loads(CALIBRATION_PATH.read_text())
    return np.array(data["homography"], dtype=np.float64)


def run_interactive_calibration(get_frame: Callable[[], np.ndarray]) -> None:
    """Shared live-preview calibration loop, driven by any frame source.

    'c' captures+checks once all 4 markers are detected; the warped preview then takes
    's' to save or any other key to retry. 'q' quits without saving. Used by both
    calibrate.py (USB webcam, cv2.VideoCapture) and calibrate_picam.py (Pi Camera Module,
    picamera2) — they only differ in how `get_frame` is implemented.
    """
    print("Point the camera at the board. Press 'c' once all 4 markers are detected, 'q' to quit.")
    try:
        while True:
            frame = get_frame()

            corners, ids, _ = DETECTOR.detectMarkers(frame)
            preview = aruco.drawDetectedMarkers(frame.copy(), corners, ids)
            centers = detect_markers(frame)
            cv2.putText(preview, f"detected: {sorted(centers)} / need [0, 1, 2, 3]",
                        (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 255), 2)
            cv2.imshow("calibrate - live", preview)

            key = cv2.waitKey(1) & 0xFF
            if key == ord('q'):
                break

            if key == ord('c'):
                homography = compute_homography(centers)
                if homography is None:
                    print(f"Not all 4 markers detected: {sorted(centers)}")
                    continue

                warped = warp(frame, homography)
                grid_window = "calibrate - warped (grid should align to board squares)"
                cv2.imshow(grid_window, draw_grid(warped))
                print("Check the grid lines against the real board. 's' to save, any other key to retry.")
                save_key = cv2.waitKey(0) & 0xFF
                if save_key == ord('s'):
                    save_homography(homography)
                    print("Saved vision/calibration.json")
                    break
                cv2.destroyWindow(grid_window)
    finally:
        cv2.destroyAllWindows()
