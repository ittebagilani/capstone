"""Baseline square classifier: compare each live square to its own empty reference
(CLAUDE.md §7.4 step 1, adapted — see vision/reference.py for why not fixed HSV cuts).

Pure numpy/OpenCV on already-warped images, so it's testable off the Pi.

Every threshold here is PROVISIONAL — set before any piece was in front of the camera.
Tune against real captures of the starting position, then record the numbers in CLAUDE.md.
"""
import cv2
import numpy as np

from vision.squares import slice_squares

EMPTY, WHITE, BLACK = "empty", "white", "black"

PIXEL_DIFF = 22.0    # per-pixel colour distance from reference that counts as "changed".
                     # Empty-board frame-to-frame noise measured at ~2.5 (Oct 22). Was 30 until
                     # Dec 2: a white queen on light d1 only differs by ~20, so 14/14 start-position
                     # frames read d1 empty. Those frames, changed-pixel fraction (cut at 0.20):
                     #   at 20: empty squares <= 0.06, occupied >= 0.45; at 30: 0.03 vs 0.12.
                     # Re-check with evaluate.py if pieces or lighting change.
SPECKLE_PX = 5        # changed-pixel specks narrower than this (px) are dropped before counting.
                      # Rig, Dec 2 evening: under the room light the dark squares' grain flickers
                      # past PIXEL_DIFF in scattered dots; empty f2 hit 0.28 changed and read
                      # "white" in 10/10 frames (lighting_f). Opening 5: 2/10; a piece is one
                      # solid blob. Weakest real piece (rook on dark h1) 0.33 -> 0.29; 7 px would
                      # take it to 0.24, too close to OCCUPIED_FRAC.
OCCUPIED_FRAC = 0.20  # fraction of a square's changed pixels above which it's occupied
WHITE_RATIO = 0.52    # darkest-10% changed-pixel brightness / local light-square brightness
                      # above which the square isn't a black piece (then white, or a shadow:
                      # WHITE_MIN_BRIGHTEN decides). Rig, Dec 2 evening, 478 pieces: black <= 0.39,
                      # white >= 0.66; shadows on empty squares 0.62-0.66.
WHITE_MIN_BRIGHTEN = 1.04  # a "white" square's brightest 10% / its own empty reference must reach
                      # this. A white piece always brightens part of its square; a shadow only
                      # darkens it. Rig, 2026-11-30 (starting position + 2 moves): white pieces
                      # 1.07-1.68, empty squares 0.92-1.05, the d7 shadow that read as a white
                      # piece 0.92. Without this, a shadowed empty light square reads "white".


def _gain_matched(live: np.ndarray, ref: np.ndarray) -> np.ndarray:
    """Scale live per channel so its median matches the reference's. Undoes auto-exposure and
    white-balance drift between the reference capture and now. The median ignores pieces as
    long as they cover well under half the board — 32 pieces on 60% crops is ~25%."""
    live = live.astype(np.float32)
    gain = np.median(ref.reshape(-1, 3), axis=0) / np.maximum(np.median(live.reshape(-1, 3), axis=0), 1)
    return live * gain


def _local_light_level(ref_lum: list[float]) -> list[float]:
    """Brightness of light (unoccupied-colour) squares around each square: itself if light,
    plus orthogonal neighbours that are light. Tracks the lighting falloff across the board."""
    levels = []
    for i in range(64):
        f, r = i % 8, i // 8
        near = [(f, r), (f - 1, r), (f + 1, r), (f, r - 1), (f, r + 1)]
        light = [ref_lum[nr * 8 + nf] for nf, nr in near
                 if 0 <= nf < 8 and 0 <= nr < 8 and (nf + nr) % 2 == 1]  # a1 is dark
        levels.append(float(np.mean(light)))
    return levels


def _margin_confidence(value: float, threshold: float, span: float) -> float:
    """0.5 at the threshold, rising linearly to 1.0 at `span` away from it. A heuristic until
    real confidence distributions exist — only its ordering matters to the retry rule (§3.5)."""
    return 0.5 + 0.5 * min(1.0, abs(value - threshold) / span)


def classify(live: np.ndarray, ref: np.ndarray,
             offsets: list[tuple[int, int]] | None = None) -> tuple[list[str], list[float]]:
    """(squares, confidence) for one warped BGR frame against the warped empty reference.
    Both lists are 64 long, a1-row-major. `offsets`: per-square crop shift toward where the
    piece's body appears (vision/geometry.lean_offsets); None samples square centres.

    Only a global gain is matched. Dec 2: fitting a brightness gradient from the empty squares
    was tried and dropped — the daylight drift near the h-file isn't planar, and the honest
    gain made a white queen on light d1 vanish (it differs from the empty square by ~14). A
    reference captured under the current light (vision/lighting.py) is the fix for drift."""
    ref_f = ref.astype(np.float32)
    return _classify_gained(_gain_matched(live.astype(np.float32), ref_f), ref_f, offsets)


def _classify_gained(live: np.ndarray, ref_f: np.ndarray,
                     offsets: list[tuple[int, int]] | None) -> tuple[list[str], list[float]]:
    """One classification pass over a frame already brightness-matched to the reference."""
    live_sq, ref_sq = slice_squares(live, offsets=offsets), slice_squares(ref_f, offsets=offsets)

    def lum(img: np.ndarray) -> np.ndarray:
        return img @ np.float32([0.114, 0.587, 0.299])  # BGR -> luma

    # Light level from the unshifted squares: a shifted crop can clip a neighbouring dark square.
    light_level = _local_light_level([float(lum(s).mean()) for s in slice_squares(ref_f)])

    squares, confidence = [], []
    for i, (lv, rf) in enumerate(zip(live_sq, ref_sq)):
        changed = np.linalg.norm(lv - rf, axis=2) > PIXEL_DIFF
        if SPECKLE_PX:
            changed = cv2.morphologyEx(changed.astype(np.uint8), cv2.MORPH_OPEN,
                                       np.ones((SPECKLE_PX, SPECKLE_PX), np.uint8)).astype(bool)
        frac = float(changed.mean())
        occ_conf = _margin_confidence(frac, OCCUPIED_FRAC, OCCUPIED_FRAC)
        if frac <= OCCUPIED_FRAC:
            squares.append(EMPTY)
            confidence.append(occ_conf)
            continue

        # The darkest tenth of the changed pixels, not the mean or median. A black piece always
        # has a truly dark body; its bright steel nut and pale shadow edge lift the middle of the
        # distribution, never the bottom. Rig, Dec 2: a black pawn on light d5 had median
        # 0.59-0.61 against the old 0.60 median cut and read "white", then "empty" by the shadow
        # rule; its darkest tenth 0.39. A shadow darkens evenly (darkest tenth >= 0.62), so it
        # still goes to the shadow rule below rather than reading "black".
        ratio = float(np.percentile(lum(lv)[changed], 10)) / max(light_level[i], 1.0)
        if ratio > WHITE_RATIO:
            brighten = float(np.percentile(lum(lv), 90)) / max(float(lum(rf).mean()), 1.0)
            if brighten < WHITE_MIN_BRIGHTEN:
                # Changed and bright-ish, but nothing got brighter than the empty square:
                # a shadow on an empty light square, not a white piece.
                squares.append(EMPTY)
                confidence.append(_margin_confidence(brighten, WHITE_MIN_BRIGHTEN, 0.1))
                continue
            squares.append(WHITE)
            confidence.append(min(occ_conf, _margin_confidence(ratio, WHITE_RATIO, 0.3),
                                  _margin_confidence(brighten, WHITE_MIN_BRIGHTEN, 0.1)))
        else:
            squares.append(BLACK)
            confidence.append(min(occ_conf, _margin_confidence(ratio, WHITE_RATIO, 0.3)))
    return squares, confidence


def vote(frames: list[tuple[list[str], list[float]]]) -> tuple[list[str], list[float]]:
    """Per-square majority over several classified frames (CLAUDE.md §3.6). Confidence is the
    mean over frames of each frame's confidence in the winning label; a frame that voted
    otherwise contributes 0, so disagreement lowers confidence and can trigger a re-scan."""
    squares, confidence = [], []
    for i in range(64):
        labels = [f[0][i] for f in frames]
        winner = max(set(labels), key=labels.count)
        squares.append(winner)
        confidence.append(sum(f[1][i] for f in frames if f[0][i] == winner) / len(frames))
    return squares, confidence
