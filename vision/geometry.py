"""Where the camera is relative to the board, and how far each piece leans in the warped image.

The homography flattens the *board plane*. A piece's body and crown stand 2-8 cm above it, and
anything above the plane lands in the warped image pushed radially away from the camera's
nadir (the board point straight under the lens) by  d * h / (Z - h):
    d = the square's distance from the nadir, h = height above the board, Z = lens height.
With the camera over ~c7 at ~65 cm (Dec 2 calibration), a 5 cm queen crown on d1 lands
~17 mm (half a square) toward the board edge -- out of the classifier's centre crop, and into
the neighbouring square's. That was the "piece on d2 reads as still on d1" misread.

classify() samples each square where a point PIECE_LIFT_MM above its centre appears, instead
of at the centre itself. Pure numpy, no camera: testable anywhere.

Z comes from the cached homography plus the lens focal length. A near-overhead homography
can't tell focal length from height, so FOCAL_PX is the Camera Module 3 spec (4.74 mm lens,
1536 px across the full 6.45 mm sensor). Measure the real lens height with a tape and put it in
vision/geometry.json ({"camera_height_mm": 640}) to override the estimate.
"""
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from vision.homography import WARP_SIZE

SQUARE_MM = 35.0        # prototype board (CLAUDE.md §8.3). Change with the board.
FOCAL_PX = 1130.0       # imx708 (Camera Module 3, standard lens) at the 1536x864 stream
FRAME_CENTRE = (768.0, 432.0)
#: Height above the board sampled for each square: roughly mid-body of a pawn-to-king set, so
#: the crop sits on the piece for short and tall pieces alike. Tune with real pieces.
PIECE_LIFT_MM = 25.0
OVERRIDE_PATH = Path(__file__).parent / "geometry.json"

_PX_PER_MM = WARP_SIZE / 8 / SQUARE_MM


@dataclass(frozen=True)
class CameraPose:
    nadir_mm: tuple[float, float]  # board point under the lens: x toward the h-file, y toward rank 8, a1 corner = 0
    height_mm: float

    def describe(self) -> str:
        fx, fy = self.nadir_mm[0] / SQUARE_MM, self.nadir_mm[1] / SQUARE_MM
        f = "abcdefgh"[min(7, max(0, int(fx)))] if 0 <= fx < 8 else f"off-board x={fx:.1f}sq"
        r = str(min(8, max(1, int(fy) + 1))) if 0 <= fy < 8 else f" off-board y={fy:.1f}sq"
        return f"camera over {f}{r}, {self.height_mm:.0f} mm up"


def camera_pose(homography: np.ndarray, focal_px: float = FOCAL_PX,
                height_mm: float | None = None) -> CameraPose:
    """Decompose image->warp `homography` into the lens position over the board."""
    # board mm -> warp px (y flips: rank 1 is the bottom of the warp) -> image px
    board_to_warp = np.array([[_PX_PER_MM, 0, 0], [0, -_PX_PER_MM, WARP_SIZE], [0, 0, 1]])
    g = np.linalg.inv(homography) @ board_to_warp
    k = np.array([[focal_px, 0, FRAME_CENTRE[0]], [0, focal_px, FRAME_CENTRE[1]], [0, 0, 1]])
    m = np.linalg.inv(k) @ g
    m = m * (2 / (np.linalg.norm(m[:, 0]) + np.linalg.norm(m[:, 1])))
    if m[2, 2] < 0:  # the board must be in front of the camera
        m = -m
    r1, r2, t = m[:, 0], m[:, 1], m[:, 2]
    rot = np.column_stack([r1, r2, np.cross(r1, r2)])
    centre = -rot.T @ t
    z = abs(float(centre[2]))
    if height_mm is None:
        height_mm = load_height_override() or z
    return CameraPose((float(centre[0]), float(centre[1])), float(height_mm))


def load_height_override() -> float | None:
    if OVERRIDE_PATH.exists():
        return float(json.loads(OVERRIDE_PATH.read_text())["camera_height_mm"])
    return None


def lean_offsets(pose: CameraPose, lift_mm: float = PIECE_LIFT_MM) -> list[tuple[int, int]]:
    """Per square (a1-row-major), the (dx, dy) in warp pixels from the square's centre to where
    a point `lift_mm` above that centre appears. dy is in image rows (down = toward rank 1)."""
    scale = lift_mm / max(pose.height_mm - lift_mm, 1.0)
    nx, ny = pose.nadir_mm
    out = []
    for i in range(64):
        cx, cy = (i % 8 + 0.5) * SQUARE_MM, (i // 8 + 0.5) * SQUARE_MM
        dx_mm, dy_mm = (cx - nx) * scale, (cy - ny) * scale
        out.append((round(dx_mm * _PX_PER_MM), round(-dy_mm * _PX_PER_MM)))
    return out
