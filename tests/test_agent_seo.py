import os
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from src.agents.seo import (
    SeoAgent,
    SeoAgentError,
    _LaneKeywordSelection,
    _RawKeywordAllocation,
)
from src.clients.claude import ClaudeCallResult, ClaudeClient, ClaudeClientError
from src.clients.etsy_client import AutocompleteResult, EtsyListing, ListingsSearchResult
from src.models.config import AgentModelConfig, LaneConfig, PersonalizationConfig, SportLanesConfig
from src.models.design import DesignBrief
from src.models.listing import KeywordAllocation
from src.models.seo import (
    KeywordBank,
    KeywordBankEntry,
    KeywordBankLane,
    PerListingSeoInput,
    WeeklySeoInput,
)

# --- fixtures ----------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture
def config() -> AgentModelConfig:
    return AgentModelConfig(model="claude-sonnet-5", temperature=1.0, max_tokens=2048)


@pytest.fixture
def sport_lanes() -> SportLanesConfig:
    pickleball = LaneConfig(
        palette="woodsy",
        personalization=PersonalizationConfig(fixed_variants=True, buyer_overlay=True, dropdowns=[]),
        season_peak=["spring", "summer"],
        seed_search_terms=["pickleball mug", "pickleball gift"],
    )
    return SportLanesConfig(lanes={"pickleball": pickleball}, rotation_order=["pickleball"])


AUTOCOMPLETE_MAP = {
    "pickleball mug": ["pickleball mug for dad", "pickleball mug personalized"],
    "pickleball gift": ["pickleball gift for mom"],
}

# term (lowercase) -> (result_count, tags on its top listing)
LISTINGS_MAP = {
    "pickleball mug": (500, ["pickleball dad gift", "pickleball mug custom"]),
    "pickleball mug for dad": (200, ["pickleball dad gift", "fathers day pickleball"]),
    "pickleball mug personalized": (1500, ["custom pickleball mug"]),
    "pickleball gift": (800, ["pickleball lover gift"]),
    "pickleball gift for mom": (300, ["pickleball mom gift"]),
}


async def _autocomplete_side_effect(term: str) -> AutocompleteResult:
    return AutocompleteResult(
        query=term, suggestions=AUTOCOMPLETE_MAP.get(term, []), fetched_at=_now(), source="live"
    )


async def _search_listings_side_effect(
    term: str, limit: int = 100, sort_on: str = "score"
) -> ListingsSearchResult:
    count, tags = LISTINGS_MAP.get(term.strip().lower(), (1000, []))
    return ListingsSearchResult(
        query=term,
        count=count,
        results=[
            EtsyListing(
                listing_id=1,
                title=f"Sample listing for {term}",
                tags=tags,
                price_amount=22.0,
                price_currency="USD",
                num_favorers=5,
            )
        ],
        fetched_at=_now(),
        source="live",
    )


@pytest.fixture
def etsy_client() -> MagicMock:
    client = MagicMock()
    client.autocomplete = AsyncMock(side_effect=_autocomplete_side_effect)
    client.search_listings = AsyncMock(side_effect=_search_listings_side_effect)
    return client


SELECTED_ORDER = [
    "pickleball mug for dad",
    "pickleball gift for mom",
    "pickleball mug",
    "pickleball gift",
    "pickleball mug personalized",
]


@pytest.fixture
def claude_client_weekly() -> MagicMock:
    client = MagicMock()

    async def _call_structured(**kwargs):
        assert kwargs["output_model"] is _LaneKeywordSelection
        return ClaudeCallResult(
            content=_LaneKeywordSelection(selected_terms=SELECTED_ORDER),
            input_tokens=50,
            output_tokens=20,
        )

    client.call_structured = AsyncMock(side_effect=_call_structured)
    return client


def _make_agent(claude_client, etsy_client, config, sport_lanes, tmp_path) -> SeoAgent:
    return SeoAgent(
        claude_client=claude_client,
        config=config,
        etsy_client=etsy_client,
        sport_lanes=sport_lanes,
        keyword_bank_path=tmp_path / "keyword_bank.yaml",
        seo_snapshots_dir=tmp_path / "seo_snapshots",
    )


# --- weekly mode ---------------------------------------------------------------


async def test_weekly_run_produces_well_shaped_bank(
    claude_client_weekly, etsy_client, config, sport_lanes, tmp_path
):
    agent = _make_agent(claude_client_weekly, etsy_client, config, sport_lanes, tmp_path)
    input_data = WeeklySeoInput(
        lanes=["pickleball"],
        previous_bank=None,
        current_season="summer",
        upcoming_holidays=["Fathers Day"],
    )

    output = await agent.execute(input_data)

    lane_bank = output.updated_bank.lane("pickleball")
    assert lane_bank is not None
    assert [e.term for e in lane_bank.keywords] == SELECTED_ORDER
    for entry in lane_bank.keywords:
        assert entry.result_count == LISTINGS_MAP[entry.term.lower()][0]
        assert entry.top_titles == [f"Sample listing for {entry.term}"]
        assert entry.score == pytest.approx(
            (11 - entry.autocomplete_rank) * 2 + (10000 / max(entry.result_count, 100)) * 1
        )
    # seed terms get the best possible autocomplete_rank
    seed_entries = {e.term: e for e in lane_bank.keywords if e.term in ("pickleball mug", "pickleball gift")}
    assert all(e.autocomplete_rank == 1 for e in seed_entries.values())

    # persisted to disk
    written = yaml.safe_load((tmp_path / "keyword_bank.yaml").read_text())
    assert [k["term"] for k in written["pickleball"]["keywords"]] == SELECTED_ORDER
    # no previous bank => nothing to snapshot
    assert not (tmp_path / "seo_snapshots").exists()


async def test_weekly_run_merges_and_backs_up_previous_bank(
    claude_client_weekly, etsy_client, config, sport_lanes, tmp_path
):
    agent = _make_agent(claude_client_weekly, etsy_client, config, sport_lanes, tmp_path)
    golf_lane = KeywordBankLane(
        updated_at=_now(),
        keywords=[
            KeywordBankEntry(term="golf mug", autocomplete_rank=1, result_count=900, score=42.0)
        ],
    )
    previous_bank = KeywordBank({"golf": golf_lane})
    input_data = WeeklySeoInput(
        lanes=["pickleball"], previous_bank=previous_bank, current_season="summer"
    )

    output = await agent.execute(input_data)

    # untouched lane survives the merge
    assert output.updated_bank.lane("golf") is not None
    assert output.updated_bank.lane("golf").keywords[0].term == "golf mug"
    assert output.updated_bank.lane("pickleball") is not None

    snapshot_dir = tmp_path / "seo_snapshots"
    snapshots = list(snapshot_dir.glob("*.yaml"))
    assert len(snapshots) == 1
    backed_up = yaml.safe_load(snapshots[0].read_text())
    assert "golf" in backed_up
    assert "pickleball" not in backed_up  # backup is the OLD bank, pre-merge


async def test_weekly_run_falls_back_to_previous_entry_when_scraper_unavailable(
    claude_client_weekly, config, sport_lanes, tmp_path
):
    etsy_client = MagicMock()
    etsy_client.autocomplete = AsyncMock(
        return_value=AutocompleteResult(query="x", suggestions=[], fetched_at=_now(), source="unavailable")
    )
    etsy_client.search_listings = AsyncMock(
        return_value=ListingsSearchResult(
            query="x", count=None, results=[], fetched_at=_now(), source="unavailable"
        )
    )
    previous_lane = KeywordBankLane(
        updated_at=_now(),
        keywords=[
            KeywordBankEntry(
                term="pickleball mug", autocomplete_rank=1, result_count=555, top_titles=["old title"], score=1.0
            )
        ],
    )
    previous_bank = KeywordBank({"pickleball": previous_lane})

    async def _selection(**kwargs):
        return ClaudeCallResult(
            content=_LaneKeywordSelection(selected_terms=["pickleball mug"]),
            input_tokens=1,
            output_tokens=1,
        )

    claude_client_weekly.call_structured = AsyncMock(side_effect=_selection)
    agent = _make_agent(claude_client_weekly, etsy_client, config, sport_lanes, tmp_path)
    input_data = WeeklySeoInput(
        lanes=["pickleball"], previous_bank=previous_bank, current_season="summer"
    )

    output = await agent.execute(input_data)

    lane_bank = output.updated_bank.lane("pickleball")
    # both seed terms ("pickleball mug" and "pickleball gift") hit the
    # unavailable scraper; only the one with a previous entry survives.
    assert [e.term for e in lane_bank.keywords] == ["pickleball mug"]
    assert lane_bank.keywords[0].result_count == 555
    assert lane_bank.keywords[0].top_titles == ["old title"]


async def test_weekly_run_unknown_lane_raises(claude_client_weekly, etsy_client, config, sport_lanes, tmp_path):
    agent = _make_agent(claude_client_weekly, etsy_client, config, sport_lanes, tmp_path)
    input_data = WeeklySeoInput(lanes=["not_a_real_lane"], previous_bank=None, current_season="summer")

    with pytest.raises(SeoAgentError, match="not_a_real_lane"):
        await agent.execute(input_data)


# --- per-listing mode ------------------------------------------------------------


@pytest.fixture
def populated_bank_path(tmp_path, sport_lanes):
    entries = [
        KeywordBankEntry(
            term=f"term {i}", autocomplete_rank=i, result_count=500 + i * 10, score=100 - i
        )
        for i in range(1, 9)
    ]
    bank = KeywordBank({"pickleball": KeywordBankLane(updated_at=_now(), keywords=entries)})
    path = tmp_path / "keyword_bank.yaml"
    path.write_text(yaml.safe_dump(bank.model_dump(mode="json"), sort_keys=False))
    return path


def _design_brief() -> DesignBrief:
    return DesignBrief(
        lane="pickleball",
        palette="woodsy",
        theme="Dad's pickleball obsession",
        occasion="Father's Day",
        concept_name="Home Court Badge",
        visual_description="Vintage circular badge with paddle and ball",
        seo_anchor_keyword=None,
    )


async def test_run_per_listing_produces_valid_allocation_with_correct_counts(
    config, sport_lanes, populated_bank_path, tmp_path
):
    raw = _RawKeywordAllocation(
        primary="term 1",
        secondary=["term 2", "term 3"],
        long_tails=["term 4", "term 5", "term 6", "term 7", "term 8"],
        occasion="Father's Day",
        recipient="Dad",
        rationale="Term 1 has the best rank/competition balance and matches the design's dad-gift angle.",
    )
    claude_client = MagicMock()

    async def _call_structured(**kwargs):
        assert kwargs["output_model"] is _RawKeywordAllocation
        return ClaudeCallResult(content=raw, input_tokens=80, output_tokens=40)

    claude_client.call_structured = AsyncMock(side_effect=_call_structured)
    agent = SeoAgent(
        claude_client=claude_client,
        config=config,
        etsy_client=MagicMock(),
        sport_lanes=sport_lanes,
        keyword_bank_path=populated_bank_path,
        seo_snapshots_dir=tmp_path / "seo_snapshots",
        errors_dir=tmp_path / "errors",
    )

    result = await agent.run_per_listing(
        PerListingSeoInput(design_brief=_design_brief(), lane="pickleball")
    )

    assert result == KeywordAllocation(
        primary="term 1",
        secondary=["term 2", "term 3"],
        long_tails=["term 4", "term 5", "term 6", "term 7", "term 8"],
        attributes={"occasion": "Father's Day", "recipient": "Dad"},
        rationale="Term 1 has the best rank/competition balance and matches the design's dad-gift angle.",
        degraded=False,
    )
    assert isinstance(result.primary, str)
    assert len(result.secondary) == 2
    assert len(result.long_tails) == 5
    assert claude_client.call_structured.await_count == 1


# --- per-listing mode: fallback (never skip a lane on a Claude parse failure) ------


async def test_run_per_listing_falls_back_on_hallucinated_keyword(
    config, sport_lanes, populated_bank_path, tmp_path
):
    """Stability sprint Phase 2: a hallucinated keyword used to raise
    `SeoAgentError` and lose that day's listing for the lane. Now it degrades
    to a deterministic top-8-by-score selection instead."""
    bogus = _RawKeywordAllocation(
        primary="a keyword claude made up",
        secondary=["term 2", "term 3"],
        long_tails=["term 4", "term 5", "term 6", "term 7", "term 8"],
        rationale="...",
    )
    claude_client = MagicMock()
    claude_client.call_structured = AsyncMock(
        return_value=ClaudeCallResult(content=bogus, input_tokens=1, output_tokens=1)
    )
    agent = SeoAgent(
        claude_client=claude_client,
        config=config,
        etsy_client=MagicMock(),
        sport_lanes=sport_lanes,
        keyword_bank_path=populated_bank_path,
        seo_snapshots_dir=tmp_path / "seo_snapshots",
        errors_dir=tmp_path / "errors",
    )

    result = await agent.run_per_listing(
        PerListingSeoInput(design_brief=_design_brief(), lane="pickleball")
    )

    assert result.degraded is True
    # populated_bank_path's top-8-by-score are exactly "term 1".."term 8"
    assert result.primary == "term 1"
    assert result.secondary == ["term 2", "term 3"]
    assert result.long_tails == ["term 4", "term 5", "term 6", "term 7", "term 8"]
    # only one call — hallucination is caught post-hoc, not via the
    # simplified-schema retry path (that's only for parse-shaped failures)
    assert claude_client.call_structured.await_count == 1


async def test_run_per_listing_falls_back_when_claude_call_raises(
    config, sport_lanes, populated_bank_path, tmp_path
):
    claude_client = MagicMock()
    claude_client.call_structured = AsyncMock(
        side_effect=ClaudeClientError("Claude did not return a parsed _RawKeywordAllocation")
    )
    agent = SeoAgent(
        claude_client=claude_client,
        config=config,
        etsy_client=MagicMock(),
        sport_lanes=sport_lanes,
        keyword_bank_path=populated_bank_path,
        seo_snapshots_dir=tmp_path / "seo_snapshots",
        errors_dir=tmp_path / "errors",
    )

    result = await agent.run_per_listing(
        PerListingSeoInput(design_brief=_design_brief(), lane="pickleball")
    )

    assert result.degraded is True
    assert result.primary == "term 1"
    assert len(result.secondary) == 2
    assert len(result.long_tails) == 5
    # full-schema attempt + simplified-schema retry, both failed, before fallback
    assert claude_client.call_structured.await_count == 2

    log_path = tmp_path / "errors" / f"seo_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
    assert log_path.exists()


async def test_run_per_listing_missing_lane_bank_raises(config, sport_lanes, tmp_path):
    claude_client = MagicMock()
    agent = SeoAgent(
        claude_client=claude_client,
        config=config,
        etsy_client=MagicMock(),
        sport_lanes=sport_lanes,
        keyword_bank_path=tmp_path / "keyword_bank.yaml",  # never written -> doesn't exist
        seo_snapshots_dir=tmp_path / "seo_snapshots",
    )

    with pytest.raises(SeoAgentError, match="No keyword bank entries"):
        await agent.run_per_listing(
            PerListingSeoInput(design_brief=_design_brief(), lane="pickleball")
        )
    claude_client.call_structured.assert_not_called()


# --- optional live test ------------------------------------------------------------


@pytest.mark.live
@pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_API_KEY"), reason="requires a real ANTHROPIC_API_KEY in .env"
)
async def test_live_per_listing_call_returns_well_shaped_non_degraded_allocation(
    config, sport_lanes, populated_bank_path, tmp_path
):
    """Hits the real Claude API once — the regression test for the open-dict
    schema bug in `KeywordAllocation.attributes` flagged alongside the Design
    Concept live failure. Verifies the per-listing allocation parses cleanly
    and attributes actually get populated."""
    live_client = ClaudeClient()
    agent = SeoAgent(
        claude_client=live_client,
        config=config,
        etsy_client=MagicMock(),
        sport_lanes=sport_lanes,
        keyword_bank_path=populated_bank_path,
        seo_snapshots_dir=tmp_path / "seo_snapshots",
        errors_dir=tmp_path / "errors",
    )

    result = await agent.run_per_listing(
        PerListingSeoInput(design_brief=_design_brief(), lane="pickleball")
    )

    assert isinstance(result, KeywordAllocation)
    assert result.degraded is False
    assert result.primary
    assert len(result.secondary) == 2
    assert len(result.long_tails) == 5
    assert result.rationale
