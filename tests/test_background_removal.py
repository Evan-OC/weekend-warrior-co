from pathlib import Path

import pytest
from PIL import Image

from src.pipeline.background_removal import strip_background


def _colored_square(path: Path, color: tuple = (220, 90, 40), size: int = 64) -> None:
    Image.new("RGB", (size, size), color).save(path)


def test_strip_background_produces_rgba_png_in_place(tmp_path):
    image_path = tmp_path / "colored_square.png"
    _colored_square(image_path)

    strip_background(image_path)

    assert image_path.exists()
    result = Image.open(image_path)
    assert result.mode == "RGBA"


def test_strip_background_actually_strips_a_featureless_background(tmp_path):
    """A plain colored square has no recognizable subject, so rembg's U2-Net
    model classifies the whole frame as background — verified locally: alpha
    values come back near-zero across the image. Not fully opaque anywhere
    is the concrete, deterministic signal that background removal actually
    ran rather than the file merely being re-saved with a bogus alpha
    channel."""
    image_path = tmp_path / "colored_square.png"
    _colored_square(image_path)

    strip_background(image_path)

    result = Image.open(image_path)
    alpha_values = [px[3] for px in result.getdata()]
    assert max(alpha_values) < 255


def test_strip_background_preserves_image_dimensions(tmp_path):
    image_path = tmp_path / "colored_square.png"
    _colored_square(image_path, size=128)

    strip_background(image_path)

    result = Image.open(image_path)
    assert result.size == (128, 128)


def test_strip_background_raises_on_missing_file(tmp_path):
    missing = tmp_path / "does_not_exist.png"

    with pytest.raises(FileNotFoundError):
        strip_background(missing)


def test_strip_background_raises_on_corrupt_image(tmp_path):
    corrupt = tmp_path / "corrupt.png"
    corrupt.write_bytes(b"not a real png")

    with pytest.raises(Exception):  # noqa: B017 — rembg/PIL's own decode error, not ours to narrow
        strip_background(corrupt)
