"""Pi Camera Module (imx708, CSI) setup shared by calibration, reference capture and scan().

The homography is in pixels of *this* stream. Anything that warps frames must open the camera
through here, or a different size/crop silently invalidates vision/calibration.json.
Pi only — picamera2 comes from apt (python3-picamera2), not pip.
"""
import json
import time
from pathlib import Path

import numpy as np
from libcamera import controls
from picamera2 import Picamera2

# Per sensor: (full-sensor 2x2-binned mode, output frame with the same aspect). Without an
# explicit full-sensor mode libcamera may pick a centre-cropped one and the board won't fit
# (on the imx708 the 1536x864 mode is a crop).
#   imx708 = Camera Module 3 (16:9, autofocus) -- the rig's camera
#   imx219 = Camera Module 2, ov5647 = Camera Module 1 (4:3, fixed focus) -- stand-ins
CAMERA_MODES = {
    "imx708": ((2304, 1296), (1536, 864)),
    "imx219": ((1640, 1232), (1280, 960)),
    "ov5647": ((1296, 972), (1296, 972)),
}
SETTLE_S = 2.0  # autofocus + auto-exposure need a moment after start

#: Exposure, gain, white balance and focus frozen when the empty reference was captured.
#: The classifier diffs every scan against that reference, so the camera must not re-adjust
#: when pieces appear: on 2026-11-30 auto-exposure/AWB made empty squares 6-15% darker (blue
#: most) with the starting position set up, and two empty light squares read as white.
SETTINGS_PATH = Path(__file__).parent / "camera_settings.json"


def _modes_for(picam2: Picamera2) -> tuple[tuple[int, int], tuple[int, int]]:
    model = picam2.camera_properties.get("Model", "")
    if model in CAMERA_MODES:
        return CAMERA_MODES[model]
    # Unknown sensor: the largest mode that still runs at >= 10 fps, frame scaled to <= 1600 px wide.
    modes = [m for m in picam2.sensor_modes if m.get("fps", 0) >= 10] or picam2.sensor_modes
    sensor = max(modes, key=lambda m: m["size"][0] * m["size"][1])["size"]
    scale = min(1.0, 1600 / sensor[0])
    return sensor, (int(sensor[0] * scale) // 2 * 2, int(sensor[1] * scale) // 2 * 2)


def open_camera(zoom: float = 1.0) -> Picamera2:
    """Started camera. zoom 1.0 = full field of view (widest possible), 2.0 = centre half.

    The frame size depends on the sensor, so vision/calibration.json is only valid for the
    camera it was made with: re-run calibration after swapping modules."""
    picam2 = Picamera2()
    sensor_mode, frame_size = _modes_for(picam2)
    picam2.configure(picam2.create_preview_configuration(
        main={"format": "RGB888", "size": frame_size}, sensor={"output_size": sensor_mode}))
    picam2.start()

    x0, y0, w, h = picam2.camera_properties["ScalerCropMaximum"]
    cw, ch = int(w / zoom), int(h / zoom)
    ctrl = {"ScalerCrop": (x0 + (w - cw) // 2, y0 + (h - ch) // 2, cw, ch)}
    if "AfMode" in picam2.camera_controls:  # only the Camera Module 3 has autofocus
        ctrl["AfMode"] = controls.AfModeEnum.Continuous
    picam2.set_controls(ctrl)
    time.sleep(SETTLE_S)
    apply_locked_settings(picam2)
    return picam2


def measure_auto_settings(picam2: Picamera2) -> dict:
    """Let auto exposure / white balance / focus settle on the current scene and return what
    they chose, without locking anything. Board EMPTY: that's the scene the reference shows."""
    ctrl = {"AeEnable": True, "AwbEnable": True}
    if "AfMode" in picam2.camera_controls:
        ctrl["AfMode"] = controls.AfModeEnum.Continuous
    picam2.set_controls(ctrl)
    time.sleep(SETTLE_S)
    md = picam2.capture_metadata()
    saved = {"ExposureTime": int(md["ExposureTime"]), "AnalogueGain": float(md["AnalogueGain"]),
             "ColourGains": [float(g) for g in md["ColourGains"]]}
    if "LensPosition" in md and "AfMode" in picam2.camera_controls:
        saved["LensPosition"] = float(md["LensPosition"])
    return saved


def lock_settings(picam2: Picamera2, settings: dict | None = None) -> dict:
    """Freeze exposure / white balance / focus and save them as the active settings: the
    camera's current auto values if `settings` is None (call with the board EMPTY, right
    before capturing the empty reference), else the given ones (a lighting profile's)."""
    if settings is None:
        md = picam2.capture_metadata()
        settings = {"ExposureTime": int(md["ExposureTime"]), "AnalogueGain": float(md["AnalogueGain"]),
                    "ColourGains": [float(g) for g in md["ColourGains"]]}
        if "LensPosition" in md and "AfMode" in picam2.camera_controls:
            settings["LensPosition"] = float(md["LensPosition"])
    SETTINGS_PATH.write_text(json.dumps(settings, indent=2))
    apply_locked_settings(picam2)
    return settings


def apply_locked_settings(picam2: Picamera2) -> bool:
    """Apply camera_settings.json if it exists. Returns True if settings were locked."""
    if not SETTINGS_PATH.exists():
        return False
    s = json.loads(SETTINGS_PATH.read_text())
    ctrl = {"AeEnable": False, "ExposureTime": s["ExposureTime"], "AnalogueGain": s["AnalogueGain"],
            "AwbEnable": False, "ColourGains": tuple(s["ColourGains"])}
    if "LensPosition" in s and "AfMode" in picam2.camera_controls:
        ctrl["AfMode"] = controls.AfModeEnum.Manual
        ctrl["LensPosition"] = s["LensPosition"]
    picam2.set_controls(ctrl)
    time.sleep(0.5)  # a few frames for the new settings to take effect
    return True


def capture_mean(picam2: Picamera2, n: int = 8) -> np.ndarray:
    """Average of n frames — less sensor noise, for references rather than live scans."""
    frames = [picam2.capture_array().astype(np.float32) for _ in range(n)]
    return np.mean(frames, axis=0).round().astype(np.uint8)
