"""Camera pose from the homography (parallax correction) and lighting-profile selection."""
import numpy as np
import pytest

from vision import lighting
from vision.geometry import SQUARE_MM, CameraPose, camera_pose, lean_offsets
from vision.homography import WARP_SIZE


def _homography_for(cam_mm, focal=1130.0, centre=(768.0, 432.0)) -> np.ndarray:
    """image->warp homography of a camera looking straight down from `cam_mm` (x, y, z)."""
    px_per_mm = WARP_SIZE / 8 / SQUARE_MM
    board_to_warp = np.array([[px_per_mm, 0, 0], [0, -px_per_mm, WARP_SIZE], [0, 0, 1]])
    k = np.array([[focal, 0, centre[0]], [0, focal, centre[1]], [0, 0, 1]])
    rot = np.diag([1.0, -1.0, -1.0])          # looking down: camera z points at the board
    t = -rot @ np.array(cam_mm, dtype=float)
    board_to_image = k @ np.column_stack([rot[:, 0], rot[:, 1], t])
    return board_to_warp @ np.linalg.inv(board_to_image)


def test_camera_pose_recovers_position():
    pose = camera_pose(_homography_for((80, 220, 650)))
    assert pose.nadir_mm == pytest.approx((80, 220), abs=1)
    assert pose.height_mm == pytest.approx(650, abs=2)
    assert pose.describe().startswith("camera over c7")


def test_lean_offsets_point_away_from_the_nadir_and_grow_with_distance():
    offs = lean_offsets(CameraPose((140, 140), 600))  # over the board centre
    a1, h8, d1 = offs[0], offs[63], offs[3]
    assert a1[0] < 0 and a1[1] > 0      # a1 leans left and down (toward the a1 corner)
    assert h8[0] > 0 and h8[1] < 0
    assert abs(d1[1]) > abs(offs[3 + 8 * 2][1])  # d1 leans further than d3


def _profile(name, brightness, exposure):
    ref = np.full((WARP_SIZE, WARP_SIZE, 3), brightness, np.uint8)
    ref[:, : WARP_SIZE // 2] = brightness // 2        # its own light pattern: dim left half
    return lighting.Profile(name, ref, {"ExposureTime": exposure, "AnalogueGain": 1.0,
                                        "ColourGains": [1.5, 2.0]})


def test_choose_switches_to_the_profile_matching_the_room():
    lamps, daylight = _profile("lamps", 60, 20000), _profile("daylight", 60, 5000)
    # Taken with the lamps settings, but the room is 4x brighter: daylight's exposure fits.
    frame = np.clip(lamps.reference.astype(np.float32) * 4, 0, 255).astype(np.uint8)
    frame[::7] = 30   # pieces/noise on part of the board don't matter to the median
    to, scores = lighting.choose(frame, lamps.settings, "lamps", [lamps, daylight])
    assert to is daylight and scores["daylight"] < scores["lamps"]


def test_choose_stays_put_when_the_active_profile_still_fits():
    lamps, daylight = _profile("lamps", 180, 20000), _profile("daylight", 170, 5000)
    to, _ = lighting.choose(lamps.reference, lamps.settings, "lamps", [lamps, daylight])
    assert to is None


def test_profiles_from_an_old_calibration_are_ignored(tmp_path, monkeypatch):
    monkeypatch.setattr(lighting, "PROFILES_DIR", tmp_path)
    h_old, h_new = np.eye(3), np.diag([1.0, 1.0, 1.01])
    lighting.save_profile("lamps", _profile("x", 100, 1).reference, {"ExposureTime": 1}, h_old)
    assert [p.name for p in lighting.load_profiles(h_old)] == ["lamps"]
    assert lighting.load_profiles(h_new) == []
