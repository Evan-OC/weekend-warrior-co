import json

from src.models.mockup import load_mockup_templates


def test_load_mockup_templates_parses_real_manifest():
    """Structural smoke test against the real extracted manifest."""
    templates = load_mockup_templates()

    assert len(templates) >= 5
    for t in templates:
        assert t.label
        assert t.background_image.endswith(".png")
        assert len(t.quad) == 4
        assert t.canvas_width > 0
        assert t.canvas_height > 0


def test_load_mockup_templates_missing_file_returns_empty_not_error(tmp_path):
    templates = load_mockup_templates(tmp_path / "does_not_exist.json")

    assert templates == []


def test_load_mockup_templates_parses_real_content(tmp_path):
    path = tmp_path / "templates.json"
    path.write_text(
        json.dumps(
            {
                "templates": [
                    {
                        "label": "mug_02",
                        "background_image": "mug_02.png",
                        "canvas_width": 2000,
                        "canvas_height": 1600,
                        "quad": [845.0, 646.07, 1422.0, 1411.93],
                        "warp_style": "warpCylinder",
                        "theta_max": 0.5,
                    }
                ]
            }
        )
    )

    templates = load_mockup_templates(path)

    assert len(templates) == 1
    assert templates[0].label == "mug_02"
    assert templates[0].quad == [845.0, 646.07, 1422.0, 1411.93]
    assert templates[0].theta_max == 0.5
