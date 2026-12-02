"""Lighting profiles: one empty-board reference + locked camera settings per lighting condition.

The classifier diffs every square against an empty-board reference taken with exposure and
white balance frozen (vision/camera.py). That works only while the room looks like it did when
the reference was taken. Daylight vs the lab lamps, blinds open vs closed, the demo-day hall:
each changes brightness *and* where the light falls across the board, which a single global
gain (classifier._gain_matched) can't undo.

So keep a reference per condition, captured with the board empty under that light:
    vision/lighting/<name>/reference.png   warped empty board
    vision/lighting/<name>/camera.json     exposure, gain, colour gains, focus it was taken with
scan() checks every scan which profile the current frame looks most like and, when another fits
clearly better, switches the camera's locked settings and the reference to it (vision/live.py).
Callers never see this, as with the 3-frame vote (CLAUDE.md §3.6).

The *active* profile is also mirrored into vision/empty_reference.png and
vision/camera_settings.json, so scan_once.py, camera_preview.py and evaluate.py keep working.

Profiles are warped with the cached homography, so each records the homography it was taken
with and is ignored once the calibration changes (camera or board moved): it no longer lines
up. Re-capture each lighting after a recalibration.

No camera access here: testable anywhere.
"""
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

PROFILES_DIR = Path(__file__).parent / "lighting"
#: Switch only when another profile's mismatch is below this fraction of the active one's,
#: so two similar profiles don't flip back and forth scan to scan.
SWITCH_RATIO = 0.75
#: Mismatch (median |log brightness difference|) above which no profile fits the room. Logged
#: as a warning: the fix is to capture a profile for this lighting. Provisional.
POOR_FIT = 0.25
_STEP = 4  # every 4th pixel each way: 40k samples, plenty for a median


@dataclass
class Profile:
    name: str
    reference: np.ndarray  # warped BGR uint8
    settings: dict         # camera.json: ExposureTime, AnalogueGain, ColourGains[r, b], ...


def save_profile(name: str, reference: np.ndarray, settings: dict, homography: np.ndarray) -> Path:
    d = PROFILES_DIR / safe_name(name)
    d.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(d / "reference.png"), reference)
    (d / "camera.json").write_text(json.dumps(settings, indent=2))
    (d / "homography.json").write_text(json.dumps(np.asarray(homography).tolist()))
    return d


def load_profiles(homography: np.ndarray) -> list[Profile]:
    """Profiles captured with this calibration; ones from an older calibration are skipped."""
    out = []
    if not PROFILES_DIR.exists():
        return out
    for d in sorted(PROFILES_DIR.iterdir()):
        files = [d / "reference.png", d / "camera.json", d / "homography.json"]
        if not all(f.exists() for f in files):
            continue
        if not np.allclose(json.loads(files[2].read_text()), homography, rtol=1e-6, atol=1e-9):
            continue
        ref = cv2.imread(str(files[0]))
        if ref is not None:
            out.append(Profile(d.name, ref, json.loads(files[1].read_text())))
    return out


def clear_profiles() -> None:
    if PROFILES_DIR.exists():
        shutil.rmtree(PROFILES_DIR)


def safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", name.strip()).strip("-") or "default"


def _channel_scale(current: dict, target: dict) -> np.ndarray:
    """BGR factors turning a frame taken with `current` settings into what `target` settings
    would have recorded. The sensor is linear in exposure time x analogue gain; ColourGains
    are (red, blue) multipliers applied on top."""
    exp = lambda s: s["ExposureTime"] * s["AnalogueGain"]
    k = exp(target) / exp(current)
    (cr, cb), (tr, tb) = current["ColourGains"], target["ColourGains"]
    return np.float32([k * tb / cb, k, k * tr / cr])


def mismatch(frame: np.ndarray, current: dict, profile: Profile) -> float:
    """How unlike `profile`'s empty reference the warped `frame` looks once re-exposed to that
    profile's settings: median over pixels of |log brightness difference|, all channels.
    Robust to pieces as long as they cover well under half the board (the median ignores them).
    Brightness *level* and its *pattern* across the board both count."""
    f = frame[::_STEP, ::_STEP].astype(np.float32) * _channel_scale(current, profile.settings)
    r = profile.reference[::_STEP, ::_STEP].astype(np.float32)
    return float(np.median(np.abs(np.log1p(np.minimum(f, 255)) - np.log1p(r))))


def choose(frame: np.ndarray, current: dict, active: str,
           profiles: list[Profile]) -> tuple[Profile | None, dict[str, float]]:
    """(profile to switch to or None to stay, every profile's mismatch). Switches only when one
    fits clearly better than the active profile (SWITCH_RATIO)."""
    scores = {p.name: mismatch(frame, current, p) for p in profiles}
    if not scores:
        return None, scores
    best = min(profiles, key=lambda p: scores[p.name])
    if best.name == active or active not in scores:
        return (best if active not in scores else None), scores
    return (best if scores[best.name] < SWITCH_RATIO * scores[active] else None), scores
