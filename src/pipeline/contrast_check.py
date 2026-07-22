"""Deterministic text/background contrast analysis (2026-07-09 revert layer).

Context: `src/agents/design_concept.py` reverted to asking Ideogram to render
the badge's top/bottom text directly, integrated onto the shield/ribbon
shapes, because Ideogram-integrated text looked significantly better than the
2026-07-08 endgame fix's all-Pillow rendering. The trade-off is that Ideogram
occasionally renders text with poor contrast against its background (the
"cream text on a cream shield" failure mode) — a defect a human notices
instantly but that isn't guaranteed to fail Claude's own vision-based QC pass.
This module is a mathematical, non-AI backstop: OCR-locate every text region,
sample its actual ink color against its surrounding background color, convert
both to CIE Lab, and compute the perceptual color distance (Delta E). Cheap,
deterministic, and runs before QC Judge ever sees the candidate (see
`src/pipeline/orchestrator.py`).

Fails open (returns `(True, [])`) whenever OCR can't run at all — a missing
`tesseract` binary or any other OCR-layer failure — rather than rejecting
every candidate on an environment problem; QC Judge's own vision-based
`text_contrast_adequate` hard-fail rule (see `src/agents/qc_judge.py`) is the
fallback layer for whatever this check can't run.
"""

import shutil
from pathlib import Path

import numpy as np
import pytesseract
from PIL import Image

DEFAULT_MIN_DELTA_E = 40.0

# Below this per-word OCR confidence (0-100, tesseract's own scale), a
# detection is treated as noise rather than real text worth checking.
_OCR_MIN_CONFIDENCE = 60

# How far outside a text region's bounding box to sample as "background" —
# wide enough to clear anti-aliased glyph edges, narrow enough to stay inside
# the same badge shape the text sits on.
_BACKGROUND_MARGIN_PX = 12

# D65 reference white (CIE Lab).
_XN, _YN, _ZN = 95.047, 100.0, 108.883


def tesseract_available() -> bool:
    """True if the `tesseract` binary is on PATH. As a side effect, pins
    `pytesseract.pytesseract.tesseract_cmd` to the exact resolved path, so a
    later `pytesseract.image_to_data()` call can't independently re-resolve
    (and disagree with) a bare `"tesseract"` string."""
    path = shutil.which("tesseract")
    if path is None:
        return False
    pytesseract.pytesseract.tesseract_cmd = path
    return True


def _srgb_to_lab(rgb: np.ndarray) -> np.ndarray:
    """sRGB (0-255, any shape ending in 3) -> CIE Lab, D65 white point."""
    c = rgb.astype(np.float64) / 255.0
    linear = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    r, g, b = linear[..., 0], linear[..., 1], linear[..., 2]

    x = (r * 0.4124 + g * 0.3576 + b * 0.1805) * 100.0 / _XN
    y = (r * 0.2126 + g * 0.7152 + b * 0.0722) * 100.0 / _YN
    z = (r * 0.0193 + g * 0.1192 + b * 0.9505) * 100.0 / _ZN

    delta = 6.0 / 29.0

    def _f(t: np.ndarray) -> np.ndarray:
        return np.where(t > delta**3, np.cbrt(t), t / (3 * delta**2) + 4.0 / 29.0)

    fx, fy, fz = _f(x), _f(y), _f(z)
    lightness = 116.0 * fy - 16.0
    a = 500.0 * (fx - fy)
    b_ = 200.0 * (fy - fz)
    return np.stack([lightness, a, b_], axis=-1)


def _delta_e(color_a: np.ndarray, color_b: np.ndarray) -> float:
    lab_a, lab_b = _srgb_to_lab(color_a), _srgb_to_lab(color_b)
    return float(np.linalg.norm(lab_a - lab_b))


def _text_ink_color(patch: np.ndarray, background_luma: float) -> np.ndarray:
    """Proxy for glyph ink color: the darkest pixels in `patch` if the
    surrounding background is light, or the lightest pixels if it's dark —
    the bounding box is mostly background with the glyph strokes as the
    minority, extreme-luma pixels."""
    # Elementwise multiply + sum, not `@`/`.dot()`: mathematically identical
    # for this (N, 3) x (3,) case, but avoids routing through Accelerate's
    # BLAS gemv path, which spuriously raises divide-by-zero/overflow/invalid
    # RuntimeWarnings on macOS/arm64 + numpy 2.0.2 for this exact
    # slice-then-reshape input shape (verified: the `@` result is numerically
    # correct despite the warnings — this is a benign upstream quirk, not a
    # real error — but the warning noise is worth avoiding).
    luma = (patch.astype(np.float64) * np.array([0.299, 0.587, 0.114])).sum(axis=-1)
    if background_luma >= 128.0:
        mask = luma <= np.percentile(luma, 10)
    else:
        mask = luma >= np.percentile(luma, 90)
    if not mask.any():
        mask = np.ones(len(patch), dtype=bool)
    return patch[mask].mean(axis=0)


def _background_color(arr: np.ndarray, bbox: tuple[int, int, int, int]) -> np.ndarray:
    """Mean color of the ring of pixels just outside `bbox` (a text region's
    bounding box), excluding the bbox itself — a proxy for the shape/color
    the text sits on."""
    height, width = arr.shape[:2]
    x, y, w, h = bbox
    x0, y0 = max(x - _BACKGROUND_MARGIN_PX, 0), max(y - _BACKGROUND_MARGIN_PX, 0)
    x1, y1 = min(x + w + _BACKGROUND_MARGIN_PX, width), min(y + h + _BACKGROUND_MARGIN_PX, height)

    mask = np.ones((y1 - y0, x1 - x0), dtype=bool)
    inner_y0, inner_y1 = y - y0, y + h - y0
    inner_x0, inner_x1 = x - x0, x + w - x0
    mask[max(inner_y0, 0) : max(inner_y1, 0), max(inner_x0, 0) : max(inner_x1, 0)] = False

    ring = arr[y0:y1, x0:x1][mask]
    if ring.size == 0:
        return arr[y:y+h, x:x+w].reshape(-1, 3).mean(axis=0)
    return ring.mean(axis=0)


def analyze_text_contrast(
    image_path: Path,
    min_delta_e: float = DEFAULT_MIN_DELTA_E,
) -> tuple[bool, list[dict]]:
    """For each text region OCR detects in the image at `image_path`: sample
    its ink color, sample the background color just outside its bounding
    box, convert both to CIE Lab, and compute Delta E (perceptual color
    distance). A region fails if its Delta E is below `min_delta_e`.

    Returns `(all_regions_pass, regions)`, where each region dict is
    `{"text": str, "delta_e": float, "pass": bool}`. Fails open — returns
    `(True, [])` — if tesseract is unavailable or OCR/image loading raises
    for any other reason; QC Judge's own vision-based contrast check is the
    fallback layer for whatever this can't evaluate.
    """
    if not tesseract_available():
        return True, []

    try:
        image = Image.open(image_path).convert("RGB")
        arr = np.asarray(image)
        data = pytesseract.image_to_data(image, output_type=pytesseract.Output.DICT)
    except Exception:
        return True, []

    regions: list[dict] = []
    all_pass = True
    for i, raw_text in enumerate(data["text"]):
        text = raw_text.strip()
        if not text:
            continue
        try:
            confidence = int(float(data["conf"][i]))
        except (ValueError, TypeError):
            continue
        if confidence < _OCR_MIN_CONFIDENCE:
            continue

        x, y, w, h = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
        if w <= 0 or h <= 0:
            continue

        text_patch = arr[y : y + h, x : x + w].reshape(-1, 3)
        if text_patch.size == 0:
            continue

        background_color = _background_color(arr, (x, y, w, h))
        background_luma = float(background_color @ np.array([0.299, 0.587, 0.114]))
        text_color = _text_ink_color(text_patch, background_luma)

        delta_e = _delta_e(text_color, background_color)
        region_pass = delta_e >= min_delta_e
        all_pass = all_pass and region_pass
        regions.append({"text": text, "delta_e": round(delta_e, 2), "pass": region_pass})

    return all_pass, regions
