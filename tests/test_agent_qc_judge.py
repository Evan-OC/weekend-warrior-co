import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.qc_judge import (
    DEFAULT_HARD_FAIL_RULES,
    QcJudgeAgent,
    QcJudgeError,
    _RawHardFailVerdict,
    _RawSoftScoring,
)
from src.clients.claude import ClaudeCallResult, ClaudeClient, ClaudeClientError
from src.models.config import AgentModelConfig
from src.models.design import (
    IdeogramPrompt,
    PersonalizationZone,
    QcInput,
    QcVerdict,
    ScoringRubric,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "qc"
GOOD_BADGE = FIXTURES_DIR / "good_badge.png"
BAD_BADGE = FIXTURES_DIR / "bad_badge.png"

RULE_NAMES = [rule.name for rule in DEFAULT_HARD_FAIL_RULES]
DIMENSION_NAMES = list(ScoringRubric().dimensions.keys())

# --- fixtures ----------------------------------------------------------------


@pytest.fixture
def config() -> AgentModelConfig:
    return AgentModelConfig(model="claude-sonnet-5", temperature=1.0, max_tokens=1024)


def _ideogram_prompt(**overrides) -> IdeogramPrompt:
    defaults = dict(
        concept_name="Home Court Badge",
        seo_anchor_keyword="pickleball mug for dad",
        visual_description="Circular vintage badge illustration with crossed paddles and a pickleball, no text.",
        top_text_content="HOME COURT",
        bottom_text_content="EST. 2026",
        palette_hex_codes=["#2C5F3F", "#F4EBD4", "#B25A3E"],
        personalization_zone=PersonalizationZone(),
        ideogram_prompt_string="Vintage circular badge illustration, forest green and cream, crossed paddles...",
        negative_prompt="no photorealism, no gradients, no extra limbs, no warped hands",
        lane="pickleball",
        palette="woodsy",
    )
    defaults.update(overrides)
    return IdeogramPrompt(**defaults)


def _qc_input(image_path: Path, **overrides) -> QcInput:
    defaults = dict(
        candidate_image_path=str(image_path),
        original_prompt=_ideogram_prompt(),
        hard_fail_checklist=DEFAULT_HARD_FAIL_RULES,
        scoring_rubric=ScoringRubric(),
        expected_top_text="HOME COURT",
        expected_bottom_text="EST. 2026",
    )
    defaults.update(overrides)
    return QcInput(**defaults)


def _raw_hard_fail_all_pass(**overrides) -> _RawHardFailVerdict:
    """A `_RawHardFailVerdict` with every hard-fail rule passing — the
    "Claude behaved" baseline for QC call 1. Pass e.g. `palette_compliance=False`
    to simulate a specific rule failing, or omit a field's override to leave it
    at its fail-closed default (False), modeling Claude never setting it."""
    fields: dict = dict.fromkeys(RULE_NAMES, True)
    fields["rationale"] = "Clean, centered vintage badge with legible text and a proper banner."
    fields.update(overrides)
    return _RawHardFailVerdict(**fields)


def _raw_soft_scoring(**overrides) -> _RawSoftScoring:
    """A `_RawSoftScoring` with every dimension scored and a quality_score set
    — the "Claude behaved" baseline for QC call 2. Pass e.g.
    `emotional_appeal=None` to model Claude never scoring that dimension."""
    fields: dict = dict.fromkeys(DIMENSION_NAMES, 80)
    fields["quality_score"] = 80
    fields["rationale"] = "Strong composition and clean palette execution."
    fields.update(overrides)
    return _RawSoftScoring(**fields)


def _mock_claude(hard_fail: _RawHardFailVerdict, soft: Optional[_RawSoftScoring] = None) -> MagicMock:
    """Mocks both QC calls. `soft` may be omitted for tests where the
    hard-fail call is expected to fail closed before a second call ever
    happens — if the agent calls for `_RawSoftScoring` anyway in that case,
    the assertion below fails loudly rather than silently returning None."""
    client = MagicMock()

    async def _call_structured(**kwargs):
        assert kwargs.get("images") and isinstance(kwargs["images"][0], bytes)
        if kwargs["output_model"] is _RawHardFailVerdict:
            return ClaudeCallResult(content=hard_fail, input_tokens=500, output_tokens=120)
        assert kwargs["output_model"] is _RawSoftScoring
        assert soft is not None, "soft-scoring call made but no _RawSoftScoring fixture was given"
        return ClaudeCallResult(content=soft, input_tokens=300, output_tokens=80)

    client.call_structured = AsyncMock(side_effect=_call_structured)
    return client


def _mock_claude_raising(exc: Exception) -> MagicMock:
    client = MagicMock()
    client.call_structured = AsyncMock(side_effect=exc)
    return client


def _agent(claude_client, config, tmp_path) -> QcJudgeAgent:
    return QcJudgeAgent(claude_client=claude_client, config=config, errors_dir=tmp_path / "errors")


# --- tests ---------------------------------------------------------------------


def test_hard_fail_rules_use_renamed_blank_placeholder_rule_not_personalization_zone_present():
    """Fix 2 (2026-07-08, production-blocking): Ideogram no longer renders a
    personalization zone at all, so the hard-fail rule that used to require
    one being *present* is inverted — it now requires no blank/placeholder
    area being present. Renamed accordingly."""
    assert "no_blank_placeholder_areas" in RULE_NAMES
    assert "personalization_zone_present" not in RULE_NAMES


def test_hard_fail_rules_use_renamed_text_rendered_correctly_rule():
    """Endgame text-reliability fix (2026-07-08): text is now rendered
    deterministically by the pipeline, not Ideogram, so the rule is renamed
    from text_legible_and_correct (implying an AI spelling risk) to
    text_rendered_correctly (implying a pipeline-rendering-bug risk).
    2026-07-09 revert: Ideogram renders the text again, so a failure here
    once again usually means an AI misspelling or missing text — but the
    rule keeps its current name."""
    assert "text_rendered_correctly" in RULE_NAMES
    assert "text_legible_and_correct" not in RULE_NAMES


def test_hard_fail_rules_include_contrast_and_overlap_checks():
    """2026-07-09 revert: two new hard-fail rules back Ideogram-integrated
    text with a vision-based second layer behind
    src/pipeline/contrast_check.py's deterministic Delta-E analysis."""
    assert "text_contrast_adequate" in RULE_NAMES
    assert "text_does_not_overlap_illustration_badly" in RULE_NAMES


def test_hard_fail_user_prompt_carries_expected_text_from_qc_input_not_original_prompt():
    """The hard-fail prompt must compare against QcInput.expected_top_text/
    expected_bottom_text (what Ideogram was told to render onto THIS
    candidate) — original_prompt.visual_description now describes Ideogram's
    text-integrated illustration directly (2026-07-09 revert)."""
    qc_input = _qc_input(
        GOOD_BADGE, expected_top_text="DINK RESPONSIBLY", expected_bottom_text="PICKLEBALL RANGER"
    )

    prompt_text = QcJudgeAgent._build_hard_fail_user_prompt(qc_input)

    assert "DINK RESPONSIBLY" in prompt_text
    assert "PICKLEBALL RANGER" in prompt_text
    assert "text integrated onto the badge shapes" in prompt_text


async def test_well_shaped_verdict_all_rules_and_dimensions_present(config, tmp_path):
    hard_fail = _raw_hard_fail_all_pass()
    soft = _raw_soft_scoring(quality_score=88)
    agent = _agent(_mock_claude(hard_fail, soft), config, tmp_path)

    result = await agent.execute(_qc_input(GOOD_BADGE))

    assert isinstance(result, QcVerdict)
    assert result.candidate_id == GOOD_BADGE.stem
    assert result.overall_pass is True
    assert result.quality_score == 88
    assert set(result.hard_fail_results.keys()) == set(RULE_NAMES)
    assert all(result.hard_fail_results.values())
    assert set(result.dimension_scores.keys()) == set(DIMENSION_NAMES)
    assert result.rationale


async def test_hard_fail_one_rule_failing_drops_score_and_never_calls_soft_scoring(config, tmp_path):
    hard_fail = _raw_hard_fail_all_pass(
        palette_compliance=False,
        rationale="Off-palette neon colors dominate the badge.",
    )
    claude_client = _mock_claude(hard_fail)  # no soft fixture — call 2 must never happen
    agent = _agent(claude_client, config, tmp_path)

    result = await agent.execute(_qc_input(BAD_BADGE))

    assert result.overall_pass is False
    assert result.quality_score is None
    assert result.hard_fail_results["palette_compliance"] is False
    for name in RULE_NAMES:
        if name != "palette_compliance":
            assert result.hard_fail_results[name] is True
    assert claude_client.call_structured.await_count == 1


async def test_text_contrast_inadequate_fails_closed(config, tmp_path):
    hard_fail = _raw_hard_fail_all_pass(
        text_contrast_adequate=False,
        rationale="Cream text on a cream shield is nearly invisible.",
    )
    claude_client = _mock_claude(hard_fail)  # no soft fixture — call 2 must never happen
    agent = _agent(claude_client, config, tmp_path)

    result = await agent.execute(_qc_input(BAD_BADGE))

    assert result.overall_pass is False
    assert result.quality_score is None
    assert result.hard_fail_results["text_contrast_adequate"] is False
    assert claude_client.call_structured.await_count == 1


async def test_text_overlaps_illustration_badly_fails_closed(config, tmp_path):
    hard_fail = _raw_hard_fail_all_pass(
        text_does_not_overlap_illustration_badly=False,
        rationale="Bottom banner text overlaps the main device and is unreadable.",
    )
    claude_client = _mock_claude(hard_fail)  # no soft fixture — call 2 must never happen
    agent = _agent(claude_client, config, tmp_path)

    result = await agent.execute(_qc_input(BAD_BADGE))

    assert result.overall_pass is False
    assert result.quality_score is None
    assert result.hard_fail_results["text_does_not_overlap_illustration_badly"] is False
    assert claude_client.call_structured.await_count == 1


async def test_missing_rule_from_claude_response_treated_as_hard_fail(config, tmp_path):
    # content_safety left at its fail-closed default (False) — models Claude
    # simply never setting that field in its response.
    hard_fail = _raw_hard_fail_all_pass(content_safety=False)
    claude_client = _mock_claude(hard_fail)
    agent = _agent(claude_client, config, tmp_path)

    result = await agent.execute(_qc_input(GOOD_BADGE))

    assert result.hard_fail_results["content_safety"] is False
    assert result.overall_pass is False
    assert result.quality_score is None
    assert claude_client.call_structured.await_count == 1


async def test_missing_dimension_score_treated_as_hard_fail(config, tmp_path):
    # emotional_appeal left unset (None) — models Claude never scoring that
    # dimension even though every hard-fail rule genuinely passed.
    hard_fail = _raw_hard_fail_all_pass()
    soft = _raw_soft_scoring(emotional_appeal=None, quality_score=85)
    agent = _agent(_mock_claude(hard_fail, soft), config, tmp_path)

    result = await agent.execute(_qc_input(GOOD_BADGE))

    assert result.overall_pass is False
    assert result.quality_score is None
    # Hard-fail rules genuinely all passed — that verdict is preserved even
    # though the soft-score assessment itself is what failed closed.
    assert all(result.hard_fail_results.values())


async def test_quality_score_out_of_range_is_clamped(config, tmp_path):
    hard_fail = _raw_hard_fail_all_pass()
    soft = _raw_soft_scoring(quality_score=150)
    agent = _agent(_mock_claude(hard_fail, soft), config, tmp_path)

    result = await agent.execute(_qc_input(GOOD_BADGE))

    assert result.overall_pass is True
    assert result.quality_score == 100


async def test_two_calls_made_in_order_hard_fail_then_soft_scoring_when_passing(config, tmp_path):
    """Regression test for the stability-sprint-2 QC split: call 1 must use
    the small `_RawHardFailVerdict` schema, and call 2 (only made because
    call 1 passed) must use `_RawSoftScoring` — never one combined schema."""
    hard_fail = _raw_hard_fail_all_pass()
    soft = _raw_soft_scoring()
    client = MagicMock()
    seen_models = []

    async def _call_structured(**kwargs):
        seen_models.append(kwargs["output_model"])
        if kwargs["output_model"] is _RawHardFailVerdict:
            return ClaudeCallResult(content=hard_fail, input_tokens=500, output_tokens=120)
        return ClaudeCallResult(content=soft, input_tokens=300, output_tokens=80)

    client.call_structured = AsyncMock(side_effect=_call_structured)
    agent = _agent(client, config, tmp_path)

    await agent.execute(_qc_input(GOOD_BADGE))

    assert seen_models == [_RawHardFailVerdict, _RawSoftScoring]


async def test_soft_scoring_call_failure_fails_closed_but_preserves_hard_fail_results(config, tmp_path):
    hard_fail = _raw_hard_fail_all_pass()
    client = MagicMock()
    call_count = {"n": 0}

    async def _call_structured(**kwargs):
        call_count["n"] += 1
        if kwargs["output_model"] is _RawHardFailVerdict:
            return ClaudeCallResult(content=hard_fail, input_tokens=500, output_tokens=120)
        raise ClaudeClientError("Claude did not return a parsed _RawSoftScoring")

    client.call_structured = AsyncMock(side_effect=_call_structured)
    agent = _agent(client, config, tmp_path)

    result = await agent.execute(_qc_input(GOOD_BADGE))

    assert result.overall_pass is False
    assert result.quality_score is None
    assert all(result.hard_fail_results.values())
    assert call_count["n"] == 2

    log_path = tmp_path / "errors" / f"qc_judge_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
    assert log_path.exists()
    record = json.loads(log_path.read_text().splitlines()[-1])
    assert "soft-scoring evaluation failed" in record["message"]


async def test_malformed_response_fails_closed_without_raising_and_logs_error(config, tmp_path):
    claude_client = _mock_claude_raising(ClaudeClientError("Claude did not return parsed output"))
    agent = _agent(claude_client, config, tmp_path)

    result = await agent.execute(_qc_input(GOOD_BADGE))

    assert isinstance(result, QcVerdict)
    assert result.overall_pass is False
    assert result.quality_score is None
    assert set(result.hard_fail_results.keys()) == set(RULE_NAMES)
    assert not any(result.hard_fail_results.values())

    log_path = tmp_path / "errors" / f"qc_judge_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
    assert log_path.exists()
    record = json.loads(log_path.read_text().splitlines()[-1])
    assert record["candidate_id"] == GOOD_BADGE.stem
    assert "Claude did not return parsed output" in record["message"]


async def test_bad_image_path_raises_qc_judge_error(config, tmp_path):
    claude_client = MagicMock()
    claude_client.call_structured = AsyncMock()
    agent = _agent(claude_client, config, tmp_path)
    bad_path = tmp_path / "does_not_exist.png"

    with pytest.raises(QcJudgeError, match="does_not_exist"):
        await agent.execute(_qc_input(bad_path))

    claude_client.call_structured.assert_not_called()


@pytest.mark.live
@pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_API_KEY"), reason="requires a real ANTHROPIC_API_KEY in .env"
)
async def test_live_vision_call_returns_structured_verdict(config, tmp_path):
    """Hits the real Claude API (up to twice — hard-fail call, then soft-scoring
    call if it passes) with the good-badge fixture — verifies vision content
    actually reaches Claude and a well-shaped QcVerdict comes back, without
    asserting a specific score (that's a prompt-tuning concern, not a contract
    concern)."""
    live_client = ClaudeClient()
    agent = _agent(live_client, config, tmp_path)

    result = await agent.execute(_qc_input(GOOD_BADGE))

    assert isinstance(result, QcVerdict)
    assert set(result.hard_fail_results.keys()) == set(RULE_NAMES)
    assert all(isinstance(v, bool) for v in result.hard_fail_results.values())
    assert isinstance(result.overall_pass, bool)
    assert result.rationale
