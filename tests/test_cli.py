from unittest.mock import AsyncMock, MagicMock

from typer.testing import CliRunner

from src.cli import REQUIRED_ENV_KEYS, app
from src.models.design import QcVerdict
from src.models.run import CadenceState
from src.pipeline.orchestrator import DailyRunResult, LaneOutcome, WeeklyRunResult

runner = CliRunner()


def _mock_all_checks(monkeypatch) -> None:
    for name in ("_check_anthropic", "_check_ideogram", "_check_printify", "_check_etsy"):
        monkeypatch.setattr(f"src.cli.{name}", lambda label=name: (label, True, "ok"))


def _mock_config_loaders(monkeypatch) -> None:
    for name in ("load_shop_brand", "load_sport_lanes", "load_model_config", "load_fixed_name_variants"):
        monkeypatch.setattr(f"src.cli.{name}", lambda path: object())


# --- daily / weekly ------------------------------------------------------------


def test_daily_dry_run_invokes_orchestrator(monkeypatch):
    mock_orchestrator = MagicMock()
    mock_orchestrator.run_daily = AsyncMock(
        return_value=DailyRunResult(status="completed", dry_run=True, lanes=[])
    )
    monkeypatch.setattr("src.cli.build_default_orchestrator", lambda: mock_orchestrator)

    result = runner.invoke(app, ["daily", "--dry-run"])

    assert result.exit_code == 0, result.output
    mock_orchestrator.run_daily.assert_awaited_once_with(
        dry_run=True, printify_draft=False, lane=None, max_lanes=None
    )


def test_daily_max_lanes_invokes_orchestrator(monkeypatch):
    """2026-07-21: --max-lanes lets a scheduler spread the day's publishes
    across several separate calls instead of one run doing all of them."""
    mock_orchestrator = MagicMock()
    mock_orchestrator.run_daily = AsyncMock(
        return_value=DailyRunResult(
            status="completed",
            dry_run=False,
            lanes=[LaneOutcome(lane="pickleball", status="published", printify_product_id="123")],
        )
    )
    monkeypatch.setattr("src.cli.build_default_orchestrator", lambda: mock_orchestrator)

    result = runner.invoke(app, ["daily", "--max-lanes", "1"])

    assert result.exit_code == 0, result.output
    mock_orchestrator.run_daily.assert_awaited_once_with(
        dry_run=False, printify_draft=False, lane=None, max_lanes=1
    )


def test_daily_lane_override_invokes_orchestrator(monkeypatch):
    mock_orchestrator = MagicMock()
    mock_orchestrator.run_daily = AsyncMock(
        return_value=DailyRunResult(
            status="completed",
            dry_run=False,
            lanes=[LaneOutcome(lane="pickleball", status="published", printify_product_id="123")],
        )
    )
    monkeypatch.setattr("src.cli.build_default_orchestrator", lambda: mock_orchestrator)

    result = runner.invoke(app, ["daily", "--lane", "pickleball"])

    assert result.exit_code == 0, result.output
    mock_orchestrator.run_daily.assert_awaited_once_with(
        dry_run=False, printify_draft=False, lane="pickleball", max_lanes=None
    )
    assert "pickleball" in result.output


def test_daily_printify_draft_invokes_orchestrator(monkeypatch):
    mock_orchestrator = MagicMock()
    mock_orchestrator.run_daily = AsyncMock(
        return_value=DailyRunResult(
            status="completed",
            dry_run=False,
            lanes=[LaneOutcome(lane="pickleball", status="printify_draft", printify_product_id="123")],
        )
    )
    monkeypatch.setattr("src.cli.build_default_orchestrator", lambda: mock_orchestrator)

    result = runner.invoke(app, ["daily", "--printify-draft", "--lane", "pickleball"])

    assert result.exit_code == 0, result.output
    mock_orchestrator.run_daily.assert_awaited_once_with(
        dry_run=False, printify_draft=True, lane="pickleball", max_lanes=None
    )
    assert "printify_draft" in result.output


def test_daily_reports_nonzero_exit_on_skipped_lane(monkeypatch):
    mock_orchestrator = MagicMock()
    mock_orchestrator.run_daily = AsyncMock(
        return_value=DailyRunResult(
            status="completed",
            dry_run=False,
            lanes=[LaneOutcome(lane="golf", status="skipped_error", detail="boom")],
        )
    )
    monkeypatch.setattr("src.cli.build_default_orchestrator", lambda: mock_orchestrator)

    result = runner.invoke(app, ["daily"])

    assert result.exit_code == 1


def test_weekly_dry_run_invokes_orchestrator(monkeypatch):
    mock_orchestrator = MagicMock()
    mock_orchestrator.run_weekly = AsyncMock(
        return_value=WeeklyRunResult(status="completed", dry_run=True, keyword_bank_lanes_updated=8)
    )
    monkeypatch.setattr("src.cli.build_default_orchestrator", lambda: mock_orchestrator)

    result = runner.invoke(app, ["weekly", "--dry-run"])

    assert result.exit_code == 0, result.output
    mock_orchestrator.run_weekly.assert_awaited_once_with(dry_run=True)
    assert "8" in result.output


# --- setup -----------------------------------------------------------------


def test_setup_valid_env_exits_zero(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for key in REQUIRED_ENV_KEYS:
        monkeypatch.setenv(key, "test-value")
    _mock_config_loaders(monkeypatch)
    _mock_all_checks(monkeypatch)

    result = runner.invoke(app, ["setup"])

    assert result.exit_code == 0, result.output
    assert (tmp_path / "output" / "candidates").is_dir()
    assert (tmp_path / "state").is_dir()


def test_setup_missing_env_key_exits_nonzero(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for key in REQUIRED_ENV_KEYS:
        monkeypatch.setenv(key, "test-value")
    monkeypatch.delenv("SHOP_NAME", raising=False)
    _mock_config_loaders(monkeypatch)
    _mock_all_checks(monkeypatch)

    result = runner.invoke(app, ["setup"])

    assert result.exit_code != 0
    assert "SHOP_NAME" in result.output


# --- status ------------------------------------------------------------------


def test_status_reads_cadence_state_fixture(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "state").mkdir()
    cadence = CadenceState(
        published_today=2,
        lane_rotation_cursor=5,
        fallback_mode=False,
        lanes_published_today=["pickleball", "golf"],
    )
    (tmp_path / "state" / "cadence_state.json").write_text(cadence.model_dump_json())

    result = runner.invoke(app, ["status"])

    assert result.exit_code == 0, result.output
    assert "2/3" in result.output
    assert "pickleball" in result.output
    assert "golf" in result.output


def test_status_with_no_cadence_state_uses_defaults(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["status"])

    assert result.exit_code == 0, result.output
    assert "0/3" in result.output


# --- unpublish -----------------------------------------------------------------


def test_unpublish_without_yes_prompts_for_confirmation(monkeypatch):
    result = runner.invoke(app, ["unpublish", "12345"], input="n\n")

    assert result.exit_code != 0
    assert "Unpublish" in result.output


def test_unpublish_with_yes_skips_prompt_and_calls_printify(monkeypatch):
    for key in ("PRINTIFY_API_KEY", "PRINTIFY_SHOP_ID", "PRINTIFY_BLUEPRINT_ID", "PRINTIFY_PROVIDER_ID"):
        monkeypatch.setenv(key, "1")

    mock_client = MagicMock()
    mock_client.update_product = AsyncMock(return_value=None)
    monkeypatch.setattr("src.cli.PrintifyClient", lambda **kwargs: mock_client)

    result = runner.invoke(app, ["unpublish", "12345", "--yes"])

    assert result.exit_code == 0, result.output
    mock_client.update_product.assert_awaited_once_with("12345", {"visible": False})


# --- qc ------------------------------------------------------------------------


def test_qc_with_mocked_agent_prints_verdict(monkeypatch, tmp_path):
    image_path = tmp_path / "candidate.png"
    image_path.write_bytes(b"fake-png-bytes")

    verdict = QcVerdict(
        candidate_id="candidate",
        hard_fail_results={"text_rendered_correctly": True, "no_ai_artifacts": True},
        overall_pass=True,
        quality_score=88,
        dimension_scores={"aesthetic_cohesion": 90},
        rationale="Clean vintage badge, text matches brief.",
    )
    mock_agent = MagicMock()
    mock_agent.execute = AsyncMock(return_value=verdict)
    monkeypatch.setattr("src.cli.QcJudgeAgent", lambda *args, **kwargs: mock_agent)
    monkeypatch.setattr("src.cli.ClaudeClient", lambda *args, **kwargs: MagicMock())

    result = runner.invoke(app, ["qc", str(image_path)])

    assert result.exit_code == 0, result.output
    mock_agent.execute.assert_awaited_once()
    assert "88" in result.output
    assert "Clean vintage badge" in result.output


def test_qc_missing_file_exits_nonzero():
    result = runner.invoke(app, ["qc", "/no/such/file.png"])

    assert result.exit_code == 1
    assert "No such file" in result.output


# --- seo query -----------------------------------------------------------------


def test_seo_query_hits_etsy_client_only(monkeypatch):
    from src.clients.etsy_client import AutocompleteResult, ListingsSearchResult

    mock_client = MagicMock()
    mock_client.autocomplete = AsyncMock(
        return_value=AutocompleteResult(
            query="pickleball mug", suggestions=["pickleball mug for dad"], fetched_at="2026-07-06T00:00:00+00:00", source="live"
        )
    )
    mock_client.search_listings = AsyncMock(
        return_value=ListingsSearchResult(
            query="pickleball mug", count=42, results=[], fetched_at="2026-07-06T00:00:00+00:00", source="live"
        )
    )
    monkeypatch.setattr("src.cli.EtsyClient", lambda: mock_client)

    result = runner.invoke(app, ["seo", "query", "pickleball mug"])

    assert result.exit_code == 0, result.output
    assert "pickleball mug for dad" in result.output
    assert "42" in result.output
