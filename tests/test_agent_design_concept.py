import json
import os
from datetime import datetime, timezone
from typing import Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.design_concept import (
    _RESERVED_ZONE_TRIGGER_PHRASES,
    NEGATIVE_BACKGROUND_TERMS,
    NEGATIVE_BLANK_ZONE_TERMS,
    NEGATIVE_TEXT_TERMS,
    NEGATIVE_YEAR_TERMS,
    SAYING_SUBSTYLES,
    SAYING_TEMPLATES,
    DesignConceptAgent,
    DesignConceptError,
    _augment_ideogram_prompt_string,
    _augment_negative_prompt,
    _ConceptCandidate,
    _ConceptCandidateBatch,
    _contains_banned_year_reference,
    _fallback_batch,
    _strip_reserved_zone_sentences,
    _total_score,
)
from src.clients.claude import ClaudeCallResult, ClaudeClient, ClaudeClientError
from src.models.config import AgentModelConfig
from src.models.design import DesignConceptInput, IdeogramPrompt, PersonalizationZone
from src.models.seo import TrendBrief

# --- fixtures ----------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


WOODSY_HEXES = {"#2C5F3F", "#F4EBD4", "#B25A3E", "#D4A24C", "#6B4226"}
NAUTICAL_HEXES = {"#1D3557", "#F1E7D0", "#B25A3E", "#C9A96E", "#2A6F73"}

_FIRST_TEMPLATE = next(iter(SAYING_TEMPLATES))
_FIRST_SUBSTYLE = SAYING_SUBSTYLES[0]


@pytest.fixture
def config() -> AgentModelConfig:
    # 4096 matches config/model_config.yaml's design_concept setting — 2048
    # was verified live (stability sprint 1) to truncate a 3-candidate batch
    # mid-JSON; keeping the test fixture in sync avoids the same truncation
    # showing up as a spurious live-test failure instead of a real regression.
    return AgentModelConfig(model="claude-sonnet-5", temperature=1.0, max_tokens=4096)


@pytest.fixture
def brand_config() -> dict:
    return {
        "shop_name": "Test Shop",
        "visual": {
            "style": "vintage_badge",
            "banned_styles": ["photorealistic", "modern_flat"],
            "distress_texture": {"enabled": True, "opacity": 0.15, "type": "halftone_screenprint"},
        },
        "palettes": {
            "woodsy": {
                "forest_green": "#2C5F3F",
                "cream": "#F4EBD4",
                "warm_rust": "#B25A3E",
                "mustard": "#D4A24C",
                "warm_brown": "#6B4226",
                "used_for": ["pickleball", "golf"],
            },
            "nautical": {
                "navy": "#1D3557",
                "weathered_white": "#F1E7D0",
                "rust": "#B25A3E",
                "rope_tan": "#C9A96E",
                "deep_teal": "#2A6F73",
                "used_for": ["saltwater_fishing", "boating"],
            },
        },
        "banned_colors": ["neon", "pastel_pink", "chrome"],
        "typography": {
            "decorative": {"style_families": ["retro_condensed_slab_serif"]},
            "personalization_zone": {
                "style_family": "condensed_sans",
                "max_chars": 20,
                "single_line": True,
            },
        },
        "composition": {
            "badge_area_pct_of_mug_print_area": 0.70,
            "safe_margin_pct": 0.15,
            "personalization_zone": {
                "width_pct_of_badge": 0.65,
                "position": "bottom_third",
                "shape": "horizontal_rectangle",
            },
        },
        "voice": {"tone": "prideful identity-marker", "banned_registers": ["sarcastic", "crude"]},
    }


@pytest.fixture
def trend_brief() -> TrendBrief:
    return TrendBrief(
        lane="pickleball",
        top_selling_themes=["dad-gift angle", "Est. + Year title format"],
        emerging_phrases=["dink responsibly"],
        saturation_signals=["pickleball gift"],
        opportunity_gaps=["dink responsibly"],
        generated_at=_now(),
    )


def _input(
    brand_config,
    trend_brief,
    *,
    lane: str = "pickleball",
    palette: str = "woodsy",
    target_keyword: str = "pickleball mug for dad",
    published_history: Optional[list[str]] = None,
) -> DesignConceptInput:
    return DesignConceptInput(
        lane=lane,
        palette=palette,
        brand_config=brand_config,
        trend_brief=trend_brief,
        target_keyword=target_keyword,
        published_history=published_history or [],
    )


def _candidate(
    *,
    concept_name: str = "Home Court Badge",
    top_text_content: str = "HOME COURT",
    bottom_text_content: str = "TRUE FAN",
    palette_hex_codes: Optional[list[str]] = None,
    shape: str = "horizontal_rectangle",
    relevance_score: int = 80,
    distinctiveness_score: int = 80,
    buyer_appeal_score: int = 80,
    recommended: bool = False,
    visual_description: str = "Circular vintage badge illustration with crossed paddles and a pickleball, no text.",
    ideogram_prompt_string: str = "Vintage badge illustration, circular, crossed paddles, forest green and cream, halftone texture...",
) -> _ConceptCandidate:
    return _ConceptCandidate(
        concept_name=concept_name,
        visual_description=visual_description,
        top_text_content=top_text_content,
        bottom_text_content=bottom_text_content,
        palette_hex_codes=palette_hex_codes or ["#2C5F3F", "#F4EBD4"],
        personalization_zone=PersonalizationZone(shape=shape),
        ideogram_prompt_string=ideogram_prompt_string,
        negative_prompt="no photorealism, no gradients, no extra limbs, no warped hands",
        relevance_score=relevance_score,
        distinctiveness_score=distinctiveness_score,
        buyer_appeal_score=buyer_appeal_score,
        recommended=recommended,
    )


def _mock_claude(candidates: list[_ConceptCandidate]) -> MagicMock:
    client = MagicMock()

    async def _call_structured(**kwargs):
        assert kwargs["output_model"] is _ConceptCandidateBatch
        return ClaudeCallResult(
            content=_ConceptCandidateBatch(candidates=candidates),
            input_tokens=100,
            output_tokens=200,
        )

    client.call_structured = AsyncMock(side_effect=_call_structured)
    return client


def _mock_claude_raising(exc: Exception) -> MagicMock:
    client = MagicMock()
    client.call_structured = AsyncMock(side_effect=exc)
    return client


def _agent(claude_client, config, tmp_path) -> DesignConceptAgent:
    return DesignConceptAgent(
        claude_client=claude_client,
        config=config,
        cadence_state_path=tmp_path / "cadence_state.json",
    )


# --- tests ---------------------------------------------------------------------


async def test_well_shaped_output_all_fields_present(config, brand_config, trend_brief, tmp_path):
    candidates = [
        _candidate(
            concept_name="Home Court Badge",
            recommended=True,
            relevance_score=90, distinctiveness_score=85, buyer_appeal_score=88,
        ),
        _candidate(
            concept_name="Dink Responsibly Crest",
            relevance_score=70, distinctiveness_score=75, buyer_appeal_score=70,
        ),
        _candidate(
            concept_name="Paddle Legends Shield",
            relevance_score=60, distinctiveness_score=65, buyer_appeal_score=60,
        ),
    ]
    agent = _agent(_mock_claude(candidates), config, tmp_path)
    input_data = _input(brand_config, trend_brief)

    result = await agent.execute(input_data)

    assert isinstance(result, IdeogramPrompt)
    assert result.concept_name == "Home Court Badge"
    assert result.seo_anchor_keyword == "pickleball mug for dad"
    assert result.lane == "pickleball"
    assert result.palette == "woodsy"
    assert result.visual_description
    assert result.ideogram_prompt_string
    assert result.negative_prompt
    assert result.top_text_content
    assert result.bottom_text_content
    assert result.personalization_zone.shape == "horizontal_rectangle"
    assert set(result.palette_hex_codes) <= WOODSY_HEXES


async def test_multi_shot_recommended_flag_wins_over_higher_score(
    config, brand_config, trend_brief, tmp_path
):
    candidates = [
        _candidate(
            concept_name="Highest Score Not Recommended",
            recommended=False,
            relevance_score=95, distinctiveness_score=95, buyer_appeal_score=95,
        ),
        _candidate(
            concept_name="Recommended Winner",
            recommended=True,
            relevance_score=60, distinctiveness_score=60, buyer_appeal_score=60,
        ),
        _candidate(
            concept_name="Lowest Score",
            recommended=False,
            relevance_score=50, distinctiveness_score=50, buyer_appeal_score=50,
        ),
    ]
    agent = _agent(_mock_claude(candidates), config, tmp_path)
    input_data = _input(brand_config, trend_brief)

    result = await agent.execute(input_data)

    assert result.concept_name == "Recommended Winner"


async def test_fallback_to_highest_score_when_no_recommended_flag(
    config, brand_config, trend_brief, tmp_path
):
    candidates = [
        _candidate(
            concept_name="Best Score",
            recommended=False,
            relevance_score=95, distinctiveness_score=95, buyer_appeal_score=95,
        ),
        _candidate(
            concept_name="Middle Score",
            recommended=False,
            relevance_score=60, distinctiveness_score=60, buyer_appeal_score=60,
        ),
        _candidate(
            concept_name="Lowest Score",
            recommended=False,
            relevance_score=50, distinctiveness_score=50, buyer_appeal_score=50,
        ),
    ]
    agent = _agent(_mock_claude(candidates), config, tmp_path)
    input_data = _input(brand_config, trend_brief)

    result = await agent.execute(input_data)

    assert result.concept_name == "Best Score"


async def test_exclusion_enforcement_drops_duplicate_and_uses_next_candidate(
    config, brand_config, trend_brief, tmp_path
):
    candidates = [
        _candidate(
            concept_name="Home Court Badge",  # duplicates published_history
            recommended=True,
            relevance_score=90, distinctiveness_score=90, buyer_appeal_score=90,
        ),
        _candidate(
            concept_name="Dink Responsibly Crest",
            relevance_score=80, distinctiveness_score=80, buyer_appeal_score=80,
        ),
        _candidate(
            concept_name="Paddle Legends Shield",
            relevance_score=50, distinctiveness_score=50, buyer_appeal_score=50,
        ),
    ]
    agent = _agent(_mock_claude(candidates), config, tmp_path)
    input_data = _input(brand_config, trend_brief, published_history=["Home Court Badge"])

    result = await agent.execute(input_data)

    assert result.concept_name == "Dink Responsibly Crest"


async def test_exclusion_is_case_insensitive(config, brand_config, trend_brief, tmp_path):
    candidates = [
        _candidate(
            concept_name="home court badge",  # same as published entry, different case
            recommended=True,
            relevance_score=90, distinctiveness_score=90, buyer_appeal_score=90,
        ),
        _candidate(
            concept_name="Dink Responsibly Crest",
            relevance_score=80, distinctiveness_score=80, buyer_appeal_score=80,
        ),
        _candidate(
            concept_name="Paddle Legends Shield",
            relevance_score=50, distinctiveness_score=50, buyer_appeal_score=50,
        ),
    ]
    agent = _agent(_mock_claude(candidates), config, tmp_path)
    input_data = _input(brand_config, trend_brief, published_history=["Home Court Badge"])

    result = await agent.execute(input_data)

    assert result.concept_name == "Dink Responsibly Crest"


async def test_saying_rotation_cursors_advance_across_runs(
    config, brand_config, trend_brief, tmp_path
):
    """2026-08-04 pivot: two independent cursors (template + sub-style)
    replace the old single archetype_cursors field."""
    candidates = [
        _candidate(concept_name="A", recommended=True),
        _candidate(concept_name="B"),
        _candidate(concept_name="C"),
    ]
    cadence_path = tmp_path / "cadence_state.json"
    agent = DesignConceptAgent(
        claude_client=_mock_claude(candidates), config=config, cadence_state_path=cadence_path
    )
    input_data = _input(brand_config, trend_brief)

    await agent.execute(input_data)
    state_after_first = json.loads(cadence_path.read_text())
    assert state_after_first["saying_template_cursors"]["pickleball"] == 1
    assert state_after_first["saying_substyle_cursors"]["pickleball"] == 1

    await agent.execute(input_data)
    state_after_second = json.loads(cadence_path.read_text())
    assert state_after_second["saying_template_cursors"]["pickleball"] == 2
    # 2 sub-styles: index 0 then 1, cursor wraps back to 0 after the 2nd run
    assert state_after_second["saying_substyle_cursors"]["pickleball"] == 0


def test_saying_templates_and_substyles_are_nonempty_and_distinct():
    assert len(SAYING_TEMPLATES) >= 2
    assert len(set(SAYING_TEMPLATES.keys())) == len(SAYING_TEMPLATES)
    assert len(SAYING_SUBSTYLES) == 2
    assert len(set(SAYING_SUBSTYLES)) == len(SAYING_SUBSTYLES)


async def test_rogue_hex_is_corrected_to_nearest_palette_color(
    config, brand_config, trend_brief, tmp_path
):
    candidates = [
        _candidate(
            concept_name="Home Court Badge",
            recommended=True,
            palette_hex_codes=["#2C5F3F", "#FF00FF"],  # one valid, one rogue neon
            relevance_score=90, distinctiveness_score=90, buyer_appeal_score=90,
        ),
        _candidate(concept_name="B", relevance_score=10, distinctiveness_score=10, buyer_appeal_score=10),
        _candidate(concept_name="C", relevance_score=5, distinctiveness_score=5, buyer_appeal_score=5),
    ]
    agent = _agent(_mock_claude(candidates), config, tmp_path)
    input_data = _input(brand_config, trend_brief)

    result = await agent.execute(input_data)

    assert result.concept_name == "Home Court Badge"
    assert set(result.palette_hex_codes) <= WOODSY_HEXES
    assert "#FF00FF" not in result.palette_hex_codes
    assert "#2C5F3F" in result.palette_hex_codes


async def test_all_candidates_fail_verification_raises(config, brand_config, trend_brief, tmp_path):
    candidates = [
        _candidate(concept_name="A", shape="curved_banner", recommended=True),
        _candidate(concept_name="B", shape="curved_banner"),
        _candidate(concept_name="C", shape="curved_banner"),
    ]
    cadence_path = tmp_path / "cadence_state.json"
    agent = DesignConceptAgent(
        claude_client=_mock_claude(candidates), config=config, cadence_state_path=cadence_path
    )
    input_data = _input(brand_config, trend_brief)

    with pytest.raises(DesignConceptError, match="failed"):
        await agent.execute(input_data)

    # The saying template/sub-style were already consumed for this run
    # (passed to Claude as constraints) before verification ran, so both
    # cursors still advance even though the design itself is skipped.
    state = json.loads(cadence_path.read_text())
    assert state["saying_template_cursors"]["pickleball"] == 1
    assert state["saying_substyle_cursors"]["pickleball"] == 1


# --- tests: closed-schema scoring (the open-dict bug regression) -------------------


def test_total_score_sums_the_three_named_fields_not_a_dict():
    """Direct regression test for the bug that broke the live pickleball dry
    run: `scores` used to be a `dict[str, int]` that Claude's structured
    output reliably satisfied with `{}` (see docs/prompting_notes.md). Now
    that it's three named int fields, confirm the closed-schema response
    reshapes into the correct total via plain field access, not dict lookups."""
    candidate = _candidate(relevance_score=90, distinctiveness_score=70, buyer_appeal_score=55)

    assert _total_score(candidate) == 90 + 70 + 55


# --- tests: fail-closed fallback (never skip a lane on a Claude parse failure) -----


async def test_claude_failure_falls_back_to_deterministic_template_and_logs_error(
    config, brand_config, trend_brief, tmp_path
):
    """Stability sprint Phase 2/3: a Claude structured-output failure (the
    exact live failure — `ClaudeClientError: Claude did not return a parsed
    _ConceptCandidateBatch`) must degrade to a deterministic template concept
    instead of raising and skipping the lane for the day."""
    claude_client = _mock_claude_raising(
        ClaudeClientError("Claude did not return a parsed _ConceptCandidateBatch")
    )
    agent = DesignConceptAgent(
        claude_client=claude_client,
        config=config,
        cadence_state_path=tmp_path / "cadence_state.json",
        errors_dir=tmp_path / "errors",
    )
    input_data = _input(brand_config, trend_brief)

    result = await agent.execute(input_data)

    assert isinstance(result, IdeogramPrompt)
    assert result.degraded is True
    assert result.personalization_zone.shape == "horizontal_rectangle"
    assert set(result.palette_hex_codes) <= WOODSY_HEXES
    assert result.concept_name
    assert result.ideogram_prompt_string
    # both the full-schema call AND the simplified-schema retry were attempted
    # before falling back
    assert claude_client.call_structured.await_count == 2

    log_path = tmp_path / "errors" / f"design_concept_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
    assert log_path.exists()
    record = json.loads(log_path.read_text().splitlines()[-1])
    assert record["lane"] == "pickleball"
    assert "Claude did not return a parsed _ConceptCandidateBatch" in record["message"]


async def test_claude_failure_fallback_still_respects_exclusion_history(
    config, brand_config, trend_brief, tmp_path
):
    """The deterministic fallback still has to run the same post-hoc
    verification as a real Claude response — this only passes if the
    fallback's 3 templated candidates are actually distinct enough for at
    least one to clear the published_history duplicate-name check."""
    claude_client = _mock_claude_raising(ClaudeClientError("boom"))
    agent = DesignConceptAgent(
        claude_client=claude_client,
        config=config,
        cadence_state_path=tmp_path / "cadence_state.json",
        errors_dir=tmp_path / "errors",
    )
    # Collides with the fallback's variant-0 (recommended) concept name so the
    # verification loop is forced to fall through to variant 1 or 2.
    colliding_name = _fallback_batch(
        _input(brand_config, trend_brief), _FIRST_TEMPLATE, _FIRST_SUBSTYLE, ["#2C5F3F"]
    ).candidates[0].concept_name
    input_data = _input(brand_config, trend_brief, published_history=[colliding_name])

    result = await agent.execute(input_data)

    assert result.degraded is True
    assert result.concept_name.strip().lower() != colliding_name.strip().lower()


# --- tests: 2026-07-09 revert (Ideogram-integrated text + contrast augmentation) ---


@pytest.mark.parametrize("substyle", SAYING_SUBSTYLES)
def test_augment_ideogram_prompt_string_appends_integrated_text_and_background_clauses(substyle):
    augmented = _augment_ideogram_prompt_string("Base prompt.", "HOME COURT", "TRUE FAN", substyle)

    assert augmented.startswith("Base prompt.")
    assert '"HOME COURT"' in augmented
    assert '"TRUE FAN"' in augmented
    assert "contrast" in augmented
    assert "Transparent background" in augmented
    assert "PNG with alpha channel" in augmented


def test_augment_ideogram_prompt_string_typography_only_has_no_illustration_language():
    augmented = _augment_ideogram_prompt_string("Base prompt.", "HOME COURT", "TRUE FAN", "typography_only")
    assert "No illustrated character or scene" in augmented


def test_augment_ideogram_prompt_string_illustrated_caption_mentions_a_character():
    augmented = _augment_ideogram_prompt_string(
        "Base prompt.", "HOME COURT", "TRUE FAN", "illustrated_caption"
    )
    assert "illustrated character or icon" in augmented


def test_augment_negative_prompt_appends_to_existing_terms():
    augmented = _augment_negative_prompt("no warped hands, no extra limbs")

    assert augmented.startswith("no warped hands, no extra limbs, ")
    assert "colored background" in augmented
    assert "paper texture background" in augmented
    # Fix 2: blank-placeholder-zone terms are appended alongside the
    # existing background terms, not just background terms.
    assert "blank rectangle" in augmented
    assert "empty ribbon" in augmented
    # 2026-07-09 revert: contrast/legibility negative terms, not a blanket
    # ban on text (Ideogram is supposed to render text again).
    assert "low contrast text" in augmented
    assert "misspelled text" in augmented
    # Brand cleanup (2026-07-11): no "Est."/founding-year references either.
    assert "Established" in augmented
    assert "2024" in augmented


def test_augment_negative_prompt_handles_empty_negative_prompt():
    assert (
        _augment_negative_prompt("")
        == f"{NEGATIVE_BACKGROUND_TERMS}, {NEGATIVE_BLANK_ZONE_TERMS}, {NEGATIVE_TEXT_TERMS}, "
        f"{NEGATIVE_YEAR_TERMS}"
    )


async def test_result_ideogram_prompt_string_carries_background_and_integrated_text_clause(
    config, brand_config, trend_brief, tmp_path
):
    candidates = [
        _candidate(concept_name="Home Court Badge", recommended=True),
        _candidate(concept_name="B"),
        _candidate(concept_name="C"),
    ]
    agent = _agent(_mock_claude(candidates), config, tmp_path)
    input_data = _input(brand_config, trend_brief)

    result = await agent.execute(input_data)

    assert "Transparent background" in result.ideogram_prompt_string
    assert result.top_text_content == "HOME COURT"
    assert result.bottom_text_content == "TRUE FAN"
    # the actual phrases are quoted directly into the Ideogram-facing prompt
    assert '"HOME COURT"' in result.ideogram_prompt_string
    assert '"TRUE FAN"' in result.ideogram_prompt_string
    assert "colored background" in result.negative_prompt
    assert "low contrast text" in result.negative_prompt
    # original negative prompt content is preserved, not replaced
    assert "no photorealism" in result.negative_prompt


async def test_fallback_candidate_also_gets_background_and_integrated_text_augmentation(
    config, brand_config, trend_brief, tmp_path
):
    """The zero-Claude-call fallback path (all Claude calls failed) must get
    the same transparent-background/integrated-text guarantees as a real
    Claude response — the augmentation happens centrally on whichever
    candidate is chosen, not inside the Claude-response-only code path."""
    claude_client = _mock_claude_raising(ClaudeClientError("boom"))
    agent = DesignConceptAgent(
        claude_client=claude_client,
        config=config,
        cadence_state_path=tmp_path / "cadence_state.json",
        errors_dir=tmp_path / "errors",
    )
    input_data = _input(brand_config, trend_brief)

    result = await agent.execute(input_data)

    assert result.degraded is True
    assert "Transparent background" in result.ideogram_prompt_string
    assert f'"{result.top_text_content}"' in result.ideogram_prompt_string
    assert f'"{result.bottom_text_content}"' in result.ideogram_prompt_string
    assert "colored background" in result.negative_prompt
    # Fix 2: no blank personalization zone anywhere in the fallback template.
    assert result.negative_prompt.count("blank rectangle") >= 1
    assert result.top_text_content
    assert result.bottom_text_content


def test_fallback_batch_candidates_have_top_and_bottom_text_content_no_blank_zone(brand_config, trend_brief):
    """Fix 2 (2026-07-08, production-blocking): Ideogram used to be asked
    for a blank `personalization_zone` text element and every candidate —
    including QC-approved winners — shipped with an obviously
    template-generated blank spot. The zero-Claude-call fallback template
    must produce a complete, self-contained illustration like a real Claude
    response does — no reserved third text element for personalization."""
    input_data = _input(brand_config, trend_brief)

    batch = _fallback_batch(input_data, _FIRST_TEMPLATE, _FIRST_SUBSTYLE, ["#2C5F3F", "#F4EBD4"])

    for candidate in batch.candidates:
        assert candidate.top_text_content
        assert candidate.bottom_text_content
        assert "personalization" not in candidate.ideogram_prompt_string.lower()
        assert "personalization" not in candidate.visual_description.lower()
        # 2026-07-09 revert: the Ideogram-facing prompt DOES quote the actual
        # words to render now — Ideogram renders the badge's text again.
        assert candidate.top_text_content in candidate.ideogram_prompt_string
        assert candidate.bottom_text_content in candidate.ideogram_prompt_string


def test_system_prompt_instructs_ideogram_to_render_integrated_contrasting_text(brand_config, trend_brief):
    input_data = _input(brand_config, trend_brief)
    system = DesignConceptAgent._build_system_prompt(input_data, _FIRST_TEMPLATE, _FIRST_SUBSTYLE)

    assert "Ideogram renders the design's text directly again" in system
    assert "top_text_content" in system
    assert "bottom_text_content" in system
    # explicitly requires a contrasting text color
    assert "CONTRAST" in system
    # explicitly forbids a blank/placeholder zone (personalization only)
    assert "blank rectangle" in system


def test_system_prompt_includes_forced_saying_template_and_substyle(brand_config, trend_brief):
    input_data = _input(brand_config, trend_brief)
    system = DesignConceptAgent._build_system_prompt(input_data, _FIRST_TEMPLATE, _FIRST_SUBSTYLE)

    assert _FIRST_TEMPLATE in system
    assert SAYING_TEMPLATES[_FIRST_TEMPLATE] in system
    assert _FIRST_SUBSTYLE in system


# --- tests: brand cleanup (2026-07-11) — no "Est."/founding-year references --------


def test_system_prompt_includes_no_year_references_rule(brand_config, trend_brief):
    input_data = _input(brand_config, trend_brief)
    system = DesignConceptAgent._build_system_prompt(input_data, _FIRST_TEMPLATE, _FIRST_SUBSTYLE)

    assert 'NEVER include "Est.", "Established", "Since [year]"' in system


@pytest.mark.parametrize(
    "text",
    [
        "EST. 2024",
        "Est. 2024",
        "est 2024",
        "ESTD 2024",
        "Established 2024",
        "SINCE 1985",
        "Since 1985",
        "PICKLEBALL CLUB 2024",  # a bare year with no Est./Since wording at all
        "CLASS OF 2100",  # upper edge of the banned year range
        "FOUNDED 1900",  # lower edge of the banned year range
    ],
)
def test_contains_banned_year_reference_true_cases(text):
    assert _contains_banned_year_reference(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "HOME COURT",
        "TRUE FAN",
        "BEST DAD",  # contains "est" as a substring, not the standalone word
        "TESTED TOUGH",  # same — "est" is a substring of "tested"
        "GREATEST CATCH",  # same — "est" is a substring of "greatest"
        "SINCERELY YOURS",  # "since" is a substring of "sincerely", not standalone
        "CABIN 1899",  # just outside the banned [1900, 2100] range
        "MODEL 2101",  # just outside the banned [1900, 2100] range
        "",
    ],
)
def test_contains_banned_year_reference_false_cases(text):
    assert _contains_banned_year_reference(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "Below the ribbon, empty cream space at the bottom third of the badge is left plain and "
        "flat with no text or artwork, reserved only as a clean rectangle for later personalization "
        "overlay.",
        "A blank rectangle sits beneath the crest, left blank for the buyer's name.",
        "The lower third is left empty, an unfinished placeholder for a future name.",
    ],
)
def test_strip_reserved_zone_sentences_removes_violating_sentences(text):
    base = "A circular vintage badge with crossed paddles in forest green and cream."
    cleaned = _strip_reserved_zone_sentences(f"{base} {text}")

    assert cleaned == base
    for phrase in _RESERVED_ZONE_TRIGGER_PHRASES:
        assert phrase not in cleaned.lower()


def test_strip_reserved_zone_sentences_leaves_clean_text_untouched():
    clean_text = "A circular vintage badge with crossed paddles in forest green and cream."
    assert _strip_reserved_zone_sentences(clean_text) == clean_text


def test_strip_reserved_zone_sentences_falls_back_to_original_if_fully_stripped():
    text = "Reserved for later personalization overlay."
    assert _strip_reserved_zone_sentences(text) == text


async def test_reserved_zone_language_is_stripped_from_live_claude_candidate(
    config, brand_config, trend_brief, tmp_path
):
    """Root-caused 2026-07-14 after two consecutive pickleball QC failure
    streaks: TEXT_RULES tells Claude never to describe a blank/reserved
    personalization zone, but live output shows Claude ignores that
    instruction in most candidates (see design_concept.py's
    _RESERVED_ZONE_TRIGGER_PHRASES comment for the measured violation rate).
    This is the resulting-candidate-level backstop, mirroring the
    year-reference backstop below — strip, don't reject, since rejecting
    would exhaust the 3-candidate pool too often."""
    candidates = [
        _candidate(
            concept_name="Kitchen Line Council",
            recommended=True,
            relevance_score=95, distinctiveness_score=95, buyer_appeal_score=95,
            visual_description=(
                "A circular badge with crossed paddles. Below the ribbon, empty cream space at the "
                "bottom third of the badge is left plain and flat with no text or artwork, reserved "
                "only as a clean rectangle for later personalization overlay."
            ),
            ideogram_prompt_string=(
                "Vintage badge illustration, circular, crossed paddles. Bottom third left blank, "
                "reserved for later personalization overlay."
            ),
        ),
        _candidate(concept_name="B", relevance_score=50, distinctiveness_score=50, buyer_appeal_score=50),
        _candidate(concept_name="C", relevance_score=40, distinctiveness_score=40, buyer_appeal_score=40),
    ]
    agent = _agent(_mock_claude(candidates), config, tmp_path)
    input_data = _input(brand_config, trend_brief)

    result = await agent.execute(input_data)

    assert "reserved" not in result.visual_description.lower()
    assert "reserved" not in result.ideogram_prompt_string.lower()
    assert "personalization overlay" not in result.visual_description.lower()
    assert "personalization overlay" not in result.ideogram_prompt_string.lower()
    assert "crossed paddles" in result.visual_description.lower()


async def test_candidate_with_est_year_in_top_text_is_rejected_next_candidate_used(
    config, brand_config, trend_brief, tmp_path
):
    """The core programmatic-rejection behavior: a concept containing
    "Est. 2024" in top_text_content is dropped, even if Claude recommended
    it and scored it highest — the next clean candidate ships instead."""
    candidates = [
        _candidate(
            concept_name="Founding Year Badge",
            top_text_content="EST. 2024",
            bottom_text_content="TRUE FAN",
            recommended=True,
            relevance_score=95, distinctiveness_score=95, buyer_appeal_score=95,
        ),
        _candidate(
            concept_name="Clean Badge",
            top_text_content="HOME COURT",
            bottom_text_content="TRUE FAN",
            relevance_score=60, distinctiveness_score=60, buyer_appeal_score=60,
        ),
        _candidate(concept_name="C", relevance_score=50, distinctiveness_score=50, buyer_appeal_score=50),
    ]
    agent = _agent(_mock_claude(candidates), config, tmp_path)
    input_data = _input(brand_config, trend_brief)

    result = await agent.execute(input_data)

    assert result.concept_name == "Clean Badge"
    assert result.top_text_content == "HOME COURT"


async def test_candidate_with_since_year_in_bottom_text_is_rejected(
    config, brand_config, trend_brief, tmp_path
):
    candidates = [
        _candidate(
            concept_name="Founding Year Badge",
            top_text_content="HOME COURT",
            bottom_text_content="SINCE 1985",
            recommended=True,
            relevance_score=95, distinctiveness_score=95, buyer_appeal_score=95,
        ),
        _candidate(
            concept_name="Clean Badge",
            relevance_score=60, distinctiveness_score=60, buyer_appeal_score=60,
        ),
        _candidate(concept_name="C", relevance_score=50, distinctiveness_score=50, buyer_appeal_score=50),
    ]
    agent = _agent(_mock_claude(candidates), config, tmp_path)
    input_data = _input(brand_config, trend_brief)

    result = await agent.execute(input_data)

    assert result.concept_name == "Clean Badge"


async def test_all_candidates_with_year_references_raises(config, brand_config, trend_brief, tmp_path):
    candidates = [
        _candidate(concept_name="A", bottom_text_content="EST. 2024", recommended=True),
        _candidate(concept_name="B", bottom_text_content="ESTD 2020"),
        _candidate(concept_name="C", top_text_content="SINCE 1999"),
    ]
    agent = _agent(_mock_claude(candidates), config, tmp_path)
    input_data = _input(brand_config, trend_brief)

    with pytest.raises(DesignConceptError, match="Est./founding-year"):
        await agent.execute(input_data)


def test_fallback_batch_hooks_never_contain_banned_year_references(brand_config, trend_brief):
    """Regression: the zero-Claude-call fallback path bypasses every
    prompt-level defense, so its hardcoded hooks must be clean by
    construction — this used to fail before the 2026-07-11 cleanup, when
    _FALLBACK_TEXT_HOOKS included "EST." and "SINCE DAY ONE"."""
    input_data = _input(brand_config, trend_brief)

    batch = _fallback_batch(input_data, _FIRST_TEMPLATE, _FIRST_SUBSTYLE, ["#2C5F3F", "#F4EBD4"])

    for candidate in batch.candidates:
        assert not _contains_banned_year_reference(candidate.top_text_content)
        assert not _contains_banned_year_reference(candidate.bottom_text_content)


# --- optional live test ------------------------------------------------------------


@pytest.mark.live
@pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_API_KEY"), reason="requires a real ANTHROPIC_API_KEY in .env"
)
async def test_live_call_returns_well_shaped_non_degraded_batch(
    config, brand_config, trend_brief, tmp_path
):
    """Hits the real Claude API once — the regression test for the open-dict
    schema bug that broke the live `daily --dry-run --lane pickleball` run
    (ClaudeClientError: Claude did not return a parsed _ConceptCandidateBatch).
    Would have caught it before it hit production."""
    live_client = ClaudeClient()
    agent = DesignConceptAgent(
        claude_client=live_client,
        config=config,
        cadence_state_path=tmp_path / "cadence_state.json",
        errors_dir=tmp_path / "errors",
    )
    input_data = _input(brand_config, trend_brief)

    result = await agent.execute(input_data)

    assert isinstance(result, IdeogramPrompt)
    assert result.degraded is False
    assert result.concept_name
    assert result.visual_description
    assert result.ideogram_prompt_string
    assert result.negative_prompt
    assert result.top_text_content
    assert result.bottom_text_content
    assert result.personalization_zone.shape == "horizontal_rectangle"
    assert set(result.palette_hex_codes) <= WOODSY_HEXES
