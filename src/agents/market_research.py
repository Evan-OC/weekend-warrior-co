"""Market Research Agent (IMPLEMENTATION.md §5, Agent 2). Runs weekly, right
after the SEO Agent, and produces one `TrendBrief` per lane — built entirely
from data already sitting in the keyword bank, no fresh web fetch for MVP.
`top_titles` and `suggested_variants` (tags mined from each keyword's own
top-selling listings, see `SeoAgent._mine_tag_variants`) are the theme/phrase
signal; `result_count` is the saturation/opportunity signal.

Of the four `TrendBrief` fields, only two need real language understanding
and go through Claude (`top_selling_themes`, `emerging_phrases`). The other
two are numeric threshold checks on `result_count` that a plain comparison
does more reliably than an LLM, so they're computed directly from the bank
and never delegated to Claude. `emerging_phrases` is additionally grounded
programmatically after Claude returns: a phrase only survives if it matches
a real keyword bank term (autocomplete presence) for this lane — anything
Claude adds that isn't grounded is dropped, never fabricated.
"""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import yaml
from pydantic import BaseModel, Field

from src.agents.base import Agent
from src.models.seo import KeywordBankLane, MarketResearchInput, MarketResearchOutput, TrendBrief

logger = logging.getLogger(__name__)

SATURATION_RESULT_COUNT_THRESHOLD = 5000
OPPORTUNITY_RESULT_COUNT_THRESHOLD = 1500
TOP_N_KEYWORDS_PER_LANE = 30


class MarketResearchAgentError(Exception):
    """Programmer-facing failure: a requested lane has no keyword bank data
    (the weekly SEO agent hasn't been run for it yet)."""


SYSTEM_PROMPT = """You are the Market Research Agent for a print-on-demand vintage-badge mug shop. \
You do NOT browse the web — your only data source is a keyword bank already mined from real Etsy \
autocomplete and listings-search data for one sport lane. Each entry you're given has: a search term, \
its autocomplete rank, its search-result count (competition proxy), the titles of its top-ranking \
listings, and tags mined from those same top listings.

For the lane you're given, produce exactly two things from this data:

1. `top_selling_themes`: recurring themes, angles, or stylistic patterns you notice across the \
top-ranking titles — e.g. a recurring gift angle ("personalization + dad/husband gift angle"), \
recurring in-joke terminology, a recurring title format ("Est. + Year"). Synthesize patterns; don't \
just repeat titles verbatim.

2. `emerging_phrases`: phrases you notice in the top titles or tags that read as a distinct, \
nameable angle but are NOT one of the lane's obvious generic seed terms — candidates for future \
keyword targeting. Every phrase you list here MUST be copied verbatim (case doesn't matter) from a \
`term` in the keyword bank data you were given. If a promising angle only appears embedded inside a \
title or tag string and isn't itself a bank `term`, do not surface it as a standalone phrase — \
anything you list that isn't a real bank term will be discarded.

You are NOT responsible for saturation or opportunity analysis — that's computed separately, \
directly from result counts. Focus only on themes and emerging phrases.

If a previous week's trend brief for this lane is provided, use it only as context to notice what's \
changed since then — don't just repeat it back."""


class _LaneResearchDraft(BaseModel):
    """Claude's raw picks for one lane before emerging-phrase grounding is enforced."""

    top_selling_themes: list[str] = Field(max_length=8)
    emerging_phrases: list[str] = Field(max_length=10)


def _fallback_draft(previous_brief: Optional[TrendBrief]) -> _LaneResearchDraft:
    """Zero-Claude-call fallback (stability sprint Phase 2): reuse last
    week's themes/emerging-phrases for this lane rather than raising and
    losing the whole weekly run over one lane's Claude call. If there's no
    previous brief either (first-ever run for this lane), an empty draft is
    still a valid trend brief — saturation_signals/opportunity_gaps are
    computed deterministically regardless (see `_research_lane`)."""
    if previous_brief is None:
        return _LaneResearchDraft(top_selling_themes=[], emerging_phrases=[])
    return _LaneResearchDraft(
        top_selling_themes=previous_brief.top_selling_themes,
        emerging_phrases=previous_brief.emerging_phrases,
    )


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


DEFAULT_ERRORS_DIR = Path("logs/errors")


class MarketResearchAgent(Agent[MarketResearchInput, MarketResearchOutput]):
    name = "market_research"

    def __init__(
        self,
        claude_client,
        config,
        trend_briefs_dir: Path = Path("logs/trend_briefs"),
        errors_dir: Path = DEFAULT_ERRORS_DIR,
    ):
        super().__init__(claude_client, config)
        self.trend_briefs_dir = trend_briefs_dir
        self.errors_dir = errors_dir

    async def run(self, input_data: MarketResearchInput) -> MarketResearchOutput:
        previous_by_lane = {b.lane: b for b in input_data.previous_trend_briefs}
        briefs = []
        for lane_name in input_data.lanes:
            lane_bank = input_data.keyword_bank.lane(lane_name)
            if lane_bank is None or not lane_bank.keywords:
                raise MarketResearchAgentError(
                    f"No keyword bank entries for lane {lane_name!r} — run the weekly SEO agent first"
                )
            brief = await self._research_lane(lane_name, lane_bank, previous_by_lane.get(lane_name))
            briefs.append(brief)
        self._persist(briefs)
        return MarketResearchOutput(briefs=briefs)

    async def _research_lane(
        self,
        lane_name: str,
        lane_bank: KeywordBankLane,
        previous_brief: Optional[TrendBrief],
    ) -> TrendBrief:
        top_keywords = sorted(lane_bank.keywords, key=lambda e: e.score, reverse=True)[
            :TOP_N_KEYWORDS_PER_LANE
        ]
        candidates_payload = [
            {
                "term": e.term,
                "autocomplete_rank": e.autocomplete_rank,
                "result_count": e.result_count,
                "top_titles": e.top_titles,
                "tags_from_top_listings": e.suggested_variants,
            }
            for e in top_keywords
        ]

        user = (
            f"Lane: {lane_name}\n\n"
            f"Keyword bank entries for this lane (top {len(candidates_payload)} by score):\n"
            f"{json.dumps(candidates_payload, indent=2)}\n"
        )
        if previous_brief is not None:
            user += (
                "\nPrevious week's trend brief for this lane (context only):\n"
                f"{previous_brief.model_dump_json(indent=2)}\n"
            )
        user += "\nProduce `top_selling_themes` and `emerging_phrases` per your instructions."

        def _on_degraded(exc: Exception) -> None:
            message = f"Market research Claude call failed for lane {lane_name!r}: {exc}"
            self._log_error(lane_name, message)
            logger.warning(message)

        draft, degraded = await self.call_claude_structured_with_fallback(
            system=SYSTEM_PROMPT,
            user=user,
            output_model=_LaneResearchDraft,
            fallback=lambda: _fallback_draft(previous_brief),
            on_degraded=_on_degraded,
        )

        bank_keys = {e.term.strip().lower() for e in lane_bank.keywords}
        emerging_phrases = [p for p in draft.emerging_phrases if p.strip().lower() in bank_keys]
        dropped = len(draft.emerging_phrases) - len(emerging_phrases)
        if dropped:
            logger.warning(
                "Dropped %d ungrounded emerging phrase(s) for lane %r (not a keyword bank term)",
                dropped,
                lane_name,
            )

        saturation_signals = [
            e.term for e in lane_bank.keywords if e.result_count > SATURATION_RESULT_COUNT_THRESHOLD
        ]

        tag_mentions = {
            tag.strip().lower() for e in lane_bank.keywords for tag in e.suggested_variants
        }
        opportunity_gaps = [
            e.term
            for e in lane_bank.keywords
            if e.result_count < OPPORTUNITY_RESULT_COUNT_THRESHOLD
            and e.term.strip().lower() in tag_mentions
        ]

        return TrendBrief(
            lane=lane_name,
            top_selling_themes=draft.top_selling_themes,
            emerging_phrases=emerging_phrases,
            saturation_signals=saturation_signals,
            opportunity_gaps=opportunity_gaps,
            generated_at=_utcnow(),
            degraded=degraded,
        )

    def _persist(self, briefs: list[TrendBrief]) -> None:
        self.trend_briefs_dir.mkdir(parents=True, exist_ok=True)
        week_key = self._week_key()
        path = self.trend_briefs_dir / f"{week_key}.yaml"
        document = {
            "week": week_key,
            "generated_at": _utcnow().isoformat(),
            "briefs": [b.model_dump(mode="json") for b in briefs],
        }
        path.write_text(yaml.safe_dump(document, sort_keys=False, allow_unicode=True))

    @staticmethod
    def _week_key(now: Optional[datetime] = None) -> str:
        now = now or _utcnow()
        year, week, _ = now.isocalendar()
        return f"{year}-{week:02d}"

    def _log_error(self, lane: str, message: str) -> None:
        self.errors_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.errors_dir / f"market_research_{_utcnow():%Y-%m-%d}.jsonl"
        record = {
            "timestamp": _utcnow().isoformat(),
            "agent": "market_research",
            "lane": lane,
            "message": message,
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        logger.error(message)


def load_latest_trend_briefs(trend_briefs_dir: Path = Path("logs/trend_briefs")) -> list[TrendBrief]:
    """Load the most recent week's trend briefs. Filenames are `{yyyy-ww}.yaml`,
    which sorts lexicographically identically to chronologically, so the
    latest file is always last-by-name. Older weeks are kept on disk (per
    IMPLEMENTATION.md §5) but the pipeline only ever reads this latest one —
    returns [] if no trend brief files exist yet."""
    if not trend_briefs_dir.exists():
        return []
    files = sorted(trend_briefs_dir.glob("*.yaml"))
    if not files:
        return []
    data = yaml.safe_load(files[-1].read_text())
    if not data:
        return []
    return [TrendBrief.model_validate(b) for b in data.get("briefs", [])]
