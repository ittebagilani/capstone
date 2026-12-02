"""The real scan() (INTERFACES.md §1, CLAUDE.md §4.1). Pi only — opens the CSI camera.

Needs vision/calibration.json (calibrate_picam.py / the HMI's Recalibrate) and at least one
empty-board reference: a lighting profile (vision/lighting.py) or the legacy
vision/empty_reference.png + camera_settings.json, which is adopted as profile "default".

Inside scan(), invisible to callers:
  - lighting: each scan is compared with every saved lighting profile; when another fits the
    room clearly better, the camera's locked settings and the reference switch to it.
  - parallax: each square is sampled where its piece's body appears, not at its flat centre
    (vision/geometry.py).
  - 3-frame vote (CLAUDE.md §3.6).
  - the first frame of every scan is kept in logs/frames/<scan_id>.png (last FRAME_KEEP), so a
    misread in logs/scans.jsonl can be re-run offline instead of guessed at.
"""
import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import cv2

from vision import lighting
from vision.camera import (SETTINGS_PATH, capture_mean, lock_settings, measure_auto_settings,
                           open_camera)
from vision.classifier import classify, vote
from vision.geometry import camera_pose, lean_offsets
from vision.homography import (compute_homography, detect_markers, load_homography,
                               save_homography, warp)
from vision.reference import load_reference, save_reference

FRAMES_PER_SCAN = 3  # CLAUDE.md §3.6
FRAME_DIR = Path(__file__).resolve().parent.parent / "logs" / "frames"
FRAME_KEEP = 300     # ~150 MB of PNGs at most

log = logging.getLogger("cxra.vision")

_camera = None
_homography = None
_offsets = None
_profiles: list[lighting.Profile] = []
_active: lighting.Profile | None = None
_lock = threading.Lock()  # scan() runs in a worker thread; recalibrate/add_lighting too


def _get_camera():
    """Opened once — the camera takes ~2s to settle, so it stays open for the process."""
    global _camera
    if _camera is None:
        _camera = open_camera()
    return _camera


def _load():
    """Homography, parallax offsets and lighting profiles from disk."""
    global _homography, _offsets, _profiles, _active
    _homography = load_homography()
    if _homography is None:
        raise RuntimeError("vision not calibrated: press Recalibrate on the HMI with the board "
                           "empty, or run vision/calibrate_picam.py")
    pose = camera_pose(_homography)
    _offsets = lean_offsets(pose)
    _profiles = lighting.load_profiles(_homography)
    if not _profiles:
        # First run, or calibrated since (camera_preview.py): adopt the single reference.
        legacy = load_reference()
        if legacy is None or not SETTINGS_PATH.exists():
            raise RuntimeError("no empty-board reference: with the board empty, press Save "
                               "lighting on the HMI (or Capture reference in camera_preview.py)")
        lighting.save_profile("default", legacy, json.loads(SETTINGS_PATH.read_text()), _homography)
        _profiles = lighting.load_profiles(_homography)
    current = json.loads(SETTINGS_PATH.read_text()) if SETTINGS_PATH.exists() else None
    _active = next((p for p in _profiles if p.settings == current), _profiles[0])
    log.info("vision: %s; lighting profiles %s, active %s", pose.describe(),
             [p.name for p in _profiles], _active.name)


def _ready():
    """(camera, homography, active reference) — scan_once.py and capture_samples.py use it too."""
    if _homography is None or _active is None:
        _load()
    return _get_camera(), _homography, _active.reference


def offsets() -> list[tuple[int, int]]:
    """Per-square parallax crop offsets scan() classifies with (vision/geometry.py)."""
    _ready()
    return _offsets


def _activate(camera, profile: lighting.Profile) -> None:
    """Make `profile` the live one: camera settings locked to it, mirrored to the legacy files."""
    global _active
    lock_settings(camera, profile.settings)  # writes camera_settings.json and applies it
    save_reference(profile.reference)
    _active = profile


def _maybe_switch_lighting(camera, warped) -> bool:
    if len(_profiles) < 2:
        return False
    to, scores = lighting.choose(warped, _active.settings, _active.name, _profiles)
    best = min(scores.values())
    if best > lighting.POOR_FIT:
        log.warning("vision: no lighting profile fits the room (best mismatch %.2f, %s) — save one "
                    "for this lighting from the HMI with the board empty", best, scores)
    if to is None:
        return False
    log.info("vision: lighting changed, switching profile %s -> %s (%s)", _active.name, to.name,
             {k: round(v, 3) for k, v in scores.items()})
    _activate(camera, to)
    return True


def _keep_frame(scan_id: str, warped) -> None:
    def write():
        try:
            FRAME_DIR.mkdir(parents=True, exist_ok=True)
            cv2.imwrite(str(FRAME_DIR / f"{scan_id}.png"), warped, [cv2.IMWRITE_PNG_COMPRESSION, 1])
            old = sorted(FRAME_DIR.glob("*.png"), key=lambda p: p.stat().st_mtime)[:-FRAME_KEEP]
            for p in old:
                p.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("vision: couldn't keep frame %s: %s", scan_id, exc)
    threading.Thread(target=write, daemon=True).start()


def recalibrate() -> str:
    """The HMI's explicit recalibrate (CLAUDE.md §7.2). Board must be EMPTY: one averaged
    capture gives both the homography and the empty reference, so they can't disagree.
    Lighting profiles from before stop matching (lighting.load_profiles skips them)."""
    global _homography
    with _lock:
        camera = _get_camera()
        settings = measure_auto_settings(camera)
        lock_settings(camera, settings)
        frame = capture_mean(camera)
        centers = detect_markers(frame)
        homography = compute_homography(centers)
        if homography is None:
            missing = sorted({0, 1, 2, 3} - set(centers))
            raise RuntimeError(f"marker(s) {missing} not visible")
        save_homography(homography)
        lighting.save_profile("default", warp(frame, homography), settings, homography)
        _homography = None
        _load()
        _activate(camera, _active)
    return ("Calibrated — earlier lighting profiles no longer apply. Place the pieces and start a new "
            "game, or change the lighting and Save lighting with the board still empty")


def add_lighting_profile(name: str | None = None) -> str:
    """Board EMPTY, under the lighting to remember: let auto exposure/white balance settle,
    lock them, and save a reference. Becomes the active profile."""
    with _lock:
        camera = _ready()[0]
        name = lighting.safe_name(name or datetime.now().strftime("light-%m%d-%H%M"))
        settings = measure_auto_settings(camera)
        lock_settings(camera, settings)
        reference = warp(capture_mean(camera), _homography)
        lighting.save_profile(name, reference, settings, _homography)
        _load()
        _activate(camera, next(p for p in _profiles if p.name == name))
        names = ", ".join(p.name for p in _profiles)
    return f"Saved lighting '{name}' ({len(_profiles)} profiles: {names}). Place the pieces and start a game"


def scan() -> dict:
    with _lock:
        camera = _ready()[0]
        scan_id = str(uuid4())
        warped = [warp(camera.capture_array(), _homography) for _ in range(FRAMES_PER_SCAN)]
        if _maybe_switch_lighting(camera, warped[0]):
            warped = [warp(camera.capture_array(), _homography) for _ in range(FRAMES_PER_SCAN)]
        frames = [classify(w, _active.reference, _offsets) for w in warped]
        squares, confidence = vote(frames)
        _keep_frame(scan_id, warped[0])
    return {
        "type": "board_scan",
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        "squares": squares,
        "confidence": confidence,
        "scan_id": scan_id,
    }


def capture_warped(n: int = 4):
    """(warped mean of n frames, active empty reference) — for bench tools such as placement
    calibration (backend/placement.py). Same camera, homography and lighting as scan()."""
    with _lock:
        camera, homography, reference = _ready()
        _maybe_switch_lighting(camera, warp(camera.capture_array(), homography))
        return warp(capture_mean(camera, n), homography), _active.reference
