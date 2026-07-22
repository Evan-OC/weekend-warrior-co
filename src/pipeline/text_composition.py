"""Pillow-based personalization overlay (renamed from `personalization_overlay.py`
during the 2026-07-08 endgame text-reliability fix; reverted 2026-07-09 back
to personalization-only). Ideogram renders the badge's top/bottom decorative
text directly again, integrated onto the shield/ribbon shapes (see
`src/agents/design_concept.py`'s `INTEGRATED_TEXT_CLAUSE_TEMPLATE`) — the
2026-07-08 endgame fix's all-text-in-Pillow approach produced visually
inferior badges (flat, low-contrast text competing with the illustration
instead of integrated into it) and was reverted after visual comparison. This
module now only overlays one thing onto the rembg-stripped Ideogram output:

- **Personalization zone** (optional) — a buyer/fixed name, horizontal and
  centered, positioned dynamically per design (see `detect_badge_bottom_y()`)
  rather than at a single fixed pixel band — a fixed band clipped the name
  against the ribbon on any badge whose illustration didn't happen to end
  exactly where the old constant assumed (2026-07-10 fix).

`compose_final_badge()` is the single entry point the orchestrator uses: it
takes the rembg-stripped illustration (badge text already baked in by
Ideogram) and optionally overlays a name, always starting fresh from the
untouched illustration (never compositing onto a previously-composed image),
so calling it once per fixed name (Track A variants) or with a sample name
(Track B/C's listing photo) never double-renders anything.

`render_curved_text_top()` (the endgame fix's deterministic top-arc renderer)
stays in this module, still covered by its own unit tests, but is unused by
`compose_final_badge()` — see its docstring.
"""

import math
from pathlib import Path
from typing import Optional

import numpy as np
from PIL import Image, ImageDraw, ImageFont

DEFAULT_FONT_PATH = Path("assets/fonts/BebasNeue-Bold.ttf")

CREAM: tuple[int, int, int, int] = (244, 235, 212, 255)  # #F4EBD4
WARM_BROWN: tuple[int, int, int, int] = (107, 66, 38, 255)  # #6B4226
NAVY: tuple[int, int, int, int] = (29, 53, 87, 255)  # #1D3557
# "Rust" — a bridge color BLUEPRINT §2 lists under BOTH sub-palettes at the
# same hex (`warm_rust` for woodsy, `rust` for nautical), so the underline
# flourish below never needs to branch on palette the way the name color does.
RUST: tuple[int, int, int, int] = (178, 90, 62, 255)  # #B25A3E

# Fixed geometry (BLUEPRINT §2 / task spec) — assumes a 1024x1024 canvas,
# which is what IdeogramClient.generate() always requests (ASPECT_1_1).
TOP_ARC_CENTER: tuple[int, int] = (512, 900)
TOP_ARC_RADIUS = 680
TOP_ARC_ANGLE_DEG = 85.0
TOP_MAX_FONT_SIZE = 96

PERSONALIZATION_ZONE_WIDTH_PX = 500
PERSONALIZATION_ZONE_HEIGHT_PX = 80

# detect_badge_bottom_y() safety bounds (2026-07-10 fix) — a badge detected
# outside this range clamps to the nearer edge: below MIN_BADGE_BOTTOM_Y, a
# name would sit disconnected, floating far under a small badge; above
# MAX_BADGE_BOTTOM_Y, there's no safe room left below it on the 1024-tall
# canvas.
MIN_BADGE_BOTTOM_Y = 700
MAX_BADGE_BOTTOM_Y = 950
# Gap between the detected badge bottom and where personalization text starts.
PERSONALIZATION_MARGIN_PX = 40

# A row needs at least this many opaque pixels to count as real badge
# content — filters out isolated rembg "halo" artifacts (a stray opaque
# pixel or two left behind near the edge of the cutout) that would otherwise
# drag the detected bottom down toward the bottom of the canvas.
_MIN_OPAQUE_PIXELS_PER_ROW = 5
_HALO_ALPHA_THRESHOLD = 30

MIN_FONT_SIZE = 8
MAX_FONT_SIZE_SEARCH = 600

# The fraction of the available arc angle / zone width text should target —
# leaves a small margin so autoscaled text doesn't touch the edge of its zone.
ARC_FILL_FRACTION = 0.9

# Bookend dots + underline flourish around/under the personalization name —
# visual integration polish so it reads as part of the badge rather than a
# plain caption pasted underneath it.
_PERSONALIZATION_BOOKEND = "•"  # •
# Dot glyphs are rendered at their own, smaller font size — a fraction of the
# NAME's own rendered text height, not the same size as the name.
_BOOKEND_SIZE_FRACTION = 0.30
_BOOKEND_GAP_PX = 14
# Width budget reserved for both dots + their gaps, taken out of max_width_px
# before the name itself is autoscaled, so the whole "• NAME •" assembly —
# not just the name — fits within the zone.
_BOOKEND_WIDTH_RESERVE_FRACTION = 0.20
_UNDERLINE_MARGIN_PX = 6
_UNDERLINE_THICKNESS_PX = 3
_UNDERLINE_WIDTH_FRACTION = 0.3

_PALETTE_TEXT_COLORS: dict[str, tuple[int, int, int, int]] = {
    "woodsy": WARM_BROWN,
    "nautical": NAVY,
}


def _hex_to_rgba(hex_code: str, alpha: int = 255) -> tuple[int, int, int, int]:
    h = hex_code.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), alpha)


def _personalization_text_color(palette: str) -> tuple[int, int, int, int]:
    """warm_brown for woodsy badges, navy for nautical ones (BLUEPRINT §2) —
    falls back to warm_brown for an unrecognized palette name rather than
    raising, since a wrong-but-reasonable color beats crashing the compose
    step over a bad/missing lane palette string."""
    return _PALETTE_TEXT_COLORS.get(palette, WARM_BROWN)


def detect_badge_bottom_y(image_path: Path) -> int:
    """Y-coordinate of the last row containing meaningful badge content in
    the (rembg-stripped, transparent-background) image at `image_path`.

    A row counts as badge content only if it has at least
    `_MIN_OPAQUE_PIXELS_PER_ROW` pixels with alpha > `_HALO_ALPHA_THRESHOLD`
    — a lone stray opaque pixel (an rembg halo artifact near the cutout
    edge) isn't enough to drag the detected bottom down toward it.

    Clamped to `[MIN_BADGE_BOTTOM_Y, MAX_BADGE_BOTTOM_Y]`: badges outside
    this range are either too small (text would look disconnected, floating
    far below) or too tall (no room left below). Returns
    `MIN_BADGE_BOTTOM_Y` if no row has enough opaque pixels at all.
    """
    image = Image.open(image_path).convert("RGBA")
    alpha = np.asarray(image)[:, :, 3]
    opaque_pixels_per_row = np.count_nonzero(alpha > _HALO_ALPHA_THRESHOLD, axis=1)
    qualifying_rows = np.nonzero(opaque_pixels_per_row >= _MIN_OPAQUE_PIXELS_PER_ROW)[0]
    if qualifying_rows.size == 0:
        return MIN_BADGE_BOTTOM_Y
    bottom_y = int(qualifying_rows[-1])
    return min(max(bottom_y, MIN_BADGE_BOTTOM_Y), MAX_BADGE_BOTTOM_Y)


def personalization_zone_top_y(image_path: Path) -> int:
    """`detect_badge_bottom_y(image_path) + PERSONALIZATION_MARGIN_PX`,
    clamped to `MAX_BADGE_BOTTOM_Y` so the margin itself can never push the
    zone past the same safety ceiling the detection uses.

    The single shared coordinate `compose_final_badge()` (Track A, via
    Pillow) and `src/agents/listing_writer.py` (Track B/C's Printify runtime
    overlay zone) both derive from — Pillow and Printify's overlay engine
    MUST agree on position, or a buyer-typed name lands somewhere different
    from where our own sample-name renders showed it.
    """
    return min(detect_badge_bottom_y(image_path) + PERSONALIZATION_MARGIN_PX, MAX_BADGE_BOTTOM_Y)


def _autoscaled_font_size(
    draw: ImageDraw.ImageDraw,
    text: str,
    font_path: Path,
    max_width_px: float,
    max_height_px: float,
) -> int:
    """Largest font size (down to MIN_FONT_SIZE) whose rendered bounding box
    fits within both max_width_px and max_height_px — searched from
    MAX_FONT_SIZE_SEARCH downward so a short string grows to fill the width
    target and a long one shrinks to respect it, both still capped by the
    zone-height ceiling."""
    for size in range(MAX_FONT_SIZE_SEARCH, MIN_FONT_SIZE, -1):
        font = ImageFont.truetype(str(font_path), size)
        bbox = draw.textbbox((0, 0), text, font=font)
        text_width = bbox[2] - bbox[0]
        text_height = bbox[3] - bbox[1]
        if text_width <= max_width_px and text_height <= max_height_px:
            return size
    return MIN_FONT_SIZE


def _render_straight_text(
    canvas: Image.Image,
    text: str,
    zone_y: tuple[int, int],
    max_width_px: float,
    fill_color: tuple[int, int, int, int],
    font_path: Path = DEFAULT_FONT_PATH,
) -> Optional[tuple[float, float, float, float]]:
    """Horizontal, centered text autoscaled to fit within `zone_y` (a
    (top, bottom) pixel band) and `max_width_px`. The personalization zone's
    renderer. Returns the absolute `(x0, y0, x1, y1)` bounding box actually
    drawn (so callers can add decoration relative to it, e.g. an underline
    flourish), or `None` if `text` was empty and nothing was drawn."""
    if not text:
        return None
    width, _ = canvas.size
    zone_top, zone_bottom = zone_y
    max_height_px = zone_bottom - zone_top

    draw = ImageDraw.Draw(canvas)
    font_size = _autoscaled_font_size(draw, text, font_path, max_width_px, max_height_px)
    font = ImageFont.truetype(str(font_path), font_size)

    bbox = draw.textbbox((0, 0), text, font=font)
    text_width = bbox[2] - bbox[0]
    text_height = bbox[3] - bbox[1]

    x = (width - text_width) / 2 - bbox[0]
    y = zone_top + (max_height_px - text_height) / 2 - bbox[1]
    draw.text((x, y), text, font=font, fill=fill_color)
    return (x + bbox[0], y + bbox[1], x + bbox[2], y + bbox[3])


def _arc_font_size(
    text: str, font_path: Path, arc_radius: int, arc_angle_deg: float, max_font_size: int
) -> int:
    """Binary search (MIN_FONT_SIZE..max_font_size) for the largest font size
    whose total angular width — text width divided by arc_radius, converted
    to degrees — fits within `arc_angle_deg * ARC_FILL_FRACTION`."""
    scratch_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    target_angle_rad = math.radians(arc_angle_deg * ARC_FILL_FRACTION)

    def _angle_for(size: int) -> float:
        font = ImageFont.truetype(str(font_path), size)
        spacing = size * 0.15
        widths = [scratch_draw.textlength(ch, font=font) for ch in text]
        total_width = sum(widths) + spacing * max(len(text) - 1, 0)
        return total_width / arc_radius

    lo, hi = MIN_FONT_SIZE, max_font_size
    best = MIN_FONT_SIZE
    while lo <= hi:
        mid = (lo + hi) // 2
        if _angle_for(mid) <= target_angle_rad:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def render_curved_text_top(
    canvas: Image.Image,
    text: str,
    arc_center: tuple[int, int],
    arc_radius: int,
    arc_angle_deg: float = 80.0,
    font_path: Path = DEFAULT_FONT_PATH,
    max_font_size: int = 96,
    fill_color: tuple[int, int, int, int] = CREAM,
) -> None:
    """Render `text` along a curved arc at the top of the badge, mutating
    `canvas` in place. `arc_center` sits below the canvas (near its bottom),
    so the arc's apex — where the text sits at its highest point — is above
    it, curving down and away on both sides (the classic vintage-badge
    "rainbow" top-arc look).

    Font size is binary-searched so the text fills ~90% of `arc_angle_deg`
    (see `_arc_font_size`). Each character is rendered to its own small
    transparent tile, rotated with `Image.rotate` so its "up" direction
    points radially outward from `arc_center`, then alpha-composited onto
    `canvas` at its arc position (`math.sin`/`math.cos`).

    Deprecated pending future use (2026-07-09 revert): `compose_final_badge()`
    no longer calls this — Ideogram renders the top/bottom badge text directly
    again (see `src/agents/design_concept.py`'s `INTEGRATED_TEXT_CLAUSE_TEMPLATE`).
    Kept in this module, still covered by its own unit tests, in case a
    future fix needs deterministic top-arc rendering again.
    """
    if not text:
        return

    font_size = _arc_font_size(text, font_path, arc_radius, arc_angle_deg, max_font_size)
    font = ImageFont.truetype(str(font_path), font_size)
    scratch_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    spacing = font_size * 0.15

    widths = [scratch_draw.textlength(ch, font=font) for ch in text]
    total_width = sum(widths) + spacing * max(len(text) - 1, 0)
    total_angle = total_width / arc_radius  # radians

    cx, cy = arc_center
    cursor_angle = -total_angle / 2  # left edge of the arc, radians from "straight up"

    for ch, w in zip(text, widths):
        char_angle = cursor_angle + (w / 2) / arc_radius

        x = cx + arc_radius * math.sin(char_angle)
        y = cy - arc_radius * math.cos(char_angle)

        bbox = scratch_draw.textbbox((0, 0), ch, font=font)
        char_w = bbox[2] - bbox[0]
        char_h = bbox[3] - bbox[1]
        # Generous square tile so rotation never clips the glyph.
        tile_size = int(max(char_w, char_h, 1) * 2.2) + 4
        tile = Image.new("RGBA", (tile_size, tile_size), (0, 0, 0, 0))
        tile_draw = ImageDraw.Draw(tile)
        tile_draw.text(
            (tile_size / 2 - char_w / 2 - bbox[0], tile_size / 2 - char_h / 2 - bbox[1]),
            ch,
            font=font,
            fill=fill_color,
        )

        rotation_deg = math.degrees(char_angle)
        rotated = tile.rotate(-rotation_deg, resample=Image.Resampling.BICUBIC, expand=True)

        paste_x = int(round(x - rotated.width / 2))
        paste_y = int(round(y - rotated.height / 2))
        canvas.alpha_composite(rotated, (paste_x, paste_y))

        cursor_angle = char_angle + (w / 2) / arc_radius + spacing / arc_radius


def _draw_underline_flourish(
    canvas: Image.Image, text_bbox: tuple[float, float, float, float]
) -> None:
    """A thin rust-colored decorative line centered under the personalization
    text, `_UNDERLINE_WIDTH_FRACTION` of the text's own drawn width — visual
    integration polish so the name reads as part of the badge rather than a
    plain caption pasted underneath it."""
    x0, _y0, x1, y1 = text_bbox
    center_x = (x0 + x1) / 2
    line_half_width = (x1 - x0) * _UNDERLINE_WIDTH_FRACTION / 2
    line_y = y1 + _UNDERLINE_MARGIN_PX
    ImageDraw.Draw(canvas).line(
        (center_x - line_half_width, line_y, center_x + line_half_width, line_y),
        fill=RUST,
        width=_UNDERLINE_THICKNESS_PX,
    )


def _render_personalization_text(
    canvas: Image.Image,
    name: str,
    zone_y: tuple[int, int],
    max_width_px: float,
    fill_color: tuple[int, int, int, int],
    font_path: Path = DEFAULT_FONT_PATH,
) -> Optional[tuple[float, float, float, float]]:
    """Renders `name` centered in `zone_y` via `_render_straight_text`
    (reserving `_BOOKEND_WIDTH_RESERVE_FRACTION` of `max_width_px` up front so
    the bookends below still fit), then bookends it with small dot glyphs
    sized `_BOOKEND_SIZE_FRACTION` of the NAME's own rendered text height —
    "• NAME •" with visibly smaller dots, not one same-size string. Because
    `_render_straight_text` always centers on the full canvas width, and both
    dots are the same size with the same gap, adding them symmetrically on
    either side of the name keeps the whole assembly centered too.

    Returns the absolute `(x0, y0, x1, y1)` bounding box of the whole
    assembly (dots included), or `None` if `name` was empty.
    """
    if not name:
        return None

    name_max_width_px = max_width_px * (1 - _BOOKEND_WIDTH_RESERVE_FRACTION)
    name_bbox = _render_straight_text(canvas, name, zone_y, name_max_width_px, fill_color, font_path)
    if name_bbox is None:
        return None
    name_x0, name_y0, name_x1, name_y1 = name_bbox
    name_center_y = (name_y0 + name_y1) / 2
    name_height = name_y1 - name_y0

    dot_font_size = max(MIN_FONT_SIZE, round(name_height * _BOOKEND_SIZE_FRACTION))
    dot_font = ImageFont.truetype(str(font_path), dot_font_size)
    draw = ImageDraw.Draw(canvas)
    dot_bbox = draw.textbbox((0, 0), _PERSONALIZATION_BOOKEND, font=dot_font)
    dot_width = dot_bbox[2] - dot_bbox[0]
    dot_height = dot_bbox[3] - dot_bbox[1]

    dot_y = name_center_y - dot_height / 2 - dot_bbox[1]
    left_dot_x = name_x0 - _BOOKEND_GAP_PX - dot_width - dot_bbox[0]
    right_dot_x = name_x1 + _BOOKEND_GAP_PX - dot_bbox[0]
    draw.text((left_dot_x, dot_y), _PERSONALIZATION_BOOKEND, font=dot_font, fill=fill_color)
    draw.text((right_dot_x, dot_y), _PERSONALIZATION_BOOKEND, font=dot_font, fill=fill_color)

    x0 = name_x0 - _BOOKEND_GAP_PX - dot_width
    x1 = name_x1 + _BOOKEND_GAP_PX + dot_width
    y0 = min(name_y0, dot_y + dot_bbox[1])
    y1 = max(name_y1, dot_y + dot_bbox[1] + dot_height)
    return (x0, y0, x1, y1)


def compose_final_badge(
    illustration_path: Path,
    personalization_text: Optional[str],
    output_path: Path,
    palette: str,
) -> None:
    """Final composite: the rembg-stripped Ideogram illustration (badge text
    already integrated by Ideogram) plus an optional personalization name, in
    Bebas Neue Bold, bookended with smaller dots and underlined with a rust
    flourish. Always starts fresh from `illustration_path` — never from a
    previously-composed image — so this can be called once with
    `personalization_text=None` (for QC / print_base) and again per name
    without double-rendering anything.

    The zone is positioned per design, not at a single fixed pixel band: see
    `personalization_zone_top_y()`. `palette` is the design's lane palette
    name ("woodsy" | "nautical", see `_personalization_text_color()`), not a
    hex-code dict — pass `winner.ideogram_prompt.palette` from
    `src/pipeline/orchestrator.py`, not a `_palette_hex_map()` lookup.
    """
    canvas = Image.open(illustration_path).convert("RGBA")

    if personalization_text:
        zone_top = personalization_zone_top_y(illustration_path)
        zone = (zone_top, zone_top + PERSONALIZATION_ZONE_HEIGHT_PX)
        color = _personalization_text_color(palette)
        text_bbox = _render_personalization_text(
            canvas, personalization_text, zone, PERSONALIZATION_ZONE_WIDTH_PX, color
        )
        if text_bbox is not None:
            _draw_underline_flourish(canvas, text_bbox)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path)
