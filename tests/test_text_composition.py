import os
from pathlib import Path
from typing import Optional
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw, ImageFont

import src.pipeline.text_composition as text_composition_module
from src.agents.design_concept import _augment_ideogram_prompt_string, _augment_negative_prompt
from src.agents.qc_judge import DEFAULT_HARD_FAIL_RULES, QcJudgeAgent
from src.clients.claude import ClaudeClient
from src.clients.ideogram import IdeogramClient
from src.models.config import AgentModelConfig
from src.models.design import IdeogramPrompt, PersonalizationZone, QcInput, ScoringRubric
from src.pipeline.background_removal import strip_background
from src.pipeline.contrast_check import analyze_text_contrast
from src.pipeline.text_composition import (
    CREAM,
    DEFAULT_FONT_PATH,
    MAX_BADGE_BOTTOM_Y,
    MIN_BADGE_BOTTOM_Y,
    MIN_FONT_SIZE,
    NAVY,
    PERSONALIZATION_ZONE_HEIGHT_PX,
    RUST,
    TOP_ARC_CENTER,
    TOP_ARC_RADIUS,
    WARM_BROWN,
    _autoscaled_font_size,
    _hex_to_rgba,
    _personalization_text_color,
    compose_final_badge,
    detect_badge_bottom_y,
    personalization_zone_top_y,
    render_curved_text_top,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "text_composition"
EXPECTED_BADGE = FIXTURES_DIR / "expected_badge.png"

WOODSY_PALETTE = {
    "forest_green": "#2C5F3F",
    "cream": "#F4EBD4",
    "warm_rust": "#B25A3E",
    "mustard": "#D4A24C",
    "warm_brown": "#6B4226",
}


def _blank_canvas(size: tuple = (1024, 1024)) -> Image.Image:
    return Image.new("RGBA", size, (0, 0, 0, 0))


def _illustration_with_dark_circle(path: Path, size: tuple = (1024, 1024)) -> None:
    """Deterministic stand-in for a rembg-stripped Ideogram illustration: a
    solid dark circle roughly where a badge's main device would sit, on an
    otherwise fully transparent canvas — big enough to sit under both the
    bottom banner zone and the personalization zone."""
    canvas = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.ellipse((162, 162, 862, 862), fill=(29, 53, 87, 255))
    canvas.save(path)


def _illustration_transparent(path: Path, size: tuple = (1024, 1024)) -> None:
    Image.new("RGBA", size, (0, 0, 0, 0)).save(path)


def _illustration_with_flat_bottom(path: Path, bottom_y: int, size: tuple = (1024, 1024)) -> None:
    """A wide solid rectangle from y=0 through y=bottom_y (inclusive), fully
    transparent below — unlike `_illustration_with_dark_circle`'s ellipse
    (whose bottommost rows taper to near-zero width), this gives
    `detect_badge_bottom_y()` an exact, precisely checkable last row."""
    canvas = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(canvas).rectangle((100, 0, 900, bottom_y), fill=(29, 53, 87, 255))
    canvas.save(path)


def _illustration_with_flat_bottom_and_halo(
    path: Path, bottom_y: int, halo_y: int, size: tuple = (1024, 1024)
) -> None:
    """Same as `_illustration_with_flat_bottom`, plus a single isolated
    opaque pixel far below it — a stand-in for an rembg halo artifact that
    `detect_badge_bottom_y()`'s "≥5 opaque pixels per row" rule must ignore."""
    canvas = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((100, 0, 900, bottom_y), fill=(29, 53, 87, 255))
    draw.point((512, halo_y), fill=(29, 53, 87, 255))
    canvas.save(path)


def _personalization_box(illustration_path: Path) -> tuple:
    """The personalization zone's pixel box for whatever illustration is at
    `illustration_path` — geometry is per-design now (see
    `personalization_zone_top_y`), so tests can't assume a fixed constant."""
    top = personalization_zone_top_y(illustration_path)
    return (0, top, 1024, top + PERSONALIZATION_ZONE_HEIGHT_PX)


def _has_color(image: Image.Image, box: tuple, color: tuple) -> bool:
    region = image.crop(box)
    return color in set(region.getdata())


def _topmost_opaque_y(image: Image.Image, x: int, color: tuple) -> Optional[int]:
    """First y (top-down) at column `x` matching `color` exactly — used to
    probe the arc's shape without depending on internal geometry helpers."""
    width, height = image.size
    for y in range(height):
        if image.getpixel((x, y)) == color:
            return y
    return None


# --- render_curved_text_top ---------------------------------------------------


def test_render_curved_text_top_short_text_draws_expected_color():
    canvas = _blank_canvas()
    render_curved_text_top(canvas, "HI", arc_center=TOP_ARC_CENTER, arc_radius=TOP_ARC_RADIUS, fill_color=CREAM)

    assert canvas.size == (1024, 1024)
    assert canvas.mode == "RGBA"
    assert _has_color(canvas, (0, 0, 1024, 512), CREAM)


def test_render_curved_text_top_long_text_draws_expected_color():
    canvas = _blank_canvas()
    render_curved_text_top(
        canvas, "THE PROUD PICKLEBALL CHAMPIONS", arc_center=TOP_ARC_CENTER, arc_radius=TOP_ARC_RADIUS, fill_color=CREAM
    )

    assert _has_color(canvas, (0, 0, 1024, 512), CREAM)


def test_render_curved_text_top_empty_text_is_a_noop():
    canvas = _blank_canvas()
    render_curved_text_top(canvas, "", arc_center=TOP_ARC_CENTER, arc_radius=TOP_ARC_RADIUS, fill_color=CREAM)

    assert list(canvas.getdata()) == list(_blank_canvas().getdata())


def test_render_curved_text_top_autoscales_smaller_for_longer_text():
    """Binary-searched font size must shrink as text length grows, same
    autoscale contract as the old flat personalization overlay — otherwise a
    long top phrase would blow past the arc and clip/overlap badly."""
    short_canvas = _blank_canvas()
    render_curved_text_top(short_canvas, "HI", arc_center=TOP_ARC_CENTER, arc_radius=TOP_ARC_RADIUS, fill_color=CREAM)
    short_pixels = sum(1 for p in short_canvas.getdata() if p[3] > 0)

    long_canvas = _blank_canvas()
    render_curved_text_top(
        long_canvas,
        "THE PROUD PICKLEBALL CHAMPIONSHIP LEAGUE",
        arc_center=TOP_ARC_CENTER,
        arc_radius=TOP_ARC_RADIUS,
        fill_color=CREAM,
    )
    long_pixels = sum(1 for p in long_canvas.getdata() if p[3] > 0)

    # A 41-char string at the same font size as a 2-char string would need a
    # vastly larger canvas footprint than autoscaling actually allows within
    # the same arc span — confirms the font shrank rather than staying fixed.
    assert long_pixels < short_pixels * 10


def test_render_curved_text_top_curves_apex_higher_than_edges():
    """Geometry regression: the arc's center character must sit higher
    (smaller y) than characters near either end — the vintage-badge "rainbow"
    top-arc look, not a straight line of independently-rotated glyphs."""
    canvas = _blank_canvas()
    render_curved_text_top(
        canvas, "PICKLEBALL RANGER", arc_center=TOP_ARC_CENTER, arc_radius=TOP_ARC_RADIUS, fill_color=CREAM
    )

    center_y = _topmost_opaque_y(canvas, 512, CREAM)
    left_y = _topmost_opaque_y(canvas, 150, CREAM)
    right_y = _topmost_opaque_y(canvas, 874, CREAM)

    assert center_y is not None
    assert left_y is not None
    assert right_y is not None
    assert center_y < left_y
    assert center_y < right_y


def test_render_curved_text_top_characters_are_rotated_not_upright():
    """Characters near the left edge of the arc must be rotated to face
    outward from arc_center, not pasted upright. Signature of a rotation: the
    x-centroid of a rotated glyph cluster's top rows differs sharply from its
    bottom rows (an upright vertical stroke's x-centroid barely moves with y)."""
    canvas = _blank_canvas()
    render_curved_text_top(
        canvas, "PICKLEBALL RANGER", arc_center=TOP_ARC_CENTER, arc_radius=TOP_ARC_RADIUS, fill_color=CREAM
    )

    # Leftmost few characters, comfortably inside the canvas.
    region = canvas.crop((0, 0, 300, 600))
    pixels = [(x, y) for y in range(region.height) for x in range(region.width) if region.getpixel((x, y)) == CREAM]
    assert pixels

    ys = [p[1] for p in pixels]
    y_top, y_bottom = min(ys), max(ys)
    third = (y_bottom - y_top) / 3
    top_rows = [p for p in pixels if p[1] <= y_top + third]
    bottom_rows = [p for p in pixels if p[1] >= y_bottom - third]
    top_centroid_x = sum(p[0] for p in top_rows) / len(top_rows)
    bottom_centroid_x = sum(p[0] for p in bottom_rows) / len(bottom_rows)

    assert abs(top_centroid_x - bottom_centroid_x) > 20


# --- compose_final_badge -------------------------------------------------------


def test_compose_final_badge_renders_personalization_only(tmp_path):
    """2026-07-09 revert: Ideogram renders the badge's top/bottom text
    directly again — compose_final_badge() only overlays personalization, so
    an otherwise-transparent illustration must stay transparent everywhere
    except the personalization zone."""
    illustration = tmp_path / "illustration.png"
    _illustration_transparent(illustration)
    output = tmp_path / "composed.png"

    compose_final_badge(illustration, "DAD", output, "woodsy")

    result = Image.open(output)
    assert result.mode == "RGBA"
    assert result.size == (1024, 1024)

    top_box = (0, 0, 1024, 400)
    personalization_box = _personalization_box(illustration)

    assert all(p[3] == 0 for p in result.crop(top_box).getdata())
    assert any(p[3] > 0 for p in result.crop(personalization_box).getdata())


def test_compose_final_badge_creates_parent_dirs(tmp_path):
    illustration = tmp_path / "illustration.png"
    _illustration_transparent(illustration)
    output = tmp_path / "nested" / "approved" / "design-1" / "print_base.png"

    compose_final_badge(illustration, None, output, "woodsy")

    assert output.exists()


def test_compose_final_badge_omits_personalization_zone_when_none(tmp_path):
    """print_base.png (Track B/C, no buyer name yet) must have nothing
    rendered in the personalization zone at all."""
    illustration = tmp_path / "illustration.png"
    _illustration_transparent(illustration)
    output = tmp_path / "print_base.png"

    compose_final_badge(illustration, None, output, "woodsy")

    result = Image.open(output)
    personalization_box = _personalization_box(illustration)
    assert all(p[3] == 0 for p in result.crop(personalization_box).getdata())


def test_compose_final_badge_personalization_present_when_given(tmp_path):
    illustration = tmp_path / "illustration.png"
    _illustration_transparent(illustration)

    without_name = tmp_path / "without_name.png"
    compose_final_badge(illustration, None, without_name, "woodsy")
    with_name = tmp_path / "with_name.png"
    compose_final_badge(illustration, "DAD", with_name, "woodsy")

    personalization_box = _personalization_box(illustration)
    without = Image.open(without_name).crop(personalization_box)
    with_ = Image.open(with_name).crop(personalization_box)
    assert list(without.getdata()) != list(with_.getdata())


def test_compose_final_badge_renders_bare_name_via_shared_renderer(tmp_path):
    """The NAME itself is drawn via the shared `_render_straight_text`
    renderer as a bare string ("DAD", not "• DAD •") — the bookend dots are
    drawn separately, at their own smaller size (see the pixel-measurement
    test below), not concatenated into one same-size string."""
    illustration = tmp_path / "illustration.png"
    _illustration_transparent(illustration)
    output = tmp_path / "composed.png"

    with patch.object(
        text_composition_module,
        "_render_straight_text",
        wraps=text_composition_module._render_straight_text,
    ) as spy:
        compose_final_badge(illustration, "DAD", output, "woodsy")

    rendered_text = spy.call_args.args[1]
    assert rendered_text == "DAD"


def _opaque_column_runs(image: Image.Image, box: tuple) -> list[tuple[int, int]]:
    """Contiguous horizontal runs of columns (within `box`) containing at
    least one opaque pixel — used to isolate distinct glyph clusters (e.g.
    a bookend dot vs. the name) without depending on internal geometry."""
    left, top, right, bottom = box
    runs: list[tuple[int, int]] = []
    in_run = False
    start = left
    for x in range(left, right):
        has_opaque = any(image.getpixel((x, y))[3] > 0 for y in range(top, bottom))
        if has_opaque and not in_run:
            in_run, start = True, x
        elif not has_opaque and in_run:
            in_run = False
            runs.append((start, x))
    if in_run:
        runs.append((start, right))
    return runs


def _run_height(image: Image.Image, box: tuple, run: tuple[int, int]) -> int:
    x0, x1 = run
    top, bottom = box[1], box[3]
    ys = [y for x in range(x0, x1) for y in range(top, bottom) if image.getpixel((x, y))[3] > 0]
    return (max(ys) - min(ys)) if ys else 0


def test_compose_final_badge_bookend_dots_are_smaller_than_name(tmp_path):
    """Part 4 visual-integration polish: the bookend dots are visibly
    smaller than the name (~30% of its text height), not the same size —
    verified by measuring the pixel height of each glyph cluster directly,
    since font-size autoscaling makes string-length/pixel-count comparisons
    unreliable."""
    illustration = tmp_path / "illustration.png"
    _illustration_transparent(illustration)
    output = tmp_path / "composed.png"

    compose_final_badge(illustration, "DAD", output, "woodsy")

    result = Image.open(output)
    box = _personalization_box(illustration)
    runs = _opaque_column_runs(result, box)
    # left dot, the name (one or more touching-letter runs), right dot.
    assert len(runs) >= 3
    heights = [_run_height(result, box, r) for r in runs]
    name_height = max(heights)
    assert heights[0] < name_height * 0.6
    assert heights[-1] < name_height * 0.6


def test_compose_final_badge_draws_underline_flourish_below_name(tmp_path):
    """Part 4 visual-integration polish: a rust underline flourish is drawn
    below the personalization text."""
    illustration = tmp_path / "illustration.png"
    _illustration_transparent(illustration)
    output = tmp_path / "composed.png"

    compose_final_badge(illustration, "DAD", output, "woodsy")

    result = Image.open(output)
    # The flourish sits just below the (autoscaled, per-design-positioned)
    # text zone — searching the whole zone plus a small margin below it
    # avoids hard-coding the exact text height autoscaling picked.
    zone_top, zone_bottom = _personalization_box(illustration)[1], _personalization_box(illustration)[3]
    flourish_search_box = (0, zone_top, 1024, min(zone_bottom + 20, 1024))
    assert _has_color(result, flourish_search_box, RUST)


def test_compose_final_badge_renders_warm_brown_for_woodsy_palette(tmp_path):
    illustration = tmp_path / "illustration.png"
    _illustration_transparent(illustration)
    output = tmp_path / "composed.png"

    compose_final_badge(illustration, "DAD", output, "woodsy")

    result = Image.open(output)
    assert _has_color(result, _personalization_box(illustration), WARM_BROWN)


def test_compose_final_badge_renders_navy_for_nautical_palette(tmp_path):
    illustration = tmp_path / "illustration.png"
    _illustration_transparent(illustration)
    output = tmp_path / "composed.png"

    compose_final_badge(illustration, "DAD", output, "nautical")

    result = Image.open(output)
    assert _has_color(result, _personalization_box(illustration), NAVY)


def test_compose_final_badge_falls_back_to_warm_brown_for_unknown_palette(tmp_path):
    illustration = tmp_path / "illustration.png"
    _illustration_transparent(illustration)
    output = tmp_path / "composed.png"

    compose_final_badge(illustration, "DAD", output, "unknown_palette")

    result = Image.open(output)
    assert _has_color(result, _personalization_box(illustration), WARM_BROWN)


# --- visual regression: known input vs. checked-in fixture ---------------------


def test_compose_final_badge_matches_checked_in_visual_fixture(tmp_path):
    """Pixel-exact comparison against a checked-in golden image
    (tests/fixtures/text_composition/expected_badge.png). Rendering is fully
    deterministic (fixed font, fixed geometry, no randomness), so this only
    breaks on an intentional aesthetic change — regenerate the fixture then.
    Regenerated for the 2026-07-10 fix (per-design zone, bookend dots,
    underline flourish, palette:str)."""
    illustration = tmp_path / "illustration.png"
    _illustration_with_dark_circle(illustration)
    output = tmp_path / "composed.png"

    compose_final_badge(illustration, "DAD", output, "woodsy")

    expected = Image.open(EXPECTED_BADGE).convert("RGBA")
    actual = Image.open(output).convert("RGBA")
    assert actual.size == expected.size
    assert list(actual.getdata()) == list(expected.getdata())


# --- _autoscaled_font_size: shared straight-text autoscaling -------------------


def _draw() -> ImageDraw.ImageDraw:
    return ImageDraw.Draw(Image.new("RGBA", (10, 10)))


def test_autoscaled_font_size_shrinks_for_longer_text():
    draw = _draw()
    max_width_px = 1000 * 0.65
    max_height_px = 1000

    short_size = _autoscaled_font_size(draw, "Al", DEFAULT_FONT_PATH, max_width_px, max_height_px)
    long_size = _autoscaled_font_size(
        draw, "Alexandria-Jean", DEFAULT_FONT_PATH, max_width_px, max_height_px
    )

    assert long_size < short_size


def test_autoscaled_font_size_respects_width_and_height_caps():
    draw = _draw()
    max_width_px = 1000 * 0.65
    max_height_px = 1000 * 0.08

    for text in ("Al", "Grandpa", "Alexandria-Jean"):
        size = _autoscaled_font_size(draw, text, DEFAULT_FONT_PATH, max_width_px, max_height_px)
        font = ImageFont.truetype(str(DEFAULT_FONT_PATH), size)
        bbox = draw.textbbox((0, 0), text, font=font)
        assert (bbox[2] - bbox[0]) <= max_width_px
        assert (bbox[3] - bbox[1]) <= max_height_px


def test_autoscaled_font_size_falls_back_to_minimum_when_zone_is_tiny():
    draw = _draw()
    size = _autoscaled_font_size(draw, "A Very Long Personalized Name Indeed", DEFAULT_FONT_PATH, 5, 5)

    assert size == MIN_FONT_SIZE


# --- small helpers --------------------------------------------------------------


def test_hex_to_rgba_parses_standard_hex():
    assert _hex_to_rgba("#F4EBD4") == (244, 235, 212, 255)
    assert _hex_to_rgba("6B4226") == (107, 66, 38, 255)


def test_personalization_text_color_woodsy_is_warm_brown():
    assert _personalization_text_color("woodsy") == WARM_BROWN


def test_personalization_text_color_nautical_is_navy():
    assert _personalization_text_color("nautical") == NAVY


def test_personalization_text_color_unknown_palette_falls_back_to_warm_brown():
    assert _personalization_text_color("unknown_palette") == WARM_BROWN


# --- detect_badge_bottom_y / personalization_zone_top_y (2026-07-10 fix) --------


def test_detect_badge_bottom_y_returns_actual_bottom_within_bounds(tmp_path):
    """Badge ending at y=800 (within [MIN_BADGE_BOTTOM_Y, MAX_BADGE_BOTTOM_Y],
    no clamping needed) → detection returns 800 exactly."""
    image_path = tmp_path / "illustration.png"
    _illustration_with_flat_bottom(image_path, bottom_y=800)

    assert detect_badge_bottom_y(image_path) == 800


def test_detect_badge_bottom_y_clamps_to_max_for_tall_badge(tmp_path):
    """Badge extending to y=1000 (past MAX_BADGE_BOTTOM_Y) → detection
    clamps to 950."""
    image_path = tmp_path / "illustration.png"
    _illustration_with_flat_bottom(image_path, bottom_y=1000)

    assert detect_badge_bottom_y(image_path) == MAX_BADGE_BOTTOM_Y == 950


def test_detect_badge_bottom_y_clamps_to_min_for_small_badge(tmp_path):
    """Small badge (bottom at y=500, below MIN_BADGE_BOTTOM_Y) → detection
    clamps to 700."""
    image_path = tmp_path / "illustration.png"
    _illustration_with_flat_bottom(image_path, bottom_y=500)

    assert detect_badge_bottom_y(image_path) == MIN_BADGE_BOTTOM_Y == 700


def test_detect_badge_bottom_y_ignores_isolated_halo_pixel(tmp_path):
    """A single isolated opaque pixel at y=980 (an rembg halo artifact, far
    below the real badge content ending at y=800) must not move the
    detected bottom — a row needs >=5 opaque pixels to count."""
    image_path = tmp_path / "illustration.png"
    _illustration_with_flat_bottom_and_halo(image_path, bottom_y=800, halo_y=980)

    assert detect_badge_bottom_y(image_path) == 800


def test_detect_badge_bottom_y_returns_minimum_when_fully_transparent(tmp_path):
    image_path = tmp_path / "illustration.png"
    _illustration_transparent(image_path)

    assert detect_badge_bottom_y(image_path) == MIN_BADGE_BOTTOM_Y


def test_personalization_zone_top_y_adds_margin_to_detected_bottom(tmp_path):
    """Badge ending at y=800 → personalization zone starts at 840 (800+40)."""
    image_path = tmp_path / "illustration.png"
    _illustration_with_flat_bottom(image_path, bottom_y=800)

    assert personalization_zone_top_y(image_path) == 840


def test_personalization_zone_top_y_clamps_at_max_even_after_margin(tmp_path):
    """Badge extending to y=1000 clamps detection to 950; adding the 40px
    margin would push the zone to 990, but the zone itself is re-clamped to
    950 — the same safety ceiling detection uses, not 10px past it."""
    image_path = tmp_path / "illustration.png"
    _illustration_with_flat_bottom(image_path, bottom_y=1000)

    assert personalization_zone_top_y(image_path) == MAX_BADGE_BOTTOM_Y == 950


def test_personalization_zone_top_y_adds_margin_for_small_badge(tmp_path):
    """Small badge (bottom at y=500) clamps detection to 700; zone starts at
    740 (700+40)."""
    image_path = tmp_path / "illustration.png"
    _illustration_with_flat_bottom(image_path, bottom_y=500)

    assert personalization_zone_top_y(image_path) == 740


# --- optional live test: full 2026-07-09 revert pipeline -----------------------


@pytest.mark.live
@pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_API_KEY") or not os.environ.get("IDEOGRAM_API_KEY"),
    reason="requires real ANTHROPIC_API_KEY and IDEOGRAM_API_KEY in .env",
)
async def test_live_ideogram_integrated_text_plus_contrast_check_plus_qc_text_is_correct(tmp_path):
    """End-to-end regression for the 2026-07-09 revert: real Ideogram-rendered
    badge text (integrated onto the shield/ribbon shapes per
    INTEGRATED_TEXT_CLAUSE_TEMPLATE), real rembg background removal, a real
    deterministic contrast check, and a real Claude QC pass — verifying the
    rendered text is judged present, correct, and legible.

    Generates 3 candidates (not 1, and fewer than production's 6): even with
    an explicit contrast/spelling instruction, Ideogram occasionally still
    renders a misspelling or a low-contrast pairing — that's the accepted
    trade-off this whole revert makes for visual quality, managed by
    generating multiple candidates and publishing the best passing one. This
    test mirrors that resilience with 3 instead of hard-asserting every
    single draw. Costs ~3 Ideogram images (~$0.24) plus a handful of small
    Claude vision calls.
    """
    ideogram_client = IdeogramClient(api_key=os.environ["IDEOGRAM_API_KEY"])
    top_text = "HOME COURT"
    bottom_text = "EST. 2026"

    # Reuses the actual production augmentation helpers (not a hand-rolled
    # approximation) so this test proves the real prompt-building path, not
    # just this test file's own guess at sufficient wording.
    base_prompt = (
        "Vintage circular badge illustration with a decorative rope border and a centered star "
        "device, forest green and cream color palette, halftone distress screen-print texture."
    )
    prompt_string = _augment_ideogram_prompt_string(base_prompt, top_text, bottom_text)
    negative_prompt = _augment_negative_prompt("no photorealism, no gradients, no warped hands")

    result = await ideogram_client.generate(prompt_string, negative_prompt=negative_prompt, num_images=3)

    qc_agent = QcJudgeAgent(
        ClaudeClient(), AgentModelConfig(model="claude-sonnet-5", temperature=1.0, max_tokens=1024)
    )
    prompt = IdeogramPrompt(
        concept_name="Live composition regression check",
        seo_anchor_keyword="pickleball mug for dad",
        visual_description=base_prompt,
        top_text_content=top_text,
        bottom_text_content=bottom_text,
        palette_hex_codes=list(WOODSY_PALETTE.values()),
        personalization_zone=PersonalizationZone(),
        ideogram_prompt_string=prompt_string,
        negative_prompt=negative_prompt,
        lane="pickleball",
        palette="woodsy",
    )

    verdicts = []
    for image in result.images:
        assert image.local_path is not None
        strip_background(image.local_path)
        contrast_ok, _regions = analyze_text_contrast(image.local_path)

        verdict = await qc_agent.execute(
            QcInput(
                candidate_image_path=str(image.local_path),
                original_prompt=prompt,
                hard_fail_checklist=DEFAULT_HARD_FAIL_RULES,
                scoring_rubric=ScoringRubric(),
                expected_top_text=top_text,
                expected_bottom_text=bottom_text,
            )
        )
        verdicts.append(verdict)
        if contrast_ok and verdict.hard_fail_results.get("text_rendered_correctly"):
            break

    assert any(v.hard_fail_results.get("text_rendered_correctly") for v in verdicts), [
        v.rationale for v in verdicts
    ]
