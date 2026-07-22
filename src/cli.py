"""Pipeline CLI entry point (IMPLEMENTATION.md §8). Every command is a thin
routing layer onto already-built agents/clients/orchestrator — no pipeline
logic lives here. `daily`/`weekly` go through `build_default_orchestrator()`;
the ad-hoc/debug commands (`seo query`, `market-research`, `design`, `qc`)
wire up just the narrow slice of agents/clients they need directly.
"""

import asyncio
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import httpx
import typer
import yaml
from dotenv import load_dotenv
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.rule import Rule
from rich.table import Table

from src.agents.base import Agent
from src.agents.design_concept import DesignConceptAgent
from src.agents.market_research import MarketResearchAgent, load_latest_trend_briefs
from src.agents.qc_judge import DEFAULT_HARD_FAIL_RULES, QcJudgeAgent
from src.agents.seo import SeoAgent
from src.clients.claude import ClaudeClient
from src.clients.etsy_client import EtsyClient, EtsyClientError, run_oauth_authorization_flow
from src.clients.ideogram import IdeogramClient
from src.clients.printify import PrintifyClient
from src.models.config import (
    load_fixed_name_variants,
    load_model_config,
    load_shop_brand,
    load_sport_lanes,
)
from src.models.design import (
    DesignBrief,
    DesignConceptInput,
    IdeogramPrompt,
    PersonalizationZone,
    QcInput,
    ScoringRubric,
)
from src.models.published import load_published_listings
from src.models.run import CadenceState
from src.models.seo import KeywordBank, MarketResearchInput, PerListingSeoInput, Season, TrendBrief
from src.pipeline import rotation
from src.pipeline.background_removal import strip_background
from src.pipeline.contrast_check import tesseract_available
from src.pipeline.orchestrator import UNPUBLISH_PAYLOAD, build_default_orchestrator

load_dotenv()

console = Console()
logger = logging.getLogger("pipeline")

PING_MODEL = "claude-haiku-4-5-20251001"

REQUIRED_ENV_KEYS = [
    "ANTHROPIC_API_KEY",
    "IDEOGRAM_API_KEY",
    "ETSY_API_KEY",
    "ETSY_SHARED_SECRET",
    "PRINTIFY_API_KEY",
    "PRINTIFY_SHOP_ID",
    "PRINTIFY_BLUEPRINT_ID",
    "PRINTIFY_PROVIDER_ID",
    "SHOP_NAME",
]

REQUIRED_DIRS = [
    Path("output/candidates"),
    Path("output/approved"),
    Path("output/published"),
    Path("output/rejected"),
    Path("output/publish_queue"),
    Path("logs/runs"),
    Path("logs/seo_snapshots"),
    Path("logs/trend_briefs"),
    Path("logs/sales_analyst"),
    Path("logs/errors"),
    Path("state"),
]

app = typer.Typer(help="Etsy Mug Shop pipeline CLI")
seo_app = typer.Typer(help="SEO Agent utilities")
app.add_typer(seo_app, name="seo")


@dataclass
class _CliState:
    config_dir: Path
    verbose: bool


def _state(ctx: typer.Context) -> _CliState:
    return ctx.obj


def _configure_logging(verbose: bool) -> None:
    from rich.logging import RichHandler

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(message)s",
        handlers=[RichHandler(console=console, rich_tracebacks=True, show_path=False)],
        force=True,
    )


@app.callback()
def _main(
    ctx: typer.Context,
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Enable debug logging."),
    config_dir: str = typer.Option("config", "--config-dir", help="Override the config/ directory."),
) -> None:
    # Forces subcommand-group mode: Typer collapses a single-command app into
    # a bare top-level command otherwise, breaking `pipeline etsy-auth`.
    # (config_dir is typed str, not Path, here only to dodge a ruff B008 false
    # positive on Path-typed typer.Option defaults; converted immediately below.)
    _configure_logging(verbose)
    ctx.obj = _CliState(config_dir=Path(config_dir), verbose=verbose)


# --- shared helpers ----------------------------------------------------------


def _run_async(coro):
    """Runs one top-level coroutine, converting any exception into a clean
    user-facing message + non-zero exit rather than a raw traceback."""
    try:
        return asyncio.run(coro)
    except (typer.Exit, typer.Abort):
        raise
    except Exception as exc:
        logger.debug("Command failed", exc_info=True)
        console.print(f"[bold red]Error:[/bold red] {type(exc).__name__}: {exc}")
        raise typer.Exit(code=1) from exc


def _run_with_spinner(description: str, coro):
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    ) as progress:
        progress.add_task(description, total=None)
        return _run_async(coro)


def _season_for_month(month: int) -> Season:
    if month in (3, 4, 5):
        return "spring"
    if month in (6, 7, 8):
        return "summer"
    if month in (9, 10, 11):
        return "fall"
    return "winter"


def _load_keyword_bank(path: Path) -> Optional[KeywordBank]:
    if not path.exists():
        return None
    data = yaml.safe_load(path.read_text())
    if not data:
        return None
    return KeywordBank.model_validate(data)


def _latest_trend_brief(lane: str) -> TrendBrief:
    for brief in load_latest_trend_briefs():
        if brief.lane == lane:
            return brief
    return TrendBrief(lane=lane)


def _published_concept_names(lane: str) -> list[str]:
    published = load_published_listings(Path("output/published"))
    return [
        record.design_brief.concept_name
        for record in published.values()
        if record.lane == lane and record.design_brief.concept_name
    ]


_STATUS_COLOR = {
    "published": "green",
    "printify_draft": "cyan",
    "dry_run_approved": "cyan",
    "rejected_qc": "yellow",
    "skipped_error": "red",
}


def _styled_status(status: str) -> str:
    color = _STATUS_COLOR.get(status, "white")
    return f"[{color}]{status}[/{color}]"


# --- etsy-auth (existing — untouched) ----------------------------------------


@app.command("etsy-auth")
def etsy_auth() -> None:
    """One-time OAuth authorization for the Etsy Open API v3 (Layer B of
    src/clients/etsy_client.py). Opens a browser URL, catches the redirect on
    localhost:8000, and stores tokens in state/etsy_tokens.json."""
    try:
        run_oauth_authorization_flow()
    except EtsyClientError as exc:
        typer.echo(f"Etsy authorization failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc


# --- daily / weekly -----------------------------------------------------------


@app.command("daily")
def daily(
    dry_run: bool = typer.Option(False, "--dry-run", help="Generate + QC without publishing to Printify."),
    printify_draft: bool = typer.Option(
        False,
        "--printify-draft",
        help=(
            "Create the real Printify product (for visual review — design fit, mockups) but never "
            "call Printify's publish endpoint, so nothing syncs to Etsy. Safe for repeated same-day "
            "testing runs. Different from --dry-run, which skips Printify entirely."
        ),
    ),
    lane: Optional[str] = typer.Option(None, "--lane", help="Force this lane instead of the rotation."),
    max_lanes: Optional[int] = typer.Option(
        None,
        "--max-lanes",
        help=(
            "Cap how many lanes this single invocation publishes (the daily budget itself, "
            "normally 3, is unaffected — this only spreads it across separate calls). E.g. "
            "--max-lanes 1 for a scheduler that triggers 3 separate times a day instead of "
            "one run publishing all remaining slots back-to-back."
        ),
    ),
) -> None:
    """Run the daily pipeline: SEO -> Design Concept -> Ideogram -> QC -> Listing -> Publish, per lane."""
    mode_suffix = " (dry run)" if dry_run else " (Printify draft — not published to Etsy)" if printify_draft else ""
    console.print(Rule(f"Daily Pipeline Run{mode_suffix}"))
    orchestrator = build_default_orchestrator()

    start = datetime.now(timezone.utc)
    # The orchestrator processes lanes sequentially in-process and returns one
    # aggregate result — there's no per-lane callback to stream from, so a
    # spinner (not a per-lane progress bar) is the honest signal here.
    result = _run_with_spinner(
        "Running daily pipeline...",
        orchestrator.run_daily(dry_run=dry_run, printify_draft=printify_draft, lane=lane, max_lanes=max_lanes),
    )
    elapsed = (datetime.now(timezone.utc) - start).total_seconds()

    if result.lanes:
        table = Table(title="Lane Results")
        table.add_column("Lane")
        table.add_column("Status")
        table.add_column("Detail")
        for outcome in result.lanes:
            table.add_row(outcome.lane, _styled_status(outcome.status), outcome.detail or "-")
        console.print(table)
    if result.message:
        console.print(f"[yellow]{result.message}[/yellow]")

    published = sum(1 for o in result.lanes if o.status in ("published", "printify_draft", "dry_run_approved"))
    rejected = sum(1 for o in result.lanes if o.status == "rejected_qc")
    skipped = sum(1 for o in result.lanes if o.status == "skipped_error")
    tokens = Agent.session_tokens
    console.print(
        f"\n[bold]Summary:[/bold] {published} published, {rejected} rejected (QC), "
        f"{skipped} skipped (error) · {elapsed:.1f}s · "
        f"Claude tokens in={tokens['input_tokens']} out={tokens['output_tokens']}"
    )
    if skipped:
        raise typer.Exit(code=1)


@app.command("weekly")
def weekly(
    dry_run: bool = typer.Option(False, "--dry-run", help="Compute the kill list without unpublishing."),
) -> None:
    """Run the weekly pipeline: Sales Analyst -> kill list -> SEO weekly -> Market Research."""
    console.print(Rule(f"Weekly Pipeline Run{' (dry run)' if dry_run else ''}"))
    orchestrator = build_default_orchestrator()

    start = datetime.now(timezone.utc)
    result = _run_with_spinner(
        "Sales Analyst -> Kill list -> SEO weekly -> Market Research...",
        orchestrator.run_weekly(dry_run=dry_run),
    )
    elapsed = (datetime.now(timezone.utc) - start).total_seconds()

    table = Table(title="Weekly Summary")
    table.add_column("Step")
    table.add_column("Result")
    table.add_row("Kill list applied", str(len(result.kill_list_applied)))
    table.add_row("Kill list failed", str(len(result.kill_list_failed)))
    table.add_row("Keyword bank lanes updated", str(result.keyword_bank_lanes_updated))
    table.add_row("Trend briefs generated", str(result.trend_briefs_generated))
    console.print(table)

    tokens = Agent.session_tokens
    console.print(
        f"\n[bold]Done in {elapsed:.1f}s[/bold] · "
        f"Claude tokens in={tokens['input_tokens']} out={tokens['output_tokens']}"
    )
    if result.kill_list_failed:
        raise typer.Exit(code=1)


# --- seo weekly / seo query ---------------------------------------------------


@seo_app.command("weekly")
def seo_weekly(ctx: typer.Context) -> None:
    """Run only the SEO Agent's weekly keyword-bank refresh (subset of `weekly`). Useful for bootstrap."""
    from src.models.seo import WeeklySeoInput

    state = _state(ctx)
    console.print(Rule("SEO Weekly Refresh"))
    model_config = load_model_config(state.config_dir / "model_config.yaml")
    sport_lanes = load_sport_lanes(state.config_dir / "sport_lanes.yaml")
    bank_path = state.config_dir / "keyword_bank.yaml"

    claude_client = ClaudeClient(retry_config=model_config.retry)
    etsy_client = EtsyClient()
    seo_agent = SeoAgent(
        claude_client, model_config.agents["seo"], etsy_client, sport_lanes=sport_lanes, keyword_bank_path=bank_path
    )
    now = datetime.now(timezone.utc)
    output = _run_with_spinner(
        "Refreshing keyword bank (this can take ~15 minutes)...",
        seo_agent.execute(
            WeeklySeoInput(
                lanes=sport_lanes.rotation_order,
                previous_bank=_load_keyword_bank(bank_path),
                current_season=_season_for_month(now.month),
                upcoming_holidays=[],
            )
        ),
    )
    console.print(f"[green]Keyword bank updated for {len(output.updated_bank.root)} lane(s).[/green]")


@seo_app.command("query")
def seo_query(keyword: str) -> None:
    """Ad-hoc lookup: Etsy autocomplete + listings search for one keyword. No Claude calls, no bank writes."""
    console.print(Rule(f"Etsy Query: {keyword!r}"))
    client = EtsyClient()

    async def _fetch():
        return await client.autocomplete(keyword), await client.search_listings(keyword, limit=10)

    autocomplete, listings = _run_with_spinner("Querying Etsy...", _fetch())

    console.print(f"[bold]Autocomplete suggestions[/bold] (source: {autocomplete.source})")
    if autocomplete.suggestions:
        for i, suggestion in enumerate(autocomplete.suggestions, start=1):
            console.print(f"  {i}. {suggestion}")
    else:
        console.print("  (none)")

    count = listings.count if listings.count is not None else "unknown"
    console.print(f"\n[bold]Listings[/bold] — count: {count} (source: {listings.source})")
    table = Table()
    table.add_column("Title")
    table.add_column("Tags")
    table.add_column("Price")
    table.add_column("Favorers")
    for listing in listings.results[:10]:
        price = f"{listing.price_amount:.2f} {listing.price_currency}" if listing.price_amount else "-"
        table.add_row(listing.title[:60], ", ".join(listing.tags[:5]), price, str(listing.num_favorers or "-"))
    console.print(table)


# --- market-research / design (ad-hoc) ----------------------------------------


@app.command("market-research")
def market_research(ctx: typer.Context, lane: str) -> None:
    """Ad-hoc Market Research Agent run for one lane against the current keyword bank. Does not persist."""
    state = _state(ctx)
    console.print(Rule(f"Market Research: {lane}"))
    sport_lanes = load_sport_lanes(state.config_dir / "sport_lanes.yaml")
    if lane not in sport_lanes.lanes:
        console.print(f"[bold red]Unknown lane {lane!r}.[/bold red] Known lanes: {', '.join(sport_lanes.lanes)}")
        raise typer.Exit(code=1)

    bank = _load_keyword_bank(state.config_dir / "keyword_bank.yaml")
    if bank is None or bank.lane(lane) is None:
        console.print(f"[bold red]No keyword bank data for lane {lane!r}[/bold red] — run `pipeline seo weekly` first.")
        raise typer.Exit(code=1)

    model_config = load_model_config(state.config_dir / "model_config.yaml")
    claude_client = ClaudeClient(retry_config=model_config.retry)
    # trend_briefs_dir points at a throwaway directory so this ad-hoc run
    # never overwrites the real logs/trend_briefs/ snapshot (MarketResearchAgent
    # always persists as a side effect of run() — see src/agents/market_research.py).
    with tempfile.TemporaryDirectory() as tmp:
        agent = MarketResearchAgent(claude_client, model_config.agents["market_research"], trend_briefs_dir=Path(tmp))
        output = _run_with_spinner(
            "Researching trends...",
            agent.execute(MarketResearchInput(lanes=[lane], previous_trend_briefs=[], keyword_bank=bank)),
        )

    brief = output.briefs[0]
    table = Table(title=f"Trend Brief: {lane}")
    table.add_column("Field")
    table.add_column("Value")
    table.add_row("Top selling themes", "\n".join(brief.top_selling_themes) or "-")
    table.add_row("Emerging phrases", "\n".join(brief.emerging_phrases) or "-")
    table.add_row("Saturation signals", "\n".join(brief.saturation_signals) or "-")
    table.add_row("Opportunity gaps", "\n".join(brief.opportunity_gaps) or "-")
    console.print(table)


@app.command("design")
def design(
    ctx: typer.Context,
    lane: str,
    keyword: Optional[str] = typer.Option(None, "--keyword", help="Use this keyword instead of running the SEO agent."),
) -> None:
    """Ad-hoc design exploration: SEO (or --keyword) -> Design Concept -> Ideogram (6 candidates) ->
    rembg (preview only). Skips QC/Listing/Publish."""
    state = _state(ctx)
    console.print(Rule(f"Design Exploration: {lane}"))
    model_config = load_model_config(state.config_dir / "model_config.yaml")
    shop_brand = load_shop_brand(state.config_dir / "shop_brand.yaml")
    sport_lanes = load_sport_lanes(state.config_dir / "sport_lanes.yaml")
    lane_config = sport_lanes.lanes.get(lane)
    if lane_config is None:
        console.print(f"[bold red]Unknown lane {lane!r}.[/bold red] Known lanes: {', '.join(sport_lanes.lanes)}")
        raise typer.Exit(code=1)

    claude_client = ClaudeClient(retry_config=model_config.retry)

    async def _run():
        if keyword is None:
            etsy_client = EtsyClient()
            seo_agent = SeoAgent(
                claude_client,
                model_config.agents["seo"],
                etsy_client,
                sport_lanes=sport_lanes,
                keyword_bank_path=state.config_dir / "keyword_bank.yaml",
            )
            stub_brief = DesignBrief(lane=lane, palette=lane_config.palette)
            allocation = await seo_agent.run_per_listing(PerListingSeoInput(design_brief=stub_brief, lane=lane))
            resolved_keyword = allocation.primary
        else:
            resolved_keyword = keyword

        design_agent = DesignConceptAgent(claude_client, model_config.agents["design_concept"])
        concept = await design_agent.execute(
            DesignConceptInput(
                lane=lane,
                palette=lane_config.palette,
                brand_config=shop_brand.model_dump(mode="json"),
                trend_brief=_latest_trend_brief(lane),
                target_keyword=resolved_keyword,
                published_history=_published_concept_names(lane),
            )
        )

        ideogram_client = IdeogramClient(api_key=os.environ["IDEOGRAM_API_KEY"])
        run_id = f"{lane}_{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}"
        rendered = await ideogram_client.generate(
            concept.ideogram_prompt_string, negative_prompt=concept.negative_prompt, num_images=6, run_id=run_id
        )

        # Ideogram renders the badge's top/bottom text directly (see
        # design_concept.py's INTEGRATED_TEXT_CLAUSE_TEMPLATE) — rembg is the
        # only step needed to preview what QC will actually see.
        rembg_paths: list[Path] = []
        for image in rendered.images:
            if image.local_path is None:
                continue
            strip_background(image.local_path)
            rembg_paths.append(image.local_path)
        return concept, rendered, rembg_paths

    concept, rendered, rembg_paths = _run_with_spinner("Generating design concept + candidates...", _run())

    console.print(f"[bold]Concept:[/bold] {concept.concept_name}  [dim](keyword: {concept.seo_anchor_keyword})[/dim]")
    console.print(f"[bold]Top text:[/bold] {concept.top_text_content}   [bold]Bottom text:[/bold] {concept.bottom_text_content}")
    console.print(f"[bold]Run ID:[/bold] {rendered.run_id}   [bold]Cost:[/bold] ${rendered.cost_usd:.2f}")
    for rembg_path in rembg_paths:
        console.print(f"  candidate -> {rembg_path}")


# --- qc ------------------------------------------------------------------------


@app.command("qc")
def qc(candidate_path: Path) -> None:
    """Evaluate a single candidate image with the QC Judge Agent (debug tool — no real design-brief context)."""
    console.print(Rule(f"QC Check: {candidate_path}"))
    if not candidate_path.exists():
        console.print(f"[bold red]No such file: {candidate_path}[/bold red]")
        raise typer.Exit(code=1)

    model_config = load_model_config()
    claude_client = ClaudeClient(retry_config=model_config.retry)
    agent = QcJudgeAgent(claude_client, model_config.agents["qc_judge"])

    # No originating IdeogramPrompt exists for a standalone image, so this
    # placeholder stands in — it only affects the "does the text/palette match
    # the brief" checks, which are inherently unverifiable without one.
    placeholder_prompt = IdeogramPrompt(
        concept_name="ad-hoc QC check",
        seo_anchor_keyword="(none)",
        visual_description="(no original design brief available — standalone QC check)",
        top_text_content="",
        bottom_text_content="",
        palette_hex_codes=[],
        personalization_zone=PersonalizationZone(),
        ideogram_prompt_string="",
        negative_prompt="",
        lane="unknown",
        palette="woodsy",
    )
    verdict = _run_with_spinner(
        "Evaluating candidate...",
        agent.execute(
            QcInput(
                candidate_image_path=str(candidate_path),
                original_prompt=placeholder_prompt,
                hard_fail_checklist=DEFAULT_HARD_FAIL_RULES,
                scoring_rubric=ScoringRubric(),
                expected_top_text="",
                expected_bottom_text="",
            )
        ),
    )

    table = Table(title="Hard-Fail Checklist")
    table.add_column("Rule")
    table.add_column("Passed")
    for name, passed in verdict.hard_fail_results.items():
        table.add_row(name, "[green]YES[/green]" if passed else "[red]NO[/red]")
    console.print(table)

    console.print(f"\n[bold]Overall pass:[/bold] {'[green]YES[/green]' if verdict.overall_pass else '[red]NO[/red]'}")
    if verdict.quality_score is not None:
        console.print(f"[bold]Quality score:[/bold] {verdict.quality_score}/100")
    console.print(f"[bold]Rationale:[/bold] {verdict.rationale}")


# --- setup -----------------------------------------------------------------


def _check_anthropic() -> tuple[str, bool, str]:
    label = "Anthropic API"
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return label, False, "ANTHROPIC_API_KEY not set"
    try:
        client = ClaudeClient()
        asyncio.run(client.call_text(system="Reply with one word.", user="ping", model=PING_MODEL, max_tokens=1))
        return label, True, "reachable"
    except Exception as exc:
        return label, False, str(exc)[:200]


def _check_ideogram() -> tuple[str, bool, str]:
    label = "Ideogram API"
    api_key = os.environ.get("IDEOGRAM_API_KEY")
    if not api_key:
        return label, False, "IDEOGRAM_API_KEY not set"
    try:
        async def _ping():
            async with httpx.AsyncClient(timeout=10.0) as client:
                return await client.get("https://api.ideogram.ai/generate", headers={"Api-Key": api_key})

        resp = asyncio.run(_ping())
        if resp.status_code >= 500:
            return label, False, f"HTTP {resp.status_code}"
        return label, True, f"reachable (HTTP {resp.status_code})"
    except Exception as exc:
        return label, False, str(exc)[:200]


def _check_printify() -> tuple[str, bool, str]:
    label = "Printify API"
    required = ["PRINTIFY_API_KEY", "PRINTIFY_SHOP_ID", "PRINTIFY_BLUEPRINT_ID", "PRINTIFY_PROVIDER_ID"]
    missing = [k for k in required if not os.environ.get(k)]
    if missing:
        return label, False, f"missing env: {', '.join(missing)}"
    try:
        client = PrintifyClient(
            api_key=os.environ["PRINTIFY_API_KEY"],
            shop_id=os.environ["PRINTIFY_SHOP_ID"],
            blueprint_id=int(os.environ["PRINTIFY_BLUEPRINT_ID"]),
            provider_id=int(os.environ["PRINTIFY_PROVIDER_ID"]),
        )
        variants = asyncio.run(client.get_variants())
        return label, True, f"{len(variants)} variant(s) found"
    except Exception as exc:
        return label, False, str(exc)[:200]


def _check_etsy() -> tuple[str, bool, str]:
    label = "Etsy Open API v3"
    if not os.environ.get("ETSY_API_KEY") or not os.environ.get("ETSY_SHARED_SECRET"):
        return label, False, "ETSY_API_KEY / ETSY_SHARED_SECRET not set"
    try:
        client = EtsyClient()
        result = asyncio.run(client.search_listings("mug", limit=1))
        if result.source == "unavailable":
            return label, False, "no live or cached response available"
        return label, True, f"count={result.count} (source={result.source})"
    except Exception as exc:
        return label, False, str(exc)[:200]


def _check_tesseract() -> tuple[str, bool, str]:
    """Not gating — see `setup()`. The contrast check
    (`src/pipeline/contrast_check.py`) fails open and skips itself gracefully
    when the binary is missing (QC Judge's vision-based contrast rule remains
    the fallback catch), so this is a warning, never a setup failure."""
    label = "Tesseract OCR binary"
    if tesseract_available():
        return label, True, "found on PATH"
    return (
        label,
        False,
        "not found — run `brew install tesseract` (contrast check is skipped until then)",
    )


@app.command("setup")
def setup(ctx: typer.Context) -> None:
    """Bootstrap: create output/logs/state directories, validate configs, check .env keys, and ping every API."""
    state = _state(ctx)
    console.print(Rule("Pipeline Setup"))
    checks: list[tuple[str, bool, str]] = []

    for d in REQUIRED_DIRS:
        d.mkdir(parents=True, exist_ok=True)
    checks.append(("Directories", True, f"{len(REQUIRED_DIRS)} directories ready"))

    for filename, loader in (
        ("shop_brand.yaml", load_shop_brand),
        ("sport_lanes.yaml", load_sport_lanes),
        ("model_config.yaml", load_model_config),
        ("fixed_name_variants.yaml", load_fixed_name_variants),
    ):
        path = state.config_dir / filename
        try:
            loader(path)
            checks.append((f"Config: {filename}", True, "valid"))
        except Exception as exc:
            checks.append((f"Config: {filename}", False, str(exc)[:200]))

    missing_keys = [k for k in REQUIRED_ENV_KEYS if not os.environ.get(k)]
    if missing_keys:
        checks.append((".env required keys", False, f"missing: {', '.join(missing_keys)}"))
    else:
        checks.append((".env required keys", True, f"all {len(REQUIRED_ENV_KEYS)} present"))

    checks.append(_check_anthropic())
    checks.append(_check_ideogram())
    checks.append(_check_printify())
    checks.append(_check_etsy())

    # Tesseract is a warning, not a gate — see _check_tesseract()'s docstring
    # — so it's kept out of the `all_ok`-gating `checks` loop below and
    # rendered with its own WARN (not FAIL) status when missing.
    tesseract_label, tesseract_ok, tesseract_detail = _check_tesseract()

    table = Table(title="Setup Checklist")
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Detail")
    all_ok = True
    for label, ok, detail in checks:
        all_ok = all_ok and ok
        table.add_row(label, "[green]OK[/green]" if ok else "[red]FAIL[/red]", detail)
    table.add_row(
        tesseract_label, "[green]OK[/green]" if tesseract_ok else "[yellow]WARN[/yellow]", tesseract_detail
    )
    console.print(table)

    if not all_ok:
        console.print("\n[bold red]Setup failed — see FAIL rows above.[/bold red]")
        raise typer.Exit(code=1)
    console.print("\n[bold green]Setup OK — ready to run the pipeline.[/bold green]")


# --- unpublish -----------------------------------------------------------------


@app.command("unpublish")
def unpublish(
    listing_id: str,
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Manually unpublish (hide) a Printify product — a direct kill, outside of Sales Analyst's kill list."""
    if not yes:
        typer.confirm(f"Unpublish Printify product {listing_id!r}? This cannot be undone.", abort=True)

    required = ["PRINTIFY_API_KEY", "PRINTIFY_SHOP_ID", "PRINTIFY_BLUEPRINT_ID", "PRINTIFY_PROVIDER_ID"]
    missing = [k for k in required if not os.environ.get(k)]
    if missing:
        console.print(f"[bold red]Missing required env var(s): {', '.join(missing)}[/bold red]")
        raise typer.Exit(code=1)

    client = PrintifyClient(
        api_key=os.environ["PRINTIFY_API_KEY"],
        shop_id=os.environ["PRINTIFY_SHOP_ID"],
        blueprint_id=int(os.environ["PRINTIFY_BLUEPRINT_ID"]),
        provider_id=int(os.environ["PRINTIFY_PROVIDER_ID"]),
    )
    _run_async(client.update_product(listing_id, UNPUBLISH_PAYLOAD))
    console.print(f"[green]Unpublished {listing_id}.[/green]")


# --- status --------------------------------------------------------------------

_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _file_date(path: Path) -> Optional[datetime]:
    match = _DATE_RE.search(path.stem)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _count_lines_this_week(directory: Path, now: datetime) -> int:
    if not directory.exists():
        return 0
    target = now.isocalendar()[:2]
    total = 0
    for path in directory.glob("*.jsonl"):
        file_date = _file_date(path)
        if file_date is None or file_date.isocalendar()[:2] != target:
            continue
        with path.open(encoding="utf-8") as f:
            total += sum(1 for _ in f)
    return total


def _time_since_last_publish(published_dir: Path, now: datetime) -> str:
    if not published_dir.exists():
        return "never"
    latest: Optional[datetime] = None
    for path in published_dir.glob("*.json"):
        try:
            data = json.loads(path.read_text())
            ts = datetime.fromisoformat(data["published_at"])
        except (OSError, ValueError, KeyError):
            continue
        if latest is None or ts > latest:
            latest = ts
    if latest is None:
        return "never"
    return _format_timedelta(now - latest)


def _format_timedelta(delta: timedelta) -> str:
    total_seconds = max(int(delta.total_seconds()), 0)
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h ago"
    if hours:
        return f"{hours}h {minutes}m ago"
    return f"{minutes}m ago"


def _format_dt(dt: Optional[datetime]) -> str:
    return dt.isoformat() if dt else "never"


@app.command("status")
def status() -> None:
    """Show cadence state, recent run/error counts, and time since the last publish."""
    console.print(Rule("Pipeline Status"))
    cadence_path = Path("state/cadence_state.json")
    if cadence_path.exists():
        cadence = CadenceState.model_validate(json.loads(cadence_path.read_text()))
    else:
        cadence = CadenceState()

    limit = rotation.check_daily_limit(cadence).limit
    now = datetime.now(timezone.utc)

    cadence_table = Table(title="Cadence State")
    cadence_table.add_column("Field")
    cadence_table.add_column("Value")
    cadence_table.add_row("Published today", f"{cadence.published_today}/{limit}")
    cadence_table.add_row("Lanes published today", ", ".join(cadence.lanes_published_today) or "-")
    cadence_table.add_row("Fallback mode", "[red]ON[/red]" if cadence.fallback_mode else "[green]off[/green]")
    if cadence.fallback_reason:
        cadence_table.add_row("Fallback reason", cadence.fallback_reason)
    cadence_table.add_row("Rotation cursor", str(cadence.lane_rotation_cursor))
    cadence_table.add_row("Last daily run", _format_dt(cadence.last_daily_run))
    cadence_table.add_row("Last weekly run", _format_dt(cadence.last_weekly_run))
    console.print(cadence_table)

    health_table = Table(title="Health")
    health_table.add_column("Metric")
    health_table.add_column("Value")
    health_table.add_row("Run events logged this week", str(_count_lines_this_week(Path("logs/runs"), now)))
    health_table.add_row("Errors logged this week", str(_count_lines_this_week(Path("logs/errors"), now)))
    health_table.add_row("Time since last publish", _time_since_last_publish(Path("output/published"), now))
    console.print(health_table)


if __name__ == "__main__":
    app()
