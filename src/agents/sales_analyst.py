"""Sales Analyst Agent (IMPLEMENTATION.md §5, Agent 6). Runs weekly (Sunday
evening), analyzing the past `lookback_days` of Printify orders against
`output/published/` listing history to produce design performance, a kill
list, an SEO feedback packet, and narrative direction for next week's Design
Concept Agent.

**v1 scope — Printify-only data.** Etsy's private shop/listing analytics
(impressions, CTR, search position) require the OAuth token this agent was
originally reserved for (`src/clients/etsy_client.py`'s
`run_oauth_authorization_flow`, invoked via `pipeline etsy-auth`) — that
activation is deferred until this agent proves out against real order data.
`_fetch_etsy_shop_analytics()` stubs that path; until it's implemented,
`keyword_performance` is always `[]` (impressions/CTR are the only signals
that model needs, and neither exists yet — see its docstring below).

Almost everything here is deterministic Python, per the same principle
`listing_writer.py` and `market_research.py` apply: anything measurable from
data already on hand (sales counts, revenue, listing age, keyword-attributed
revenue, kill-list membership, current season) is computed directly rather
than asked of Claude. The one exception is `concept_direction_notes`, which
needs real synthesis (spotting *why* something is working, not just *that* it
is) — that's the single Claude call in this agent, and it uses the same
closed-schema pattern as `_RawListingContent`/`_RawQcVerdict`: one named
`narrative` string field, not an open dict.

Fail-closed contract:
- Printify orders fetch fails (`PrintifyError`, any subclass): log to
  `logs/errors/sales_analyst_{date}.jsonl`, return a fully empty
  `SalesAnalystOutput` (no metrics, no kill list) — never crash the weekly run.
- A published-listing JSON file that doesn't parse: log a warning, skip it —
  data drift (a hand-edited or half-written file), not a crash.
- An order line item whose `product_id` has no matching published listing:
  log a warning, skip that line item — the listing may have been manually
  deleted from Printify, or `output/published/` predates a restore; either
  way this is data drift, not fatal.
- Claude call for `concept_direction_notes` fails: log a warning, return an
  empty string — the deterministic metrics/kill-list/SEO-feedback already
  computed are returned unchanged.
"""

import json
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml
from pydantic import BaseModel

from src.agents.base import Agent
from src.clients.printify import PrintifyClient, PrintifyError
from src.models.analytics import (
    DesignMetric,
    KeywordMetric,
    SalesAnalystInput,
    SalesAnalystOutput,
    SeoFeedback,
)
from src.models.printify import PrintifyOrder
from src.models.published import PublishedListingRecord, load_published_listings

logger = logging.getLogger(__name__)

DEFAULT_ERRORS_DIR = Path("logs/errors")
DEFAULT_SALES_ANALYST_DIR = Path("logs/sales_analyst")

# v1 fallback kill rule (IMPLEMENTATION.md §5): the real rule is "30+ days
# live AND <100 impressions AND 0 sales", but impressions require Etsy OAuth
# (deferred — see module docstring), so the impressions check is skipped and
# the days-live bar is raised to compensate for the missing signal.
KILL_DAYS_LIVE_THRESHOLD = 45


class SalesAnalystError(Exception):
    """Programmer-facing failure: reserved for bad input, not Claude/Printify
    flakiness (both of those are fail-closed per the module docstring)."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_aware(dt: datetime) -> datetime:
    """Published-listing/order timestamps may arrive naive (no tzinfo) or
    aware depending on how they were serialized. Normalizing to UTC here
    means every arithmetic comparison in this module can assume aware
    datetimes without the caller having to think about it."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _season_for_month(month: int) -> str:
    """Categorical value fully determined by the calendar date — computed
    directly rather than asked of Claude (see module docstring)."""
    if month in (3, 4, 5):
        return "spring"
    if month in (6, 7, 8):
        return "summer"
    if month in (9, 10, 11):
        return "fall"
    return "winter"


def _verdict(sales: int, days_live: int) -> str:
    if sales > 0:
        return "converting"
    if days_live >= KILL_DAYS_LIVE_THRESHOLD:
        return "kill_candidate"
    return "monitoring"


def _compute_design_metrics(
    recent_orders: list[PrintifyOrder],
    published: dict[str, PublishedListingRecord],
    now: datetime,
) -> list[DesignMetric]:
    sales_by_product: dict[str, int] = defaultdict(int)
    revenue_by_product: dict[str, float] = defaultdict(float)

    for order in recent_orders:
        for line_item in order.line_items:
            if line_item.product_id not in published:
                logger.warning(
                    "Order %s references product_id %r with no matching published "
                    "listing on file — skipping this line item",
                    order.id,
                    line_item.product_id,
                )
                continue
            sales_by_product[line_item.product_id] += line_item.quantity
            revenue_by_product[line_item.product_id] += (
                (line_item.price_cents or 0) * line_item.quantity / 100
            )

    metrics = []
    for product_id, record in published.items():
        sales = sales_by_product.get(product_id, 0)
        revenue = round(revenue_by_product.get(product_id, 0.0), 2)
        days_live = max((now - _ensure_aware(record.published_at)).days, 0)
        metrics.append(
            DesignMetric(
                listing_id=product_id,
                lane=record.lane,
                sales=sales,
                revenue_usd=revenue,
                days_live=days_live,
                personalization_track=record.personalization_track,
                verdict=_verdict(sales, days_live),
            )
        )
    return metrics


def _compute_kill_list(design_metrics: list[DesignMetric]) -> list[str]:
    return [m.listing_id for m in design_metrics if m.verdict == "kill_candidate"]


def _compute_seo_feedback(
    design_metrics: list[DesignMetric], published: dict[str, PublishedListingRecord]
) -> SeoFeedback:
    """Pure aggregation, no Claude call (IMPLEMENTATION.md §5): sums each
    listing's revenue onto its `keyword_allocation.primary` keyword, then
    ranks keywords by attributed revenue. This is deliberately a different,
    simpler signal than `KeywordMetric` (which needs impressions/CTR and
    therefore stays empty in v1 — see `_fetch_etsy_shop_analytics`)."""
    revenue_by_keyword: dict[str, float] = defaultdict(float)
    lanes_by_keyword: dict[str, set[str]] = defaultdict(set)

    for metric in design_metrics:
        record = published.get(metric.listing_id)
        if record is None:
            continue
        keyword = record.keyword_allocation.primary
        revenue_by_keyword[keyword] += metric.revenue_usd
        lanes_by_keyword[keyword].add(metric.lane)

    ranked = sorted(revenue_by_keyword.items(), key=lambda kv: kv[1], reverse=True)
    over_performing = [term for term, revenue in ranked if revenue > 0]
    under_performing = [term for term, revenue in ranked if revenue <= 0]

    if ranked:
        top_term, top_revenue = ranked[0]
        lanes = ", ".join(sorted(lanes_by_keyword[top_term]))
        top_note = f"Top keyword this week: {top_term!r} (${top_revenue:.2f}, lane(s): {lanes})."
    else:
        top_note = "No keyword-attributed revenue this week."
    notes = (
        f"{len(over_performing)} keyword(s) drove sales; {len(under_performing)} generated "
        f"zero revenue. {top_note}"
    )
    return SeoFeedback(
        over_performing_keywords=over_performing,
        under_performing_keywords=under_performing,
        notes=notes,
    )


def _orders_by_track(design_metrics: list[DesignMetric]) -> dict[str, int]:
    """Deterministic portfolio-wide breakdown of this week's order volume by
    personalization track (BLUEPRINT §3 tracks A/B/C). Not part of the fixed
    `SalesAnalystOutput` contract (IMPLEMENTATION.md §5) — surfaced instead as
    Claude narrative context and in the persisted weekly YAML."""
    counts: dict[str, int] = {"fixed": 0, "overlay": 0, "dropdown_overlay": 0}
    for metric in design_metrics:
        if metric.sales <= 0 or metric.personalization_track is None:
            continue
        counts[metric.personalization_track] = counts.get(metric.personalization_track, 0) + metric.sales
    return counts


SYSTEM_PROMPT = """You are the Sales Analyst Agent for a vintage-badge print-on-demand mug shop. \
You do NOT compute any numbers yourself — every sales figure, revenue amount, and keyword \
ranking you're given below was already computed deterministically from real Printify order data. \
Your only job is synthesis: turn this week's performance data into narrative direction for next \
week's Design Concept Agent.

Return one field, `narrative`: 3-5 short paragraphs covering, in order —
1. What themes or concepts are converting this week and your best read on why.
2. What to double down on next week (specific, actionable).
3. What's underperforming and should be reworked or sunset.
4. Any timing consideration given the current season and the lanes represented.

Ground every claim in the concrete data given to you. Do not invent sales figures, listing names, \
or keywords that are not present in the data you were given."""


class _RawDirectionNotes(BaseModel):
    """Closed schema: a single free-text field. See docs/prompting_notes.md
    and qc_judge.py's module docstring for why Claude's structured output
    never gets an open dict/map field in this codebase."""

    narrative: str


class SalesAnalystAgent(Agent[SalesAnalystInput, SalesAnalystOutput]):
    name = "sales_analyst"

    def __init__(
        self,
        claude_client,
        config,
        printify_client: PrintifyClient,
        sales_analyst_dir: Path = DEFAULT_SALES_ANALYST_DIR,
        errors_dir: Path = DEFAULT_ERRORS_DIR,
    ):
        super().__init__(claude_client, config)
        self.printify_client = printify_client
        self.sales_analyst_dir = sales_analyst_dir
        self.errors_dir = errors_dir

    async def run(self, input_data: SalesAnalystInput) -> SalesAnalystOutput:
        now = _ensure_aware(input_data.current_time) if input_data.current_time else _utcnow()
        published = load_published_listings(Path(input_data.published_listings_path))

        try:
            orders = await self.printify_client.list_orders(limit=100)
        except PrintifyError as exc:
            message = f"Printify orders fetch failed: {exc}"
            self._log_error(message)
            logger.warning(message)
            return SalesAnalystOutput(
                seo_feedback_packet=SeoFeedback(
                    notes="Printify API unavailable this week — no sales data."
                ),
                concept_direction_notes=(
                    "Sales analysis unavailable this week: Printify orders API error."
                ),
            )

        cutoff = now - timedelta(days=input_data.lookback_days)
        recent_orders = [o for o in orders if _ensure_aware(o.created_at) >= cutoff]

        design_metrics = _compute_design_metrics(recent_orders, published, now)
        kill_list = _compute_kill_list(design_metrics)
        seo_feedback = _compute_seo_feedback(design_metrics, published)
        orders_by_track = _orders_by_track(design_metrics)

        logger.warning(
            "keyword_performance is empty in v1 — requires Etsy shop analytics "
            "(deferred; see SalesAnalystAgent._fetch_etsy_shop_analytics)"
        )
        keyword_performance: list[KeywordMetric] = []

        concept_notes = await self._generate_concept_direction_notes(
            design_metrics, seo_feedback, orders_by_track, now
        )

        output = SalesAnalystOutput(
            design_performance=design_metrics,
            keyword_performance=keyword_performance,
            kill_list=kill_list,
            seo_feedback_packet=seo_feedback,
            concept_direction_notes=concept_notes,
        )
        self._persist(output, orders_by_track, now)
        return output

    async def _generate_concept_direction_notes(
        self,
        design_metrics: list[DesignMetric],
        seo_feedback: SeoFeedback,
        orders_by_track: dict[str, int],
        now: datetime,
    ) -> str:
        if not design_metrics:
            return "No published listings on file yet — nothing to analyze this week."

        top = sorted(design_metrics, key=lambda m: m.revenue_usd, reverse=True)[:5]
        bottom = sorted(design_metrics, key=lambda m: m.revenue_usd)[:5]
        user = (
            f"Current season: {_season_for_month(now.month)}\n"
            f"Orders this week by personalization track: {orders_by_track}\n"
            f"Over-performing keywords: {seo_feedback.over_performing_keywords}\n"
            f"Under-performing keywords: {seo_feedback.under_performing_keywords}\n\n"
            f"Top performing designs this week:\n"
            f"{json.dumps([m.model_dump(mode='json') for m in top], indent=2)}\n\n"
            f"Bottom performing designs this week:\n"
            f"{json.dumps([m.model_dump(mode='json') for m in bottom], indent=2)}\n"
        )
        try:
            raw = await self.call_claude_structured(
                system=SYSTEM_PROMPT, user=user, output_model=_RawDirectionNotes
            )
            return raw.narrative
        except Exception as exc:
            message = f"Sales analyst Claude call failed: {exc}"
            self._log_error(message)
            logger.warning(message)
            return ""

    async def _fetch_etsy_shop_analytics(self, *args, **kwargs):
        """Deferred to v2 (Phase 2). Etsy's private shop/listing analytics —
        impressions, CTR, search position — require a real user-consented
        OAuth access token, not the composite `x-api-key` the SEO Agent's
        public search endpoints use (see `src/clients/etsy_client.py`'s
        `EtsyClient._get_access_token()` / `run_oauth_authorization_flow()`,
        invoked via `pipeline etsy-auth`). Once activated, this method will
        call Etsy Open API v3's shop/listing stats endpoints (IMPLEMENTATION.md
        §6) to populate `KeywordMetric.impressions`/`ctr_pct`/`performance` and
        `DesignMetric.impressions`/`clicks`/`ctr_pct`, which are placeholder
        zeros/None in v1.
        """
        raise NotImplementedError(
            "Requires Etsy OAuth activation via pipeline etsy-auth — see IMPLEMENTATION.md §6"
        )

    def _persist(
        self, output: SalesAnalystOutput, orders_by_track: dict[str, int], now: datetime
    ) -> None:
        self.sales_analyst_dir.mkdir(parents=True, exist_ok=True)
        week_key = self._week_key(now)
        path = self.sales_analyst_dir / f"{week_key}.yaml"
        document = {
            "week": week_key,
            "generated_at": now.isoformat(),
            "orders_by_track": orders_by_track,
            "output": output.model_dump(mode="json"),
        }
        path.write_text(yaml.safe_dump(document, sort_keys=False, allow_unicode=True))

    @staticmethod
    def _week_key(now: datetime) -> str:
        year, week, _ = now.isocalendar()
        return f"{year}-{week:02d}"

    def _log_error(self, message: str) -> None:
        self.errors_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.errors_dir / f"sales_analyst_{_utcnow():%Y-%m-%d}.jsonl"
        record = {
            "timestamp": _utcnow().isoformat(),
            "agent": "sales_analyst",
            "message": message,
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        logger.error(message)
