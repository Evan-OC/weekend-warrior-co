"""Pipeline orchestrator (IMPLEMENTATION.md §7). Instantiates the 6 agents +
3 external clients and sequences the daily 3-listing run and the weekly
SEO/Market-Research/Sales-Analyst run. Not an agent itself — pure runtime
plumbing (BLUEPRINT §5): state management, cadence enforcement, and fail-
closed error handling around agent/client calls that already do their own
retrying internally.

Fail-closed philosophy (IMPLEMENTATION.md §10), enforced here:
- Any exception raised while processing one lane (agent error, Ideogram
  failure, Printify failure) is caught, logged to `logs/errors/`, and that
  lane is skipped — the run continues to the next lane rather than crashing.
- `state/cadence_state.json` is saved after *every* successful publish, not
  batched at the end, so a crash mid-run never loses already-published state.
- A corrupt `cadence_state.json` is logged and replaced with fresh defaults
  rather than raised.

Dry-run wiring: every step through Listing Writer runs for real (real
Ideogram/Claude calls, real cost) — only the Printify publish step is
skipped. Cadence state is never modified by a dry run.

2026-07-09 revert: the 2026-07-08 endgame text-reliability fix (Ideogram
renders no text at all; every top/bottom phrase composed deterministically in
Pillow) produced visually inferior badges and was reverted after visual
comparison — Ideogram renders the badge's top/bottom text directly again,
integrated onto the shield/ribbon shapes (see
`src/agents/design_concept.py`'s `INTEGRATED_TEXT_CLAUSE_TEMPLATE`). Every
Ideogram candidate is now: rembg background removal ->
`src/pipeline/contrast_check.py`'s deterministic text/background contrast
analysis -> QC Judge evaluates that rembg-stripped image directly (no
pre-QC Pillow composition step runs any more — Ideogram's own output already
has everything but the buyer's name). After a winner is picked,
personalization (Track A fixed names / Track B-C sample listing photo) is
rendered by calling `src/pipeline/text_composition.py`'s
`compose_final_badge()` — now personalization-only — fresh from the winner's
rembg-stripped illustration each time, never by compositing onto a
previously-rendered image, so a name is never rendered twice.

This revert also removes the defense-in-depth OCR filter added 2026-07-09
earlier the same day (`src/pipeline/text_detection.py`, which rejected any
candidate where OCR found baked-in text) — that filter's entire purpose was
to catch Ideogram rendering text when it was NOT supposed to, which directly
contradicts this revert's whole point. Its replacement, `contrast_check.py`,
reuses the same OCR layer for a different purpose: not detecting *whether*
text is present, but analyzing the contrast of the text that's *supposed* to
be there.

Non-personalized track (2026-07-10): a 4th `PersonalizationTrack`, `"none"`,
sits alongside fixed/overlay/dropdown_overlay. `_resolve_personalization_track()`
rolls once per lane per design attempt (before Design Concept even runs, so
the same roll covers the stability-sprint-2 QC retry too) against
`LaneConfig.personalization.personalization_probability` — missing the roll
routes straight to `"none"`: no Pillow overlay, no Track A variant PNGs, no
Printify personalization config, same $22 list price. Every downstream step
(`_render_personalization_outputs`, `_personalization_config`,
`ListingWriterAgent`) branches on this track like any other.
"""

import json
import logging
import os
import random
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import yaml
from pydantic import BaseModel, Field

from src.agents.design_concept import DesignConceptAgent
from src.agents.listing_writer import ListingWriterAgent
from src.agents.market_research import MarketResearchAgent, load_latest_trend_briefs
from src.agents.qc_judge import DEFAULT_HARD_FAIL_RULES, QcJudgeAgent
from src.agents.sales_analyst import SalesAnalystAgent
from src.agents.seo import SeoAgent
from src.clients.claude import ClaudeClient
from src.clients.etsy_client import EtsyClient, EtsyClientError
from src.clients.ideogram import IdeogramClient
from src.clients.printify import PrintifyClient, PrintifyError
from src.models.analytics import SalesAnalystInput
from src.models.config import (
    AgentModelConfig,
    LaneConfig,
    ShopBrand,
    SportLanesConfig,
    load_model_config,
    load_shop_brand,
    load_shop_sections,
    load_sport_lanes,
)
from src.models.design import (
    ApprovedDesign,
    Candidate,
    DesignBrief,
    DesignConceptInput,
    IdeogramPrompt,
    PersonalizationZone,
    QcInput,
    ScoringRubric,
)
from src.models.listing import (
    KeywordAllocation,
    ListingContent,
    ListingWriterInput,
    PersonalizationSettings,
    PersonalizationTrack,
)
from src.models.mockup import DEFAULT_ASSETS_DIR as DEFAULT_MOCKUP_ASSETS_DIR
from src.models.mockup import MockupTemplate, load_mockup_templates
from src.models.printify import (
    MugVariant,
    PersonalizationConfig,
    PlaceholderImage,
    PlacementZone,
    PrintArea,
    PrintAreaPlaceholder,
    ProductSpec,
    UploadedImage,
    VariantConfig,
)
from src.models.published import PublishedListingRecord, load_published_listings
from src.models.run import CadenceState
from src.models.seo import (
    KeywordBank,
    MarketResearchInput,
    PerListingSeoInput,
    Season,
    TrendBrief,
    WeeklySeoInput,
)
from src.pipeline import rotation
from src.pipeline.background_removal import strip_background
from src.pipeline.contrast_check import analyze_text_contrast
from src.pipeline.mockup_compositor import composite_mockups
from src.pipeline.print_canvas import compose_print_ready_image
from src.pipeline.text_composition import compose_final_badge

logger = logging.getLogger(__name__)

# Publish threshold (BLUEPRINT §6): the best passing candidate must score
# >=this, or the whole design is skipped rather than shipping "least bad."
# Raised 75->82 in the 2026-07-09 revert alongside more candidates per
# design (see IdeogramClient.generate()'s num_images default) — more shots
# on goal justified a higher bar for the one that ships.
#
# Lowered back to 75 on 2026-08-04 (Evan): with QC retries now disabled
# (see MAX_QC_RETRIES_PER_LANE below, 2026-08-03) a lane gets exactly one
# shot per day, so a stricter bar means more lanes publish nothing at all
# rather than shipping a "good enough" design — the same day this reverted,
# a real run rejected 3-for-3 lanes on their only attempt. This walks back
# the 2026-07-09 reasoning now that "more shots on goal" no longer holds
# (retries were the second shot; they're gone). Revisit alongside
# MAX_QC_RETRIES_PER_LANE if either changes again.
QC_PUBLISH_THRESHOLD = 75

# 2026-08-03 (Evan, cost containment): retries disabled. In the 07-29/07-30
# window every single QC retry failed again on the second attempt (0-for-4
# observed) — the retry was just doubling Ideogram spend ($0.48/attempt,
# num_images=6) on lanes that were never going to publish anyway; 67% of
# that window's total Ideogram cost went to lanes that produced zero
# listings. The retry mechanism itself (_run_lane_pipeline's
# qc_retries_remaining path) is untouched and still fully correct — only
# this cap changed. Set back to 1 to re-enable a single retry per lane per
# day if this data point turns out to be unrepresentative.
MAX_QC_RETRIES_PER_LANE = 0

# Personalization fix (2026-07-08): Ideogram no longer bakes any name — or a
# blank zone reserved for one — into the badge itself (see
# src/agents/design_concept.py's TEXT_RULES). A name is composited on
# afterward via src/pipeline/text_composition.py, once per fixed name
# for Track A and once with a sample name for Track B/C's Etsy listing photo.
DEFAULT_SAMPLE_NAME = "DAD"

# Best-effort — Printify's public docs don't explicitly document a
# visibility toggle distinct from delete; `visible: false` is the
# conventional field name for storefront visibility elsewhere in their
# product model. Same unverified-shape caveat as
# `src/clients/printify.py`'s `_personalization_payload()` — verify against
# a real product before trusting this in production.
UNPUBLISH_PAYLOAD = {"visible": False}

_PLACEMENT_Y_BY_POSITION = {"top_third": 0.25, "center": 0.5, "bottom_third": 0.75}
# Matches IdeogramClient.generate()'s ASPECT_1_1 request / text_composition.py's
# documented 1024x1024 canvas assumption — converts a detected pixel Y into
# the fractional coordinate PlacementZone.y expects.
TEXT_COMPOSITION_CANVAS_PX = 1024


# --- result models -----------------------------------------------------------


class LaneOutcome(BaseModel):
    lane: str
    status: str  # "published" | "dry_run_approved" | "rejected_qc" | "skipped_error"
    detail: str = ""
    printify_product_id: Optional[str] = None
    # True if any agent along this lane's pipeline (SEO/DesignConcept/ListingWriter)
    # fell back to a deterministic result after a Claude call failed — see
    # call_claude_structured_with_fallback in src/agents/base.py. The lane still
    # shipped (status is NOT skipped_error for this reason alone); this just
    # flags that it shipped with degraded, not Claude-authored, content.
    degraded: bool = False


class DailyRunResult(BaseModel):
    status: str  # "completed" | "daily_limit_reached" | "lane_already_published_today" | "no_lanes_available"
    dry_run: bool
    message: str = ""
    lanes: list[LaneOutcome] = Field(default_factory=list)


class WeeklyRunResult(BaseModel):
    status: str
    dry_run: bool
    message: str = ""
    kill_list_applied: list[str] = Field(default_factory=list)
    kill_list_failed: list[str] = Field(default_factory=list)
    keyword_bank_lanes_updated: int = 0
    trend_briefs_generated: int = 0


# --- small deterministic helpers --------------------------------------------


def _season_for_month(month: int) -> Season:
    if month in (3, 4, 5):
        return "spring"
    if month in (6, 7, 8):
        return "summer"
    if month in (9, 10, 11):
        return "fall"
    return "winter"


def _personalization_track(lane_config: LaneConfig) -> PersonalizationTrack:
    """BLUEPRINT §4 lane matrix: a lane with a *required* dropdown (species,
    boat type, ...) routes through Track C regardless of fixed_variants;
    an *optional* dropdown (golf's home_course, skiing's mountain) does not
    — those lanes stay on Track A/B. Only called once a design has already
    been rolled INTO personalization — see `_resolve_personalization_track`."""
    if any(d.required for d in lane_config.personalization.dropdowns):
        return "dropdown_overlay"
    if lane_config.personalization.fixed_variants:
        return "fixed"
    return "overlay"


def _resolve_personalization_track(lane_config: LaneConfig) -> PersonalizationTrack:
    """Rolled once per lane per design attempt (see `_run_lane_pipeline` —
    before Design Concept runs, so the stability-sprint-2 QC retry reuses the
    same roll rather than re-rolling). A roll under
    `personalization_probability` routes through the existing lane-matrix
    logic (`_personalization_track`); missing it routes to `"none"` — no
    name, no Pillow overlay, no Track A variants, no Printify personalization
    config, same $22 list price."""
    if random.random() < lane_config.personalization.personalization_probability:
        return _personalization_track(lane_config)
    return "none"


def _placement_zone(zone: PersonalizationZone) -> PlacementZone:
    """Best-effort descriptive-position -> (x, y, width) mapping — see
    `src/clients/printify.py`'s `_personalization_payload()` docstring for
    the unverified-round-trip caveat this carries.

    Pillow (Track A) and Printify overlay engine (Tracks B/C) MUST agree on
    position — pass through the same detected badge-bottom coordinate:
    `y` prefers `zone.detected_bottom_y_px` (set by listing_writer.py via
    `text_composition.personalization_zone_top_y()`, measured per design)
    over the generic position-name bucket below, so a buyer-typed name lands
    where our own sample-name Pillow renders showed it would. The bucket is
    kept only as a defensive fallback for a zone that was never measured."""
    if zone.detected_bottom_y_px is not None:
        y = zone.detected_bottom_y_px / TEXT_COMPOSITION_CANVAS_PX
    else:
        y = _PLACEMENT_Y_BY_POSITION.get(zone.position, 0.75)
    return PlacementZone(x=0.5, y=y, width=zone.width_pct_of_badge)


def _personalization_config(
    settings: Optional[PersonalizationSettings],
) -> Optional[PersonalizationConfig]:
    """Track A (fixed) bakes the name into the image itself — there is no
    live overlay field to configure. Track "none" has no personalization at
    all — `settings` is `None` (see `ListingContent.personalization_settings`).
    Track B/C need the flat zone configured; best-effort shape (see
    `_placement_zone`)."""
    if settings is None or settings.track == "fixed" or settings.overlay_zone is None:
        return None
    return PersonalizationConfig(
        enabled=True,
        placement_zone=_placement_zone(settings.overlay_zone),
        max_chars=settings.overlay_zone.max_chars,
        dropdown_options=settings.dropdown_options,
    )


def _pick_winner(candidates: list[Candidate]) -> Optional[Candidate]:
    """Best passing candidate, if any clears the publish threshold. A
    hard-failed or unset-score candidate scores -1, so it never wins."""

    def _score(c: Candidate) -> int:
        v = c.qc_verdict
        if v is None or not v.overall_pass or v.quality_score is None:
            return -1
        return v.quality_score

    if not candidates:
        return None
    best = max(candidates, key=_score)
    if _score(best) < QC_PUBLISH_THRESHOLD:
        return None
    return best


class PipelineOrchestrator:
    """Dependency-injected coordinator — construct directly with already-built
    agents/clients (tests do this with mocks); `build_default_orchestrator()`
    below wires up the real thing from env vars + config/*.yaml."""

    def __init__(
        self,
        *,
        seo_agent: SeoAgent,
        design_concept_agent: DesignConceptAgent,
        qc_judge_agent: QcJudgeAgent,
        listing_writer_agent: ListingWriterAgent,
        market_research_agent: MarketResearchAgent,
        sales_analyst_agent: SalesAnalystAgent,
        ideogram_client: IdeogramClient,
        printify_client: PrintifyClient,
        shop_brand: ShopBrand,
        sport_lanes: SportLanesConfig,
        etsy_client: Optional[EtsyClient] = None,
        mockup_templates: Optional[list[MockupTemplate]] = None,
        shop_sections: Optional[dict[str, int]] = None,
        mockup_assets_dir: Path = DEFAULT_MOCKUP_ASSETS_DIR,
        mockup_output_dir: Path = Path("output/mockups"),
        cadence_state_path: Path = Path("state/cadence_state.json"),
        approved_dir: Path = Path("output/approved"),
        published_dir: Path = Path("output/published"),
        rejected_dir: Path = Path("output/rejected"),
        publish_queue_dir: Path = Path("output/publish_queue"),
        errors_dir: Path = Path("logs/errors"),
        trend_briefs_dir: Path = Path("logs/trend_briefs"),
        keyword_bank_path: Path = Path("config/keyword_bank.yaml"),
    ):
        self.seo_agent = seo_agent
        self.design_concept_agent = design_concept_agent
        self.qc_judge_agent = qc_judge_agent
        self.listing_writer_agent = listing_writer_agent
        self.market_research_agent = market_research_agent
        self.sales_analyst_agent = sales_analyst_agent
        self.ideogram_client = ideogram_client
        self.printify_client = printify_client
        self.shop_brand = shop_brand
        self.sport_lanes = sport_lanes
        # Optional: mockup-upload pipeline (2026-07-19, local compositing —
        # see src/pipeline/mockup_compositor.py). None/empty means "not
        # configured" — _upload_mockups_to_etsy() degrades to zero extra
        # mockups rather than erroring, same fail-open contract as
        # wait_for_mockups().
        self.etsy_client = etsy_client
        self.mockup_templates = mockup_templates or []
        # Optional: per-lane shop_section_id (2026-07-28, config/shop_sections.yaml).
        # Empty/missing-lane means "skip section assignment for this
        # listing" — same fail-open contract as mockup_templates above.
        self.shop_sections = shop_sections or {}
        self.mockup_assets_dir = mockup_assets_dir
        self.mockup_output_dir = mockup_output_dir
        self.cadence_state_path = cadence_state_path
        self.approved_dir = approved_dir
        self.published_dir = published_dir
        self.rejected_dir = rejected_dir
        self.publish_queue_dir = publish_queue_dir
        self.errors_dir = errors_dir
        self.trend_briefs_dir = trend_briefs_dir
        self.keyword_bank_path = keyword_bank_path

    # --- cadence state -------------------------------------------------------

    def _load_cadence_state(self) -> CadenceState:
        if not self.cadence_state_path.exists():
            return CadenceState()
        try:
            data = json.loads(self.cadence_state_path.read_text())
            return CadenceState.model_validate(data)
        except Exception as exc:
            logger.warning(
                "%s is corrupt (%s) — reinitializing with default cadence state",
                self.cadence_state_path,
                exc,
            )
            return CadenceState()

    def _save_cadence_state(self, state: CadenceState) -> None:
        self.cadence_state_path.parent.mkdir(parents=True, exist_ok=True)
        self.cadence_state_path.write_text(state.model_dump_json(indent=2))

    def _sync_archetype_cursors(self, state: CadenceState) -> CadenceState:
        """DesignConceptAgent writes `cadence_state.json` itself (advancing
        `saying_template_cursors`/`saying_substyle_cursors`, renamed from
        `archetype_cursors` in the 2026-08-04 saying-style pivot) as a side
        effect of every call, and `_upload_mockups_to_etsy()` does the same
        for `mockup_template_cursor` (2026-07-19) — all three write directly
        to disk since neither has access to this method's in-memory `state`
        object. Re-read just those fields after each lane attempt so the
        orchestrator's own save below doesn't clobber them with a stale
        in-memory copy."""
        fresh = self._load_cadence_state()
        return state.model_copy(
            update={
                "saying_template_cursors": fresh.saying_template_cursors,
                "saying_substyle_cursors": fresh.saying_substyle_cursors,
                "mockup_template_cursor": fresh.mockup_template_cursor,
            }
        )

    # --- daily run -------------------------------------------------------------

    async def run_daily(
        self,
        *,
        dry_run: bool = False,
        printify_draft: bool = False,
        lane: Optional[str] = None,
        max_lanes: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> DailyRunResult:
        now = now or datetime.now(timezone.utc)
        state = self._load_cadence_state()
        state = rotation.reset_if_new_day(state, now)
        state = state.model_copy(update={"last_daily_run": now})
        if not dry_run:
            self._save_cadence_state(state)

        remaining = rotation.check_daily_limit(state)
        if remaining.exhausted:
            return DailyRunResult(
                status="daily_limit_reached",
                dry_run=dry_run,
                message=f"Already published {state.published_today}/{remaining.limit} today.",
            )

        if lane is not None and lane in state.lanes_published_today:
            return DailyRunResult(
                status="lane_already_published_today",
                dry_run=dry_run,
                message=f"Lane {lane!r} already published today.",
            )

        # `max_lanes` caps how many lanes *this single invocation* processes,
        # independent of the daily budget itself — lets a scheduler spread
        # the day's 3 publishes across several separate runs (e.g. 3
        # `--max-lanes 1` calls at different times) instead of one run
        # publishing all remaining slots back-to-back. Never raises the
        # count above what's actually still allowed today.
        count = remaining.remaining if max_lanes is None else min(max_lanes, remaining.remaining)
        lanes = [lane] if lane is not None else rotation.next_lanes(state, self.sport_lanes, count)
        if not lanes:
            return DailyRunResult(
                status="no_lanes_available",
                dry_run=dry_run,
                message="No eligible lanes to publish (rotation exhausted for today).",
            )

        outcomes: list[LaneOutcome] = []
        for lane_name in lanes:
            outcome, state = await self._process_lane(
                lane_name,
                state,
                dry_run=dry_run,
                printify_draft=printify_draft,
                is_override=lane is not None,
            )
            outcomes.append(outcome)
            if not dry_run:
                self._save_cadence_state(state)

        return DailyRunResult(status="completed", dry_run=dry_run, lanes=outcomes)

    async def _process_lane(
        self,
        lane: str,
        state: CadenceState,
        *,
        dry_run: bool,
        printify_draft: bool = False,
        is_override: bool,
    ) -> tuple[LaneOutcome, CadenceState]:
        lane_config = self.sport_lanes.lanes.get(lane)
        if lane_config is None:
            message = f"Unknown lane {lane!r} — not found in sport_lanes.yaml"
            self._log_error(lane, message)
            return LaneOutcome(lane=lane, status="skipped_error", detail=message), state

        run_id = f"{lane}_{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}"
        # Stability sprint 2 (2026-07-08): a lane gets up to MAX_QC_RETRIES_PER_LANE
        # retries (new Design Concept -> a fresh batch of Ideogram candidates
        # -> QC) if every candidate fails QC, capped via
        # CadenceState.qc_retry_count_today so a chronically-failing lane
        # can't loop forever across daily runs. MAX_QC_RETRIES_PER_LANE is 0
        # as of 2026-08-03 (see its own comment above) — this generalizes
        # cleanly to 0 without special-casing.
        qc_retries_remaining = max(
            0, MAX_QC_RETRIES_PER_LANE - state.qc_retry_count_today.get(lane, 0)
        )
        retried = False
        try:
            outcome, retried = await self._run_lane_pipeline(
                lane,
                lane_config,
                run_id,
                dry_run=dry_run,
                printify_draft=printify_draft,
                qc_retries_remaining=qc_retries_remaining,
            )
        except Exception as exc:
            message = f"Lane {lane!r} failed: {type(exc).__name__}: {exc}"
            self._log_error(lane, message)
            logger.warning(message)
            outcome = LaneOutcome(lane=lane, status="skipped_error", detail=message[:300])

        if dry_run:
            return outcome, state

        state = self._sync_archetype_cursors(state)
        if retried:
            state = state.model_copy(
                update={
                    "qc_retry_count_today": {
                        **state.qc_retry_count_today,
                        lane: state.qc_retry_count_today.get(lane, 0) + 1,
                    }
                }
            )
        if not is_override:
            state = rotation.advance_cursor(state, self.sport_lanes, lane)
        if outcome.status == "published":
            state = rotation.record_publish(state, lane)
        return outcome, state

    async def _run_lane_pipeline(
        self,
        lane: str,
        lane_config: LaneConfig,
        run_id: str,
        *,
        dry_run: bool,
        printify_draft: bool = False,
        qc_retries_remaining: int = 0,
    ) -> tuple[LaneOutcome, bool]:
        # Rolled once, at the start of this lane's design attempt — reused
        # as-is by the QC retry below rather than re-rolled, and threaded
        # through Listing Writer + personalization rendering + Printify.
        track = _resolve_personalization_track(lane_config)

        stub_brief = DesignBrief(lane=lane, palette=lane_config.palette)
        allocation = await self.seo_agent.run_per_listing(
            PerListingSeoInput(design_brief=stub_brief, lane=lane)
        )
        degraded = allocation.degraded

        prompt, degraded, candidates, winner = await self._attempt_design_and_qc(
            lane, lane_config, run_id, allocation, degraded
        )

        retried = False
        if winner is None:
            self._write_rejected(lane, run_id, prompt, candidates)
            if qc_retries_remaining > 0:
                retried = True
                self._log_qc_retry(
                    lane, run_id, "all candidates failed QC — retrying once with a new design concept"
                )
                retry_run_id = f"{run_id}_retry"
                prompt, degraded, candidates, winner = await self._attempt_design_and_qc(
                    lane, lane_config, retry_run_id, allocation, degraded
                )
                run_id = retry_run_id
                if winner is None:
                    self._write_rejected(lane, run_id, prompt, candidates)
                    self._log_qc_retry(lane, run_id, "retry also failed QC — giving up for today")

        if winner is None:
            if degraded:
                self._log_degraded(
                    lane,
                    f"no candidate scored >= {QC_PUBLISH_THRESHOLD} (upstream SEO/design-concept "
                    "output was degraded)",
                )
            return (
                LaneOutcome(
                    lane=lane,
                    status="rejected_qc",
                    detail=f"no candidate scored >= {QC_PUBLISH_THRESHOLD}",
                    degraded=degraded,
                ),
                retried,
            )

        listing = await self.listing_writer_agent.execute(
            ListingWriterInput(
                approved_image_path=winner.image_path,
                design_brief=prompt.brief,
                keyword_allocation=allocation,
                lane=lane,
                personalization_track=track,
            )
        )
        degraded = degraded or listing.degraded
        if degraded:
            self._log_degraded(lane, "shipped with fallback (non-Claude) content from at least one agent")

        design_id = f"{run_id}_approved"
        personalization_outputs = self._render_personalization_outputs(design_id, track, winner, listing)
        approved = ApprovedDesign(
            design_id=design_id,
            lane=lane,
            candidate=winner,
            personalization_track=track,
            **personalization_outputs,
        )
        self._write_approved(design_id, approved, listing, dry_run=dry_run)

        if dry_run:
            return (
                LaneOutcome(lane=lane, status="dry_run_approved", detail=design_id, degraded=degraded),
                retried,
            )

        try:
            product_id, mockup_urls = await self._publish_to_printify(
                design_id, winner, listing, lane, printify_draft=printify_draft
            )
        except PrintifyError as exc:
            message = f"Printify publish failed for lane {lane!r}: {exc}"
            self._log_error(lane, message)
            logger.warning(message)
            self._write_publish_queue(design_id, approved, listing)
            return (
                LaneOutcome(lane=lane, status="skipped_error", detail=message[:300], degraded=degraded),
                retried,
            )

        self._write_published(product_id, lane, track, prompt.brief, allocation, approved, mockup_urls)
        return (
            LaneOutcome(
                lane=lane,
                status="printify_draft" if printify_draft else "published",
                detail=design_id,
                printify_product_id=product_id,
                degraded=degraded,
            ),
            retried,
        )

    async def _attempt_design_and_qc(
        self,
        lane: str,
        lane_config: LaneConfig,
        run_id: str,
        allocation: KeywordAllocation,
        degraded: bool,
    ) -> tuple[IdeogramPrompt, bool, list[Candidate], Optional[Candidate]]:
        """One full design attempt: Design Concept -> a batch of Ideogram
        candidates -> QC Judge on each. Factored out of `_run_lane_pipeline`
        so the stability-sprint-2 retry (all candidates failing QC) can run
        this exact sequence a second time with a fresh design concept,
        reusing the SEO keyword allocation already computed for the lane."""
        prompt = await self.design_concept_agent.execute(
            DesignConceptInput(
                lane=lane,
                palette=lane_config.palette,
                brand_config=self.shop_brand.model_dump(mode="json"),
                trend_brief=self._latest_trend_brief(lane),
                target_keyword=allocation.primary,
                published_history=self._published_concept_names(lane),
            )
        )
        degraded = degraded or prompt.degraded

        ideogram_result = await self.ideogram_client.generate(
            prompt.ideogram_prompt_string,
            negative_prompt=prompt.negative_prompt,
            num_images=6,
            run_id=run_id,
        )

        candidates: list[Candidate] = []
        for i, image in enumerate(ideogram_result.images):
            # Fix 1 (2026-07-08, production-blocking): Ideogram V_2 does not
            # reliably honor transparent-background prompt instructions (see
            # src/clients/ideogram.py's module docstring) — every candidate
            # goes through rembg here, before QC ever sees it. Fail-closed
            # per candidate: a candidate rembg can't process is logged and
            # dropped rather than ever reaching QC with an opaque background.
            if image.local_path is None:
                self._log_error(
                    lane, f"Candidate {i} (run {run_id!r}) has no local_path — dropping before QC"
                )
                continue
            try:
                strip_background(image.local_path)
            except Exception as exc:
                message = (
                    f"Background removal failed for candidate {i} (run {run_id!r}, "
                    f"lane {lane!r}): {type(exc).__name__}: {exc}"
                )
                self._log_error(lane, message)
                logger.warning(message)
                continue

            # Fix 4 (2026-07-09 revert): deterministic text/background
            # contrast analysis, between rembg and QC — catches the
            # "cream text on a cream shield" failure mode mathematically,
            # before spending a Claude call on it. Fails open (never raises)
            # when OCR is unavailable, so no per-candidate try/except is
            # needed here for that case; a genuine per-candidate failure
            # (corrupt image) is still handled fail-closed, same pattern as
            # rembg above.
            try:
                contrast_ok, contrast_regions = analyze_text_contrast(image.local_path)
            except Exception as exc:
                message = (
                    f"Contrast check failed for candidate {i} (run {run_id!r}, lane {lane!r}): "
                    f"{type(exc).__name__}: {exc}"
                )
                self._log_error(lane, message)
                logger.warning(message)
                continue
            if not contrast_ok:
                self._write_contrast_rejected(run_id, i, contrast_regions)
                continue

            verdict = await self.qc_judge_agent.execute(
                QcInput(
                    candidate_image_path=str(image.local_path),
                    original_prompt=prompt,
                    hard_fail_checklist=DEFAULT_HARD_FAIL_RULES,
                    scoring_rubric=ScoringRubric(),
                    expected_top_text=prompt.top_text_content,
                    expected_bottom_text=prompt.bottom_text_content,
                )
            )
            candidates.append(
                Candidate(
                    candidate_id=f"{run_id}_{i}",
                    design_run_id=run_id,
                    image_path=str(image.local_path),
                    illustration_path=str(image.local_path),
                    image_url=image.url,
                    ideogram_prompt=prompt,
                    qc_verdict=verdict,
                )
            )

        winner = _pick_winner(candidates)
        return prompt, degraded, candidates, winner

    def _latest_trend_brief(self, lane: str) -> TrendBrief:
        for brief in load_latest_trend_briefs(self.trend_briefs_dir):
            if brief.lane == lane:
                return brief
        return TrendBrief(lane=lane)

    def _published_concept_names(self, lane: str) -> list[str]:
        published = load_published_listings(self.published_dir)
        names: list[str] = []
        for record in published.values():
            if record.lane != lane:
                continue
            name = record.design_brief.concept_name
            if name:
                names.append(name)
        return names

    def _render_personalization_outputs(
        self, design_id: str, track: PersonalizationTrack, winner: Candidate, listing: ListingContent
    ) -> dict:
        """Fix 2 (2026-07-08, production-blocking), updated for the
        2026-07-09 revert: runs once per approved design, after QC — never
        before, since it's wasted work on a candidate that might not win.
        `winner.image_path`/`winner.illustration_path` are the same
        rembg-stripped Ideogram file (badge text already integrated by
        Ideogram, no personalization) — QC evaluated it directly. Personalized
        outputs are rendered by calling `compose_final_badge()` again from
        that same file with `personalization_text` set — never by compositing
        onto a previously-rendered output — so a name is never rendered
        twice.

        Track A (fixed): one full listing image per fixed name.
        Track B/C (overlay/dropdown_overlay): a `print_base.png` (no name —
        this is what Printify overlays onto at fulfillment; identical to
        `image_path`, just copied into the approved design's own directory)
        plus a `listing_photo.png` with a sample name, for the Etsy listing
        photo.
        Track "none" (2026-07-10): no Pillow overlay at all — a single
        `design.png` (the plain rembg-stripped badge, copied for consistency
        with every other track's own-directory artifact) doubles as both the
        print file and the Etsy listing photo.
        """
        design_dir = self.approved_dir / design_id
        illustration_path = Path(winner.illustration_path)
        # The lane palette NAME ("woodsy"/"nautical"), not a hex-code map —
        # compose_final_badge() picks the personalization text color by name
        # (see text_composition._personalization_text_color()).
        palette = winner.ideogram_prompt.palette

        if track == "none":
            design_path = design_dir / "design.png"
            design_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(winner.image_path, design_path)
            return {
                "variant_paths": {},
                "print_base_path": None,
                "listing_photo_path": None,
                "design_path": design_path,
            }

        if track == "fixed":
            assert listing.personalization_settings is not None  # only "none" ever leaves this unset
            names = listing.personalization_settings.fixed_variant_names or []
            variant_paths: dict[str, Path] = {}
            for name in names:
                out_path = design_dir / "variants" / f"{name}.png"
                compose_final_badge(illustration_path, name, out_path, palette)
                variant_paths[name] = out_path
            return {"variant_paths": variant_paths, "print_base_path": None, "listing_photo_path": None}

        print_base_path = design_dir / "print_base.png"
        print_base_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(winner.image_path, print_base_path)

        listing_photo_path = design_dir / "listing_photo.png"
        compose_final_badge(illustration_path, DEFAULT_SAMPLE_NAME, listing_photo_path, palette)

        return {
            "variant_paths": {},
            "print_base_path": print_base_path,
            "listing_photo_path": listing_photo_path,
        }

    async def _publish_to_printify(
        self,
        design_id: str,
        winner: Candidate,
        listing: ListingContent,
        lane: str,
        *,
        printify_draft: bool = False,
    ) -> tuple[str, list[str]]:
        variants = await self.printify_client.get_variants()

        # Fix (2026-07-12): the first live publish shipped a bare 1024x1024
        # square straight to Printify — our mug blueprint reports a single
        # "front" print placeholder (a wide dye-sublimation wrap canvas,
        # live-verified; 2475x1155 on blueprint 478/provider 29 as of
        # 2026-07-26, see HANDOFF.md), so Printify's own default centering
        # cropped/distorted the badge instead of landing it cleanly on the
        # visible face. Composite onto the REAL print-area size per position
        # (from get_variants(), not a hardcoded guess) before upload — see
        # src/pipeline/print_canvas.py's module docstring.
        design_dir = self.approved_dir / design_id
        uploaded_by_position, local_path_by_position = await self._upload_print_ready_images(
            design_dir, Path(winner.image_path), variants
        )

        price_cents = int(round(listing.recommended_price_usd * 100))
        variant_configs = [VariantConfig(id=v.id, price=price_cents) for v in variants]
        variant_ids = [v.id for v in variants]
        positions = set(uploaded_by_position) or {"front"}
        print_areas = [
            PrintArea(
                variant_ids=variant_ids,
                placeholders=[
                    PrintAreaPlaceholder(
                        position=pos, images=[PlaceholderImage(id=uploaded_by_position[pos].id)]
                    )
                    for pos in positions
                ],
            )
        ]
        # Bug fix (2026-07-22, live incident): the product is now ALWAYS
        # created as a draft (is_draft=True unconditionally) so that
        # configure_personalization() below runs before the product is ever
        # published/synced to Etsy — publish_product() is called explicitly,
        # exactly once, further down, only after personalization has been
        # configured. Previously `is_draft` was set straight from
        # `printify_draft`, so for a real (non-draft) publish
        # create_product() auto-published *internally*, immediately on
        # creation — before configure_personalization() ever ran. The
        # personalization PUT (src/clients/printify.py's
        # `_personalization_payload`, already flagged there as an unverified
        # guess at Printify's schema) then always landed on an
        # already-published, already-Etsy-synced product — exactly the "PUT
        # can silently no-op against Etsy's synced state" failure mode this
        # doc's "Outstanding known issues" already warned about elsewhere.
        # Confirmed live: a "dropdown_overlay" listing (boat_type dropdown +
        # buyer name, priced at the $26 premium tier) went live with NEITHER
        # actually configured — Etsy's own API showed `has_variations:
        # false`, `is_personalizable: false`. This also folds in the
        # 2026-07-14 incident's fix and the 2026-07-21 double-publish fix:
        # is_draft is never taken from the caller's intent anymore, and
        # publish_product() is called from exactly one place in this method.
        product_spec = ProductSpec(
            title=listing.title,
            description=listing.description,
            tags=listing.tags,
            blueprint_id=self.printify_client.blueprint_id,
            print_provider_id=self.printify_client.provider_id,
            variants=variant_configs,
            print_areas=print_areas,
            is_draft=True,
        )
        created = await self.printify_client.create_product(product_spec)

        personalization = _personalization_config(listing.personalization_settings)
        if personalization is not None:
            # Best-effort — see _personalization_config()/_placement_zone()
            # above and src/clients/printify.py's _personalization_payload
            # docstring for the unverified-shape caveat this call carries.
            # Runs while the product is still a draft (see comment above) so
            # it has an actual chance to take effect — verified against
            # Etsy's real listing data further down, not just trusted.
            await self.printify_client.configure_personalization(created.id, personalization)

        # Fix (2026-07-12): mockups (product shot, lifestyle scenes, etc.)
        # generate asynchronously after product creation — publishing
        # immediately risked syncing whatever partial (sometimes single-
        # image) set existed at that instant, which is why Etsy showed only
        # one photo. wait_for_mockups() polls briefly for the full set.
        mockups = await self.printify_client.wait_for_mockups(created.id)
        mockup_urls = [m.src for m in mockups]
        if not printify_draft:
            # The one and only publish call in this whole method — see the
            # is_draft comment above for why create_product() must never be
            # allowed to auto-publish here (it can't, now: it's always
            # called with is_draft=True).
            await self.printify_client.publish_product(created.id)

            # Don't blindly trust "no exception raised" as proof the listing
            # is actually live — same "verify against the real API" lesson
            # as the 2026-07-14/2026-07-21 incidents. wait_for_etsy_sync()
            # polls Printify's own record of the Etsy sync; if it never
            # completes, this is a genuine failure and must raise, not
            # silently continue as if the lane published.
            external = await self.printify_client.wait_for_etsy_sync(created.id)
            if external is None:
                raise PrintifyError(
                    f"Product {created.id} never showed a synced Etsy listing "
                    "within the wait budget after publish_product() — the publish "
                    "did not actually reach Etsy"
                )
            if personalization is not None:
                await self._verify_personalization_landed(external, personalization)
            # Shop sections (2026-07-28, see HANDOFF.md): assigns the listing
            # to its lane's section so the storefront stays organized as the
            # catalog grows — was a manual one-off backfill before this.
            # Best-effort, never fails the publish that already succeeded.
            await self._assign_shop_section(lane, external)
            # Mockup-upload pipeline (2026-07-19): Printify's own `images`
            # field is read-only (verified live 2026-07-14 — a PUT with a
            # custom images array is silently ignored), so the only way to
            # get a richer photo set onto the Etsy listing is to composite
            # mockups locally (src/pipeline/mockup_compositor.py — replaced
            # a third-party SudoMock integration the same day, see
            # HANDOFF.md) and upload them to Etsy directly. Only runs for a
            # real publish (never printify_draft, which has no Etsy listing
            # to upload to) and only if configured (see __init__ — degrades
            # to zero extra mockups otherwise, same fail-open contract as
            # everything else in this pipeline).
            print_ready_path = local_path_by_position.get("front") or next(
                iter(local_path_by_position.values()), None
            )
            etsy_mockup_paths = await self._upload_mockups_to_etsy(created.id, print_ready_path)
            mockup_urls = mockup_urls + [str(p) for p in etsy_mockup_paths]
        return created.id, mockup_urls

    async def _assign_shop_section(self, lane: str, external: dict) -> None:
        """Best-effort, never raises: assigns the just-published Etsy
        listing to its lane's shop section (config/shop_sections.yaml, IDs
        created 2026-07-28 — see HANDOFF.md). One missing mapping or a failed
        API call degrades the listing to "uncategorized," it never fails a
        publish that already succeeded — same fail-open contract as
        _upload_mockups_to_etsy(). Takes the already-resolved `external`
        dict from the caller's own wait_for_etsy_sync() call rather than
        polling Printify again."""
        if self.etsy_client is None:
            return
        section_id = self.shop_sections.get(lane)
        if section_id is None:
            logger.info("No shop_section_id configured for lane %r — skipping section assignment", lane)
            return

        try:
            listing_id = int(external["id"])
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning(
                "Product has an unusable external.id (%r) — skipping section assignment: %s",
                external,
                exc,
            )
            return

        try:
            etsy_listing = await self.etsy_client.get_listing(listing_id)
            shop_id = int(etsy_listing["shop_id"])
            await self.etsy_client.set_listing_section(shop_id, listing_id, section_id)
        except (EtsyClientError, KeyError, TypeError, ValueError) as exc:
            logger.warning(
                "Could not assign listing %s to shop_section_id %s for lane %r: %s",
                listing_id,
                section_id,
                lane,
                exc,
            )

    async def _verify_personalization_landed(
        self, external: dict, personalization: PersonalizationConfig
    ) -> None:
        """Fix (2026-07-22, live incident): a "dropdown_overlay" listing went
        live at the $26 premium price with NEITHER the boat_type dropdown nor
        the buyer-name field actually configured on Etsy — Printify's
        `configure_personalization()` PUT (see its own docstring's
        UNVERIFIED SHAPE caveat) silently failed to produce a
        personalizable/variation-bearing listing, and nothing checked
        afterward. Rather than trust that call's lack of an exception, check
        the real synced Etsy listing; if personalization genuinely never
        landed, this is a real failure — raise, so the lane comes back
        `skipped_error` instead of quietly going live mispriced and
        non-functional. Degrades to a logged warning (not a hard failure)
        only when there's no `etsy_client` configured to check with at all,
        or the check call itself fails — same fail-open contract as
        `_upload_mockups_to_etsy()`'s degradation, since a verification we
        structurally can't perform isn't evidence of anything either way."""
        if self.etsy_client is None:
            logger.warning(
                "No etsy_client configured — cannot verify personalization actually landed "
                "on the synced Etsy listing; trusting configure_personalization()'s lack of "
                "an exception (same unverified-shape caveat as always)."
            )
            return
        try:
            listing_id = int(external["id"])
            etsy_listing = await self.etsy_client.get_listing(listing_id)
        except (EtsyClientError, KeyError, TypeError, ValueError) as exc:
            logger.warning(
                "Could not verify personalization landed for Etsy listing (external=%r): %s",
                external,
                exc,
            )
            return

        if personalization.dropdown_options and not etsy_listing.get("has_variations"):
            raise PrintifyError(
                f"Listing {listing_id} was supposed to have a "
                f"{len(personalization.dropdown_options)}-option dropdown, but Etsy shows "
                "has_variations=False — personalization never actually landed"
            )
        if not etsy_listing.get("is_personalizable"):
            raise PrintifyError(
                f"Listing {listing_id} was supposed to be personalizable (buyer name field) "
                "but Etsy shows is_personalizable=False — personalization never actually landed"
            )

    async def _upload_mockups_to_etsy(
        self, product_id: str, print_ready_path: Optional[Path]
    ) -> list[Path]:
        """Best-effort, never raises: resolves the Etsy listing Printify
        synced from this product, composites 5 (rotating, see
        `src/pipeline/rotation.py`'s `select_mockup_templates()`) of
        `self.mockup_templates` locally via
        `src/pipeline/mockup_compositor.py`, and uploads each directly to
        the Etsy listing. Returns the local file paths that were
        successfully uploaded (for the local audit record — see
        `_write_published()`), skipping (not raising past) any that fail
        along the way: unconfigured client/templates, a missing
        print-ready file, a product that never synced to Etsy in time, or
        an individual upload failure. One bad mockup degrades the listing's
        photo count, it never fails the publish that already succeeded."""
        if self.etsy_client is None:
            return []
        if not self.mockup_templates or print_ready_path is None:
            return []

        external = await self.printify_client.wait_for_etsy_sync(product_id)
        if external is None:
            logger.warning(
                "Printify product %s never synced an Etsy listing within the wait budget — "
                "skipping mockup upload",
                product_id,
            )
            return []

        try:
            listing_id = int(external["id"])
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("Printify product %s has an unusable external.id (%r): %s", product_id, external, exc)
            return []

        try:
            etsy_listing = await self.etsy_client.get_listing(listing_id)
            shop_id = int(etsy_listing["shop_id"])
        except (EtsyClientError, KeyError, TypeError, ValueError) as exc:
            logger.warning("Could not resolve Etsy shop_id for listing %s: %s", listing_id, exc)
            return []

        # Rotation state lives on disk, not the in-memory CadenceState the
        # rest of _process_lane()'s call chain threads around — same
        # pattern DesignConceptAgent already uses for saying_template_cursors
        # (see _sync_archetype_cursors()'s docstring), since this method
        # has no access to that in-memory object.
        state = self._load_cadence_state()
        selected_templates = rotation.select_mockup_templates(state, self.mockup_templates, count=5)
        if not selected_templates:
            return []

        composited_paths = composite_mockups(
            print_ready_path,
            selected_templates,
            self.mockup_output_dir / product_id,
            assets_dir=self.mockup_assets_dir,
        )

        uploaded_paths: list[Path] = []
        for path in composited_paths:
            try:
                await self.etsy_client.upload_listing_image(
                    shop_id=shop_id,
                    listing_id=listing_id,
                    image_bytes=path.read_bytes(),
                    file_name=path.name,
                    content_type="image/png",
                )
                uploaded_paths.append(path)
            except EtsyClientError as exc:
                logger.warning("Failed to upload mockup %s for Etsy listing %s: %s", path.name, listing_id, exc)

        new_state = rotation.advance_mockup_template_cursor(state, self.mockup_templates, count=5)
        self._save_cadence_state(new_state)

        return uploaded_paths

    async def _upload_print_ready_images(
        self, design_dir: Path, illustration_path: Path, variants: list[MugVariant]
    ) -> tuple[dict[str, UploadedImage], dict[str, Path]]:
        """Composites `illustration_path` onto Printify's real print-area
        size (see `src/pipeline/print_canvas.py`) once per distinct size
        reported across `variants[].placeholders`, uploads each, and returns
        a `{position: UploadedImage}` map plus a `{position: local_path}` map
        (the second added 2026-07-19 — `src/pipeline/mockup_compositor.py`
        needs the local print-ready file, not just Printify's own upload
        record, to composite mug mockups). Most blueprints (e.g. 68's 11oz
        mug) report a single "front" position/size, but this stays correct
        if a future blueprint reports more than one without re-uploading an
        identical composite twice. Falls back to uploading `illustration_path`
        unmodified for any position Printify doesn't report pixel dimensions
        for (defensive — degrades to the pre-fix behavior rather than
        guessing or crashing on an incomplete catalog response)."""
        size_by_position: dict[str, Optional[tuple[int, int]]] = {}
        for variant in variants:
            for placeholder in variant.placeholders:
                if placeholder.width and placeholder.height:
                    size_by_position.setdefault(
                        placeholder.position, (placeholder.width, placeholder.height)
                    )
        if not size_by_position:
            size_by_position = {"front": None}

        uploaded_by_size: dict[Optional[tuple[int, int]], UploadedImage] = {}
        local_path_by_size: dict[Optional[tuple[int, int]], Path] = {}
        uploaded_by_position: dict[str, UploadedImage] = {}
        local_path_by_position: dict[str, Path] = {}
        badge_area_pct = self.shop_brand.composition.badge_area_pct_of_mug_print_area
        for position, size in size_by_position.items():
            if size not in uploaded_by_size:
                if size is None:
                    upload_path = illustration_path
                else:
                    upload_path = design_dir / f"print_ready_{size[0]}x{size[1]}.png"
                    compose_print_ready_image(
                        illustration_path, upload_path, size[0], size[1], badge_area_pct
                    )
                uploaded_by_size[size] = await self.printify_client.upload_image(
                    upload_path, file_name=upload_path.name
                )
                local_path_by_size[size] = upload_path
            uploaded_by_position[position] = uploaded_by_size[size]
            local_path_by_position[position] = local_path_by_size[size]
        return uploaded_by_position, local_path_by_position

    # --- weekly run --------------------------------------------------------------

    async def run_weekly(
        self,
        *,
        dry_run: bool = False,
        lookback_days: int = 7,
        current_season: Optional[Season] = None,
        upcoming_holidays: Optional[list[str]] = None,
        now: Optional[datetime] = None,
    ) -> WeeklyRunResult:
        now = now or datetime.now(timezone.utc)
        season = current_season or _season_for_month(now.month)

        sales_output = await self.sales_analyst_agent.execute(
            SalesAnalystInput(lookback_days=lookback_days)
        )

        kill_applied: list[str] = []
        kill_failed: list[str] = []
        for listing_id in sales_output.kill_list:
            if dry_run:
                kill_applied.append(listing_id)
                continue
            try:
                await self.printify_client.update_product(listing_id, UNPUBLISH_PAYLOAD)
                kill_applied.append(listing_id)
            except PrintifyError as exc:
                message = f"Failed to unpublish {listing_id!r}: {exc}"
                self._log_error(listing_id, message)
                logger.warning(message)
                kill_failed.append(listing_id)

        seo_output = await self.seo_agent.execute(
            WeeklySeoInput(
                lanes=self.sport_lanes.rotation_order,
                previous_bank=self._load_keyword_bank(),
                current_season=season,
                upcoming_holidays=upcoming_holidays or [],
            )
        )

        research_output = await self.market_research_agent.execute(
            MarketResearchInput(
                lanes=self.sport_lanes.rotation_order,
                previous_trend_briefs=load_latest_trend_briefs(self.trend_briefs_dir),
                keyword_bank=seo_output.updated_bank,
            )
        )

        state = self._load_cadence_state()
        state = state.model_copy(update={"last_weekly_run": now})
        self._save_cadence_state(state)

        return WeeklyRunResult(
            status="completed",
            dry_run=dry_run,
            kill_list_applied=kill_applied,
            kill_list_failed=kill_failed,
            keyword_bank_lanes_updated=len(seo_output.updated_bank.root),
            trend_briefs_generated=len(research_output.briefs),
        )

    def _load_keyword_bank(self) -> Optional[KeywordBank]:
        if not self.keyword_bank_path.exists():
            return None
        data = yaml.safe_load(self.keyword_bank_path.read_text())
        if not data:
            return None
        return KeywordBank.model_validate(data)

    # --- output/log writers -------------------------------------------------------

    def _write_approved(
        self, design_id: str, approved: ApprovedDesign, listing: ListingContent, *, dry_run: bool
    ) -> None:
        self.approved_dir.mkdir(parents=True, exist_ok=True)
        record = {
            **approved.model_dump(mode="json"),
            "listing_content": listing.model_dump(mode="json"),
            "dry_run": dry_run,
        }
        (self.approved_dir / f"{design_id}.json").write_text(json.dumps(record, indent=2))

    def _write_rejected(
        self, lane: str, run_id: str, prompt: IdeogramPrompt, candidates: list[Candidate]
    ) -> None:
        self.rejected_dir.mkdir(parents=True, exist_ok=True)
        record = {
            "lane": lane,
            "run_id": run_id,
            "concept_name": prompt.concept_name,
            "target_keyword": prompt.seo_anchor_keyword,
            "candidates": [c.model_dump(mode="json") for c in candidates],
        }
        (self.rejected_dir / f"{run_id}.json").write_text(json.dumps(record, indent=2))

    def _write_contrast_rejected(
        self, run_id: str, candidate_index: int, regions: list[dict]
    ) -> None:
        """Contrast check (Fix 4, 2026-07-09 revert): written only when a
        candidate is dropped for inadequate text/background contrast — a
        standalone artifact under `output/rejected/{run_id}/`, independent of
        `_write_rejected()`'s per-run `{run_id}.json` (which only ever sees
        candidates that made it far enough to get a QC verdict; a
        contrast-rejected candidate never does)."""
        design_dir = self.rejected_dir / run_id
        design_dir.mkdir(parents=True, exist_ok=True)
        record = {
            "run_id": run_id,
            "candidate_index": candidate_index,
            "regions": regions,
            "rejected_at": datetime.now(timezone.utc).isoformat(),
        }
        (design_dir / f"contrast_verdict_{candidate_index}.json").write_text(json.dumps(record, indent=2))

    def _write_publish_queue(
        self, design_id: str, approved: ApprovedDesign, listing: ListingContent
    ) -> None:
        """IMPLEMENTATION.md §10: a Printify publish failure moves the
        approved design here for a future run to retry, rather than losing
        it. (Nothing reads this directory back yet — that's future work.)"""
        self.publish_queue_dir.mkdir(parents=True, exist_ok=True)
        record = {
            **approved.model_dump(mode="json"),
            "listing_content": listing.model_dump(mode="json"),
        }
        (self.publish_queue_dir / f"{design_id}.json").write_text(json.dumps(record, indent=2))

    def _write_published(
        self,
        product_id: str,
        lane: str,
        track: PersonalizationTrack,
        design_brief: DesignBrief,
        allocation: KeywordAllocation,
        approved: ApprovedDesign,
        mockup_image_urls: Optional[list[str]] = None,
    ) -> None:
        self.published_dir.mkdir(parents=True, exist_ok=True)
        record = PublishedListingRecord(
            printify_product_id=product_id,
            etsy_url=None,  # Printify's Etsy sync is async — not known at publish time
            lane=lane,
            personalization_track=track,
            design_brief=design_brief,
            keyword_allocation=allocation,
            published_at=datetime.now(timezone.utc),
            variant_paths=approved.variant_paths,
            print_base_path=approved.print_base_path,
            listing_photo_path=approved.listing_photo_path,
            design_path=approved.design_path,
            mockup_image_urls=mockup_image_urls or [],
        )
        (self.published_dir / f"{product_id}.json").write_text(record.model_dump_json(indent=2))

    def _log_error(self, lane: str, message: str) -> None:
        self.errors_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.errors_dir / f"orchestrator_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "lane": lane,
            "message": message,
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        logger.error(message)

    def _log_qc_retry(self, lane: str, run_id: str, detail: str) -> None:
        """Stability sprint 2 (2026-07-08): records both the decision to
        retry and the retry's own outcome, in the same
        `logs/errors/orchestrator_{date}.jsonl` file `_log_error`/
        `_log_degraded` write to — one line per attempt, so a chronically
        bad-luck lane is visible without digging through `output/rejected/`."""
        self.errors_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.errors_dir / f"orchestrator_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "lane": lane,
            "run_id": run_id,
            "qc_retry": True,
            "message": f"Lane {lane!r} QC retry: {detail}",
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        logger.warning("Lane %r QC retry: %s", lane, detail)

    def _log_degraded(self, lane: str, detail: str) -> None:
        """Stability sprint Phase 2: a Claude parse failure never skips a
        lane anymore — an agent falls back to deterministic content instead
        (see call_claude_structured_with_fallback in src/agents/base.py). The
        lane still ships, but it shipped on fallback content, which is worth
        knowing about without treating it as an error. Logged as a
        `degraded: true` warning-level record in the same file `_log_error`
        writes to, so both are visible from one place per day."""
        self.errors_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.errors_dir / f"orchestrator_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "lane": lane,
            "degraded": True,
            "message": f"Lane {lane!r} ran in degraded mode: {detail}",
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        logger.warning("Lane %r ran in degraded mode: %s", lane, detail)


def build_default_orchestrator() -> PipelineOrchestrator:
    """Wires up real clients + agents from env vars and `config/*.yaml` — the
    entry point CLI commands (IMPLEMENTATION.md §12 step 10, not yet built)
    will call. Tests construct `PipelineOrchestrator` directly with mocked
    dependencies instead of going through this."""
    model_config = load_model_config()
    shop_brand = load_shop_brand()
    sport_lanes = load_sport_lanes()

    claude_client = ClaudeClient(retry_config=model_config.retry)
    etsy_client = EtsyClient()
    ideogram_client = IdeogramClient(api_key=os.environ["IDEOGRAM_API_KEY"])
    printify_client = PrintifyClient(
        api_key=os.environ["PRINTIFY_API_KEY"],
        shop_id=os.environ["PRINTIFY_SHOP_ID"],
        blueprint_id=int(os.environ["PRINTIFY_BLUEPRINT_ID"]),
        provider_id=int(os.environ["PRINTIFY_PROVIDER_ID"]),
    )
    # Mockup-upload pipeline (2026-07-19, local compositing — see
    # src/pipeline/mockup_compositor.py): optional — an empty
    # assets/mockup_templates/templates.json (or a missing file) leaves
    # mockup_templates empty, which _upload_mockups_to_etsy() treats as "not
    # configured" and skips entirely without blocking the rest of the
    # pipeline.
    mockup_templates = load_mockup_templates()
    # Shop sections (2026-07-28): optional — a missing/incomplete
    # config/shop_sections.yaml just means new listings publish without a
    # section assigned, never blocks the pipeline. See HANDOFF.md.
    shop_sections = load_shop_sections().sections

    def _cfg(name: str) -> AgentModelConfig:
        return model_config.agents[name]

    return PipelineOrchestrator(
        seo_agent=SeoAgent(claude_client, _cfg("seo"), etsy_client, sport_lanes=sport_lanes),
        design_concept_agent=DesignConceptAgent(claude_client, _cfg("design_concept")),
        qc_judge_agent=QcJudgeAgent(claude_client, _cfg("qc_judge")),
        listing_writer_agent=ListingWriterAgent(
            claude_client, _cfg("listing_writer"), shop_brand=shop_brand, sport_lanes=sport_lanes
        ),
        market_research_agent=MarketResearchAgent(claude_client, _cfg("market_research")),
        sales_analyst_agent=SalesAnalystAgent(claude_client, _cfg("sales_analyst"), printify_client),
        ideogram_client=ideogram_client,
        printify_client=printify_client,
        etsy_client=etsy_client,
        mockup_templates=mockup_templates,
        shop_sections=shop_sections,
        shop_brand=shop_brand,
        sport_lanes=sport_lanes,
    )
