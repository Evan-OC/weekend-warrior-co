import json
import os
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from src.agents.listing_writer import (
    AI_DISCLOSURE,
    HOLIDAY_OPTIONS,
    ListingWriterAgent,
    ListingWriterError,
    _ensure_buyer_intent,
    _is_personalization_tag,
    _RawListingContent,
    _SimpleListingContent,
    _truncate_to_tag,
)
from src.clients.claude import ClaudeCallResult, ClaudeClient, ClaudeClientError
from src.models.config import (
    CompositionConfig,
    CompositionPersonalizationZone,
    DecorativeTypography,
    DistressTexture,
    LaneConfig,
    LaneDropdown,
    PaletteDef,
    PalettesConfig,
    PersonalizationConfig,
    PersonalizationZoneTypography,
    ShopBrand,
    SportLanesConfig,
    TypographyConfig,
    VisualConfig,
    VoiceConfig,
)
from src.models.design import DesignBrief
from src.models.listing import KeywordAllocation, ListingContent, ListingWriterInput
from src.pipeline.text_composition import personalization_zone_top_y

# --- fixtures ----------------------------------------------------------------


@pytest.fixture
def config():
    from src.models.config import AgentModelConfig

    return AgentModelConfig(model="claude-sonnet-5", temperature=1.0, max_tokens=2048)


def _shop_brand() -> ShopBrand:
    return ShopBrand(
        shop_name="Weekend Warrior Co.",
        positioning="Vintage-badge mugs for outdoor hobbyists.",
        voice=VoiceConfig(
            tone="prideful identity-marker",
            emotional_register="this is who I am",
            banned_registers=["sarcastic"],
            approved_phrasings=["Certified ___"],
        ),
        visual=VisualConfig(
            style="vintage_badge",
            badge_variants=["circular_outdoor_emblem"],
            distress_texture=DistressTexture(enabled=True, opacity=0.15, type="halftone"),
            banned_styles=["photorealistic"],
        ),
        palettes=PalettesConfig(
            woodsy=PaletteDef(
                used_for=["pickleball"],
                forest_green="#2C5F3F",
                cream="#F4EBD4",
                warm_rust="#B25A3E",
            ),
            nautical=PaletteDef(
                used_for=["boating"],
                navy="#1D3557",
                weathered_white="#F1E7D0",
            ),
        ),
        bridge_colors=["cream", "rust"],
        banned_colors=["neon"],
        typography=TypographyConfig(
            decorative=DecorativeTypography(role="curved arcs", style_families=["slab_serif"]),
            personalization_zone=PersonalizationZoneTypography(
                role="flat banner", style_family="condensed_sans", max_chars=20, single_line=True
            ),
        ),
        composition=CompositionConfig(
            badge_area_pct_of_mug_print_area=0.70,
            safe_margin_pct=0.15,
            personalization_zone=CompositionPersonalizationZone(
                width_pct_of_badge=0.65, position="bottom_third", shape="horizontal_rectangle"
            ),
        ),
        etsy_ai_disclosure_line=AI_DISCLOSURE,
    )


def _sport_lanes() -> SportLanesConfig:
    return SportLanesConfig(
        lanes={
            "pickleball": LaneConfig(
                palette="woodsy",
                personalization=PersonalizationConfig(
                    fixed_variants=True, buyer_overlay=True, dropdowns=[]
                ),
                season_peak=["spring", "summer"],
                seed_search_terms=["pickleball mug"],
            ),
            "boating": LaneConfig(
                palette="nautical",
                personalization=PersonalizationConfig(
                    fixed_variants=False,
                    buyer_overlay=True,
                    dropdowns=[
                        LaneDropdown(
                            name="boat_type",
                            required=True,
                            options=["Bass Boat", "Pontoon", "Sailboat"],
                        )
                    ],
                ),
                season_peak=["spring", "summer", "fall"],
                seed_search_terms=["boat mug"],
            ),
            "golf": LaneConfig(
                palette="woodsy",
                personalization=PersonalizationConfig(
                    fixed_variants=True,
                    buyer_overlay=True,
                    dropdowns=[LaneDropdown(name="home_course", required=False, options=None)],
                ),
                season_peak=["spring", "summer"],
                seed_search_terms=["golf mug"],
            ),
        },
        rotation_order=["pickleball", "boating", "golf"],
    )


def _keyword_allocation(**overrides) -> KeywordAllocation:
    defaults = dict(
        primary="pickleball mug for dad",
        secondary=["pickleball gift", "pickleball dad mug"],
        long_tails=[
            "personalized pickleball mug",
            "pickleball coach gift",
            "pickleball mom mug",
            "funny pickleball mug",
            "pickleball retirement gift",
        ],
        attributes={},
        rationale="Strong autocomplete rank and low competition.",
    )
    defaults.update(overrides)
    return KeywordAllocation(**defaults)


def _design_brief(**overrides) -> DesignBrief:
    defaults = dict(
        lane="pickleball",
        palette="woodsy",
        theme="home court pride",
        occasion=None,
        concept_name="Home Court Badge",
        visual_description="Circular vintage badge with crossed paddles.",
        seo_anchor_keyword="pickleball mug for dad",
    )
    defaults.update(overrides)
    return DesignBrief(**defaults)


def _input(**overrides) -> ListingWriterInput:
    defaults = dict(
        approved_image_path="output/approved/home_court_badge.png",
        design_brief=_design_brief(),
        keyword_allocation=_keyword_allocation(),
        lane="pickleball",
        personalization_track="fixed",
    )
    defaults.update(overrides)
    return ListingWriterInput(**defaults)


def _write_real_illustration(tmp_path) -> str:
    """A real 1024x1024 transparent PNG on disk — the "fixed" track (the
    `_input()` default) never opens `approved_image_path` at all, but
    "overlay"/"dropdown_overlay" now do (see `_build_personalization_settings`'s
    `personalization_zone_top_y()` call, 2026-07-10 fix), so any test that
    exercises those two tracks needs a real file there, not just a path
    string that resolves to nothing."""
    path = tmp_path / "approved_image.png"
    Image.new("RGBA", (1024, 1024), (0, 0, 0, 0)).save(path)
    return str(path)


def _raw_content(**overrides) -> _RawListingContent:
    defaults = dict(
        occasion="Father's Day",
        recipient="Dad",
        style="Vintage",
        extra_long_tail_tags=["pickleball club gift", "vintage paddle mug"],
        buyer_intent_tags=["gift for dad", "personalized present", "custom name gift"],
        opening_hook="crafted for the player who never stops talking about their game.",
        perfect_for_bullets=["Birthdays", "Father's Day", "Tournament wins"],
        features_bullets=["11oz ceramic mug", "Dishwasher safe", "Vintage badge design"],
        closing_note="A gift they'll actually use every morning.",
    )
    defaults.update(overrides)
    return _RawListingContent(**defaults)


def _mock_claude(raw: _RawListingContent) -> MagicMock:
    client = MagicMock()

    async def _call_structured(**kwargs):
        assert kwargs["output_model"] is _RawListingContent
        return ClaudeCallResult(content=raw, input_tokens=400, output_tokens=150)

    client.call_structured = AsyncMock(side_effect=_call_structured)
    return client


def _mock_claude_raising(exc: Exception) -> MagicMock:
    client = MagicMock()
    client.call_structured = AsyncMock(side_effect=exc)
    return client


def _agent(claude_client, config, tmp_path) -> ListingWriterAgent:
    return ListingWriterAgent(
        claude_client=claude_client,
        config=config,
        shop_brand=_shop_brand(),
        sport_lanes=_sport_lanes(),
        errors_dir=tmp_path / "errors",
    )


# --- tests: well-shaped output -------------------------------------------------


async def test_well_shaped_output_all_fields_populated(config, tmp_path):
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(_input())

    assert isinstance(result, ListingContent)
    assert result.title
    assert result.description
    assert len(result.tags) == 13
    assert result.recommended_price_usd == 22.0
    expected_keys = {
        "occasion",
        "recipient",
        "style",
        "primary_color",
        "secondary_color",
        "personalization_type",
        "material",
        "capacity",
        "room",
        "craft_type",
    }
    assert expected_keys <= set(result.attributes.keys())
    assert result.attributes["material"] == "Ceramic"
    assert result.attributes["capacity"] == "11oz"
    assert result.attributes["room"] == "Kitchen"


# --- tests: title formula (2026-07-21: 2-segment Etsy-recommendation style) -----
# Evan showed Etsy's own title-recommendation feature turning our old
# 4-segment keyword-stuffed formula into "Dink Responsibly Pickleball Mug |
# Kitchen Rules Emblem, Vintage Badge Design" and asked for every listing to
# match that shape: Title Case, "[Primary Keyword (Lane) Mug] | [Concept
# Name], [Style] Badge Design", no secondary/occasion segments, no
# length-padding tail.


async def test_title_matches_two_segment_etsy_style_format(config, tmp_path):
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(_input())

    assert result.title == "Pickleball Mug For Dad | Home Court Badge, Vintage Badge Design"


async def test_title_inserts_lane_word_when_primary_keyword_lacks_it(config, tmp_path):
    ka = _keyword_allocation(primary="dink responsibly mug")
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(_input(keyword_allocation=ka))

    assert result.title.startswith("Dink Responsibly Pickleball Mug |")


async def test_title_skips_lane_word_insertion_when_already_present(config, tmp_path):
    ka = _keyword_allocation(primary="funny pickleball mug for dad")
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(_input(keyword_allocation=ka))

    assert result.title.startswith("Funny Pickleball Mug For Dad |")


async def test_title_under_140_chars(config, tmp_path):
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(_input())

    assert len(result.title) <= 140


async def test_title_second_segment_is_concept_name_and_style(config, tmp_path):
    agent = _agent(_mock_claude(_raw_content(style="Retro")), config, tmp_path)

    result = await agent.execute(
        _input(design_brief=_design_brief(concept_name="Owl Guardian Badge"))
    )

    assert result.title.endswith("Owl Guardian Badge, Retro Badge Design")


# --- tests: tag allocation math --------------------------------------------------


async def test_tags_exactly_13_multiword_and_under_20_chars(config, tmp_path):
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(_input())

    assert len(result.tags) == 13
    for tag in result.tags:
        assert 1 <= len(tag) <= 20
        assert " " in tag


async def test_tag_composition_broad_longtail_buyer_intent_split(config, tmp_path):
    # Real keyword phrases for one lane naturally share words (every entry
    # here contains "pickleball"), so cross-referencing by fuzzy text overlap
    # is unreliable — instead, recompute each category's expected tags with
    # the same pure helpers the agent itself uses and check where they land.
    # Track "overlay" (not the `_input()` default "fixed"): this test checks
    # the broad/long-tail/buyer-intent split math, not customization-language
    # filtering (which has its own dedicated tests below) — the default
    # keyword allocation's "personalized pickleball mug" long-tail would
    # otherwise get swapped out for "fixed"/"none" and break this count.
    ka = _keyword_allocation()
    raw = _raw_content()
    agent = _agent(_mock_claude(raw), config, tmp_path)
    image_path = _write_real_illustration(tmp_path)

    result = await agent.execute(
        _input(keyword_allocation=ka, personalization_track="overlay", approved_image_path=image_path)
    )

    expected_broad = {_truncate_to_tag(t) for t in (ka.primary, ka.secondary[0], ka.secondary[1])}
    expected_long_tail = {_truncate_to_tag(t) for t in (*ka.long_tails, *raw.extra_long_tail_tags)}
    expected_buyer_intent = {
        _truncate_to_tag(_ensure_buyer_intent(t, "Dad")) for t in raw.buyer_intent_tags
    }

    broad_count = sum(1 for t in result.tags if t in expected_broad)
    long_tail_count = sum(1 for t in result.tags if t in expected_long_tail)
    buyer_intent_count = sum(1 for t in result.tags if t in expected_buyer_intent)

    assert 3 <= broad_count <= 4
    assert 6 <= long_tail_count <= 7
    assert 2 <= buyer_intent_count <= 3
    assert broad_count + long_tail_count + buyer_intent_count == 13


async def test_buyer_intent_tag_without_marker_gets_recipient_fallback(config, tmp_path):
    raw = _raw_content(
        buyer_intent_tags=["totally generic phrase", "gift for dad", "custom name gift"]
    )
    agent = _agent(_mock_claude(raw), config, tmp_path)

    result = await agent.execute(_input())

    buyer_intent_markers = ["gift", "personalized", "custom", "present"]
    assert sum(1 for t in result.tags if any(m in t.lower() for m in buyer_intent_markers)) >= 2


# --- tests: description -----------------------------------------------------------


async def test_description_primary_keyword_in_first_sentence_and_disclosure_present(
    config, tmp_path
):
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(_input())

    assert "pickleball mug for dad" in result.description[:160].lower()
    assert AI_DISCLOSURE in result.description


async def test_disclosure_appended_even_if_claude_never_asked_for_it(config, tmp_path):
    # _RawListingContent has no disclosure field at all — this just confirms
    # the agent always appends it regardless of Claude's creative content.
    raw = _raw_content(closing_note="")
    agent = _agent(_mock_claude(raw), config, tmp_path)

    result = await agent.execute(_input())

    assert result.description.count(AI_DISCLOSURE) == 1


# --- tests: personalization tracks -------------------------------------------------


async def test_track_fixed_has_no_overlay_zone_and_fixed_variant_names(config, tmp_path):
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(_input(personalization_track="fixed"))

    settings = result.personalization_settings
    assert settings.track == "fixed"
    assert settings.overlay_zone is None
    assert settings.fixed_variant_names
    assert "Dad" in settings.fixed_variant_names
    assert result.recommended_price_usd == 22.0
    assert result.attributes["craft_type"] == "Printing"
    assert result.attributes["personalization_type"] == "Name"


async def test_track_overlay_has_overlay_zone_and_correct_field_settings(config, tmp_path):
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)
    image_path = _write_real_illustration(tmp_path)

    result = await agent.execute(_input(personalization_track="overlay", approved_image_path=image_path))

    settings = result.personalization_settings
    assert settings.track == "overlay"
    assert settings.overlay_zone is not None
    assert settings.overlay_zone.max_chars == 20
    assert settings.fixed_variant_names is None
    assert settings.dropdown_options is None
    assert result.recommended_price_usd == 24.0
    assert result.attributes["craft_type"] == "Custom"
    assert result.attributes["personalization_type"] == "Name"


async def test_track_dropdown_overlay_populates_dropdown_options_from_lane_config(config, tmp_path):
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)
    image_path = _write_real_illustration(tmp_path)
    boating_input = _input(
        lane="boating",
        personalization_track="dropdown_overlay",
        design_brief=_design_brief(lane="boating", palette="nautical"),
        approved_image_path=image_path,
    )

    result = await agent.execute(boating_input)

    settings = result.personalization_settings
    assert settings.track == "dropdown_overlay"
    assert settings.dropdown_name == "boat_type"
    assert settings.dropdown_options == ["Bass Boat", "Pontoon", "Sailboat"]
    assert settings.overlay_zone is not None
    assert result.recommended_price_usd == 26.0
    assert result.attributes["personalization_type"] == "Name + Boat Type"


# --- Track B/C overlay_zone.detected_bottom_y_px (2026-07-10 fix) ---------------


async def test_track_overlay_detected_bottom_y_px_matches_text_composition(config, tmp_path):
    """Part 3: the overlay zone's detected_bottom_y_px must be exactly what
    text_composition.personalization_zone_top_y() computes for this same
    image — Pillow (Track A) and Printify's overlay engine (Tracks B/C) must
    agree on position."""
    image_path = _write_real_illustration(tmp_path)
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(_input(personalization_track="overlay", approved_image_path=image_path))

    expected_y = personalization_zone_top_y(Path(image_path))
    assert result.personalization_settings.overlay_zone.detected_bottom_y_px == expected_y


async def test_track_dropdown_overlay_detected_bottom_y_px_matches_text_composition(config, tmp_path):
    image_path = _write_real_illustration(tmp_path)
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)
    boating_input = _input(
        lane="boating",
        personalization_track="dropdown_overlay",
        design_brief=_design_brief(lane="boating", palette="nautical"),
        approved_image_path=image_path,
    )

    result = await agent.execute(boating_input)

    expected_y = personalization_zone_top_y(Path(image_path))
    assert result.personalization_settings.overlay_zone.detected_bottom_y_px == expected_y


# --- Track "none" — non-personalized (BLUEPRINT §3's 4th track, 2026-07-10) -----


async def test_track_none_has_no_personalization_settings(config, tmp_path):
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(_input(personalization_track="none"))

    assert result.personalization_settings is None
    assert result.recommended_price_usd == 22.0
    assert result.attributes["personalization_type"] == "None"
    assert result.attributes["craft_type"] == "Printing"


async def test_track_none_title_has_no_personalization_language(config, tmp_path):
    """Title's 2nd segment is always the design reference (concept_name) —
    no "Personalized"/"Custom Name" anywhere, for any track."""
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(
        _input(
            personalization_track="none",
            design_brief=_design_brief(concept_name="Owl Guardian Badge"),
        )
    )

    assert "Owl Guardian Badge" in result.title
    assert "personalized" not in result.title.lower()
    assert "custom name" not in result.title.lower()


async def test_track_none_tags_exclude_personalization_language(config, tmp_path):
    """The shared `_raw_content()` fixture's buyer_intent_tags include
    "personalized present"/"custom name gift" — both must be filtered out
    (replaced, not dropped, so the tag count stays at 13) for track "none"."""
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(_input(personalization_track="none"))

    assert len(result.tags) == 13
    assert not any(_is_personalization_tag(tag) for tag in result.tags)


async def test_track_none_description_has_no_personalization_language(config, tmp_path):
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(_input(personalization_track="none"))

    lowered = result.description.lower()
    assert "personalized" not in lowered
    assert "add your name" not in lowered
    assert "custom name" not in lowered


def test_build_user_prompt_warns_claude_off_customization_language_for_no_custom_tracks():
    none_input = _input(personalization_track="none")
    fixed_input = _input(personalization_track="fixed")
    overlay_input = _input(personalization_track="overlay")
    lane_config = _sport_lanes().lanes["pickleball"]

    none_prompt = ListingWriterAgent._build_user_prompt(none_input, lane_config)
    fixed_prompt = ListingWriterAgent._build_user_prompt(fixed_input, lane_config)
    overlay_prompt = ListingWriterAgent._build_user_prompt(overlay_input, lane_config)

    assert "NO personalization" in none_prompt
    assert "NO personalization" not in fixed_prompt
    assert "FIXED preset dropdown" in fixed_prompt
    assert "FIXED preset dropdown" not in none_prompt
    assert "FIXED preset dropdown" not in overlay_prompt
    assert "custom" not in overlay_prompt.lower()


# --- Track "fixed" — preset dropdown, never buyer-typed (2026-07-21) -----------
# Evan: for "fixed" listings, never say "custom"/"add your name"/anything
# implying free-text customization in the title or description (the buyer
# only ever picks a name off a preset dropdown, like choosing a variant) —
# same rule track "none" already had, extended to "fixed" for the same
# reason.


async def test_track_fixed_title_has_no_customization_language(config, tmp_path):
    """The design's own concept_name is used for the 2nd segment, same as
    track "none" — never a raw "Custom Name Mug"-style phrase."""
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(
        _input(
            personalization_track="fixed",
            design_brief=_design_brief(concept_name="Home Court Badge"),
        )
    )

    lowered = result.title.lower()
    assert "custom" not in lowered
    assert "add your name" not in lowered
    assert "Home Court Badge" in result.title


async def test_track_fixed_tags_exclude_customization_language(config, tmp_path):
    """The shared `_raw_content()` fixture's buyer_intent_tags include
    "personalized present"/"custom name gift" — both must be filtered out
    (replaced, not dropped, so the tag count stays at 13) for track "fixed"."""
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(_input(personalization_track="fixed"))

    assert len(result.tags) == 13
    assert not any(_is_personalization_tag(tag) for tag in result.tags)


async def test_track_fixed_description_has_no_customization_language(config, tmp_path):
    raw = _raw_content(
        opening_hook="add your own custom name to make it personal.",
        closing_note="fully customizable for any recipient.",
    )
    agent = _agent(_mock_claude(raw), config, tmp_path)

    result = await agent.execute(_input(personalization_track="fixed"))

    lowered = result.description.lower()
    assert "custom" not in lowered
    assert "add your" not in lowered


async def test_track_fixed_title_falls_back_when_seo_keywords_contain_custom(config, tmp_path):
    """Regression: the live incident this rule came from — the SEO keyword
    bank handed back "custom pickleball mug" as the primary keyword (the only
    keyword field the new 2-segment title formula actually uses), and it
    landed straight in a "fixed"-track title verbatim. The safe fallback
    keyword must be used instead."""
    ka = _keyword_allocation(primary="custom pickleball mug")
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(_input(keyword_allocation=ka, personalization_track="fixed"))

    assert "custom" not in result.title.lower()


async def test_dropdown_overlay_without_lane_options_raises(config, tmp_path):
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)
    # "golf" lane has a dropdown entry but no populated options list.
    golf_input = _input(
        lane="golf",
        personalization_track="dropdown_overlay",
        design_brief=_design_brief(lane="golf"),
    )

    with pytest.raises(ListingWriterError, match="golf"):
        await agent.execute(golf_input)


async def test_unknown_lane_raises(config, tmp_path):
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    with pytest.raises(ListingWriterError, match="unknown_lane"):
        await agent.execute(
            _input(lane="unknown_lane", design_brief=_design_brief(lane="unknown_lane"))
        )


# --- tests: attribute reshape (the schema-bug regression) --------------------------


async def test_attribute_reshape_populates_all_keys_from_closed_schema(config, tmp_path):
    agent = _agent(_mock_claude(_raw_content()), config, tmp_path)

    result = await agent.execute(_input())

    assert result.attributes != {}
    assert result.attributes["primary_color"] == "Forest Green"
    assert result.attributes["secondary_color"] == "Cream"


async def test_holiday_derived_from_occasion_not_asked_of_claude(config, tmp_path):
    raw = _raw_content(occasion="Father's Day")
    agent = _agent(_mock_claude(raw), config, tmp_path)

    result = await agent.execute(_input())

    assert result.attributes["occasion"] == "Father's Day"
    assert result.attributes["holiday"] == "Father's Day"
    assert result.attributes["holiday"] in HOLIDAY_OPTIONS


async def test_no_holiday_key_when_occasion_is_not_a_holiday(config, tmp_path):
    raw = _raw_content(occasion="Birthday")
    agent = _agent(_mock_claude(raw), config, tmp_path)

    result = await agent.execute(_input())

    assert result.attributes["occasion"] == "Birthday"
    assert "holiday" not in result.attributes


async def test_invalid_occasion_from_claude_falls_back_to_just_because(config, tmp_path):
    raw = _raw_content(occasion="Not A Real Occasion")
    agent = _agent(_mock_claude(raw), config, tmp_path)

    result = await agent.execute(_input())

    assert result.attributes["occasion"] == "Just Because"


# --- tests: fail-closed on Claude errors -------------------------------------------


async def test_claude_failure_falls_back_to_best_effort_listing_and_logs_error(config, tmp_path):
    claude_client = _mock_claude_raising(ClaudeClientError("Claude did not return parsed output"))
    agent = _agent(claude_client, config, tmp_path)

    result = await agent.execute(_input())

    assert isinstance(result, ListingContent)
    assert result.degraded is True
    assert len(result.tags) == 13
    assert AI_DISCLOSURE in result.description
    # full-schema attempt + simplified-schema retry, both failed, before fallback
    assert claude_client.call_structured.await_count == 2

    log_path = tmp_path / "errors" / f"listing_writer_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
    assert log_path.exists()
    record = json.loads(log_path.read_text().splitlines()[-1])
    assert record["lane"] == "pickleball"
    assert "Claude did not return parsed output" in record["message"]


async def test_simplified_retry_success_avoids_fallback_and_is_not_degraded(config, tmp_path):
    """Stability sprint Phase 3: when the full-schema call fails to parse but
    the simplified-schema retry succeeds, the result uses Claude's genuine
    picks for the fields it did supply (not the generic fallback template)
    and is NOT flagged degraded — the retry recovered, no lane was skipped."""
    claude_client = MagicMock()
    call_count = 0

    async def _call_structured(**kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise ClaudeClientError("Claude did not return parsed output")
        assert kwargs["output_model"] is _SimpleListingContent
        return ClaudeCallResult(
            content=_SimpleListingContent(
                occasion="Father's Day",
                recipient="Dad",
                style="Vintage",
                opening_hook="crafted for the player who never stops talking about their game.",
            ),
            input_tokens=100,
            output_tokens=50,
        )

    claude_client.call_structured = AsyncMock(side_effect=_call_structured)
    agent = _agent(claude_client, config, tmp_path)

    result = await agent.execute(_input())

    assert result.degraded is False
    assert result.attributes["occasion"] == "Father's Day"
    assert result.attributes["recipient"] == "Dad"
    assert call_count == 2


# --- optional live test ------------------------------------------------------------


@pytest.mark.live
@pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_API_KEY"), reason="requires a real ANTHROPIC_API_KEY in .env"
)
async def test_live_call_returns_non_empty_attributes_dict(config, tmp_path):
    """Hits the real Claude API once — the regression test for the
    open-dict schema bug documented in docs/prompting_notes.md: attributes
    must never come back empty."""
    live_client = ClaudeClient()
    agent = _agent(live_client, config, tmp_path)

    result = await agent.execute(_input())

    assert isinstance(result, ListingContent)
    assert result.attributes != {}
    expected_keys = {
        "occasion",
        "recipient",
        "style",
        "primary_color",
        "secondary_color",
        "personalization_type",
        "material",
        "capacity",
        "room",
        "craft_type",
    }
    assert expected_keys <= set(result.attributes.keys())
    assert len(result.tags) == 13
