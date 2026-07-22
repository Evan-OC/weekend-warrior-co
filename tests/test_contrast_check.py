from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PIL import Image, ImageDraw

from src.pipeline import contrast_check
from src.pipeline.contrast_check import DEFAULT_MIN_DELTA_E, analyze_text_contrast

# A single synthetic "text region": a solid ink-colored rectangle inside an
# otherwise solid-background-colored canvas. Real OCR/anti-aliasing isn't
# exercised here — `tesseract_available`/`pytesseract.image_to_data` are
# monkeypatched to hand back a canned bounding box for this exact rectangle,
# so the test isolates the deterministic color-sampling + Delta-E math this
# module actually owns, independent of whether a real `tesseract` binary is
# installed on the machine running the suite (it may not be — this check
# fails open in that case, covered separately below).
_BOX = (100, 50, 100, 50)  # left, top, width, height


def _fixture_image(path: Path, background: tuple, ink: tuple, size: tuple = (300, 150)) -> None:
    canvas = Image.new("RGB", size, background)
    left, top, width, height = _BOX
    ImageDraw.Draw(canvas).rectangle((left, top, left + width, top + height), fill=ink)
    canvas.save(path)


def _fake_image_to_data(**overrides):
    left, top, width, height = _BOX
    data = {
        "text": ["TEST"],
        "conf": ["95"],
        "left": [left],
        "top": [top],
        "width": [width],
        "height": [height],
    }
    data.update(overrides)

    def _fn(_image, output_type=None):
        return data

    return _fn


@pytest.fixture(autouse=True)
def _tesseract_available(monkeypatch):
    """Every test in this file models tesseract as installed by default —
    the one test that cares about the opposite overrides this itself."""
    monkeypatch.setattr(contrast_check, "tesseract_available", lambda: True)


# --- high contrast -> pass ------------------------------------------------------


def test_high_contrast_fixture_passes(tmp_path, monkeypatch):
    image_path = tmp_path / "high_contrast.png"
    _fixture_image(image_path, background=(255, 255, 255), ink=(0, 0, 0))
    monkeypatch.setattr(contrast_check.pytesseract, "image_to_data", _fake_image_to_data())

    all_pass, regions = analyze_text_contrast(image_path)

    assert all_pass is True
    assert len(regions) == 1
    assert regions[0]["pass"] is True
    assert regions[0]["delta_e"] >= DEFAULT_MIN_DELTA_E


# --- cream-on-cream -> fail ------------------------------------------------------


def test_cream_on_cream_fixture_fails_with_low_delta_e(tmp_path, monkeypatch):
    image_path = tmp_path / "cream_on_cream.png"
    # #F4EBD4 (BLUEPRINT cream) vs a barely-different near-cream — the
    # "Ideogram rendered cream text on a cream shield" failure mode.
    _fixture_image(image_path, background=(244, 235, 212), ink=(233, 224, 200))
    monkeypatch.setattr(contrast_check.pytesseract, "image_to_data", _fake_image_to_data())

    all_pass, regions = analyze_text_contrast(image_path)

    assert all_pass is False
    assert len(regions) == 1
    assert regions[0]["pass"] is False
    assert 0.0 <= regions[0]["delta_e"] < 15.0


# --- missing tesseract -> fails open ---------------------------------------------


def test_missing_tesseract_fails_open_without_calling_ocr(tmp_path, monkeypatch):
    image_path = tmp_path / "irrelevant.png"
    _fixture_image(image_path, background=(255, 255, 255), ink=(0, 0, 0))
    monkeypatch.setattr(contrast_check, "tesseract_available", lambda: False)
    ocr_spy = MagicMock(side_effect=AssertionError("image_to_data must not be called"))
    monkeypatch.setattr(contrast_check.pytesseract, "image_to_data", ocr_spy)

    all_pass, regions = analyze_text_contrast(image_path)

    assert all_pass is True
    assert regions == []
    ocr_spy.assert_not_called()


# --- other fail-open / filtering behavior ----------------------------------------


def test_ocr_failure_fails_open(tmp_path, monkeypatch):
    image_path = tmp_path / "cream_on_cream.png"
    _fixture_image(image_path, background=(244, 235, 212), ink=(233, 224, 200))

    def _raise(*_args, **_kwargs):
        raise RuntimeError("simulated tesseract invocation failure")

    monkeypatch.setattr(contrast_check.pytesseract, "image_to_data", _raise)

    all_pass, regions = analyze_text_contrast(image_path)

    assert all_pass is True
    assert regions == []


def test_low_confidence_detection_is_ignored(tmp_path, monkeypatch):
    image_path = tmp_path / "cream_on_cream.png"
    _fixture_image(image_path, background=(244, 235, 212), ink=(233, 224, 200))
    monkeypatch.setattr(
        contrast_check.pytesseract, "image_to_data", _fake_image_to_data(conf=["10"])
    )

    all_pass, regions = analyze_text_contrast(image_path)

    assert all_pass is True
    assert regions == []


def test_blank_text_detection_is_ignored(tmp_path, monkeypatch):
    image_path = tmp_path / "high_contrast.png"
    _fixture_image(image_path, background=(255, 255, 255), ink=(0, 0, 0))
    monkeypatch.setattr(
        contrast_check.pytesseract, "image_to_data", _fake_image_to_data(text=["   "])
    )

    all_pass, regions = analyze_text_contrast(image_path)

    assert all_pass is True
    assert regions == []


def test_any_failing_region_fails_the_whole_image(tmp_path, monkeypatch):
    """Two OCR regions on the same image: one high-contrast, one cream-on-
    cream — the low-contrast region alone must flip the overall verdict."""
    image_path = tmp_path / "mixed.png"
    canvas = Image.new("RGB", (300, 250), (244, 235, 212))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((100, 50, 200, 100), fill=(0, 0, 0))  # high contrast region
    draw.rectangle((100, 150, 200, 200), fill=(233, 224, 200))  # cream-on-cream region
    canvas.save(image_path)

    data = {
        "text": ["GOOD", "BAD"],
        "conf": ["95", "95"],
        "left": [100, 100],
        "top": [50, 150],
        "width": [100, 100],
        "height": [50, 50],
    }
    monkeypatch.setattr(contrast_check.pytesseract, "image_to_data", lambda *_a, **_k: data)

    all_pass, regions = analyze_text_contrast(image_path)

    assert all_pass is False
    assert len(regions) == 2
    by_text = {r["text"]: r for r in regions}
    assert by_text["GOOD"]["pass"] is True
    assert by_text["BAD"]["pass"] is False


def test_custom_min_delta_e_threshold_is_respected(tmp_path, monkeypatch):
    """A borderline pairing that passes the default threshold must fail
    against a stricter caller-supplied one."""
    image_path = tmp_path / "borderline.png"
    _fixture_image(image_path, background=(244, 235, 212), ink=(180, 160, 120))
    monkeypatch.setattr(contrast_check.pytesseract, "image_to_data", _fake_image_to_data())

    lenient_pass, lenient_regions = analyze_text_contrast(image_path, min_delta_e=5.0)
    strict_pass, strict_regions = analyze_text_contrast(image_path, min_delta_e=200.0)

    assert lenient_pass is True
    assert strict_pass is False
    assert lenient_regions[0]["delta_e"] == strict_regions[0]["delta_e"]
