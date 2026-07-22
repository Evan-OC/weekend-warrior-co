import os
from datetime import datetime, timezone
from typing import Optional
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from src.agents.market_research import (
    MarketResearchAgent,
    MarketResearchAgentError,
    _LaneResearchDraft,
    load_latest_trend_briefs,
)
from src.clients.claude import ClaudeCallResult, ClaudeClient, ClaudeClientError
from src.models.config import AgentModelConfig
from src.models.seo import (
    KeywordBank,
    KeywordBankEntry,
    KeywordBankLane,
    MarketResearchInput,
    TrendBrief,
)

# --- fixtures ----------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _entry(
    term: str,
    *,
    result_count: int,
    autocomplete_rank: int = 1,
    top_titles: Optional[list[str]] = None,
    suggested_variants: Optional[list[str]] = None,
    score: float = 10.0,
) -> KeywordBankEntry:
    return KeywordBankEntry(
        term=term,
        autocomplete_rank=autocomplete_rank,
        result_count=result_count,
        top_titles=top_titles or [],
        suggested_variants=suggested_variants or [],
        score=score,
    )


@pytest.fixture
def config() -> AgentModelConfig:
    return AgentModelConfig(model="claude-sonnet-5", temperature=1.0, max_tokens=2048)


@pytest.fixture
def keyword_bank() -> KeywordBank:
    pickleball = KeywordBankLane(
        updated_at=_now(),
        keywords=[
            # low result_count AND tagged as a "suggested variant" elsewhere ->
            # should surface as both an emerging phrase (Claude-grounded) and
            # an opportunity gap (deterministic).
            _entry("dink responsibly", result_count=800, score=40, top_titles=["Dink Responsibly Mug"]),
            # references "dink responsibly" as a mined tag, and is itself
            # comfortably below both thresholds.
            _entry(
                "pickleball mug for dad",
                result_count=1200,
                score=50,
                top_titles=["Pickleball Dad Mug"],
                suggested_variants=["dink responsibly"],
            ),
            # over the saturation threshold -> should surface in saturation_signals.
            _entry(
                "pickleball gift",
                result_count=6200,
                score=30,
                top_titles=["Generic Pickleball Gift Mug"],
            ),
            # below the opportunity threshold but never mentioned as a tag
            # anywhere -> should NOT surface as an opportunity gap.
            _entry("pickleball club est", result_count=300, score=20),
        ],
    )
    return KeywordBank({"pickleball": pickleball})


@pytest.fixture
def claude_client() -> MagicMock:
    client = MagicMock()

    async def _call_structured(**kwargs):
        assert kwargs["output_model"] is _LaneResearchDraft
        return ClaudeCallResult(
            content=_LaneResearchDraft(
                top_selling_themes=[
                    "dad-gift angle",
                    "in-joke terminology like Dink Responsibly",
                ],
                emerging_phrases=["dink responsibly", "a phrase claude made up"],
            ),
            input_tokens=50,
            output_tokens=20,
        )

    client.call_structured = AsyncMock(side_effect=_call_structured)
    return client


def _make_agent(claude_client, config, tmp_path) -> MarketResearchAgent:
    return MarketResearchAgent(
        claude_client=claude_client,
        config=config,
        trend_briefs_dir=tmp_path / "trend_briefs",
    )


# --- tests -------------------------------------------------------------------


async def test_well_shaped_output_all_fields_present_per_lane(
    claude_client, config, keyword_bank, tmp_path
):
    agent = _make_agent(claude_client, config, tmp_path)
    input_data = MarketResearchInput(
        lanes=["pickleball"], previous_trend_briefs=[], keyword_bank=keyword_bank
    )

    briefs = (await agent.execute(input_data)).briefs

    assert len(briefs) == 1
    brief = briefs[0]
    assert brief.lane == "pickleball"
    assert brief.top_selling_themes
    assert brief.emerging_phrases
    assert brief.saturation_signals
    assert brief.opportunity_gaps
    assert isinstance(brief.generated_at, datetime)

    week_key = agent._week_key()
    written = yaml.safe_load((tmp_path / "trend_briefs" / f"{week_key}.yaml").read_text())
    assert written["week"] == week_key
    assert written["briefs"][0]["lane"] == "pickleball"


async def test_emerging_phrase_grounding_drops_hallucinations(
    claude_client, config, keyword_bank, tmp_path
):
    agent = _make_agent(claude_client, config, tmp_path)
    input_data = MarketResearchInput(lanes=["pickleball"], keyword_bank=keyword_bank)

    briefs = (await agent.execute(input_data)).briefs

    assert briefs[0].emerging_phrases == ["dink responsibly"]
    assert "a phrase claude made up" not in briefs[0].emerging_phrases


async def test_saturation_threshold_surfaces_high_result_count_keywords(
    claude_client, config, keyword_bank, tmp_path
):
    agent = _make_agent(claude_client, config, tmp_path)
    input_data = MarketResearchInput(lanes=["pickleball"], keyword_bank=keyword_bank)

    briefs = (await agent.execute(input_data)).briefs

    assert briefs[0].saturation_signals == ["pickleball gift"]
    assert "dink responsibly" not in briefs[0].saturation_signals
    assert "pickleball mug for dad" not in briefs[0].saturation_signals


async def test_opportunity_gap_surfaces_low_result_count_tagged_keywords(
    claude_client, config, keyword_bank, tmp_path
):
    agent = _make_agent(claude_client, config, tmp_path)
    input_data = MarketResearchInput(lanes=["pickleball"], keyword_bank=keyword_bank)

    briefs = (await agent.execute(input_data)).briefs

    assert briefs[0].opportunity_gaps == ["dink responsibly"]
    # low result_count, but never mentioned as a tag elsewhere in the bank
    assert "pickleball club est" not in briefs[0].opportunity_gaps


async def test_missing_lane_input_errors_cleanly(claude_client, config, keyword_bank, tmp_path):
    agent = _make_agent(claude_client, config, tmp_path)
    input_data = MarketResearchInput(lanes=["golf"], keyword_bank=keyword_bank)

    with pytest.raises(MarketResearchAgentError, match="golf"):
        await agent.execute(input_data)
    claude_client.call_structured.assert_not_called()


async def test_multiple_lanes_all_researched_and_persisted_together(
    claude_client, config, keyword_bank, tmp_path
):
    bank = KeywordBank(
        {**keyword_bank.root, "golf": keyword_bank.root["pickleball"]}
    )
    agent = _make_agent(claude_client, config, tmp_path)
    input_data = MarketResearchInput(lanes=["pickleball", "golf"], keyword_bank=bank)

    briefs = (await agent.execute(input_data)).briefs

    assert {b.lane for b in briefs} == {"pickleball", "golf"}
    assert claude_client.call_structured.await_count == 2


# --- fallback: never lose a lane's brief on a Claude parse failure -----------------


async def test_claude_failure_falls_back_to_previous_weeks_brief_and_logs_error(
    config, keyword_bank, tmp_path
):
    """Stability sprint Phase 2: a Claude call failure for one lane used to
    propagate straight out of `run()` and abort the whole weekly research
    step. Now it degrades to last week's themes/emerging-phrases for that
    lane instead."""
    claude_client = MagicMock()
    claude_client.call_structured = AsyncMock(
        side_effect=ClaudeClientError("Claude did not return a parsed _LaneResearchDraft")
    )
    previous_brief = TrendBrief(
        lane="pickleball",
        top_selling_themes=["last week's dad-gift angle"],
        emerging_phrases=["dink responsibly"],
        generated_at=datetime.now(timezone.utc),
    )
    agent = MarketResearchAgent(
        claude_client=claude_client,
        config=config,
        trend_briefs_dir=tmp_path / "trend_briefs",
        errors_dir=tmp_path / "errors",
    )
    input_data = MarketResearchInput(
        lanes=["pickleball"], previous_trend_briefs=[previous_brief], keyword_bank=keyword_bank
    )

    briefs = (await agent.execute(input_data)).briefs

    assert len(briefs) == 1
    brief = briefs[0]
    assert brief.degraded is True
    assert brief.top_selling_themes == ["last week's dad-gift angle"]
    # still re-grounded against the CURRENT bank, same as a real Claude response
    assert brief.emerging_phrases == ["dink responsibly"]
    # full-schema attempt only — market research has no simplified retry schema
    assert claude_client.call_structured.await_count == 1

    log_path = tmp_path / "errors" / f"market_research_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
    assert log_path.exists()


async def test_claude_failure_with_no_previous_brief_falls_back_to_empty_but_valid(
    config, keyword_bank, tmp_path
):
    claude_client = MagicMock()
    claude_client.call_structured = AsyncMock(side_effect=RuntimeError("network down"))
    agent = MarketResearchAgent(
        claude_client=claude_client,
        config=config,
        trend_briefs_dir=tmp_path / "trend_briefs",
        errors_dir=tmp_path / "errors",
    )
    input_data = MarketResearchInput(lanes=["pickleball"], keyword_bank=keyword_bank)

    briefs = (await agent.execute(input_data)).briefs

    assert briefs[0].degraded is True
    assert briefs[0].top_selling_themes == []
    assert briefs[0].emerging_phrases == []
    # deterministic saturation/opportunity signals still computed normally
    assert briefs[0].saturation_signals == ["pickleball gift"]


# --- optional live test ------------------------------------------------------------


@pytest.mark.live
@pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_API_KEY"), reason="requires a real ANTHROPIC_API_KEY in .env"
)
async def test_live_call_returns_well_shaped_non_degraded_brief(config, keyword_bank, tmp_path):
    """Hits the real Claude API once — a general regression test for this
    agent's structured-output shape (its schema has no dict fields to begin
    with, but this closes the same live-verification gap the other 5 agents
    got as part of the stability sprint)."""
    live_client = ClaudeClient()
    agent = MarketResearchAgent(
        claude_client=live_client,
        config=config,
        trend_briefs_dir=tmp_path / "trend_briefs",
        errors_dir=tmp_path / "errors",
    )
    input_data = MarketResearchInput(lanes=["pickleball"], keyword_bank=keyword_bank)

    briefs = (await agent.execute(input_data)).briefs

    assert len(briefs) == 1
    assert briefs[0].degraded is False
    assert briefs[0].top_selling_themes


# --- load_latest_trend_briefs -------------------------------------------------


def test_load_latest_trend_briefs_reads_most_recent_file(tmp_path):
    trend_dir = tmp_path / "trend_briefs"
    trend_dir.mkdir()
    old_brief = TrendBrief(lane="old", generated_at=_now())
    latest_brief = TrendBrief(lane="pickleball", generated_at=_now())
    (trend_dir / "2026-01.yaml").write_text(
        yaml.safe_dump({"week": "2026-01", "briefs": [old_brief.model_dump(mode="json")]})
    )
    (trend_dir / "2026-27.yaml").write_text(
        yaml.safe_dump({"week": "2026-27", "briefs": [latest_brief.model_dump(mode="json")]})
    )

    briefs = load_latest_trend_briefs(trend_dir)

    assert len(briefs) == 1
    assert briefs[0].lane == "pickleball"


def test_load_latest_trend_briefs_returns_empty_when_missing(tmp_path):
    assert load_latest_trend_briefs(tmp_path / "does_not_exist") == []
