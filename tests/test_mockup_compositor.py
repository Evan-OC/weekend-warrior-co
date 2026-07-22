import numpy as np
import pytest
from PIL import Image

from src.models.mockup import MockupTemplate
from src.pipeline.mockup_compositor import (
    _cylinder_warp_x,
    composite_mockup,
    composite_mockups,
)


def _print_ready(path, print_area_width=300, print_area_height=150, badge_size=60, color=(200, 50, 50, 255)):
    """A synthetic print-ready file: transparent canvas with a centered
    square opaque badge — mirrors what src/pipeline/print_canvas.py
    actually produces."""
    canvas = Image.new("RGBA", (print_area_width, print_area_height), (0, 0, 0, 0))
    badge = Image.new("RGBA", (badge_size, badge_size), color)
    x = (print_area_width - badge_size) // 2
    y = (print_area_height - badge_size) // 2
    canvas.alpha_composite(badge, (x, y))
    canvas.save(path)
    return x, y, badge_size


def _background(path, size=(400, 320), color=(240, 240, 240)):
    Image.new("RGB", size, color).save(path)
    return size


def _template(label="mug_test", background_image="bg.png", quad=(50.0, 40.0, 350.0, 280.0), theta_max=0.0, warp_style="warpNone"):
    return MockupTemplate(
        label=label,
        background_image=background_image,
        canvas_width=400,
        canvas_height=320,
        quad=list(quad),
        warp_style=warp_style,
        theta_max=theta_max,
    )


# --- _cylinder_warp_x --------------------------------------------------------------


def test_cylinder_warp_theta_zero_is_identity():
    img = Image.new("RGBA", (40, 20), (10, 20, 30, 255))
    result = _cylinder_warp_x(img, theta_max=0.0)

    assert result is img


def test_cylinder_warp_preserves_size():
    img = Image.new("RGBA", (40, 20), (10, 20, 30, 255))
    result = _cylinder_warp_x(img, theta_max=0.5)

    assert result.size == img.size


def test_cylinder_warp_actually_changes_pixels_for_nonzero_theta():
    # Width matters: the warp's effect near the edges is sub-pixel at small
    # widths and rounds away to nothing (verified: a 40px-wide version of
    # this test was an accidental no-op at theta_max=0.6) — a realistic
    # badge width makes the effect unambiguous.
    width = 400
    arr = np.zeros((20, width, 4), dtype=np.uint8)
    for x in range(width):
        arr[:, x] = (x % 255, 0, 0, 255)
    img = Image.fromarray(arr)

    warped = _cylinder_warp_x(img, theta_max=0.6)

    assert np.array(warped).tobytes() != np.array(img).tobytes()


# --- composite_mockup --------------------------------------------------------------


def test_output_matches_background_canvas_size(tmp_path):
    print_ready = tmp_path / "print_ready.png"
    _print_ready(print_ready)
    background = tmp_path / "bg.png"
    bg_size = _background(background)
    output = tmp_path / "mockups" / "mug_test.png"

    composite_mockup(print_ready, _template(), output, assets_dir=tmp_path)

    with Image.open(output) as img:
        assert img.size == bg_size


def test_badge_scale_matches_real_print_area_ratio(tmp_path):
    """The core correctness requirement: badge height in the mockup must be
    the SAME fraction of the placement box that the badge is of the real
    print area — not "fill the box.\""""
    print_ready = tmp_path / "print_ready.png"
    bx, by, badge_size = _print_ready(print_ready, print_area_width=300, print_area_height=150, badge_size=60)
    background = tmp_path / "bg.png"
    _background(background)
    output = tmp_path / "mockups" / "mug_test.png"
    quad = (50.0, 40.0, 350.0, 280.0)  # box: 300 wide x 240 tall

    composite_mockup(print_ready, _template(quad=quad), output, assets_dir=tmp_path)

    real_ratio = badge_size / 150  # badge height / print area height
    box_h = quad[3] - quad[1]
    expected_h = round(box_h * real_ratio)

    with Image.open(output) as img:
        arr = np.asarray(img.convert("RGB"))
    # Find rows containing the badge color (darker than the flat gray bg).
    is_badge = np.any(np.abs(arr.astype(int) - 240) > 20, axis=2)
    rows = np.where(np.any(is_badge, axis=1))[0]
    measured_h = rows[-1] - rows[0] + 1
    assert abs(measured_h - expected_h) <= 2  # LANCZOS/rounding tolerance


def test_badge_centered_within_quad_box(tmp_path):
    print_ready = tmp_path / "print_ready.png"
    _print_ready(print_ready, print_area_width=300, print_area_height=150, badge_size=60)
    background = tmp_path / "bg.png"
    _background(background)
    output = tmp_path / "mockups" / "mug_test.png"
    quad = (50.0, 40.0, 350.0, 280.0)  # center: (200, 160)

    composite_mockup(print_ready, _template(quad=quad), output, assets_dir=tmp_path)

    with Image.open(output) as img:
        arr = np.asarray(img.convert("RGB"))
    is_badge = np.any(np.abs(arr.astype(int) - 240) > 20, axis=2)
    cols = np.where(np.any(is_badge, axis=0))[0]
    center_x = (cols[0] + cols[-1]) / 2
    assert abs(center_x - 200) <= 2


def test_missing_print_ready_raises(tmp_path):
    background = tmp_path / "bg.png"
    _background(background)
    output = tmp_path / "mockups" / "mug_test.png"

    with pytest.raises(FileNotFoundError):
        composite_mockup(tmp_path / "does_not_exist.png", _template(), output, assets_dir=tmp_path)


def test_creates_output_parent_directories(tmp_path):
    print_ready = tmp_path / "print_ready.png"
    _print_ready(print_ready)
    background = tmp_path / "bg.png"
    _background(background)
    output = tmp_path / "nested" / "deep" / "mug_test.png"

    composite_mockup(print_ready, _template(), output, assets_dir=tmp_path)

    assert output.exists()


# --- composite_mockups (batch) ------------------------------------------------------


def test_batch_composites_all_templates(tmp_path):
    print_ready = tmp_path / "print_ready.png"
    _print_ready(print_ready)
    _background(tmp_path / "bg1.png")
    _background(tmp_path / "bg2.png")
    templates = [
        _template(label="mug_a", background_image="bg1.png"),
        _template(label="mug_b", background_image="bg2.png"),
    ]
    output_dir = tmp_path / "out"

    results = composite_mockups(print_ready, templates, output_dir, assets_dir=tmp_path)

    assert len(results) == 2
    assert (output_dir / "mug_a.png").exists()
    assert (output_dir / "mug_b.png").exists()


def test_batch_skips_template_with_missing_background_but_keeps_others(tmp_path):
    """Fail-open: one bad/missing asset shouldn't lose the whole batch —
    same contract as wait_for_mockups()/SudoMockClient.render_mockups()."""
    print_ready = tmp_path / "print_ready.png"
    _print_ready(print_ready)
    _background(tmp_path / "bg1.png")
    # bg2.png intentionally not created.
    templates = [
        _template(label="mug_a", background_image="bg1.png"),
        _template(label="mug_b", background_image="bg2.png"),
    ]
    output_dir = tmp_path / "out"

    results = composite_mockups(print_ready, templates, output_dir, assets_dir=tmp_path)

    assert len(results) == 1
    assert (output_dir / "mug_a.png").exists()
    assert not (output_dir / "mug_b.png").exists()
