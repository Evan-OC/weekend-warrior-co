import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from src.agents.sales_analyst import (
    SalesAnalystAgent,
    _RawDirectionNotes,
    load_published_listings,
)
from src.clients.claude import ClaudeCallResult, ClaudeClient
from src.clients.printify import PrintifyClient, PrintifyError
from src.models.analytics import SalesAnalystInput
from src.models.config import AgentModelConfig
from src.models.printify import OrderLineItem, PrintifyOrder

# --- fixtures ----------------------------------------------------------------


def _now() -> datetime:
    return datetime(2026, 7, 6, 18, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def config() -> AgentModelConfig:
    return AgentModelConfig(model="claude-sonnet-5", temperature=1.0, max_tokens=4096)


def _write_published_listing(
    published_dir: Path,
    *,
    filename: str,
    product_id: str,
    lane: str = "pickleball",
    track: str = "overlay",
    primary_keyword: str = "pickleball mug for dad",
    published_at: datetime,
    concept_name: str = "Dink Responsibly Badge",
) -> None:
    published_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "printify_product_id": product_id,
        "etsy_url": f"https://etsy.com/listing/{product_id}",
        "lane": lane,
        "personalization_track": track,
        "design_brief": {
            "lane": lane,
            "palette": "woodsy",
            "concept_name": concept_name,
        },
        "keyword_allocation": {
            "primary": primary_keyword,
            "secondary": ["pickleball dad gift", "pickleball club mug"],
            "long_tails": [
                "pickleball mug for grandpa",
                "dink responsibly mug",
                "pickleball gift for him",
                "personalized pickleball mug",
                "pickleball retirement gift",
            ],
            "rationale": "test fixture rationale",
        },
        "published_at": published_at.isoformat(),
    }
    (published_dir / filename).write_text(json.dumps(record))


def _order(order_id: str, *, product_id: str, quantity: int, price_cents: int, created_at: datetime) -> PrintifyOrder:
    return PrintifyOrder(
        id=order_id,
        status="fulfilled",
        created_at=created_at,
        line_items=[
            OrderLineItem(product_id=product_id, quantity=quantity, price_cents=price_cents)
        ],
    )


@pytest.fixture
def printify_client() -> MagicMock:
    client = MagicMock()
    client.list_orders = AsyncMock(return_value=[])
    return client


@pytest.fixture
def claude_client() -> MagicMock:
    client = MagicMock()

    async def _call_structured(**kwargs):
        assert kwargs["output_model"] is _RawDirectionNotes
        return ClaudeCallResult(
            content=_RawDirectionNotes(
                narrative="Pickleball dad-gift angle is converting well. Double down on it next "
                "week. Underperforming concepts should be reworked. Season timing favors "
                "pickleball and golf right now."
            ),
            input_tokens=120,
            output_tokens=60,
        )

    client.call_structured = AsyncMock(side_effect=_call_structured)
    return client


def _make_agent(claude_client, printify_client, config, tmp_path) -> SalesAnalystAgent:
    return SalesAnalystAgent(
        claude_client=claude_client,
        config=config,
        printify_client=printify_client,
        sales_analyst_dir=tmp_path / "sales_analyst",
        errors_dir=tmp_path / "errors",
    )


# --- well-shaped output / cross-referencing -----------------------------------


async def test_well_shaped_output_with_cross_referenced_sale(
    claude_client, printify_client, config, tmp_path
):
    published_dir = tmp_path / "published"
    _write_published_listing(
        published_dir,
        filename="p1.json",
        product_id="prod-1",
        published_at=_now() - timedelta(days=10),
    )
    printify_client.list_orders = AsyncMock(
        return_value=[
            _order("order-1", product_id="prod-1", quantity=2, price_cents=2200, created_at=_now() - timedelta(days=1)),
        ]
    )
    agent = _make_agent(claude_client, printify_client, config, tmp_path)
    input_data = SalesAnalystInput(
        lookback_days=7, published_listings_path=str(published_dir), current_time=_now()
    )

    output = await agent.execute(input_data)

    assert len(output.design_performance) == 1
    metric = output.design_performance[0]
    assert metric.listing_id == "prod-1"
    assert metric.lane == "pickleball"
    assert metric.sales == 2
    assert metric.revenue_usd == 44.0
    assert metric.days_live == 10
    assert metric.personalization_track == "overlay"
    assert metric.verdict == "converting"
    assert output.kill_list == []
    assert output.keyword_performance == []
    assert output.seo_feedback_packet.over_performing_keywords == ["pickleball mug for dad"]
    assert output.concept_direction_notes  # non-empty — Claude call succeeded

    week_key = agent._week_key(_now())
    written = yaml.safe_load((tmp_path / "sales_analyst" / f"{week_key}.yaml").read_text())
    assert written["week"] == week_key
    assert written["output"]["design_performance"][0]["listing_id"] == "prod-1"


async def test_missing_published_file_skips_order_without_crashing(
    claude_client, printify_client, config, tmp_path, caplog
):
    published_dir = tmp_path / "published"
    _write_published_listing(
        published_dir,
        filename="p1.json",
        product_id="prod-1",
        published_at=_now() - timedelta(days=5),
    )
    # Order references a product_id with no corresponding published listing.
    printify_client.list_orders = AsyncMock(
        return_value=[
            _order("order-orphan", product_id="prod-ghost", quantity=1, price_cents=2200, created_at=_now() - timedelta(days=1)),
        ]
    )
    agent = _make_agent(claude_client, printify_client, config, tmp_path)
    input_data = SalesAnalystInput(published_listings_path=str(published_dir), current_time=_now())

    with caplog.at_level(logging.WARNING):
        output = await agent.execute(input_data)

    assert len(output.design_performance) == 1
    assert output.design_performance[0].sales == 0
    assert any("prod-ghost" in message for message in caplog.messages)


# --- kill list -----------------------------------------------------------------


async def test_kill_list_v1_rule_surfaces_old_zero_sale_listings(
    claude_client, printify_client, config, tmp_path
):
    published_dir = tmp_path / "published"
    _write_published_listing(
        published_dir,
        filename="old_zero_sales.json",
        product_id="prod-old-dead",
        published_at=_now() - timedelta(days=50),
    )
    _write_published_listing(
        published_dir,
        filename="old_with_sale.json",
        product_id="prod-old-alive",
        published_at=_now() - timedelta(days=50),
    )
    _write_published_listing(
        published_dir,
        filename="young_zero_sales.json",
        product_id="prod-young",
        published_at=_now() - timedelta(days=10),
    )
    printify_client.list_orders = AsyncMock(
        return_value=[
            _order(
                "order-1",
                product_id="prod-old-alive",
                quantity=1,
                price_cents=2200,
                created_at=_now() - timedelta(days=1),
            ),
        ]
    )
    agent = _make_agent(claude_client, printify_client, config, tmp_path)
    input_data = SalesAnalystInput(published_listings_path=str(published_dir), current_time=_now())

    output = await agent.execute(input_data)

    assert output.kill_list == ["prod-old-dead"]
    by_id = {m.listing_id: m for m in output.design_performance}
    assert by_id["prod-old-dead"].verdict == "kill_candidate"
    assert by_id["prod-old-alive"].verdict == "converting"
    assert by_id["prod-young"].verdict == "monitoring"


# --- deterministic keyword revenue aggregation ---------------------------------


async def test_revenue_per_keyword_ranked_correctly(claude_client, printify_client, config, tmp_path):
    published_dir = tmp_path / "published"
    _write_published_listing(
        published_dir,
        filename="high.json",
        product_id="prod-high",
        primary_keyword="pickleball mug for dad",
        published_at=_now() - timedelta(days=5),
    )
    _write_published_listing(
        published_dir,
        filename="low.json",
        product_id="prod-low",
        primary_keyword="pickleball club est",
        published_at=_now() - timedelta(days=5),
    )
    _write_published_listing(
        published_dir,
        filename="zero.json",
        product_id="prod-zero",
        primary_keyword="pickleball gift",
        published_at=_now() - timedelta(days=5),
    )
    printify_client.list_orders = AsyncMock(
        return_value=[
            _order("o1", product_id="prod-high", quantity=3, price_cents=2200, created_at=_now() - timedelta(days=1)),
            _order("o2", product_id="prod-low", quantity=1, price_cents=2200, created_at=_now() - timedelta(days=1)),
        ]
    )
    agent = _make_agent(claude_client, printify_client, config, tmp_path)
    input_data = SalesAnalystInput(published_listings_path=str(published_dir), current_time=_now())

    output = await agent.execute(input_data)

    feedback = output.seo_feedback_packet
    assert feedback.over_performing_keywords == ["pickleball mug for dad", "pickleball club est"]
    assert feedback.under_performing_keywords == ["pickleball gift"]
    assert "pickleball mug for dad" in feedback.notes


# --- keyword_performance / Etsy analytics deferral ------------------------------


async def test_keyword_performance_empty_in_v1_with_warning(
    claude_client, printify_client, config, tmp_path, caplog
):
    published_dir = tmp_path / "published"
    _write_published_listing(
        published_dir, filename="p1.json", product_id="prod-1", published_at=_now() - timedelta(days=5)
    )
    agent = _make_agent(claude_client, printify_client, config, tmp_path)
    input_data = SalesAnalystInput(published_listings_path=str(published_dir), current_time=_now())

    with caplog.at_level(logging.WARNING):
        output = await agent.execute(input_data)

    assert output.keyword_performance == []
    assert any("keyword_performance is empty in v1" in message for message in caplog.messages)


async def test_fetch_etsy_shop_analytics_raises_not_implemented(claude_client, printify_client, config, tmp_path):
    agent = _make_agent(claude_client, printify_client, config, tmp_path)

    with pytest.raises(NotImplementedError, match="etsy-auth"):
        await agent._fetch_etsy_shop_analytics()


# --- fail-closed: Claude call failure -------------------------------------------


async def test_claude_failure_preserves_deterministic_metrics(
    printify_client, config, tmp_path, caplog
):
    published_dir = tmp_path / "published"
    _write_published_listing(
        published_dir, filename="p1.json", product_id="prod-1", published_at=_now() - timedelta(days=5)
    )
    printify_client.list_orders = AsyncMock(
        return_value=[
            _order("o1", product_id="prod-1", quantity=1, price_cents=2200, created_at=_now() - timedelta(days=1)),
        ]
    )
    failing_claude = MagicMock()
    failing_claude.call_structured = AsyncMock(side_effect=RuntimeError("Claude API down"))
    agent = _make_agent(failing_claude, printify_client, config, tmp_path)
    input_data = SalesAnalystInput(published_listings_path=str(published_dir), current_time=_now())

    with caplog.at_level(logging.WARNING):
        output = await agent.execute(input_data)

    assert output.concept_direction_notes == ""
    assert len(output.design_performance) == 1
    assert output.design_performance[0].sales == 1
    assert any("Claude call failed" in message for message in caplog.messages)


# --- fail-closed: Printify API failure ------------------------------------------


async def test_printify_failure_returns_fully_empty_output(claude_client, config, tmp_path, caplog):
    published_dir = tmp_path / "published"
    _write_published_listing(
        published_dir, filename="p1.json", product_id="prod-1", published_at=_now() - timedelta(days=5)
    )
    broken_printify = MagicMock()
    broken_printify.list_orders = AsyncMock(side_effect=PrintifyError("HTTP 500"))
    agent = _make_agent(claude_client, broken_printify, config, tmp_path)
    input_data = SalesAnalystInput(published_listings_path=str(published_dir), current_time=_now())

    with caplog.at_level(logging.WARNING):
        output = await agent.execute(input_data)

    assert output.design_performance == []
    assert output.keyword_performance == []
    assert output.kill_list == []
    assert output.concept_direction_notes != ""
    claude_client.call_structured.assert_not_called()
    error_log = tmp_path / "errors" / f"sales_analyst_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
    assert error_log.exists()


# --- load_published_listings ----------------------------------------------------


def test_load_published_listings_returns_empty_for_missing_dir(tmp_path):
    assert load_published_listings(tmp_path / "does_not_exist") == {}


def test_load_published_listings_skips_malformed_file(tmp_path, caplog):
    published_dir = tmp_path / "published"
    published_dir.mkdir()
    _write_published_listing(
        published_dir, filename="good.json", product_id="prod-good", published_at=_now()
    )
    (published_dir / "bad.json").write_text("{not valid json")

    with caplog.at_level(logging.WARNING):
        records = load_published_listings(published_dir)

    assert list(records.keys()) == ["prod-good"]
    assert any("bad.json" in message for message in caplog.messages)


# --- optional live tests ---------------------------------------------------------


@pytest.mark.live
@pytest.mark.skipif(
    not (os.environ.get("PRINTIFY_API_KEY") and os.environ.get("PRINTIFY_SHOP_ID")),
    reason="requires real PRINTIFY_API_KEY/SHOP_ID in .env",
)
async def test_list_orders_live_call_is_read_only_and_succeeds():
    """Hits the real Printify orders endpoint once — read-only, side-effect-
    free. Proves auth + connectivity for the data source this agent depends
    on without needing a live Claude call or real published-listing fixtures."""
    live_client = PrintifyClient(
        api_key=os.environ["PRINTIFY_API_KEY"],
        shop_id=os.environ["PRINTIFY_SHOP_ID"],
        blueprint_id=int(os.environ.get("PRINTIFY_BLUEPRINT_ID", "1")),
        provider_id=int(os.environ.get("PRINTIFY_PROVIDER_ID", "1")),
    )

    orders = await live_client.list_orders(limit=5)

    assert isinstance(orders, list)


@pytest.mark.live
@pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_API_KEY"), reason="requires a real ANTHROPIC_API_KEY in .env"
)
async def test_live_call_returns_non_empty_narrative(printify_client, config, tmp_path):
    """Hits the real Claude API once for `concept_direction_notes` — this
    agent's schema (`_RawDirectionNotes`) has no dict fields, so this closes
    the same live-verification gap the other 5 agents got as part of the
    stability sprint rather than regression-testing a known open-dict bug."""
    published_dir = tmp_path / "published"
    _write_published_listing(
        published_dir, filename="p1.json", product_id="prod-1", published_at=_now() - timedelta(days=5)
    )
    printify_client.list_orders = AsyncMock(
        return_value=[
            _order("o1", product_id="prod-1", quantity=1, price_cents=2200, created_at=_now() - timedelta(days=1)),
        ]
    )
    live_client = ClaudeClient()
    agent = SalesAnalystAgent(
        claude_client=live_client,
        config=config,
        printify_client=printify_client,
        sales_analyst_dir=tmp_path / "sales_analyst",
        errors_dir=tmp_path / "errors",
    )
    input_data = SalesAnalystInput(published_listings_path=str(published_dir), current_time=_now())

    output = await agent.execute(input_data)

    assert output.concept_direction_notes.strip() != ""
