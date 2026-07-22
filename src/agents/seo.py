"""Etsy SEO Agent (IMPLEMENTATION.md §5, Agent 1). Two operating modes on one class:

- `run(WeeklySeoInput)` — weekly keyword bank refresh for all lanes. Expands each
  lane's `seed_search_terms` via Etsy autocomplete, scores every candidate
  (seed + suggestions) by a deterministic demand/competition formula, then asks
  Claude to pick+order the top 30 per lane weighted by relevance to that lane's
  identity. Writes `config/keyword_bank.yaml`, backing up the old bank to
  `logs/seo_snapshots/{yyyy-ww}.yaml` first.
- `run_per_listing(PerListingSeoInput)` — one-off keyword allocation for a
  specific design brief, selecting only from the current keyword bank.

Both modes are built around one hard rule from the agent spec: this agent
observes real Etsy data, it does not invent keywords or result counts. Every
Claude call here is constrained to *select and order* from a candidate list
built from live (or, on scraper failure, previously-cached) data. Weekly mode
already tolerated a partially-hallucinated selection (it drops only the
invalid terms and keeps the valid ones, falling back to raw score order only
if *none* are valid). Per-listing mode used to raise on ANY hallucinated term
instead of degrading — stability sprint Phase 2 replaced that with the same
"degrade, don't skip the lane" fallback the other agents use: a fully
hallucinated or unparseable response falls back to a deterministic top-8
selection by score, flagged `degraded=True`, rather than raising
`SeoAgentError` and losing that day's listing for the lane. `SeoAgentError`
is now reserved for genuine programmer-facing bugs: an unknown lane, no bank
data for a lane per-listing mode was asked to allocate against, or the
fallback itself picking an invalid term (which would mean the keyword bank
and the candidate list it was built from have drifted apart — a real bug,
not a Claude flake).

`KeywordAllocation.attributes` is filled from `_RawKeywordAllocation`'s named
occasion/recipient/holiday/style/primary_color/secondary_color/personalization_type
fields, not a `dict[str, str]` asked of Claude directly — see
docs/prompting_notes.md for why an open dict there reliably comes back `{}`.
"""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import yaml
from pydantic import BaseModel, Field

from src.agents.base import Agent
from src.clients.claude import ClaudeClient
from src.clients.etsy_client import EtsyClient, EtsyListing
from src.models.config import AgentModelConfig, LaneConfig, SportLanesConfig, load_sport_lanes
from src.models.listing import KeywordAllocation
from src.models.seo import (
    KeywordBank,
    KeywordBankEntry,
    KeywordBankLane,
    PerListingSeoInput,
    WeeklySeoInput,
    WeeklySeoOutput,
)

logger = logging.getLogger(__name__)

DEFAULT_ERRORS_DIR = Path("logs/errors")

# Structured-attribute keys this agent recommends per listing (task spec /
# ListingWriterAgent's Etsy attribute set). Closed list, not an open dict —
# see the module docstring.
_ATTRIBUTE_FIELDS = (
    "occasion",
    "recipient",
    "holiday",
    "style",
    "primary_color",
    "secondary_color",
    "personalization_type",
)


class SeoAgentError(Exception):
    """Programmer-facing failures: unknown lane, no bank data for a lane that
    per-listing mode was asked to allocate against, or the deterministic
    fallback itself picking a term outside the candidate list (bank/candidate
    drift — a real bug, not a Claude flake; see module docstring)."""


WEEKLY_SYSTEM_PROMPT = """You are the Etsy SEO Agent for a print-on-demand mug shop. You own \
keyword intelligence for the shop. Your data comes from a DIY Etsy scraper (autocomplete \
suggestions + Open API v3 listings search) — every rank, count, and title you are given below \
is real and already fetched. You do NOT invent keywords, and you never fabricate result counts \
or autocomplete positions.

You will be given, for one sport lane, a list of candidate keywords already scored by a \
deterministic formula: (11 - autocomplete_rank) * 2 + (10000 / max(result_count, 100)) * 1. \
Higher score means a stronger demand signal and/or lower competition.

Your job: select up to 30 of these candidates for this lane, ordered best-first. Weigh the \
deterministic score alongside how relevant each keyword is to this lane's specific identity, \
the current season, and any upcoming holidays — you may reorder relative to raw score when a \
lower-scored keyword is clearly more relevant to this lane. You may ONLY select terms that \
appear in the candidate list given to you; do not add, alter, or merge terms."""

PER_LISTING_SYSTEM_PROMPT = """You are the Etsy SEO Agent for a print-on-demand mug shop, running \
in per-listing mode. You own keyword intelligence for the shop and you do NOT invent keywords — \
every candidate below came from real Etsy autocomplete/search data mined during the weekly SEO \
run. Select ONLY from the candidate list given to you for `primary`, `secondary`, and \
`long_tails` — never introduce a term that is not in that list.

Rank candidates by a blend of autocomplete rank, inverse result count (lower competition wins), \
and relevance to the specific design brief you are given. Pick:
- `primary`: the single best keyword for this design.
- `secondary`: exactly 2 strong, complementary keywords.
- `long_tails`: exactly 5 specific, longer phrases that have room to rank (lower competition).

Also recommend Etsy structured-field values based on the lane and design brief: `occasion`, \
`recipient`, `holiday`, `style`, `primary_color`, `secondary_color`, `personalization_type` — each \
its own field below. Leave a field as an empty string ("") if you genuinely have no recommendation \
for it; do not guess. Write a one-to-two sentence `rationale` for your picks."""

SIMPLIFIED_PER_LISTING_RETRY_NOTE = """

IMPORTANT — this is a simplified retry: your previous response for this request failed to parse. \
This time, return ONLY `primary`, `secondary`, and `long_tails` — the structured-attribute fields \
and rationale are not needed for this retry."""


def _keyword_score(autocomplete_rank: int, result_count: int) -> float:
    return (11 - autocomplete_rank) * 2 + (10000 / max(result_count, 100)) * 1


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class _LaneKeywordSelection(BaseModel):
    """Claude's weekly-mode picks for one lane — term strings only, ordered
    best-first; the agent looks each one up in the already-scored candidate
    dict to build the real KeywordBankEntry list."""

    selected_terms: list[str] = Field(max_length=30)


class _RawKeywordAllocation(BaseModel):
    """Claude's raw per-listing structured response. `occasion`/`recipient`/
    `holiday`/`style`/`primary_color`/`secondary_color`/`personalization_type`
    are named string fields (default "" — Claude just omits ones it has no
    recommendation for), not a `KeywordAllocation.attributes`-shaped open
    `dict[str, str]` — see module docstring. `_attributes_from_raw` reshapes
    these into that dict after the fact, dropping empty ones."""

    primary: str = ""
    secondary: list[str] = Field(default_factory=list)
    long_tails: list[str] = Field(default_factory=list)
    occasion: str = ""
    recipient: str = ""
    holiday: str = ""
    style: str = ""
    primary_color: str = ""
    secondary_color: str = ""
    personalization_type: str = ""
    rationale: str = ""


class _SimpleKeywordAllocation(BaseModel):
    """Simplified retry schema (stability sprint Phase 3): just the 3 keyword
    picks, no structured-attribute fields or rationale — fewer required
    fields is more likely for Claude to satisfy cleanly on a retry."""

    primary: str = ""
    secondary: list[str] = Field(default_factory=list)
    long_tails: list[str] = Field(default_factory=list)


def _attributes_from_raw(raw: _RawKeywordAllocation) -> dict[str, str]:
    return {field: value for field in _ATTRIBUTE_FIELDS if (value := getattr(raw, field))}


def _upgrade_simple_allocation(simple: BaseModel) -> _RawKeywordAllocation:
    assert isinstance(simple, _SimpleKeywordAllocation)
    return _RawKeywordAllocation(
        primary=simple.primary, secondary=simple.secondary, long_tails=simple.long_tails
    )


def _fallback_raw_allocation(lane_bank: KeywordBankLane) -> _RawKeywordAllocation:
    """Zero-Claude-call fallback (stability sprint Phase 2): deterministic
    top-8-by-score selection from the already-scored keyword bank, used when
    both the full and simplified Claude calls fail or hallucinate a term
    outside the candidate list. No structured attributes — ListingWriterAgent
    already has its own fallback defaults for those (see listing_writer.py's
    `_resolve_occasion`/`_resolve_recipient`/etc.), so leaving them empty
    here doesn't lose any listing-writer coverage."""
    top = sorted(lane_bank.keywords, key=lambda e: e.score, reverse=True)
    terms = [e.term for e in top[:8]]
    if len(terms) < 8:
        # Should not happen against a properly populated bank (weekly SEO run
        # keeps up to 30/lane) — pad defensively so this fallback itself
        # never crashes on a thin bank.
        terms = (terms * ((8 // max(len(terms), 1)) + 1))[:8]
    return _RawKeywordAllocation(
        primary=terms[0],
        secondary=terms[1:3],
        long_tails=terms[3:8],
        rationale="Deterministic fallback: top 8 keyword-bank terms by score (Claude unavailable).",
    )


class SeoAgent(Agent[WeeklySeoInput, WeeklySeoOutput]):
    name = "seo"

    def __init__(
        self,
        claude_client: ClaudeClient,
        config: AgentModelConfig,
        etsy_client: EtsyClient,
        sport_lanes: Optional[SportLanesConfig] = None,
        keyword_bank_path: Path = Path("config/keyword_bank.yaml"),
        seo_snapshots_dir: Path = Path("logs/seo_snapshots"),
        errors_dir: Path = DEFAULT_ERRORS_DIR,
    ):
        super().__init__(claude_client, config)
        self.etsy_client = etsy_client
        self._sport_lanes = sport_lanes
        self.keyword_bank_path = keyword_bank_path
        self.seo_snapshots_dir = seo_snapshots_dir
        self.errors_dir = errors_dir

    @property
    def sport_lanes(self) -> SportLanesConfig:
        if self._sport_lanes is None:
            self._sport_lanes = load_sport_lanes()
        return self._sport_lanes

    # --- weekly mode ---------------------------------------------------------

    async def run(self, input_data: WeeklySeoInput) -> WeeklySeoOutput:
        # Merge into the previous bank rather than replacing it wholesale, so a
        # partial run (e.g. one lane, for debugging) doesn't wipe the others.
        merged: dict[str, KeywordBankLane] = (
            dict(input_data.previous_bank.root) if input_data.previous_bank else {}
        )

        for lane_name in input_data.lanes:
            lane_config = self.sport_lanes.lanes.get(lane_name)
            if lane_config is None:
                raise SeoAgentError(f"Unknown lane {lane_name!r} — not found in sport_lanes.yaml")

            previous_lane = (
                input_data.previous_bank.lane(lane_name) if input_data.previous_bank else None
            )
            scored = await self._score_lane_candidates(lane_name, lane_config, previous_lane)

            if not scored:
                logger.warning("No scored keyword candidates for lane %r this week", lane_name)
                merged[lane_name] = KeywordBankLane(updated_at=_utcnow(), keywords=[])
                continue

            selected_terms = await self._select_top_keywords(
                lane_name,
                lane_config,
                scored,
                input_data.current_season,
                input_data.upcoming_holidays,
            )
            ordered = self._order_by_selection(scored, selected_terms)
            merged[lane_name] = KeywordBankLane(updated_at=_utcnow(), keywords=ordered[:30])

        updated_bank = KeywordBank(merged)
        self._persist_bank(input_data.previous_bank, updated_bank)
        return WeeklySeoOutput(updated_bank=updated_bank)

    async def _score_lane_candidates(
        self,
        lane_name: str,
        lane_config: LaneConfig,
        previous_lane: Optional[KeywordBankLane],
    ) -> dict[str, KeywordBankEntry]:
        previous_by_term = {e.term.strip().lower(): e for e in (previous_lane.keywords if previous_lane else [])}

        # First pass: collect every unique candidate term (seed + suggestions)
        # and its best (lowest) autocomplete rank, deduped across seeds, before
        # spending a search_listings() call on any of them.
        best_rank: dict[str, int] = {}
        display_term: dict[str, str] = {}

        for seed in lane_config.seed_search_terms:
            key = seed.strip().lower()
            if not key:
                continue
            # The seed itself isn't a literal autocomplete suggestion, but it's
            # a hand-curated term already believed to have real demand — treat
            # it as rank 1 (best) for scoring purposes.
            best_rank[key] = min(best_rank.get(key, 1), 1)
            display_term.setdefault(key, seed.strip())

            autocomplete = await self.etsy_client.autocomplete(seed)
            for rank, suggestion in enumerate(autocomplete.suggestions, start=1):
                skey = suggestion.strip().lower()
                if not skey:
                    continue
                best_rank[skey] = min(best_rank.get(skey, rank), rank)
                display_term.setdefault(skey, suggestion.strip())

        scored: dict[str, KeywordBankEntry] = {}
        for key, rank in best_rank.items():
            term = display_term[key]
            search_result = await self.etsy_client.search_listings(term, limit=10)
            result_count = search_result.count
            top_titles = [listing.title for listing in search_result.results[:10] if listing.title]

            if result_count is None:
                fallback = previous_by_term.get(key)
                if fallback is None:
                    logger.warning(
                        "Dropping candidate %r for lane %r: no live result_count and no "
                        "previous bank entry to fall back to",
                        term,
                        lane_name,
                    )
                    continue
                result_count = fallback.result_count
                if not top_titles:
                    top_titles = fallback.top_titles

            suggested_variants = self._mine_tag_variants(search_result.results, exclude={key})
            score = _keyword_score(rank, result_count)
            previous_entry = previous_by_term.get(key)
            delta = (score - previous_entry.score) if previous_entry else None

            scored[key] = KeywordBankEntry(
                term=term,
                autocomplete_rank=rank,
                result_count=result_count,
                top_titles=top_titles,
                suggested_variants=suggested_variants,
                week_over_week_delta=delta,
                score=score,
            )

        return scored

    @staticmethod
    def _mine_tag_variants(
        results: list[EtsyListing], exclude: set[str], limit: int = 5
    ) -> list[str]:
        """Etsy autocomplete depth is thin in practice (often 1-3 suggestions
        per seed). Top-listing tags are what buyers are actually clicking on,
        so they're mined here as extra keyword ideas beyond the thin
        autocomplete signal — never fabricated, always pulled from a real
        listing's real tags array."""
        seen: dict[str, str] = {}
        for listing in results:
            for tag in listing.tags:
                key = tag.strip().lower()
                if not key or key in exclude or key in seen:
                    continue
                seen[key] = tag.strip()
                if len(seen) >= limit:
                    return list(seen.values())
        return list(seen.values())

    async def _select_top_keywords(
        self,
        lane_name: str,
        lane_config: LaneConfig,
        scored: dict[str, KeywordBankEntry],
        current_season: str,
        upcoming_holidays: list[str],
    ) -> list[str]:
        candidates_payload = [
            {
                "term": e.term,
                "autocomplete_rank": e.autocomplete_rank,
                "result_count": e.result_count,
                "score": round(e.score, 2),
                "top_titles": e.top_titles[:3],
            }
            for e in sorted(scored.values(), key=lambda e: e.score, reverse=True)
        ]
        user = (
            f"Lane: {lane_name}\n"
            f"Palette: {lane_config.palette}\n"
            f"Season peak: {lane_config.season_peak}\n"
            f"Current season: {current_season}\n"
            f"Upcoming holidays: {upcoming_holidays}\n\n"
            f"Candidate keywords (already scored, sorted best-first):\n"
            f"{json.dumps(candidates_payload, indent=2)}\n\n"
            "Select up to 30 of these terms for this lane, ordered best-first."
        )
        selection = await self.call_claude_structured(
            system=WEEKLY_SYSTEM_PROMPT, user=user, output_model=_LaneKeywordSelection
        )
        valid_terms = [t for t in selection.selected_terms if t.strip().lower() in scored]
        if not valid_terms:
            logger.warning(
                "Claude's selection for lane %r had no valid candidate matches; "
                "falling back to raw score order",
                lane_name,
            )
            return [e.term for e in sorted(scored.values(), key=lambda e: e.score, reverse=True)]
        return valid_terms

    @staticmethod
    def _order_by_selection(
        scored: dict[str, KeywordBankEntry], selected_terms: list[str]
    ) -> list[KeywordBankEntry]:
        ordered = []
        seen: set[str] = set()
        for term in selected_terms:
            key = term.strip().lower()
            if key in seen or key not in scored:
                continue
            seen.add(key)
            ordered.append(scored[key])
        return ordered

    @staticmethod
    def _snapshot_week_key(now: Optional[datetime] = None) -> str:
        now = now or _utcnow()
        year, week, _ = now.isocalendar()
        return f"{year}-{week:02d}"

    def _persist_bank(self, previous_bank: Optional[KeywordBank], updated_bank: KeywordBank) -> None:
        # Never edit config/keyword_bank.yaml in place: back up whatever was
        # there before, then write the new bank.
        self.keyword_bank_path.parent.mkdir(parents=True, exist_ok=True)
        if previous_bank is not None:
            self.seo_snapshots_dir.mkdir(parents=True, exist_ok=True)
            snapshot_path = self.seo_snapshots_dir / f"{self._snapshot_week_key()}.yaml"
            snapshot_path.write_text(
                yaml.safe_dump(
                    previous_bank.model_dump(mode="json"), sort_keys=False, allow_unicode=True
                )
            )
        self.keyword_bank_path.write_text(
            yaml.safe_dump(updated_bank.model_dump(mode="json"), sort_keys=False, allow_unicode=True)
        )

    # --- per-listing mode ------------------------------------------------------

    async def run_per_listing(self, input_data: PerListingSeoInput) -> KeywordAllocation:
        bank = self._load_bank()
        lane_bank = bank.lane(input_data.lane) if bank else None
        if lane_bank is None or not lane_bank.keywords:
            raise SeoAgentError(
                f"No keyword bank entries for lane {input_data.lane!r} — "
                "run the weekly SEO agent first"
            )

        lane_config = self.sport_lanes.lanes.get(input_data.lane)
        candidates_by_key = {e.term.strip().lower(): e for e in lane_bank.keywords}
        candidates_payload = [
            {
                "term": e.term,
                "autocomplete_rank": e.autocomplete_rank,
                "result_count": e.result_count,
                "score": round(e.score, 2),
                "suggested_variants": e.suggested_variants,
            }
            for e in sorted(lane_bank.keywords, key=lambda e: e.score, reverse=True)
        ]

        brief = input_data.design_brief
        user = (
            f"Lane: {input_data.lane}\n"
            f"Palette: {lane_config.palette if lane_config else brief.palette}\n"
            f"Design concept: {brief.concept_name or '(unnamed)'}\n"
            f"Theme: {brief.theme or '(none)'}\n"
            f"Occasion: {brief.occasion or '(none)'}\n"
            f"Visual description: {brief.visual_description or '(none)'}\n"
            f"Existing SEO anchor keyword (if any): {brief.seo_anchor_keyword or '(none)'}\n\n"
            f"Candidate keywords for this lane (already scored, sorted best-first):\n"
            f"{json.dumps(candidates_payload, indent=2)}\n"
        )

        def _on_degraded(exc: Exception) -> None:
            message = f"SEO per-listing Claude call failed for lane {input_data.lane!r}: {exc}"
            self._log_error(input_data.lane, message)
            logger.warning(message)

        raw, degraded = await self.call_claude_structured_with_fallback(
            system=PER_LISTING_SYSTEM_PROMPT,
            user=user,
            output_model=_RawKeywordAllocation,
            fallback=lambda: _fallback_raw_allocation(lane_bank),
            simplified_model=_SimpleKeywordAllocation,
            upgrade_simplified=_upgrade_simple_allocation,
            simplified_system=PER_LISTING_SYSTEM_PROMPT + SIMPLIFIED_PER_LISTING_RETRY_NOTE,
            on_degraded=_on_degraded,
        )

        # `_RawKeywordAllocation` deliberately has no count constraints (same
        # permissive-intermediate-model philosophy as qc_judge.py's
        # `_RawQcVerdict`) — validate the shape explicitly instead of trusting
        # pydantic Field constraints to reject a malformed Claude response.
        if not degraded and (len(raw.secondary) != 2 or len(raw.long_tails) != 5):
            logger.warning(
                "Claude returned the wrong keyword counts for lane %r (secondary=%d, "
                "long_tails=%d, need 2/5) — falling back to deterministic top-8 selection",
                input_data.lane,
                len(raw.secondary),
                len(raw.long_tails),
            )
            raw = _fallback_raw_allocation(lane_bank)
            degraded = True

        chosen = [raw.primary, *raw.secondary, *raw.long_tails]
        invalid = [t for t in chosen if t.strip().lower() not in candidates_by_key]
        if invalid:
            if degraded:
                # The deterministic fallback itself picked an invalid term —
                # that means the keyword bank and the candidate list it was
                # just built from have drifted apart, which is a real bug,
                # not a Claude flake. Worth crashing on.
                raise SeoAgentError(
                    f"SEO fallback allocation returned keyword(s) not present in the keyword bank "
                    f"for lane {input_data.lane!r}: {invalid}"
                )
            logger.warning(
                "Claude returned hallucinated keyword(s) not in the keyword bank for lane %r: %s "
                "— falling back to deterministic top-8 selection",
                input_data.lane,
                invalid,
            )
            raw = _fallback_raw_allocation(lane_bank)
            degraded = True

        return KeywordAllocation(
            primary=raw.primary,
            secondary=raw.secondary,
            long_tails=raw.long_tails,
            attributes=_attributes_from_raw(raw),
            rationale=raw.rationale,
            degraded=degraded,
        )

    def _load_bank(self) -> Optional[KeywordBank]:
        if not self.keyword_bank_path.exists():
            return None
        data = yaml.safe_load(self.keyword_bank_path.read_text())
        if not data:
            return None
        return KeywordBank.model_validate(data)

    def _log_error(self, lane: str, message: str) -> None:
        self.errors_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.errors_dir / f"seo_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "agent": "seo",
            "lane": lane,
            "message": message,
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        logger.error(message)
