from src.models.config import VoiceConfig, load_shop_brand

# --- brand cleanup (2026-07-11): no "Est."/founding-year references ------------


def test_real_shop_brand_yaml_approved_phrasings_no_longer_contains_est_entry():
    shop_brand = load_shop_brand()

    for phrasing in shop_brand.voice.approved_phrasings:
        assert "est" not in phrasing.lower(), f"banned Est. phrasing survived: {phrasing!r}"


def test_real_shop_brand_yaml_approved_phrasings_matches_saying_style_pivot():
    """2026-08-04 saying-style pivot replaced the vintage-badge approved
    phrasings ("Certified ___", "Home Court", etc.) with the proven joke
    templates from SAYING_TEMPLATES — see src/agents/design_concept.py."""
    shop_brand = load_shop_brand()

    assert shop_brand.voice.approved_phrasings == [
        "Sometimes I wonder if my ___ is thinking about me too",
        "___ is full of important choices",
        "Tears of the people I beat at ___",
        "I'm not retired, ___ is hard work",
        "Warning: will absolutely talk about ___",
    ]


def test_real_shop_brand_yaml_has_banned_phrasings_populated():
    shop_brand = load_shop_brand()
    banned = [p.lower() for p in shop_brand.voice.banned_phrasings]

    assert "est." in banned
    assert "established" in banned
    assert "estd" in banned
    assert "since" in banned


def test_voice_config_banned_phrasings_defaults_to_empty_list():
    """Backward compatibility: a VoiceConfig built without banned_phrasings
    (e.g. an older config fixture, or a future test) doesn't fail to
    validate — it just gets no banned phrasings rather than an error."""
    voice = VoiceConfig(tone="prideful identity-marker", emotional_register="test")
    assert voice.banned_phrasings == []
