import itertools
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from PIL import Image

import src.pipeline.orchestrator as orchestrator_module
from src.clients.etsy_client import EtsyClientError
from src.clients.ideogram import GeneratedImage, IdeogramGenerationError, IdeogramResult
from src.clients.printify import PrintifyError
from src.models.analytics import SalesAnalystOutput, SeoFeedback
from src.models.config import (
    CompositionConfig,
    CompositionPersonalizationZone,
    DecorativeTypography,
    DistressTexture,
    LaneConfig,
    LaneDropdown,
    PaletteDef,
    PalettesConfig,
    PersonalizationZoneTypography,
    ShopBrand,
    SportLanesConfig,
    TypographyConfig,
    VisualConfig,
    VoiceConfig,
)
from src.models.config import (
    PersonalizationConfig as LanePersonalizationConfig,
)
from src.models.design import (
    IdeogramPrompt,
    PersonalizationZone,
    QcVerdict,
    ScoringRubric,
)
from src.models.listing import KeywordAllocation, ListingContent, PersonalizationSettings
from src.models.mockup import MockupTemplate
from src.models.printify import (
    CreatedProduct,
    MugVariant,
    ProductImage,
    UploadedImage,
    VariantPlaceholder,
)
from src.models.seo import (
    KeywordBank,
    KeywordBankLane,
    MarketResearchOutput,
    TrendBrief,
    WeeklySeoOutput,
)
from src.pipeline.orchestrator import PipelineOrchestrator

AI_DISCLOSURE = "Designs created with AI-assisted illustration tools, curated and quality-checked by the shop owner."

RULE_NAMES = [
    "text_rendered_correctly",
    "text_contrast_adequate",
    "text_does_not_overlap_illustration_badly",
    "composition_centered_and_safe",
    "no_ai_artifacts",
    "palette_compliance",
    "no_blank_placeholder_areas",
    "style_compliance",
    "content_safety",
]
DIMENSION_NAMES = list(ScoringRubric().dimensions.keys())


# --- shop_brand / sport_lanes fixtures ----------------------------------------


def _shop_brand() -> ShopBrand:
    return ShopBrand(
        shop_name="Weekend Warrior Co.",
        positioning="Vintage-badge mugs for outdoor hobbyists.",
        voice=VoiceConfig(
            tone="prideful identity-marker",
            emotional_register="this is who I am",
            banned_registers=["sarcastic"],
            approved_phrasings=["Certified ___"],
        ),
        visual=VisualConfig(
            style="vintage_badge",
            badge_variants=["circular_outdoor_emblem"],
            distress_texture=DistressTexture(enabled=True, opacity=0.15, type="halftone"),
            banned_styles=["photorealistic"],
        ),
        palettes=PalettesConfig(
            woodsy=PaletteDef(used_for=["pickleball", "golf"], forest_green="#2C5F3F", cream="#F4EBD4"),
            nautical=PaletteDef(used_for=["boating"], navy="#1D3557", weathered_white="#F1E7D0"),
        ),
        bridge_colors=["cream", "rust"],
        banned_colors=["neon"],
        typography=TypographyConfig(
            decorative=DecorativeTypography(role="curved arcs", style_families=["slab_serif"]),
            personalization_zone=PersonalizationZoneTypography(
                role="flat banner", style_family="condensed_sans", max_chars=20, single_line=True
            ),
        ),
        composition=CompositionConfig(
            badge_area_pct_of_mug_print_area=0.70,
            safe_margin_pct=0.15,
            personalization_zone=CompositionPersonalizationZone(
                width_pct_of_badge=0.65, position="bottom_third", shape="horizontal_rectangle"
            ),
        ),
        etsy_ai_disclosure_line=AI_DISCLOSURE,
    )


def _sport_lanes() -> SportLanesConfig:
    return SportLanesConfig(
        lanes={
            "pickleball": LaneConfig(
                palette="woodsy",
                personalization=LanePersonalizationConfig(
                    fixed_variants=True, buyer_overlay=True, dropdowns=[]
                ),
                season_peak=["spring", "summer"],
                seed_search_terms=["pickleball mug"],
            ),
            "boating": LaneConfig(
                palette="nautical",
                personalization=LanePersonalizationConfig(
                    fixed_variants=False,
                    buyer_overlay=True,
                    dropdowns=[
                        LaneDropdown(
                            name="boat_type", required=True, options=["Bass Boat", "Pontoon"]
                        )
                    ],
                ),
                season_peak=["spring", "summer", "fall"],
                seed_search_terms=["boat mug"],
            ),
            "golf": LaneConfig(
                palette="woodsy",
                personalization=LanePersonalizationConfig(
                    fixed_variants=True,
                    buyer_overlay=True,
                    dropdowns=[LaneDropdown(name="home_course", required=False, options=None)],
                ),
                season_peak=["spring", "summer"],
                seed_search_terms=["golf mug"],
            ),
        },
        rotation_order=["pickleball", "boating", "golf"],
    )


@pytest.fixture
def shop_brand() -> ShopBrand:
    return _shop_brand()


@pytest.fixture
def sport_lanes() -> SportLanesConfig:
    return _sport_lanes()


def _now() -> datetime:
    return datetime(2026, 7, 6, 9, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _contrast_check_clean_by_default(monkeypatch):
    """Every orchestrator test exercises the real rembg/Pillow pipeline (see
    `_write_colored_png`'s docstring) but NOT real tesseract OCR — invoking
    the actual binary would make the whole suite slower and, worse, couple
    every test's behavior to whether tesseract happens to be installed on
    whatever machine runs them. Default here: the contrast check always
    passes with no regions — the existing pipeline tests behave as if it's a
    no-op pass-through. Dedicated tests below override this per-test to
    exercise the contrast-rejected / per-candidate-error paths."""
    monkeypatch.setattr(orchestrator_module, "analyze_text_contrast", lambda path: (True, []))


# --- agent/client mock builders ------------------------------------------------


def _keyword_allocation(lane: str) -> KeywordAllocation:
    return KeywordAllocation(
        primary=f"{lane} mug for dad",
        secondary=[f"{lane} dad gift", f"{lane} club mug"],
        long_tails=[f"{lane} mug grandpa", f"{lane} gift him", f"personalized {lane} mug", f"{lane} retirement gift", f"{lane} mom gift"],
        rationale="test rationale",
    )


def _make_seo_agent() -> MagicMock:
    agent = MagicMock()

    async def _run_per_listing(input_data):
        return _keyword_allocation(input_data.lane)

    agent.run_per_listing = AsyncMock(side_effect=_run_per_listing)
    agent.execute = AsyncMock()
    return agent


def _ideogram_prompt(lane: str, *, degraded: bool = False) -> IdeogramPrompt:
    return IdeogramPrompt(
        concept_name=f"{lane.title()} Badge",
        seo_anchor_keyword=f"{lane} mug for dad",
        visual_description="Circular vintage badge illustration, no text.",
        top_text_content="EST. 2026",
        bottom_text_content="TRUE FAN",
        palette_hex_codes=["#2C5F3F", "#F4EBD4"],
        personalization_zone=PersonalizationZone(),
        ideogram_prompt_string=f"Vintage badge illustration for {lane}...",
        negative_prompt="no photorealism, no warped hands",
        lane=lane,
        palette="woodsy",
        degraded=degraded,
    )


def _make_design_concept_agent(degraded_lanes: frozenset = frozenset()) -> MagicMock:
    agent = MagicMock()

    async def _execute(input_data):
        return _ideogram_prompt(input_data.lane, degraded=input_data.lane in degraded_lanes)

    agent.execute = AsyncMock(side_effect=_execute)
    return agent


def _passing_verdict(candidate_id: str, score: int = 90) -> QcVerdict:
    return QcVerdict(
        candidate_id=candidate_id,
        hard_fail_results=dict.fromkeys(RULE_NAMES, True),
        overall_pass=True,
        quality_score=score,
        dimension_scores=dict.fromkeys(DIMENSION_NAMES, score),
        rationale="looks great",
    )


def _failing_verdict(candidate_id: str) -> QcVerdict:
    return QcVerdict(
        candidate_id=candidate_id,
        hard_fail_results=dict.fromkeys(RULE_NAMES, False),
        overall_pass=False,
        quality_score=None,
        dimension_scores={},
        rationale="rejected in test",
    )


def _make_qc_judge_agent(reject_lanes: frozenset = frozenset()) -> MagicMock:
    agent = MagicMock()
    counters: dict[str, int] = {}

    async def _execute(input_data):
        lane = input_data.original_prompt.lane
        idx = counters.get(lane, 0)
        counters[lane] = idx + 1
        candidate_id = f"{lane}_{idx}"
        if lane in reject_lanes:
            return _failing_verdict(candidate_id)
        return _passing_verdict(candidate_id)

    agent.execute = AsyncMock(side_effect=_execute)
    return agent


def _make_qc_judge_agent_fail_first_batch_then_pass(fail_lanes: frozenset) -> MagicMock:
    """Stability sprint 2: models a lane whose first 6 candidates (the
    initial attempt) all fail QC but whose next 6 (the orchestrator's one
    retry) pass — the "bad-luck Ideogram batch" scenario the retry exists
    for."""
    agent = MagicMock()
    counters: dict[str, int] = {}

    async def _execute(input_data):
        lane = input_data.original_prompt.lane
        idx = counters.get(lane, 0)
        counters[lane] = idx + 1
        candidate_id = f"{lane}_{idx}"
        if lane in fail_lanes and idx < 6:
            return _failing_verdict(candidate_id)
        return _passing_verdict(candidate_id)

    agent.execute = AsyncMock(side_effect=_execute)
    return agent


def _personalization_settings(track: str) -> Optional[PersonalizationSettings]:
    if track == "none":
        return None
    if track == "fixed":
        return PersonalizationSettings(track="fixed", fixed_variant_names=["Dad", "Mom"])
    if track == "dropdown_overlay":
        return PersonalizationSettings(
            track="dropdown_overlay",
            overlay_zone=PersonalizationZone(),
            dropdown_name="boat_type",
            dropdown_options=["Bass Boat", "Pontoon"],
        )
    return PersonalizationSettings(track="overlay", overlay_zone=PersonalizationZone())


def _listing_content(track: str) -> ListingContent:
    return ListingContent(
        title="Pickleball Mug For Dad | Custom Name | Pickleball Club | Gift For Dad",
        description=f"A great mug.\n\n{AI_DISCLOSURE}",
        tags=[
            "pickleball mug",
            "gift for dad",
            "pickleball gift",
            "dad gift mug",
            "custom name mug",
            "personalized mug",
            "gift for him",
            "vintage badge mug",
            "retro mug gift",
            "pickleball dad gift",
            "mug for dad",
            "great gift idea",
            "pickleball club mug",
        ],
        attributes={"occasion": "Father's Day", "recipient": "Dad"},
        recommended_price_usd=22.0,
        personalization_settings=_personalization_settings(track),
    )


def _make_listing_writer_agent() -> MagicMock:
    agent = MagicMock()

    async def _execute(input_data):
        return _listing_content(input_data.personalization_track)

    agent.execute = AsyncMock(side_effect=_execute)
    return agent


def _write_colored_png(path: Path, color: tuple = (200, 120, 60)) -> None:
    """A real (non-transparent) PNG on disk — `strip_background` (rembg) runs
    for real, unmocked, in every orchestrator test that reaches candidate
    generation, so it needs an actual image on disk to strip rather than a
    path string that resolves to nothing. rembg's ONNX session is cached at
    module scope (see src/pipeline/background_removal.py) so only the first
    call in the whole test run pays real model-load cost.

    1024x1024 (not a smaller placeholder) because `compose_final_badge()`
    also runs for real, unmocked, in these tests — its personalization zone
    is fixed pixel geometry against the same 1024x1024 canvas
    IdeogramClient.generate() always requests (ASPECT_1_1); a smaller canvas
    would place that zone outside the image entirely."""
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (1024, 1024), color).save(path)


def _make_ideogram_client(tmp_path: Path, fail_lanes: frozenset = frozenset()) -> MagicMock:
    client = MagicMock()

    async def _generate(prompt, negative_prompt="", num_images=6, run_id=None, **kwargs):
        # Stability-sprint-2 retry run_ids are "{lane}_{timestamp}_retry" —
        # strip that suffix before parsing the lane back out, same as a
        # first-attempt "{lane}_{timestamp}" run_id.
        base_run_id = run_id[: -len("_retry")] if run_id.endswith("_retry") else run_id
        lane = base_run_id.rsplit("_", 1)[0]
        if lane in fail_lanes:
            raise IdeogramGenerationError(f"prompt rejected in test for {lane}")
        images = []
        for i in range(num_images):
            local_path = tmp_path / "candidates" / run_id / f"candidate_{i}.png"
            _write_colored_png(local_path)
            images.append(GeneratedImage(url=f"https://example.com/{run_id}_{i}.png", local_path=local_path))
        return IdeogramResult(run_id=run_id, images=images, cost_usd=0.32)

    client.generate = AsyncMock(side_effect=_generate)
    return client


def _make_printify_client(fail_create: bool = False) -> MagicMock:
    client = MagicMock()
    client.blueprint_id = 68
    client.provider_id = 1
    client.upload_image = AsyncMock(
        side_effect=lambda path, file_name: UploadedImage(id=f"img-{file_name}", file_name=file_name)
    )
    client.get_variants = AsyncMock(
        return_value=[
            MugVariant(
                id=1,
                title="11oz White",
                options={},
                # Real blueprint 68 / provider 1 dimensions (live-verified via
                # GET /catalog/blueprints/68/print_providers/1/variants.json,
                # 2026-07-12) — a single wide dye-sublimation wrap
                # placeholder, not a small separate "emblem" print area.
                placeholders=[VariantPlaceholder(position="front", width=2700, height=1120)],
            )
        ]
    )
    counter = itertools.count(1)

    async def _create_product(spec):
        if fail_create:
            raise PrintifyError("HTTP 500 in test")
        return CreatedProduct(id=f"prod-{next(counter)}", title=spec.title, is_draft=spec.is_draft)

    client.create_product = AsyncMock(side_effect=_create_product)
    client.configure_personalization = AsyncMock(return_value=None)
    client.publish_product = AsyncMock(return_value=None)
    client.update_product = AsyncMock(return_value=None)
    client.wait_for_mockups = AsyncMock(
        return_value=[
            ProductImage(src="https://images.printify.com/mockup/1.jpg", position="front", is_default=True),
            ProductImage(src="https://images.printify.com/mockup/2.jpg", position="front"),
            ProductImage(src="https://images.printify.com/mockup/3.jpg", position="front"),
        ]
    )
    # Default: a successful sync — 2026-07-21, this is now a hard gate in
    # _publish_to_printify() (raises PrintifyError if it comes back None,
    # since that means the publish never actually reached Etsy), so most
    # tests need it to succeed by default. Tests that specifically exercise
    # the mockup-upload pipeline or the "never synced" failure path override
    # this explicitly (a distinct external.id per test where the exact value
    # matters isn't needed — only its presence is checked).
    client.wait_for_etsy_sync = AsyncMock(return_value={"id": "4537996790"})
    return client


def _make_etsy_client(shop_id: int = 66805487) -> MagicMock:
    client = MagicMock()
    # has_variations/is_personalizable default True — 2026-07-22,
    # _verify_personalization_landed() now hard-fails a real publish whose
    # track needed personalization but Etsy shows it didn't land, so most
    # tests need this to look "landed" by default. Tests specifically for
    # the failure path override these to False.
    client.get_listing = AsyncMock(
        return_value={"shop_id": shop_id, "has_variations": True, "is_personalizable": True}
    )
    client.upload_listing_image = AsyncMock(return_value={"listing_image_id": 1})
    client.set_listing_section = AsyncMock(return_value={"shop_section_id": 42})
    return client


def _mockup_template(label: str) -> MockupTemplate:
    return MockupTemplate(
        label=label,
        background_image=f"{label}.png",
        canvas_width=2000,
        canvas_height=1600,
        quad=[100.0, 100.0, 900.0, 900.0],
        warp_style="warpNone",
        theta_max=0.0,
    )


_TEST_MOCKUP_TEMPLATES = [_mockup_template("front"), _mockup_template("lifestyle")]


def _patch_composite_mockups(monkeypatch) -> list[dict]:
    """Replaces the real (PIL-based, already covered by
    tests/test_mockup_compositor.py) compositor with a fake that writes
    tiny real files — orchestrator tests exercise orchestration logic
    (which templates get selected, upload/error handling, rotation), not
    compositing internals. Returns the list of calls made, for assertions."""
    calls: list[dict] = []

    def _fake_composite_mockups(print_ready_path, templates, output_dir, assets_dir):
        calls.append(
            {"print_ready_path": print_ready_path, "templates": templates, "output_dir": output_dir}
        )
        output_dir.mkdir(parents=True, exist_ok=True)
        paths = []
        for template in templates:
            path = output_dir / f"{template.label}.png"
            path.write_bytes(b"fake-mockup-bytes")
            paths.append(path)
        return paths

    monkeypatch.setattr(orchestrator_module, "composite_mockups", _fake_composite_mockups)
    return calls


def _build_orchestrator(
    tmp_path: Path,
    *,
    sport_lanes: SportLanesConfig,
    shop_brand: ShopBrand,
    seo_agent=None,
    design_concept_agent=None,
    qc_judge_agent=None,
    listing_writer_agent=None,
    market_research_agent=None,
    sales_analyst_agent=None,
    ideogram_client=None,
    printify_client=None,
    etsy_client=None,
    mockup_templates=None,
    shop_sections=None,
) -> PipelineOrchestrator:
    return PipelineOrchestrator(
        seo_agent=seo_agent or _make_seo_agent(),
        design_concept_agent=design_concept_agent or _make_design_concept_agent(),
        qc_judge_agent=qc_judge_agent or _make_qc_judge_agent(),
        listing_writer_agent=listing_writer_agent or _make_listing_writer_agent(),
        market_research_agent=market_research_agent or MagicMock(),
        sales_analyst_agent=sales_analyst_agent or MagicMock(),
        ideogram_client=ideogram_client or _make_ideogram_client(tmp_path),
        printify_client=printify_client or _make_printify_client(),
        etsy_client=etsy_client,
        mockup_templates=mockup_templates,
        shop_sections=shop_sections,
        shop_brand=shop_brand,
        sport_lanes=sport_lanes,
        mockup_assets_dir=tmp_path / "assets" / "mockup_templates",
        mockup_output_dir=tmp_path / "output" / "mockups",
        cadence_state_path=tmp_path / "state" / "cadence_state.json",
        approved_dir=tmp_path / "output" / "approved",
        published_dir=tmp_path / "output" / "published",
        rejected_dir=tmp_path / "output" / "rejected",
        publish_queue_dir=tmp_path / "output" / "publish_queue",
        errors_dir=tmp_path / "logs" / "errors",
        trend_briefs_dir=tmp_path / "logs" / "trend_briefs",
        keyword_bank_path=tmp_path / "config" / "keyword_bank.yaml",
    )


def _read_cadence_state(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "state" / "cadence_state.json").read_text())


# --- daily: happy path ---------------------------------------------------------


async def test_happy_path_daily_publishes_all_three_lanes(tmp_path, sport_lanes, shop_brand):
    printify_client = _make_printify_client()
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, printify_client=printify_client
    )

    result = await orch.run_daily(now=_now())

    assert result.status == "completed"
    assert [o.lane for o in result.lanes] == ["pickleball", "boating", "golf"]
    assert all(o.status == "published" for o in result.lanes)
    assert all(o.printify_product_id for o in result.lanes)
    # 2026-07-22: create_product() must always be called with is_draft=True
    # (never auto-publishes internally) — the orchestrator calls
    # publish_product() explicitly, exactly once per lane, AFTER
    # configure_personalization() has had a chance to run (see
    # _publish_to_printify()'s comments for why the ordering matters).
    # wait_for_etsy_sync() is the real verification that a publish actually
    # reached Etsy, once per lane.
    assert printify_client.publish_product.await_count == 3
    assert printify_client.wait_for_etsy_sync.await_count == 3
    for call in printify_client.create_product.await_args_list:
        assert call.args[0].is_draft is True

    state = _read_cadence_state(tmp_path)
    assert state["published_today"] == 3
    assert state["lane_rotation_cursor"] == 0  # advanced 3 steps around a 3-lane rotation
    assert sorted(state["lanes_published_today"]) == ["boating", "golf", "pickleball"]

    published_files = list((tmp_path / "output" / "published").glob("*.json"))
    assert len(published_files) == 3
    assert printify_client.create_product.await_count == 3
    # pickleball and golf are both "fixed" track (name baked into the image,
    # nothing to configure); only boating (dropdown_overlay) needs a live
    # personalization zone configured.
    assert printify_client.configure_personalization.await_count == 1


async def test_max_lanes_caps_a_single_invocation(tmp_path, sport_lanes, shop_brand):
    """2026-07-21: `max_lanes` lets a scheduler spread the day's 3 publishes
    across several separate calls (e.g. 3 `--max-lanes 1` runs at different
    times) instead of one run publishing all remaining slots back-to-back."""
    printify_client = _make_printify_client()
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, printify_client=printify_client
    )

    result = await orch.run_daily(now=_now(), max_lanes=1)

    assert result.status == "completed"
    assert len(result.lanes) == 1
    assert result.lanes[0].lane == "pickleball"

    state = _read_cadence_state(tmp_path)
    assert state["published_today"] == 1
    assert state["lane_rotation_cursor"] == 1


async def test_max_lanes_one_across_three_separate_calls_publishes_three_different_lanes(
    tmp_path, sport_lanes, shop_brand
):
    """The rotation cursor and daily-publish counter persist to
    cadence_state.json between invocations, so 3 separate `max_lanes=1` calls
    (as a launchd scheduler firing 3 times a day would make) rotate through 3
    different lanes rather than repeating the same one."""
    printify_client = _make_printify_client()
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, printify_client=printify_client
    )

    results = [await orch.run_daily(now=_now(), max_lanes=1) for _ in range(3)]

    assert [r.lanes[0].lane for r in results] == ["pickleball", "boating", "golf"]
    assert all(r.lanes[0].status == "published" for r in results)

    state = _read_cadence_state(tmp_path)
    assert state["published_today"] == 3
    assert sorted(state["lanes_published_today"]) == ["boating", "golf", "pickleball"]

    # A 4th call the same day should find the daily budget exhausted.
    fourth = await orch.run_daily(now=_now(), max_lanes=1)
    assert fourth.status == "daily_limit_reached"


async def test_max_lanes_never_exceeds_the_remaining_daily_budget(tmp_path, sport_lanes, shop_brand):
    """`max_lanes` only caps a single invocation — it can't raise the actual
    daily limit above what `DEFAULT_DAILY_LIMIT` (3, here via the 3-lane
    `sport_lanes` fixture) still allows."""
    printify_client = _make_printify_client()
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, printify_client=printify_client
    )

    result = await orch.run_daily(now=_now(), max_lanes=5)

    assert len(result.lanes) == 3


async def test_printify_draft_never_calls_publish_product(tmp_path, sport_lanes, shop_brand):
    """Regression test for the 2026-07-14 live-listing incident: a
    printify_draft=True run must create the Printify product (for visual
    review — design fit, mockups) but must NEVER call publish_product(),
    since that's what actually syncs to Etsy. Previously, is_draft=True was
    hardcoded in _publish_to_printify() as the believed safety gate, but an
    unconditional publish_product() call a few lines later ignored it
    entirely — every "draft" run published live regardless."""
    printify_client = _make_printify_client()
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, printify_client=printify_client
    )

    result = await orch.run_daily(now=_now(), lane="pickleball", printify_draft=True)

    assert result.lanes[0].status == "printify_draft"
    assert result.lanes[0].printify_product_id
    printify_client.create_product.assert_awaited_once()
    printify_client.publish_product.assert_not_awaited()

    created_spec = printify_client.create_product.await_args.args[0]
    assert created_spec.is_draft is True


async def test_real_publish_calls_publish_product_exactly_once_after_create_product(
    tmp_path, sport_lanes, shop_brand
):
    """Regression test, now covering two incidents:

    2026-07-21: a real (non-draft) publish must not have the orchestrator
    call publish_product() *and* have create_product() auto-publish
    internally — that was a double-call, and Printify's second call failed
    with "Product is disabled for editing" (code 8252) since the product was
    already published, wrongly reporting a genuinely-live listing as
    skipped_error.

    2026-07-22: the fix for that turned out to have a second-order bug —
    create_product() was still passed is_draft=printify_draft, so for a real
    publish it auto-published *immediately on creation*, before
    configure_personalization() ever ran. A "dropdown_overlay" listing went
    live with neither its dropdown nor its buyer-name field configured
    because the personalization PUT landed on an already-published product.
    The real fix: create_product() is ALWAYS called with is_draft=True (so
    it never auto-publishes), and the orchestrator calls publish_product()
    itself exactly once, after personalization has been configured."""
    printify_client = _make_printify_client()
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, printify_client=printify_client
    )

    result = await orch.run_daily(now=_now(), lane="pickleball")

    assert result.lanes[0].status == "published"
    printify_client.publish_product.assert_awaited_once()

    created_spec = printify_client.create_product.await_args.args[0]
    assert created_spec.is_draft is True


async def test_real_publish_fails_lane_if_etsy_sync_never_completes(tmp_path, sport_lanes, shop_brand):
    """The orchestrator must independently verify a real publish actually
    reached Etsy (wait_for_etsy_sync()) before treating the lane as published
    — a publish_product() call that raises no exception is not, on its own,
    proof anything went live. If Etsy sync genuinely never completes, the
    lane must fail loudly (skipped_error, written to the publish queue for a
    retry) rather than silently reporting success."""
    printify_client = _make_printify_client()
    printify_client.wait_for_etsy_sync = AsyncMock(return_value=None)
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, printify_client=printify_client
    )

    result = await orch.run_daily(now=_now(), lane="pickleball")

    assert result.lanes[0].status == "skipped_error"
    assert "never showed a synced Etsy listing" in result.lanes[0].detail
    # publish_product() DID run (that's what triggers the sync attempt) —
    # it's the verification afterward that catches the failure.
    printify_client.publish_product.assert_awaited_once()

    state = _read_cadence_state(tmp_path)
    assert state["published_today"] == 0
    published_files = list((tmp_path / "output" / "published").glob("*.json"))
    assert published_files == []
    queue_files = list((tmp_path / "output" / "publish_queue").glob("*.json"))
    assert len(queue_files) == 1


async def test_real_publish_fails_lane_if_dropdown_personalization_never_landed(
    tmp_path, sport_lanes, shop_brand
):
    """Regression test for the 2026-07-22 live incident: a "dropdown_overlay"
    listing (boat_type dropdown + buyer name, priced at the $26 premium
    tier) went live on Etsy with NEITHER actually configured —
    configure_personalization()'s PUT silently failed to produce a
    personalizable/variation-bearing listing, and nothing caught it. Etsy's
    own listing data (has_variations=False) must now fail the lane rather
    than let a mispriced, non-functional listing publish quietly."""
    printify_client = _make_printify_client()
    etsy_client = _make_etsy_client()
    etsy_client.get_listing = AsyncMock(
        return_value={"shop_id": 66805487, "has_variations": False, "is_personalizable": False}
    )
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        printify_client=printify_client,
        etsy_client=etsy_client,
    )

    result = await orch.run_daily(now=_now(), lane="boating")

    assert result.lanes[0].status == "skipped_error"
    assert "personalization never actually landed" in result.lanes[0].detail
    printify_client.publish_product.assert_awaited_once()

    state = _read_cadence_state(tmp_path)
    assert state["published_today"] == 0
    published_files = list((tmp_path / "output" / "published").glob("*.json"))
    assert published_files == []


async def test_printify_draft_does_not_count_against_daily_lane_limit(tmp_path, sport_lanes, shop_brand):
    """A printify_draft run must not mark the lane as published for the
    day — otherwise a testing run would block a real same-day publish (or a
    second testing run), the exact friction that led to manually editing
    state/cadence_state.json mid-session as a workaround."""
    printify_client = _make_printify_client()
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, printify_client=printify_client
    )

    await orch.run_daily(now=_now(), lane="pickleball", printify_draft=True)
    state = _read_cadence_state(tmp_path)

    assert state["lanes_published_today"] == []
    assert state["published_today"] == 0

    second = await orch.run_daily(now=_now(), lane="pickleball", printify_draft=True)
    assert second.status != "lane_already_published_today"
    assert second.lanes[0].status == "printify_draft"


# --- mockup upload pipeline (2026-07-19) -----------------------------------------


async def test_upload_mockups_to_etsy_skipped_when_etsy_client_not_configured(tmp_path, sport_lanes, shop_brand):
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, mockup_templates=_TEST_MOCKUP_TEMPLATES
    )

    result = await orch._upload_mockups_to_etsy("prod-1", tmp_path / "print_ready.png")

    assert result == []


async def test_upload_mockups_to_etsy_skipped_when_no_templates_configured(tmp_path, sport_lanes, shop_brand):
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, etsy_client=_make_etsy_client(), mockup_templates=[]
    )

    result = await orch._upload_mockups_to_etsy("prod-1", tmp_path / "print_ready.png")

    assert result == []


async def test_upload_mockups_to_etsy_skipped_when_no_print_ready_path(tmp_path, sport_lanes, shop_brand):
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        etsy_client=_make_etsy_client(),
        mockup_templates=_TEST_MOCKUP_TEMPLATES,
    )

    result = await orch._upload_mockups_to_etsy("prod-1", None)

    assert result == []


async def test_upload_mockups_to_etsy_skipped_when_etsy_sync_never_completes(tmp_path, sport_lanes, shop_brand):
    printify_client = _make_printify_client()
    printify_client.wait_for_etsy_sync = AsyncMock(return_value=None)
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        printify_client=printify_client,
        etsy_client=_make_etsy_client(),
        mockup_templates=_TEST_MOCKUP_TEMPLATES,
    )

    result = await orch._upload_mockups_to_etsy("prod-1", tmp_path / "print_ready.png")

    assert result == []


async def test_upload_mockups_to_etsy_happy_path(tmp_path, sport_lanes, shop_brand, monkeypatch):
    """Full chain: resolve Etsy listing_id from Printify's external.id,
    resolve shop_id from Etsy's own get_listing(), composite mockups
    locally, upload each to the Etsy listing."""
    printify_client = _make_printify_client()
    printify_client.wait_for_etsy_sync = AsyncMock(
        return_value={"id": "4537996790", "handle": "https://www.etsy.com/listing/4537996790/x"}
    )
    etsy_client = _make_etsy_client(shop_id=66805487)
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        printify_client=printify_client,
        etsy_client=etsy_client,
        mockup_templates=_TEST_MOCKUP_TEMPLATES,
    )
    calls = _patch_composite_mockups(monkeypatch)
    print_ready_path = tmp_path / "print_ready.png"

    result = await orch._upload_mockups_to_etsy("prod-1", print_ready_path)

    assert [p.name for p in result] == ["front.png", "lifestyle.png"]
    etsy_client.get_listing.assert_awaited_once_with(4537996790)
    assert len(calls) == 1
    assert calls[0]["print_ready_path"] == print_ready_path
    assert [t.label for t in calls[0]["templates"]] == ["front", "lifestyle"]
    assert etsy_client.upload_listing_image.await_count == 2
    for call in etsy_client.upload_listing_image.await_args_list:
        assert call.kwargs["shop_id"] == 66805487
        assert call.kwargs["listing_id"] == 4537996790
        assert call.kwargs["image_bytes"] == b"fake-mockup-bytes"


async def test_upload_mockups_to_etsy_only_selects_five_templates(tmp_path, sport_lanes, shop_brand, monkeypatch):
    """Even with more templates configured, a single listing only gets 5 —
    see src/pipeline/rotation.py's select_mockup_templates()."""
    printify_client = _make_printify_client()
    printify_client.wait_for_etsy_sync = AsyncMock(return_value={"id": "4537996790"})
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        printify_client=printify_client,
        etsy_client=_make_etsy_client(),
        mockup_templates=[_mockup_template(f"mug_{i:02d}") for i in range(21)],
    )
    calls = _patch_composite_mockups(monkeypatch)

    await orch._upload_mockups_to_etsy("prod-1", tmp_path / "print_ready.png")

    assert len(calls[0]["templates"]) == 5


async def test_upload_mockups_to_etsy_degrades_on_partial_upload_failure(tmp_path, sport_lanes, shop_brand, monkeypatch):
    """One mockup failing to upload shouldn't lose the others — same
    fail-open contract as wait_for_mockups()."""
    printify_client = _make_printify_client()
    printify_client.wait_for_etsy_sync = AsyncMock(return_value={"id": "4537996790"})
    etsy_client = _make_etsy_client()
    etsy_client.upload_listing_image = AsyncMock(
        side_effect=[EtsyClientError("HTTP 500"), {"listing_image_id": 2}]
    )
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        printify_client=printify_client,
        etsy_client=etsy_client,
        mockup_templates=_TEST_MOCKUP_TEMPLATES,
    )
    _patch_composite_mockups(monkeypatch)

    result = await orch._upload_mockups_to_etsy("prod-1", tmp_path / "print_ready.png")

    assert [p.name for p in result] == ["lifestyle.png"]


async def test_upload_mockups_to_etsy_resolve_shop_id_failure_returns_empty(
    tmp_path, sport_lanes, shop_brand
):
    printify_client = _make_printify_client()
    printify_client.wait_for_etsy_sync = AsyncMock(return_value={"id": "4537996790"})
    etsy_client = _make_etsy_client()
    etsy_client.get_listing = AsyncMock(side_effect=EtsyClientError("HTTP 404"))
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        printify_client=printify_client,
        etsy_client=etsy_client,
        mockup_templates=_TEST_MOCKUP_TEMPLATES,
    )

    result = await orch._upload_mockups_to_etsy("prod-1", tmp_path / "print_ready.png")

    assert result == []


async def test_printify_draft_never_calls_upload_mockups_to_etsy(tmp_path, sport_lanes, shop_brand, monkeypatch):
    """The mockup-upload step must only run for a real publish — a
    printify_draft run has no Etsy listing to upload to."""
    printify_client = _make_printify_client()
    etsy_client = _make_etsy_client()
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        printify_client=printify_client,
        etsy_client=etsy_client,
        mockup_templates=_TEST_MOCKUP_TEMPLATES,
    )
    calls = _patch_composite_mockups(monkeypatch)

    result = await orch.run_daily(now=_now(), lane="pickleball", printify_draft=True)

    assert result.lanes[0].status == "printify_draft"
    printify_client.wait_for_etsy_sync.assert_not_awaited()
    assert calls == []
    etsy_client.upload_listing_image.assert_not_awaited()


async def test_real_publish_uploads_mockups_and_merges_paths_when_configured(
    tmp_path, sport_lanes, shop_brand, monkeypatch
):
    """End-to-end through run_daily: a real (non-draft) publish with the
    mockup pipeline configured resolves the Etsy listing, composites +
    uploads mockups, and the resulting local paths are merged onto the
    published record alongside Printify's own single mockup."""
    printify_client = _make_printify_client()
    printify_client.wait_for_etsy_sync = AsyncMock(return_value={"id": "4537996790"})
    etsy_client = _make_etsy_client()
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        printify_client=printify_client,
        etsy_client=etsy_client,
        mockup_templates=_TEST_MOCKUP_TEMPLATES,
    )
    _patch_composite_mockups(monkeypatch)

    result = await orch.run_daily(now=_now(), lane="pickleball")

    assert result.lanes[0].status == "published"
    etsy_client.upload_listing_image.assert_awaited()
    published_files = list((tmp_path / "output" / "published").glob("*.json"))
    assert len(published_files) == 1
    record = json.loads(published_files[0].read_text())
    assert any(url.endswith("front.png") for url in record["mockup_image_urls"])
    assert any(url.endswith("lifestyle.png") for url in record["mockup_image_urls"])


async def test_real_publish_assigns_shop_section_for_configured_lane(tmp_path, sport_lanes, shop_brand):
    """2026-07-28: shop sections were previously a one-off manual backfill —
    this is the actual wiring so future publishes assign themselves without
    another manual pass."""
    printify_client = _make_printify_client()
    printify_client.wait_for_etsy_sync = AsyncMock(return_value={"id": "4537996790"})
    etsy_client = _make_etsy_client(shop_id=66805487)
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        printify_client=printify_client,
        etsy_client=etsy_client,
        shop_sections={"pickleball": 59601445},
    )

    result = await orch.run_daily(now=_now(), lane="pickleball")

    assert result.lanes[0].status == "published"
    etsy_client.set_listing_section.assert_awaited_once_with(66805487, 4537996790, 59601445)


async def test_real_publish_skips_section_assignment_when_lane_not_configured(
    tmp_path, sport_lanes, shop_brand
):
    printify_client = _make_printify_client()
    printify_client.wait_for_etsy_sync = AsyncMock(return_value={"id": "4537996790"})
    etsy_client = _make_etsy_client()
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        printify_client=printify_client,
        etsy_client=etsy_client,
        shop_sections={"boating": 1},  # pickleball deliberately absent
    )

    result = await orch.run_daily(now=_now(), lane="pickleball")

    assert result.lanes[0].status == "published"
    etsy_client.set_listing_section.assert_not_awaited()


async def test_real_publish_degrades_gracefully_when_section_assignment_fails(
    tmp_path, sport_lanes, shop_brand
):
    """A failed section assignment must never fail a publish that already
    succeeded — same fail-open contract as the mockup-upload pipeline."""
    printify_client = _make_printify_client()
    printify_client.wait_for_etsy_sync = AsyncMock(return_value={"id": "4537996790"})
    etsy_client = _make_etsy_client()
    etsy_client.set_listing_section = AsyncMock(side_effect=EtsyClientError("HTTP 500 in test"))
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        printify_client=printify_client,
        etsy_client=etsy_client,
        shop_sections={"pickleball": 59601445},
    )

    result = await orch.run_daily(now=_now(), lane="pickleball")

    assert result.lanes[0].status == "published"


async def test_printify_draft_never_assigns_shop_section(tmp_path, sport_lanes, shop_brand):
    etsy_client = _make_etsy_client()
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        etsy_client=etsy_client,
        shop_sections={"pickleball": 59601445},
    )

    result = await orch.run_daily(now=_now(), lane="pickleball", printify_draft=True)

    assert result.lanes[0].status == "printify_draft"
    etsy_client.set_listing_section.assert_not_awaited()


async def test_mockup_template_rotation_advances_after_real_publish(tmp_path, sport_lanes, shop_brand, monkeypatch):
    """Two consecutive real publishes should composite different templates,
    not the same ones every time — the rotation cursor must actually
    persist to disk between publishes."""
    printify_client = _make_printify_client()
    printify_client.wait_for_etsy_sync = AsyncMock(return_value={"id": "4537996790"})
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        printify_client=printify_client,
        etsy_client=_make_etsy_client(),
        mockup_templates=[_mockup_template(f"mug_{i:02d}") for i in range(7)],
    )
    calls = _patch_composite_mockups(monkeypatch)

    await orch.run_daily(now=_now(), lane="pickleball")
    first_labels = [t.label for t in calls[0]["templates"]]

    state = _read_cadence_state(tmp_path)
    assert state["mockup_template_cursor"] == 5

    # A second lane's publish should pick up where the first left off.
    await orch.run_daily(now=_now(), lane="boating")
    second_labels = [t.label for t in calls[1]["templates"]]

    assert first_labels != second_labels
    assert first_labels == ["mug_00", "mug_01", "mug_02", "mug_03", "mug_04"]
    assert second_labels == ["mug_05", "mug_06", "mug_00", "mug_01", "mug_02"]


async def test_mockup_template_rotation_not_advanced_by_printify_draft(tmp_path, sport_lanes, shop_brand, monkeypatch):
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        etsy_client=_make_etsy_client(),
        mockup_templates=[_mockup_template(f"mug_{i:02d}") for i in range(7)],
    )
    _patch_composite_mockups(monkeypatch)

    await orch.run_daily(now=_now(), lane="pickleball", printify_draft=True)

    state = _read_cadence_state(tmp_path)
    assert state["mockup_template_cursor"] == 0


# --- daily: QC rejection --------------------------------------------------------


async def test_qc_rejects_all_candidates_for_one_lane_skips_but_cadence_advances(
    tmp_path, sport_lanes, shop_brand, monkeypatch
):
    """A lane that fails QC on both the initial attempt AND the stability-
    sprint-2 retry (still 0 for 4 candidates each time) ends up rejected_qc,
    same as before the retry existed — just with one extra attempt burned in
    between, tracked via qc_retry_count_today. Retries are disabled by
    default since 2026-08-03 (see MAX_QC_RETRIES_PER_LANE) — re-enabled here
    to test the mechanism itself, which is still fully correct code."""
    monkeypatch.setattr(orchestrator_module, "MAX_QC_RETRIES_PER_LANE", 1)
    qc_judge_agent = _make_qc_judge_agent(reject_lanes=frozenset({"boating"}))
    design_concept_agent = _make_design_concept_agent()
    listing_writer_agent = _make_listing_writer_agent()
    printify_client = _make_printify_client()
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        qc_judge_agent=qc_judge_agent,
        design_concept_agent=design_concept_agent,
        listing_writer_agent=listing_writer_agent,
        printify_client=printify_client,
    )

    result = await orch.run_daily(now=_now())

    by_lane = {o.lane: o for o in result.lanes}
    assert by_lane["boating"].status == "rejected_qc"
    assert by_lane["pickleball"].status == "published"
    assert by_lane["golf"].status == "published"

    state = _read_cadence_state(tmp_path)
    assert state["published_today"] == 2
    assert "boating" not in state["lanes_published_today"]
    # cursor still advances past the rejected lane -> 3 attempts on a 3-lane rotation
    assert state["lane_rotation_cursor"] == 0
    assert state["qc_retry_count_today"]["boating"] == 1

    assert listing_writer_agent.execute.await_count == 2  # never called for the rejected lane
    assert printify_client.create_product.await_count == 2
    # design_concept ran twice for boating (initial attempt + one retry),
    # once each for pickleball/golf: 1 + 2 + 1 = 4
    assert design_concept_agent.execute.await_count == 4
    # one rejected record for the initial attempt, one for the retry
    rejected_files = list((tmp_path / "output" / "rejected").glob("*.json"))
    assert len(rejected_files) == 2


async def test_qc_retry_triggers_when_first_batch_fails_and_publishes_on_success(
    tmp_path, sport_lanes, shop_brand, monkeypatch
):
    """The scenario the retry exists for: a bad-luck first Ideogram batch (0
    for 4 on QC) followed by a clean retry batch — the lane should still
    publish today instead of being skipped. Retries are disabled by default
    since 2026-08-03 (see MAX_QC_RETRIES_PER_LANE) — re-enabled here to test
    the mechanism itself, which is still fully correct code."""
    monkeypatch.setattr(orchestrator_module, "MAX_QC_RETRIES_PER_LANE", 1)
    qc_judge_agent = _make_qc_judge_agent_fail_first_batch_then_pass(fail_lanes=frozenset({"boating"}))
    design_concept_agent = _make_design_concept_agent()
    printify_client = _make_printify_client()
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        qc_judge_agent=qc_judge_agent,
        design_concept_agent=design_concept_agent,
        printify_client=printify_client,
    )

    result = await orch.run_daily(now=_now())

    by_lane = {o.lane: o for o in result.lanes}
    assert by_lane["boating"].status == "published"
    assert by_lane["pickleball"].status == "published"
    assert by_lane["golf"].status == "published"

    state = _read_cadence_state(tmp_path)
    assert state["published_today"] == 3
    assert state["qc_retry_count_today"]["boating"] == 1
    assert design_concept_agent.execute.await_count == 4  # 1 + 2(boating) + 1

    # only the failed first attempt produced a rejected record
    rejected_files = list((tmp_path / "output" / "rejected").glob("*.json"))
    assert len(rejected_files) == 1


async def test_qc_retry_not_triggered_when_first_attempt_passes(tmp_path, sport_lanes, shop_brand):
    orch = _build_orchestrator(tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand)

    result = await orch.run_daily(now=_now())

    assert all(o.status == "published" for o in result.lanes)
    state = _read_cadence_state(tmp_path)
    assert state["qc_retry_count_today"] == {}


async def test_qc_retry_disabled_by_default_lane_rejected_after_single_attempt(
    tmp_path, sport_lanes, shop_brand
):
    """2026-08-03 (cost containment): MAX_QC_RETRIES_PER_LANE defaults to 0
    now — a lane whose first batch fails QC must go straight to
    rejected_qc, never burning a second Ideogram batch on a retry."""
    qc_judge_agent = _make_qc_judge_agent(reject_lanes=frozenset({"boating"}))
    design_concept_agent = _make_design_concept_agent()
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        qc_judge_agent=qc_judge_agent,
        design_concept_agent=design_concept_agent,
    )

    result = await orch.run_daily(lane="boating", now=_now())

    assert result.lanes[0].status == "rejected_qc"
    assert design_concept_agent.execute.await_count == 1  # no retry — single attempt only

    state = _read_cadence_state(tmp_path)
    assert state["qc_retry_count_today"] == {}  # no retry was ever attempted, nothing to track

    rejected_files = list((tmp_path / "output" / "rejected").glob("*.json"))
    assert len(rejected_files) == 1


async def test_qc_retry_capped_at_one_per_day_across_separate_runs(
    tmp_path, sport_lanes, shop_brand, monkeypatch
):
    """A lane that already burned its one retry today (persisted from an
    earlier run_daily invocation) must go straight to rejected_qc on a fresh
    all-4-fail batch — never a second retry the same day. Retries are
    disabled by default since 2026-08-03 (see MAX_QC_RETRIES_PER_LANE) —
    re-enabled here to test the cap-across-runs logic itself."""
    monkeypatch.setattr(orchestrator_module, "MAX_QC_RETRIES_PER_LANE", 1)
    qc_judge_agent = _make_qc_judge_agent(reject_lanes=frozenset({"golf"}))
    design_concept_agent = _make_design_concept_agent()
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        qc_judge_agent=qc_judge_agent,
        design_concept_agent=design_concept_agent,
    )
    orch.cadence_state_path.parent.mkdir(parents=True, exist_ok=True)
    orch.cadence_state_path.write_text(
        json.dumps({"last_daily_run": _now().isoformat(), "qc_retry_count_today": {"golf": 1}})
    )

    result = await orch.run_daily(lane="golf", now=_now())

    assert result.lanes[0].status == "rejected_qc"
    assert design_concept_agent.execute.await_count == 1  # no retry burned — cap already spent

    state = _read_cadence_state(tmp_path)
    assert state["qc_retry_count_today"]["golf"] == 1  # unchanged

    rejected_files = list((tmp_path / "output" / "rejected").glob("*.json"))
    assert len(rejected_files) == 1


# --- daily: Ideogram failure -----------------------------------------------------


async def test_ideogram_failure_skips_lane_and_logs(tmp_path, sport_lanes, shop_brand):
    ideogram_client = _make_ideogram_client(tmp_path, fail_lanes=frozenset({"golf"}))
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, ideogram_client=ideogram_client
    )

    result = await orch.run_daily(now=_now())

    by_lane = {o.lane: o for o in result.lanes}
    assert by_lane["golf"].status == "skipped_error"
    assert "golf" in by_lane["golf"].detail
    assert by_lane["pickleball"].status == "published"
    assert by_lane["boating"].status == "published"

    state = _read_cadence_state(tmp_path)
    assert state["published_today"] == 2
    assert state["lane_rotation_cursor"] == 0  # still advanced past golf

    # _log_error timestamps its filename with the real wall clock (same
    # pattern as every other agent's error logger), not the injected `now`.
    error_logs = list((tmp_path / "logs" / "errors").glob("orchestrator_*.jsonl"))
    assert len(error_logs) == 1
    assert "golf" in error_logs[0].read_text()


# --- daily: degraded (fallback) upstream output -----------------------------------


async def test_degraded_upstream_output_still_ships_lane_and_logs_degraded(
    tmp_path, sport_lanes, shop_brand
):
    """Stability sprint Phase 2: an agent falling back to deterministic
    content (e.g. Design Concept Agent's `_fallback_batch` after a Claude
    parse failure) must NOT be treated like an error that skips the lane —
    the lane still publishes, just flagged `degraded=True`, and the
    orchestrator logs it separately from a real failure."""
    design_concept_agent = _make_design_concept_agent(degraded_lanes=frozenset({"golf"}))
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        design_concept_agent=design_concept_agent,
    )

    result = await orch.run_daily(lane="golf", now=_now())

    assert result.lanes[0].status == "published"
    assert result.lanes[0].degraded is True

    error_logs = list((tmp_path / "logs" / "errors").glob("orchestrator_*.jsonl"))
    assert len(error_logs) == 1
    records = [json.loads(line) for line in error_logs[0].read_text().splitlines()]
    degraded_records = [r for r in records if r.get("degraded") is True]
    assert len(degraded_records) == 1
    assert degraded_records[0]["lane"] == "golf"


async def test_non_degraded_lane_has_no_degraded_log_entry(tmp_path, sport_lanes, shop_brand):
    orch = _build_orchestrator(tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand)

    result = await orch.run_daily(lane="pickleball", now=_now())

    assert result.lanes[0].status == "published"
    assert result.lanes[0].degraded is False
    assert not (tmp_path / "logs" / "errors").exists()


# --- daily: dry run --------------------------------------------------------------


async def test_dry_run_makes_no_printify_calls_and_leaves_cadence_unchanged(
    tmp_path, sport_lanes, shop_brand
):
    printify_client = _make_printify_client()
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, printify_client=printify_client
    )

    result = await orch.run_daily(dry_run=True, now=_now())

    assert result.dry_run is True
    assert all(o.status == "dry_run_approved" for o in result.lanes)
    printify_client.upload_image.assert_not_called()
    printify_client.create_product.assert_not_called()
    printify_client.publish_product.assert_not_called()

    assert not (tmp_path / "state" / "cadence_state.json").exists()

    approved_files = sorted((tmp_path / "output" / "approved").glob("*.json"))
    assert len(approved_files) == 3
    for f in approved_files:
        record = json.loads(f.read_text())
        assert record["dry_run"] is True
        assert "listing_content" in record


# --- daily: lane override --------------------------------------------------------


async def test_lane_override_forces_specific_lane_ignoring_cursor(tmp_path, sport_lanes, shop_brand):
    orch = _build_orchestrator(tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand)
    # Seed a cadence state whose cursor points at "boating" (index 1).
    orch.cadence_state_path.parent.mkdir(parents=True, exist_ok=True)
    orch.cadence_state_path.write_text(
        json.dumps({"last_daily_run": _now().isoformat(), "lane_rotation_cursor": 1})
    )

    result = await orch.run_daily(lane="golf", now=_now())

    assert [o.lane for o in result.lanes] == ["golf"]
    assert result.lanes[0].status == "published"

    state = _read_cadence_state(tmp_path)
    assert state["published_today"] == 1
    assert state["lanes_published_today"] == ["golf"]
    assert state["lane_rotation_cursor"] == 1  # override does not touch the rotation cursor


async def test_lane_override_skips_if_lane_already_published_today(tmp_path, sport_lanes, shop_brand):
    orch = _build_orchestrator(tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand)
    orch.cadence_state_path.parent.mkdir(parents=True, exist_ok=True)
    orch.cadence_state_path.write_text(
        json.dumps(
            {
                "last_daily_run": _now().isoformat(),
                "published_today": 1,
                "lanes_published_today": ["golf"],
            }
        )
    )

    result = await orch.run_daily(lane="golf", now=_now())

    assert result.status == "lane_already_published_today"
    assert result.lanes == []


# --- daily: fallback mode --------------------------------------------------------


async def test_fallback_mode_publishes_only_one(tmp_path, sport_lanes, shop_brand):
    orch = _build_orchestrator(tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand)
    orch.cadence_state_path.parent.mkdir(parents=True, exist_ok=True)
    orch.cadence_state_path.write_text(
        json.dumps({"last_daily_run": _now().isoformat(), "fallback_mode": True, "fallback_reason": "etsy warning"})
    )

    result = await orch.run_daily(now=_now())

    assert result.status == "completed"
    assert len(result.lanes) == 1
    assert result.lanes[0].status == "published"

    state = _read_cadence_state(tmp_path)
    assert state["published_today"] == 1


# --- daily: already published today ----------------------------------------------


async def test_already_published_today_exits_cleanly(tmp_path, sport_lanes, shop_brand):
    seo_agent = _make_seo_agent()
    orch = _build_orchestrator(tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, seo_agent=seo_agent)
    orch.cadence_state_path.parent.mkdir(parents=True, exist_ok=True)
    orch.cadence_state_path.write_text(
        json.dumps(
            {
                "last_daily_run": _now().isoformat(),
                "published_today": 3,
                "lanes_published_today": ["pickleball", "boating", "golf"],
            }
        )
    )

    result = await orch.run_daily(now=_now())

    assert result.status == "daily_limit_reached"
    assert result.lanes == []
    assert result.message
    seo_agent.run_per_listing.assert_not_called()


# --- daily: cadence state corruption ----------------------------------------------


async def test_corrupt_cadence_state_reinitializes_with_defaults(tmp_path, sport_lanes, shop_brand):
    orch = _build_orchestrator(tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand)
    orch.cadence_state_path.parent.mkdir(parents=True, exist_ok=True)
    orch.cadence_state_path.write_text("{not valid json")

    result = await orch.run_daily(now=_now())

    assert result.status == "completed"
    assert len(result.lanes) == 3
    state = _read_cadence_state(tmp_path)
    assert state["published_today"] == 3


# --- daily: Printify publish failure -> publish_queue -----------------------------


async def test_printify_failure_writes_publish_queue_and_skips_lane(tmp_path, sport_lanes, shop_brand):
    printify_client = _make_printify_client(fail_create=True)
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, printify_client=printify_client
    )

    result = await orch.run_daily(now=_now())

    assert all(o.status == "skipped_error" for o in result.lanes)
    queue_files = list((tmp_path / "output" / "publish_queue").glob("*.json"))
    assert len(queue_files) == 3

    state = _read_cadence_state(tmp_path)
    assert state["published_today"] == 0


# --- daily: rembg background removal (Fix 1) --------------------------------------


async def test_rembg_strips_background_on_every_candidate_before_qc(tmp_path, sport_lanes, shop_brand):
    """Fix 1: every Ideogram candidate must go through rembg before QC ever
    sees it — verified by checking the actual candidate PNGs on disk gained
    an alpha channel (RGBA) after a run. `strip_background` runs for real
    (unmocked) in these tests — see `_write_colored_png`'s docstring.
    2026-07-09 revert: QC evaluates the rembg-stripped Ideogram output
    directly — there is no separate composed file any more, since Ideogram
    renders the badge's text itself again."""
    orch = _build_orchestrator(tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand)

    result = await orch.run_daily(dry_run=True, lane="pickleball", now=_now())

    assert result.lanes[0].status == "dry_run_approved"
    candidate_files = list((tmp_path / "candidates").rglob("candidate_*.png"))
    assert len(candidate_files) == 6  # one design attempt, 6 candidates, no retry needed
    for f in candidate_files:
        with Image.open(f) as img:
            assert img.mode == "RGBA"


async def test_rembg_failure_on_one_candidate_drops_it_but_others_still_reach_qc(
    tmp_path, sport_lanes, shop_brand, monkeypatch
):
    """Fail-closed contract (Fix 1): a candidate rembg can't process is
    logged and dropped — never reaches QC with an opaque background — but
    the lane still publishes off the surviving 5 candidates."""
    real_strip = orchestrator_module.strip_background
    call_count = {"n": 0}

    def _flaky_strip(path):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("simulated rembg failure")
        return real_strip(path)

    monkeypatch.setattr(orchestrator_module, "strip_background", _flaky_strip)

    qc_judge_agent = _make_qc_judge_agent()
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, qc_judge_agent=qc_judge_agent
    )

    result = await orch.run_daily(dry_run=True, lane="pickleball", now=_now())

    assert result.lanes[0].status == "dry_run_approved"
    assert qc_judge_agent.execute.await_count == 5  # one candidate dropped before QC

    error_logs = list((tmp_path / "logs" / "errors").glob("orchestrator_*.jsonl"))
    assert len(error_logs) == 1
    assert "Background removal failed" in error_logs[0].read_text()


# --- daily: contrast check filter (Fix 4, 2026-07-09 revert) -----------------------


def _make_analyze_text_contrast_reject_indices(reject_indices: frozenset = frozenset()):
    """`analyze_text_contrast` stand-in keyed off the candidate index encoded
    in its filename (`candidate_{i}.png`) — same "parse identity out of the
    path" trick `_make_ideogram_client`'s fake `generate()` uses for lane."""

    def _analyze(path):
        index = int(path.stem.rsplit("_", 1)[-1])
        if index in reject_indices:
            return (False, [{"text": "HOME COURT", "delta_e": 8.2, "pass": False}])
        return (True, [{"text": "HOME COURT", "delta_e": 55.0, "pass": True}])

    return _analyze


def _make_analyze_text_contrast_reject_first_attempt_only():
    """Models the "bad-luck first Ideogram batch" scenario for the contrast
    check, same spirit as `_make_qc_judge_agent_fail_first_batch_then_pass`
    for QC: every candidate in the initial attempt fails contrast, but the
    stability-sprint-2 retry's fresh batch is clean. The stability-sprint-2
    retry's run_id is the original with a `_retry` suffix (see
    `_make_ideogram_client`), which lands in the candidate path's parent
    directory name."""

    def _analyze(path):
        run_id = path.parent.name
        if run_id.endswith("_retry"):
            return (True, [{"text": "HOME COURT", "delta_e": 55.0, "pass": True}])
        return (False, [{"text": "HOME COURT", "delta_e": 8.2, "pass": False}])

    return _analyze


async def test_contrast_filter_drops_candidate_with_inadequate_contrast_before_qc(
    tmp_path, sport_lanes, shop_brand, monkeypatch
):
    """The core defense-in-depth behavior (Fix 4): a candidate the contrast
    check rejects never reaches QC Judge (no Claude call spent on it) and
    gets a standalone `contrast_verdict_{i}.json` artifact instead of a QC
    verdict."""
    qc_judge_agent = _make_qc_judge_agent()
    monkeypatch.setattr(
        orchestrator_module,
        "analyze_text_contrast",
        _make_analyze_text_contrast_reject_indices(frozenset({0})),
    )
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, qc_judge_agent=qc_judge_agent
    )

    result = await orch.run_daily(dry_run=True, lane="pickleball", now=_now())

    assert result.lanes[0].status == "dry_run_approved"
    assert qc_judge_agent.execute.await_count == 5  # candidate 0 dropped before QC

    run_id = result.lanes[0].detail.removesuffix("_approved")
    contrast_verdict_path = tmp_path / "output" / "rejected" / run_id / "contrast_verdict_0.json"
    assert contrast_verdict_path.exists()
    record = json.loads(contrast_verdict_path.read_text())
    assert record["regions"] == [{"text": "HOME COURT", "delta_e": 8.2, "pass": False}]


async def test_contrast_filter_per_candidate_error_drops_just_that_candidate(
    tmp_path, sport_lanes, shop_brand, monkeypatch
):
    """A per-candidate contrast-check failure (corrupted image, OCR
    invocation error) drops just that candidate — logged, not crashed — same
    fail-closed pattern as a per-candidate rembg failure."""
    call_count = {"n": 0}

    def _flaky_analyze(path):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("simulated contrast-check failure")
        return (True, [])

    monkeypatch.setattr(orchestrator_module, "analyze_text_contrast", _flaky_analyze)
    qc_judge_agent = _make_qc_judge_agent()
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, qc_judge_agent=qc_judge_agent
    )

    result = await orch.run_daily(dry_run=True, lane="pickleball", now=_now())

    assert result.lanes[0].status == "dry_run_approved"
    assert qc_judge_agent.execute.await_count == 5  # one candidate dropped before QC

    error_logs = list((tmp_path / "logs" / "errors").glob("orchestrator_*.jsonl"))
    assert len(error_logs) == 1
    assert "Contrast check failed" in error_logs[0].read_text()


async def test_contrast_filter_all_candidates_rejected_triggers_existing_qc_retry(
    tmp_path, sport_lanes, shop_brand, monkeypatch
):
    """All 6 candidates contrast-rejected must fall into the SAME retry
    machinery all-candidates-fail-QC already uses (no new retry semantics) —
    the lane still publishes off the second, clean attempt. Retries are
    disabled by default since 2026-08-03 (see MAX_QC_RETRIES_PER_LANE) —
    re-enabled here to test the mechanism itself, which is still fully
    correct code."""
    monkeypatch.setattr(orchestrator_module, "MAX_QC_RETRIES_PER_LANE", 1)
    monkeypatch.setattr(
        orchestrator_module, "analyze_text_contrast", _make_analyze_text_contrast_reject_first_attempt_only()
    )
    design_concept_agent = _make_design_concept_agent()
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, design_concept_agent=design_concept_agent
    )

    result = await orch.run_daily(lane="pickleball", now=_now())

    assert result.lanes[0].status == "published"
    state = _read_cadence_state(tmp_path)
    assert state["qc_retry_count_today"]["pickleball"] == 1
    assert design_concept_agent.execute.await_count == 2  # initial attempt + one retry


# --- daily: personalization overlay (Fix 2) -----------------------------------------


async def test_personalization_overlay_track_a_fixed_produces_one_file_per_name(
    tmp_path, sport_lanes, shop_brand
):
    """Fix 2, Track A: one full listing image per fixed name, rendered only
    after QC approves a winner — pickleball is a `fixed_variants: true` lane
    in the test sport_lanes fixture (fixed_variant_names=["Dad", "Mom"])."""
    orch = _build_orchestrator(tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand)

    result = await orch.run_daily(dry_run=True, lane="pickleball", now=_now())

    design_id = result.lanes[0].detail
    variants_dir = tmp_path / "output" / "approved" / design_id / "variants"
    assert sorted(p.name for p in variants_dir.glob("*.png")) == ["Dad.png", "Mom.png"]
    for f in variants_dir.glob("*.png"):
        with Image.open(f) as img:
            assert img.mode == "RGBA"
    # Track A has no print_base/listing_photo — the variant files ARE the listing images.
    assert not (tmp_path / "output" / "approved" / design_id / "print_base.png").exists()

    approved_record = json.loads((tmp_path / "output" / "approved" / f"{design_id}.json").read_text())
    assert sorted(approved_record["variant_paths"].keys()) == ["Dad", "Mom"]
    assert approved_record["print_base_path"] is None
    assert approved_record["listing_photo_path"] is None


async def test_personalization_overlay_track_b_c_produces_print_base_and_listing_photo(
    tmp_path, sport_lanes, shop_brand
):
    """Fix 2, Track B/C: boating is a dropdown_overlay lane in the test
    sport_lanes fixture — the pipeline must produce a print_base.png (no
    name; uploaded to Printify as the print template) AND a
    listing_photo.png (sample name composited on, for the Etsy listing
    photo), both derived from the same underlying transparent badge."""
    orch = _build_orchestrator(tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand)

    result = await orch.run_daily(dry_run=True, lane="boating", now=_now())

    design_id = result.lanes[0].detail
    design_dir = tmp_path / "output" / "approved" / design_id
    assert (design_dir / "print_base.png").exists()
    assert (design_dir / "listing_photo.png").exists()
    assert not (design_dir / "variants").exists()

    with Image.open(design_dir / "print_base.png") as base, Image.open(
        design_dir / "listing_photo.png"
    ) as named:
        assert base.mode == "RGBA"
        assert named.mode == "RGBA"
        # sample-name overlay must have changed pixels relative to the un-named base
        assert list(named.getdata()) != list(base.getdata())

    approved_record = json.loads((tmp_path / "output" / "approved" / f"{design_id}.json").read_text())
    assert approved_record["variant_paths"] == {}
    assert approved_record["print_base_path"] is not None
    assert approved_record["listing_photo_path"] is not None


async def test_published_record_carries_personalization_paths(tmp_path, sport_lanes, shop_brand):
    """The published record (not just the approved one) must carry the same
    personalization paths through to output/published/*.json."""
    orch = _build_orchestrator(tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand)

    result = await orch.run_daily(lane="boating", now=_now())

    assert result.lanes[0].status == "published"
    published_files = list((tmp_path / "output" / "published").glob("*.json"))
    assert len(published_files) == 1
    record = json.loads(published_files[0].read_text())
    assert record["print_base_path"] is not None
    assert record["listing_photo_path"] is not None
    assert record["variant_paths"] == {}


# --- daily: print-area sizing + mockups (2026-07-12 fix) ----------------------------


async def test_uploaded_print_image_matches_real_print_area_dimensions(
    tmp_path, sport_lanes, shop_brand
):
    """Smoke test: the file uploaded to Printify must be resized to the REAL
    print-area dimensions get_variants() reports (2700x1120 for blueprint 68
    / provider 1, live-verified 2026-07-12) — not the bare 1024x1024 composed
    badge, which is what the first live publish uploaded and which Printify's
    own default centering then cropped/distorted against the much wider
    real canvas."""
    printify_client = _make_printify_client()
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, printify_client=printify_client
    )

    result = await orch.run_daily(lane="pickleball", now=_now())

    assert result.lanes[0].status == "published"
    uploaded_paths = [call.args[0] for call in printify_client.upload_image.await_args_list]
    assert len(uploaded_paths) == 1
    with Image.open(uploaded_paths[0]) as img:
        assert img.size == (2700, 1120)
        assert img.mode == "RGBA"


async def test_print_ready_badge_centered_in_visible_face_area(tmp_path, sport_lanes, shop_brand):
    """Regression test: the badge must land in the visible-face area of the
    print-ready canvas — centered on both axes, sized to
    ShopBrand.composition.badge_area_pct_of_mug_print_area (70%) of the print
    area's height — not stretched across the whole wrap, not pinned to an
    edge/corner (which would print on the back of the mug or get cropped by
    Printify's own bleed/trim)."""
    printify_client = _make_printify_client()
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, printify_client=printify_client
    )

    result = await orch.run_daily(lane="pickleball", now=_now())

    assert result.lanes[0].status == "published"
    uploaded_path = printify_client.upload_image.await_args_list[0].args[0]
    with Image.open(uploaded_path) as img:
        width, height = img.size
        alpha = np.asarray(img)[:, :, 3]

    rows = np.any(alpha > 0, axis=1)
    cols = np.any(alpha > 0, axis=0)
    top, bottom = np.where(rows)[0][[0, -1]]
    left, right = np.where(cols)[0][[0, -1]]

    # Centered horizontally and vertically (equal margins, within rounding).
    assert abs(int(left) - (width - 1 - int(right))) <= 2
    assert abs(int(top) - (height - 1 - int(bottom))) <= 2
    # Badge height matches badge_area_pct_of_mug_print_area (70%) of the
    # print area height, within rounding.
    expected_height = round(height * shop_brand.composition.badge_area_pct_of_mug_print_area)
    assert abs((int(bottom) - int(top) + 1) - expected_height) <= 2
    # On the visible face, not touching an edge (full-wrap/cropped-edge risk)
    # and not covering the whole canvas (unscaled, still wrap-style).
    assert left > 0 and right < width - 1
    assert top > 0 and bottom < height - 1


async def test_publish_flow_waits_for_and_records_mockups(tmp_path, sport_lanes, shop_brand):
    """After create_product, the orchestrator must fetch Printify's
    auto-generated mockups (wait_for_mockups()) and record their URLs onto
    PublishedListingRecord — the first live publish showed only one Etsy
    photo because this step didn't exist."""
    printify_client = _make_printify_client()
    orch = _build_orchestrator(
        tmp_path, sport_lanes=sport_lanes, shop_brand=shop_brand, printify_client=printify_client
    )

    result = await orch.run_daily(lane="pickleball", now=_now())

    assert result.lanes[0].status == "published"
    printify_client.wait_for_mockups.assert_awaited_once()
    # 2026-07-22: the orchestrator calls publish_product() itself, exactly
    # once, after configure_personalization() — the mockup URLs land on the
    # published record via _write_published(), not as a publish_product()
    # call argument.
    printify_client.publish_product.assert_awaited_once()

    published_files = list((tmp_path / "output" / "published").glob("*.json"))
    record = json.loads(published_files[0].read_text())
    assert record["mockup_image_urls"] == [
        "https://images.printify.com/mockup/1.jpg",
        "https://images.printify.com/mockup/2.jpg",
        "https://images.printify.com/mockup/3.jpg",
    ]


# --- daily: track "none" — non-personalized (2026-07-10) ---------------------------


def _with_personalization_probability(
    sport_lanes: SportLanesConfig, lane: str, probability: float
) -> SportLanesConfig:
    """A copy of `sport_lanes` with one lane's `personalization_probability`
    overridden — the fixture's lanes all default to 1.0 (always personalized,
    matching pre-2026-07-10 behavior), so forcing the "none" branch in a test
    needs a lane whose probability a mocked `random.random()` can actually
    fall on the wrong side of."""
    lane_config = sport_lanes.lanes[lane]
    updated_lane_config = lane_config.model_copy(
        update={
            "personalization": lane_config.personalization.model_copy(
                update={"personalization_probability": probability}
            )
        }
    )
    return sport_lanes.model_copy(update={"lanes": {**sport_lanes.lanes, lane: updated_lane_config}})


async def test_none_track_skips_personalization_and_writes_single_design_png(
    tmp_path, sport_lanes, shop_brand, monkeypatch
):
    """Mocking random to land on the "none" side of the roll: no Pillow
    overlay, no variants/ folder, a single output/approved/{design_id}/design.png,
    personalization_track == "none" end to end."""
    lanes = _with_personalization_probability(sport_lanes, "pickleball", 0.5)
    monkeypatch.setattr(orchestrator_module.random, "random", lambda: 0.99)  # 0.99 >= 0.5 -> "none"
    orch = _build_orchestrator(tmp_path, sport_lanes=lanes, shop_brand=shop_brand)

    result = await orch.run_daily(dry_run=True, lane="pickleball", now=_now())

    assert result.lanes[0].status == "dry_run_approved"
    design_id = result.lanes[0].detail
    design_dir = tmp_path / "output" / "approved" / design_id
    assert (design_dir / "design.png").exists()
    assert not (design_dir / "variants").exists()
    assert not (design_dir / "print_base.png").exists()
    assert not (design_dir / "listing_photo.png").exists()

    approved_record = json.loads((tmp_path / "output" / "approved" / f"{design_id}.json").read_text())
    assert approved_record["personalization_track"] == "none"
    assert approved_record["variant_paths"] == {}
    assert approved_record["print_base_path"] is None
    assert approved_record["listing_photo_path"] is None
    assert approved_record["listing_content"]["personalization_settings"] is None


async def test_below_probability_roll_still_uses_existing_personalized_path(
    tmp_path, sport_lanes, shop_brand, monkeypatch
):
    """Mocking random to land on the personalized side of the same roll:
    the existing fixed/overlay/dropdown_overlay lane-matrix path runs
    unchanged — pickleball is a `fixed_variants: true` lane in the fixture,
    so this should still produce Track A's variants/ folder."""
    lanes = _with_personalization_probability(sport_lanes, "pickleball", 0.5)
    monkeypatch.setattr(orchestrator_module.random, "random", lambda: 0.01)  # 0.01 < 0.5 -> personalized
    orch = _build_orchestrator(tmp_path, sport_lanes=lanes, shop_brand=shop_brand)

    result = await orch.run_daily(dry_run=True, lane="pickleball", now=_now())

    assert result.lanes[0].status == "dry_run_approved"
    design_id = result.lanes[0].detail
    design_dir = tmp_path / "output" / "approved" / design_id
    assert sorted(p.name for p in (design_dir / "variants").glob("*.png")) == ["Dad.png", "Mom.png"]
    assert not (design_dir / "design.png").exists()

    approved_record = json.loads((tmp_path / "output" / "approved" / f"{design_id}.json").read_text())
    assert approved_record["personalization_track"] == "fixed"


# --- weekly: happy path ------------------------------------------------------------


async def test_weekly_happy_path(tmp_path, sport_lanes, shop_brand):
    sales_analyst_agent = MagicMock()
    sales_analyst_agent.execute = AsyncMock(
        return_value=SalesAnalystOutput(
            design_performance=[],
            keyword_performance=[],
            kill_list=["prod-old-1"],
            seo_feedback_packet=SeoFeedback(notes="test"),
            concept_direction_notes="keep going",
        )
    )

    seo_agent = MagicMock()
    seo_agent.execute = AsyncMock(
        return_value=WeeklySeoOutput(
            updated_bank=KeywordBank(
                {lane: KeywordBankLane(updated_at=_now(), keywords=[]) for lane in sport_lanes.rotation_order}
            )
        )
    )

    market_research_agent = MagicMock()
    market_research_agent.execute = AsyncMock(
        return_value=MarketResearchOutput(
            briefs=[TrendBrief(lane=lane) for lane in sport_lanes.rotation_order]
        )
    )

    printify_client = _make_printify_client()
    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        sales_analyst_agent=sales_analyst_agent,
        seo_agent=seo_agent,
        market_research_agent=market_research_agent,
        printify_client=printify_client,
    )

    result = await orch.run_weekly(now=_now())

    assert result.status == "completed"
    assert result.kill_list_applied == ["prod-old-1"]
    assert result.kill_list_failed == []
    assert result.keyword_bank_lanes_updated == 3
    assert result.trend_briefs_generated == 3
    printify_client.update_product.assert_awaited_once_with("prod-old-1", {"visible": False})

    state = _read_cadence_state(tmp_path)
    assert state["last_weekly_run"] is not None


async def test_weekly_kill_list_failure_is_recorded_not_raised(tmp_path, sport_lanes, shop_brand):
    sales_analyst_agent = MagicMock()
    sales_analyst_agent.execute = AsyncMock(
        return_value=SalesAnalystOutput(
            kill_list=["prod-broken"],
            seo_feedback_packet=SeoFeedback(notes="test"),
        )
    )
    seo_agent = MagicMock()
    seo_agent.execute = AsyncMock(
        return_value=WeeklySeoOutput(
            updated_bank=KeywordBank(
                {lane: KeywordBankLane(updated_at=_now(), keywords=[]) for lane in sport_lanes.rotation_order}
            )
        )
    )
    market_research_agent = MagicMock()
    market_research_agent.execute = AsyncMock(
        return_value=MarketResearchOutput(briefs=[TrendBrief(lane=lane) for lane in sport_lanes.rotation_order])
    )
    printify_client = _make_printify_client()
    printify_client.update_product = AsyncMock(side_effect=PrintifyError("HTTP 500"))

    orch = _build_orchestrator(
        tmp_path,
        sport_lanes=sport_lanes,
        shop_brand=shop_brand,
        sales_analyst_agent=sales_analyst_agent,
        seo_agent=seo_agent,
        market_research_agent=market_research_agent,
        printify_client=printify_client,
    )

    result = await orch.run_weekly(now=_now())

    assert result.kill_list_applied == []
    assert result.kill_list_failed == ["prod-broken"]
