from pathlib import Path

import numpy as np
from PIL import Image

from src.pipeline.print_canvas import DEFAULT_BADGE_AREA_PCT, compose_print_ready_image


def _opaque_bbox(image_path: Path) -> tuple[int, int, int, int]:
    """(left, top, right, bottom) of the opaque-pixel bounding box, inclusive."""
    with Image.open(image_path) as img:
        alpha = np.asarray(img.convert("RGBA"))[:, :, 3]
    rows = np.any(alpha > 0, axis=1)
    cols = np.any(alpha > 0, axis=0)
    top, bottom = np.where(rows)[0][[0, -1]]
    left, right = np.where(cols)[0][[0, -1]]
    return int(left), int(top), int(right), int(bottom)


def _square_badge(path: Path, size: int = 1024, color: tuple = (200, 100, 50, 255)) -> None:
    Image.new("RGBA", (size, size), color).save(path)


# --- dimensions -----------------------------------------------------------------


def test_output_matches_print_area_dimensions_exactly(tmp_path):
    badge = tmp_path / "badge.png"
    _square_badge(badge)
    output = tmp_path / "print_ready.png"

    compose_print_ready_image(badge, output, print_area_width=2700, print_area_height=1120)

    with Image.open(output) as img:
        assert img.size == (2700, 1120)
        assert img.mode == "RGBA"


def test_output_matches_print_area_dimensions_for_a_different_size(tmp_path):
    """Not hardcoded to blueprint 68's specific numbers — any real print
    area Printify reports must be honored exactly."""
    badge = tmp_path / "badge.png"
    _square_badge(badge)
    output = tmp_path / "print_ready.png"

    compose_print_ready_image(badge, output, print_area_width=1800, print_area_height=1800)

    with Image.open(output) as img:
        assert img.size == (1800, 1800)


# --- centering + sizing -----------------------------------------------------------


def test_badge_centered_horizontally_and_vertically(tmp_path):
    badge = tmp_path / "badge.png"
    _square_badge(badge)
    output = tmp_path / "print_ready.png"

    compose_print_ready_image(badge, output, print_area_width=2700, print_area_height=1120)

    left, top, right, bottom = _opaque_bbox(output)
    width, height = 2700, 1120
    assert left == width - 1 - right
    assert top == height - 1 - bottom


def test_badge_height_matches_badge_area_pct_of_print_area_height(tmp_path):
    badge = tmp_path / "badge.png"
    _square_badge(badge)
    output = tmp_path / "print_ready.png"

    compose_print_ready_image(
        badge, output, print_area_width=2700, print_area_height=1120, badge_area_pct=0.70
    )

    left, top, right, bottom = _opaque_bbox(output)
    assert (bottom - top + 1) == round(1120 * 0.70)
    # A square source badge must stay square after a uniform scale — not
    # stretched wide to fill the wrap-style canvas.
    assert (right - left + 1) == (bottom - top + 1)


def test_custom_badge_area_pct_changes_target_size(tmp_path):
    badge = tmp_path / "badge.png"
    _square_badge(badge)

    small_output = tmp_path / "small.png"
    compose_print_ready_image(badge, small_output, 2700, 1120, badge_area_pct=0.40)
    large_output = tmp_path / "large.png"
    compose_print_ready_image(badge, large_output, 2700, 1120, badge_area_pct=0.90)

    _, small_top, _, small_bottom = _opaque_bbox(small_output)
    _, large_top, _, large_bottom = _opaque_bbox(large_output)
    assert (small_bottom - small_top) < (large_bottom - large_top)


def test_default_badge_area_pct_is_seventy_percent():
    """Matches config/shop_brand.yaml's composition.badge_area_pct_of_mug_print_area
    — the same "how big is the badge relative to its canvas" rule already
    used elsewhere in the brand's design system."""
    assert DEFAULT_BADGE_AREA_PCT == 0.70


# --- lands on the visible face, not an edge or the whole canvas -------------------


def test_badge_does_not_touch_any_edge(tmp_path):
    """Regression test: the badge must land in the visible-face area, not
    pinned to an edge (which risks being trimmed by Printify's own print
    bleed) or stretched to cover the whole wrap (which is what a bare
    1024x1024 upload effectively risked before this fix)."""
    badge = tmp_path / "badge.png"
    _square_badge(badge)
    output = tmp_path / "print_ready.png"

    compose_print_ready_image(badge, output, print_area_width=2700, print_area_height=1120)

    left, top, right, bottom = _opaque_bbox(output)
    assert left > 0
    assert top > 0
    assert right < 2700 - 1
    assert bottom < 1120 - 1


def test_margins_outside_badge_are_fully_transparent(tmp_path):
    badge = tmp_path / "badge.png"
    _square_badge(badge)
    output = tmp_path / "print_ready.png"

    compose_print_ready_image(badge, output, print_area_width=2700, print_area_height=1120)

    with Image.open(output) as img:
        arr = np.asarray(img)
    # Corners are always outside the centered badge — must be transparent.
    assert arr[0, 0, 3] == 0
    assert arr[0, -1, 3] == 0
    assert arr[-1, 0, 3] == 0
    assert arr[-1, -1, 3] == 0


# --- non-square badges (defensive — badges are always square in production,
# but the compositing math itself shouldn't assume it) -----------------------------


def test_non_square_badge_keeps_its_own_aspect_ratio(tmp_path):
    badge = tmp_path / "badge.png"
    Image.new("RGBA", (1024, 512), (10, 20, 30, 255)).save(badge)
    output = tmp_path / "print_ready.png"

    compose_print_ready_image(badge, output, print_area_width=2700, print_area_height=1120)

    left, top, right, bottom = _opaque_bbox(output)
    badge_width, badge_height = right - left + 1, bottom - top + 1
    # Original aspect ratio (2:1) preserved within rounding.
    assert abs((badge_width / badge_height) - 2.0) < 0.02


def test_output_creates_parent_directories(tmp_path):
    badge = tmp_path / "badge.png"
    _square_badge(badge)
    output = tmp_path / "nested" / "approved" / "design-1" / "print_ready_2700x1120.png"

    compose_print_ready_image(badge, output, 2700, 1120)

    assert output.exists()


def test_tiny_print_area_does_not_crash(tmp_path):
    """Defensive: an unexpectedly tiny reported print area must still
    produce a valid (if small) image rather than raising — round()/max(1, ...)
    guards against a zero-size resize target."""
    badge = tmp_path / "badge.png"
    _square_badge(badge)
    output = tmp_path / "print_ready.png"

    compose_print_ready_image(badge, output, print_area_width=10, print_area_height=10)

    with Image.open(output) as img:
        assert img.size == (10, 10)
