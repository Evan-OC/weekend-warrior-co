"""Print-area canvas compositing (2026-07-12 fix).

Context: the first live publish shipped a design that didn't fit the mug
correctly. Every composed badge (`src/pipeline/text_composition.py`'s
`compose_final_badge()`) is a fixed 1024x1024 square, but our mug blueprint
(live-verified via `GET /catalog/blueprints/{blueprint_id}/
print_providers/{provider_id}/variants.json`) reports exactly ONE print
placeholder, position `"front"` — a single wide dye-sublimation wrap canvas
(2475x1155px on blueprint 478/provider 29 "Monster Digital", migrated
2026-07-26 from blueprint 68/provider 1's 2700x1120px after provider 1 went
out of stock — see HANDOFF.md), not a separate small "emblem" print area. The
exact size is read dynamically per variant, never hardcoded. Printify has no
blueprint-level concept of "print just a small badge on the visible face" —
that's a design decision this pipeline has to make itself by pre-compositing
the square badge onto a canvas already sized to the real print area, with
transparent margins, before upload. Uploading the bare 1024x1024 square let
Printify's own default placement (`PlaceholderImage.x/y/scale`) center-crop
or distort it against the much wider real canvas.

This module owns exactly that: `compose_print_ready_image()` takes the
already-composed badge and produces a new image at the real print-area
pixel size, with the badge scaled uniformly (never stretched off-square) so
it occupies `badge_area_pct` of the print area's height (matching
`config/shop_brand.yaml`'s `composition.badge_area_pct_of_mug_print_area` —
the same "how big is the badge relative to its canvas" rule already used
elsewhere in this brand's design system), centered both horizontally and
vertically. Once the uploaded image already matches the print area 1:1,
`PlaceholderImage`'s default `x=0.5, y=0.5, scale=1.0` place it with no
further transform needed — see `src/pipeline/orchestrator.py`'s
`_publish_to_printify()`.
"""

from pathlib import Path

from PIL import Image

# Matches config/shop_brand.yaml's composition.badge_area_pct_of_mug_print_area
# — kept in sync manually (not imported from config) so this module has no
# dependency on src/models/config.py; callers with a loaded ShopBrand should
# pass its real value explicitly (see orchestrator.py).
DEFAULT_BADGE_AREA_PCT = 0.70


def compose_print_ready_image(
    badge_path: Path,
    output_path: Path,
    print_area_width: int,
    print_area_height: int,
    badge_area_pct: float = DEFAULT_BADGE_AREA_PCT,
) -> None:
    """Composites the square badge at `badge_path` onto a transparent
    `print_area_width` x `print_area_height` canvas — Printify's real,
    per-blueprint print-area pixel size (see module docstring) — scaled
    uniformly so its height equals `badge_area_pct` of the print area's
    height, then centered on both axes. The output IS the file to upload to
    Printify: since it already matches the print area's exact dimensions,
    `PlaceholderImage`'s default `x=0.5, y=0.5, scale=1.0` place it correctly
    with no further Printify-side transform needed.

    Never stretches the badge to fill the wide canvas non-uniformly (that
    would distort a square vintage badge into an oval) — the badge keeps its
    own aspect ratio and the rest of the canvas stays transparent, landing
    it on the mug's visible face rather than wrapping or cropping.
    """
    badge = Image.open(badge_path).convert("RGBA")

    target_height = max(1, round(print_area_height * badge_area_pct))
    scale = target_height / badge.height
    target_width = max(1, round(badge.width * scale))
    resized_badge = badge.resize((target_width, target_height), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (print_area_width, print_area_height), (0, 0, 0, 0))
    paste_x = (print_area_width - target_width) // 2
    paste_y = (print_area_height - target_height) // 2
    canvas.alpha_composite(resized_badge, (paste_x, paste_y))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path)
