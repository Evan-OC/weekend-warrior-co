from src.models.config import load_shop_sections


def test_load_shop_sections_parses_real_config():
    """Structural smoke test against the real config/shop_sections.yaml —
    all 8 lanes should have a section id (see HANDOFF.md's 2026-07-28 entry)."""
    config = load_shop_sections()

    expected_lanes = {
        "pickleball",
        "golf",
        "freshwater_fishing",
        "saltwater_fishing",
        "boating",
        "hunting",
        "skiing",
        "camping_hiking",
    }
    assert expected_lanes.issubset(config.sections.keys())
    for section_id in config.sections.values():
        assert isinstance(section_id, int)
        assert section_id > 0


def test_load_shop_sections_missing_file_returns_empty_not_error(tmp_path):
    config = load_shop_sections(tmp_path / "does_not_exist.yaml")

    assert config.sections == {}


def test_load_shop_sections_parses_given_content(tmp_path):
    path = tmp_path / "shop_sections.yaml"
    path.write_text("sections:\n  pickleball: 111\n  golf: 222\n")

    config = load_shop_sections(path)

    assert config.sections == {"pickleball": 111, "golf": 222}
