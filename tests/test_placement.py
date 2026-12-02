"""Placement calibration (backend/placement.py, vision/placement.py): camera-measured drop
misses become corner corrections, in the gantry's own axes, without touching the rig's files."""
import asyncio
import json

import cv2
import numpy as np
import pytest

from backend import bench, placement
from motion.calibration import build_table
from motion.coordinates import CoordinateTable
from tests.test_bench import make_executor
from vision.geometry import CameraPose
from vision.placement import locate_dark_piece

#: Alex's frame: H8 near home, +X toward the a-file, +Y toward rank 1 (the rig's Nov 30 corners).
CORNERS = {"a1": (336.0, 285.0), "h1": (90.0, 282.0), "a8": (337.0, 41.0), "h8": (90.0, 40.0)}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    table_path = tmp_path / "coordinates.json"
    data = build_table(CORNERS, graveyard_columns=2, graveyard_side="both")
    data["park"] = [6.0, 11.0]
    table_path.write_text(json.dumps(data))
    monkeypatch.setattr(placement, "DEFAULT_TABLE_PATH", table_path)
    monkeypatch.setattr(placement, "MARKS_FILE", tmp_path / "marks.json")
    monkeypatch.setattr("vision.geometry.camera_pose", lambda h: CameraPose((80, 220), 650))
    monkeypatch.setattr("vision.homography.load_homography", lambda: np.eye(3))
    ex, _, _ = make_executor()
    ex.table = CoordinateTable.load(table_path)
    monkeypatch.setattr(bench, "_motion", ex)
    placement._meas.clear()
    yield ex, table_path
    placement._meas.clear()


def test_miss_is_converted_into_the_gantrys_axes(rig):
    # Piece had to be slid 10 mm (x 0.9615 lean correction) toward the h-file to be centred.
    px = 100 / 35
    placement._meas["a1"] = {"before": (50.0, 750.0), "after": (50.0 + 10 * px, 750.0)}
    miss = placement._miss("a1")
    assert miss["board_mm"] == pytest.approx([9.62, 0.0], abs=0.01)
    # Toward the h-file is -X on this frame (h1 is at lower X than a1).
    assert miss["gantry_mm"][0] == pytest.approx(9.62 / 35 * (90 - 336) / 7, abs=0.05)  # squares x mm per file
    assert miss["gantry_mm"][0] < -9 and abs(miss["gantry_mm"][1]) < 0.2


def test_apply_shifts_measured_corner_and_the_rest_by_the_average(rig):
    ex, table_path = rig
    px = 100 / 35
    placement._meas["a1"] = {"before": (50.0, 750.0), "after": (50.0, 750.0 - 5 * px)}  # 5 mm toward rank 8
    old = CoordinateTable.load(table_path)
    note = asyncio.run(placement.apply())
    new = CoordinateTable.load(table_path)
    assert ex.table.square("e4") == new.square("e4")       # the running executor reloaded
    dx, dy = (new.square("a1")[i] - old.square("a1")[i] for i in (0, 1))
    assert dy < -4.5 and abs(dx) < 0.3                       # toward rank 8 is -Y on this frame
    hx, hy = (new.square("h8")[i] - old.square("h8")[i] for i in (0, 1))
    assert (hx, hy) == pytest.approx((dx, dy), abs=0.01)     # unmeasured: same average shift
    assert "a1" in note["note"] and list(table_path.parent.glob("coordinates.*.json"))
    assert json.loads(table_path.read_text())["calibration"]["placement_corrections_mm"]["measured"] == ["a1"]
    asyncio.run(placement.undo())
    assert CoordinateTable.load(table_path).square("a1") == old.square("a1")


def test_apply_needs_a_corner(rig):
    placement._meas["e4"] = {"before": (450.0, 450.0), "after": (452.0, 450.0)}
    with pytest.raises(Exception, match="corner"):
        asyncio.run(placement.apply())


def test_locate_dark_piece_finds_the_offset_and_ignores_neighbours():
    ref = np.full((800, 800, 3), 190, np.uint8)
    live = ref.copy()
    cv2.circle(live, (450 + 12, 450 - 7), 15, (30, 30, 30), -1)   # on e4, 12 px right, 7 px up
    cv2.circle(live, (550, 450), 15, (30, 30, 30), -1)            # neighbour on f4
    x, y, _ = locate_dark_piece(live, ref, 28)                    # e4
    assert (x, y) == pytest.approx((462, 443), abs=0.5)
    assert locate_dark_piece(live, ref, 26) is None               # c4: nothing on it
