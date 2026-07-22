"""Local mug mockup compositing (2026-07-19) — replaces the SudoMock
integration (removed same day: their public template library had no real
PSD file behind any of its 18 mug listings, verified live via `has_psd:
false`/`download_count: 0` on every one). Evan bought a real 21-mockup PSD
bundle instead; `assets/mockup_templates/templates.json` is a one-time
extraction (background photo + design-placement geometry per template, via
`psd-tools`) of that bundle — this module composites the approved,
print-ready badge onto each template's background photo locally, no
third-party API, no per-render cost, no watermark.

Two things had to be gotten right, both verified against a real rendered
comparison before shipping (2026-07-19, against the bundle's own
"hoo-ho-ho" reference PNG for Mug 02):

1. **Scale must match the real product, not "fill the mockup's placement
   box."** The badge is composited using the EXACT same pixels Printify
   prints (`print_ready_path`'s non-transparent bounding box, i.e. what
   `src/pipeline/print_canvas.py` already produced) and scaled by the exact
   same badge-height : print-area-height ratio the real mug has — not an
   independently-guessed fit. An earlier draft that just fit the badge to
   the template's placement box came out visibly larger than reality.
2. **The curve must be approximated, not skipped.** A flat design pasted
   onto a photographed cylindrical mug without any warp looks like a flat
   sticker, not printed ink. Of the original 21 templates, only 3 used
   Photoshop's `warpCylinder` preset (a well-defined cylindrical projection,
   replicated exactly by `_cylinder_warp_x`); 2 used no warp at all (flat,
   fine as-is); the remaining 16 used Photoshop's fully custom bezier-mesh
   warp (`warpCustom`), which is NOT replicated exactly here — implementing
   Photoshop's proprietary mesh-warp math was judged too large/uncertain a
   lift for the payoff. Instead, each `warpCustom` template's actual mesh
   deviation was measured (see the one-time extraction script referenced in
   HANDOFF.md) and converted into a calibrated `theta_max` for the same
   `_cylinder_warp_x` approximation used for real cylinder warps — visually
   reasonable given the measured deviations were consistently mild
   (edge-column compression, not dramatic reshaping), not pixel-exact.
   (2026-07-21: `mug_02`, `mug_04`, `mug_14`, `mug_34`, `mug_37`, and
   `mug_38` were all permanently removed from `templates.json` the same
   day — each one's background photo depicts a different mug than the
   shop's actual 11oz ceramic product, found across two different live
   listings' actual uploaded photos. Active pool is now **14 templates**:
   1 `warpCylinder`, 2 no-warp, 11 `warpCustom`.)
"""

import logging
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops

from src.models.mockup import DEFAULT_ASSETS_DIR, MockupTemplate

logger = logging.getLogger(__name__)


def _cylinder_warp_x(design_rgba: Image.Image, theta_max: float) -> Image.Image:
    """Approximates a cylindrical wrap: columns near the horizontal edges of
    `design_rgba` compress (a flat design's edges foreshorten as a
    cylindrical surface curves away from the camera), while the center stays
    essentially unchanged. `theta_max` (radians) is the half-angle of the
    visible arc — larger means a more pronounced curve. `theta_max <= 0`
    returns the input unchanged (used for templates with no warp at all)."""
    if theta_max <= 0:
        return design_rgba

    src = np.array(design_rgba)
    h, w = src.shape[:2]
    xs = np.linspace(-1, 1, w)
    # Inverse map: for each output column (normalized -1..1), find which
    # source column (normalized -1..1) it should sample from.
    u_src = np.arcsin(np.clip(xs * np.sin(theta_max), -1, 1)) / theta_max
    src_x = ((u_src + 1) / 2 * (w - 1)).round().astype(int)
    src_x = np.clip(src_x, 0, w - 1)
    return Image.fromarray(src[:, src_x])


def composite_mockup(
    print_ready_path: Path,
    template: MockupTemplate,
    output_path: Path,
    assets_dir: Path = DEFAULT_ASSETS_DIR,
) -> None:
    """Composites the real print-ready badge (see module docstring — the
    exact file Printify prints, not a re-derived approximation) onto
    `template`'s background photo, applying the calibrated cylinder-warp
    approximation and a MULTIPLY blend (matching every template PSD's own
    blend mode — lets the mug photo's highlights/shading show through so the
    result reads as printed ink, not a flat sticker). Writes the result to
    `output_path`.

    Raises `FileNotFoundError` if `print_ready_path` or the template's
    background image can't be opened — both are expected to exist by the
    time this is called; a missing print-ready file is a caller bug, and a
    missing background image means `assets/mockup_templates/` is out of
    sync with its manifest. Callers processing a batch of templates (see
    `composite_mockups`) should catch this per-template rather than letting
    one bad asset block the rest."""
    background_path = assets_dir / template.background_image
    bg = Image.open(background_path).convert("RGB")
    print_ready = Image.open(print_ready_path).convert("RGBA")
    print_area_height = print_ready.height

    bbox = print_ready.getbbox()
    if bbox is None:
        raise ValueError(f"{print_ready_path} has no non-transparent content to composite")
    badge_crop = print_ready.crop(bbox)
    badge_height_real = bbox[3] - bbox[1]

    x0, y0, x1, y1 = template.quad
    box_w, box_h = int(x1 - x0), int(y1 - y0)

    # Preserve the exact same badge-height : print-area-height ratio the
    # real product has (see module docstring point 1).
    real_ratio = badge_height_real / print_area_height
    target_h = max(1, round(box_h * real_ratio))
    scale = target_h / badge_crop.height
    target_w = max(1, round(badge_crop.width * scale))
    badge_fit = badge_crop.resize((target_w, target_h), Image.Resampling.LANCZOS)

    warped = _cylinder_warp_x(badge_fit, template.theta_max)

    paste_x = int(x0 + (box_w - target_w) / 2)
    paste_y = int(y0 + (box_h - target_h) / 2)

    design_layer = Image.new("RGBA", bg.size, (0, 0, 0, 0))
    design_layer.paste(warped, (paste_x, paste_y), warped)

    design_rgb = Image.new("RGB", bg.size, (255, 255, 255))
    design_rgb.paste(warped, (paste_x, paste_y), warped)
    multiplied = ImageChops.multiply(bg, design_rgb)

    alpha_mask = design_layer.split()[3]
    result = Image.composite(multiplied, bg, alpha_mask)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    result.save(output_path)


def composite_mockups(
    print_ready_path: Path,
    templates: list[MockupTemplate],
    output_dir: Path,
    assets_dir: Path = DEFAULT_ASSETS_DIR,
) -> list[Path]:
    """Runs `composite_mockup()` for each template, writing
    `output_dir/{template.label}.png`. Fail-open per template — a missing or
    corrupt background asset skips just that template (logged) rather than
    losing the whole batch, same contract as `wait_for_mockups()`/
    `SudoMockClient.render_mockups()`'s replacement of this module."""
    output_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for template in templates:
        out_path = output_dir / f"{template.label}.png"
        try:
            composite_mockup(print_ready_path, template, out_path, assets_dir=assets_dir)
            results.append(out_path)
        except (FileNotFoundError, ValueError) as exc:
            logger.warning("Skipping mockup template %r: %s", template.label, exc)
    return results
