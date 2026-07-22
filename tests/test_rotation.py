from datetime import datetime, timedelta, timezone

import pytest

from src.models.config import LaneConfig, PersonalizationConfig, SportLanesConfig
from src.models.mockup import MockupTemplate
from src.models.run import CadenceState
from src.pipeline.rotation import (
    DEFAULT_DAILY_LIMIT,
    FALLBACK_DAILY_LIMIT,
    advance_cursor,
    advance_mockup_template_cursor,
    check_daily_limit,
    check_fallback_mode,
    next_lanes,
    record_publish,
    reset_if_new_day,
    select_mockup_templates,
)

LANES = ["pickleball", "boating", "freshwater_fishing", "golf"]


def _lane_config(palette: str = "woodsy") -> LaneConfig:
    return LaneConfig(
        palette=palette,
        personalization=PersonalizationConfig(fixed_variants=True, buyer_overlay=True, dropdowns=[]),
        season_peak=["spring"],
        seed_search_terms=["mug"],
    )


@pytest.fixture
def sport_lanes() -> SportLanesConfig:
    return SportLanesConfig(
        lanes={name: _lane_config() for name in LANES},
        rotation_order=list(LANES),
    )


def _now() -> datetime:
    return datetime(2026, 7, 6, 9, 0, tzinfo=timezone.utc)


# --- check_fallback_mode / check_daily_limit ---------------------------------


def test_check_fallback_mode_reflects_state_flag():
    assert check_fallback_mode(CadenceState(fallback_mode=True)) is True
    assert check_fallback_mode(CadenceState(fallback_mode=False)) is False


def test_check_daily_limit_returns_3_normally():
    remaining = check_daily_limit(CadenceState(published_today=1))
    assert remaining.limit == DEFAULT_DAILY_LIMIT
    assert remaining.remaining == 2
    assert not remaining.exhausted


def test_check_daily_limit_returns_1_in_fallback():
    remaining = check_daily_limit(CadenceState(fallback_mode=True, published_today=0))
    assert remaining.limit == FALLBACK_DAILY_LIMIT
    assert remaining.remaining == 1


def test_check_daily_limit_exhausted_when_published_today_hits_limit():
    remaining = check_daily_limit(CadenceState(published_today=3))
    assert remaining.remaining == 0
    assert remaining.exhausted


def test_check_daily_limit_exhausted_in_fallback_after_one_publish():
    remaining = check_daily_limit(CadenceState(fallback_mode=True, published_today=1))
    assert remaining.exhausted


# --- reset_if_new_day ---------------------------------------------------------


def test_reset_if_new_day_noop_when_no_prior_run():
    state = CadenceState()
    result = reset_if_new_day(state, _now())
    assert result == state


def test_reset_if_new_day_noop_same_calendar_day():
    state = CadenceState(last_daily_run=_now(), published_today=2, lanes_published_today=["golf"])
    result = reset_if_new_day(state, _now() + timedelta(hours=3))
    assert result.published_today == 2
    assert result.lanes_published_today == ["golf"]


def test_reset_if_new_day_zeroes_counters_on_new_date():
    state = CadenceState(
        last_daily_run=_now(),
        published_today=3,
        lanes_published_today=["golf", "boating"],
        qc_retry_count_today={"golf": 1},
    )
    result = reset_if_new_day(state, _now() + timedelta(days=1))
    assert result.published_today == 0
    assert result.lanes_published_today == []
    assert result.qc_retry_count_today == {}
    # last_daily_run itself isn't touched by this function — the orchestrator sets it.
    assert result.last_daily_run == _now()


def test_reset_if_new_day_preserves_qc_retry_count_same_calendar_day():
    state = CadenceState(last_daily_run=_now(), qc_retry_count_today={"golf": 1})
    result = reset_if_new_day(state, _now() + timedelta(hours=3))
    assert result.qc_retry_count_today == {"golf": 1}


# --- next_lanes ----------------------------------------------------------------


def test_next_lanes_respects_cursor(sport_lanes):
    state = CadenceState(lane_rotation_cursor=2)
    assert next_lanes(state, sport_lanes, 2) == ["freshwater_fishing", "golf"]


def test_next_lanes_wraps_past_end_of_rotation_order(sport_lanes):
    state = CadenceState(lane_rotation_cursor=3)
    assert next_lanes(state, sport_lanes, 2) == ["golf", "pickleball"]


def test_next_lanes_skips_lanes_already_published_today(sport_lanes):
    state = CadenceState(lane_rotation_cursor=0, lanes_published_today=["pickleball"])
    assert next_lanes(state, sport_lanes, 2) == ["boating", "freshwater_fishing"]


def test_next_lanes_returns_fewer_than_count_if_rotation_exhausted(sport_lanes):
    state = CadenceState(lane_rotation_cursor=0, lanes_published_today=list(LANES[:3]))
    assert next_lanes(state, sport_lanes, 3) == ["golf"]


def test_next_lanes_empty_when_all_lanes_published_today(sport_lanes):
    state = CadenceState(lanes_published_today=list(LANES))
    assert next_lanes(state, sport_lanes, 2) == []


def test_next_lanes_empty_for_zero_count(sport_lanes):
    assert next_lanes(CadenceState(), sport_lanes, 0) == []


# --- advance_cursor ------------------------------------------------------------


def test_advance_cursor_moves_to_next_lane(sport_lanes):
    state = CadenceState(lane_rotation_cursor=0)
    result = advance_cursor(state, sport_lanes, "pickleball")
    assert result.lane_rotation_cursor == 1


def test_advance_cursor_wraps_at_end_of_rotation_order(sport_lanes):
    state = CadenceState(lane_rotation_cursor=3)
    result = advance_cursor(state, sport_lanes, "golf")
    assert result.lane_rotation_cursor == 0


def test_advance_cursor_unknown_lane_leaves_cursor_unchanged(sport_lanes):
    state = CadenceState(lane_rotation_cursor=1)
    result = advance_cursor(state, sport_lanes, "not_a_real_lane")
    assert result.lane_rotation_cursor == 1


def test_advance_cursor_does_not_touch_published_today(sport_lanes):
    state = CadenceState(lane_rotation_cursor=0, published_today=1)
    result = advance_cursor(state, sport_lanes, "pickleball")
    assert result.published_today == 1


# --- record_publish -------------------------------------------------------------


def test_record_publish_increments_count_and_appends_lane():
    state = CadenceState(published_today=1, lanes_published_today=["golf"])
    result = record_publish(state, "pickleball")
    assert result.published_today == 2
    assert result.lanes_published_today == ["golf", "pickleball"]


def test_record_publish_does_not_touch_rotation_cursor():
    state = CadenceState(lane_rotation_cursor=5)
    result = record_publish(state, "pickleball")
    assert result.lane_rotation_cursor == 5


# --- select_mockup_templates / advance_mockup_template_cursor -------------------


def _templates(n: int) -> list[MockupTemplate]:
    return [
        MockupTemplate(
            label=f"mug_{i:02d}",
            background_image=f"mug_{i:02d}.png",
            canvas_width=2000,
            canvas_height=1600,
            quad=[0.0, 0.0, 100.0, 100.0],
            warp_style="warpNone",
            theta_max=0.0,
        )
        for i in range(n)
    ]


def test_select_mockup_templates_returns_five_starting_at_cursor():
    templates = _templates(21)
    state = CadenceState(mockup_template_cursor=0)

    selected = select_mockup_templates(state, templates, count=5)

    assert [t.label for t in selected] == ["mug_00", "mug_01", "mug_02", "mug_03", "mug_04"]


def test_select_mockup_templates_wraps_around_the_end():
    templates = _templates(21)
    state = CadenceState(mockup_template_cursor=19)

    selected = select_mockup_templates(state, templates, count=5)

    assert [t.label for t in selected] == ["mug_19", "mug_20", "mug_00", "mug_01", "mug_02"]


def test_select_mockup_templates_empty_list_returns_empty():
    state = CadenceState(mockup_template_cursor=0)

    assert select_mockup_templates(state, [], count=5) == []


def test_select_mockup_templates_fewer_templates_than_count_returns_all_once():
    templates = _templates(3)
    state = CadenceState(mockup_template_cursor=0)

    selected = select_mockup_templates(state, templates, count=5)

    assert [t.label for t in selected] == ["mug_00", "mug_01", "mug_02"]


def test_advance_mockup_template_cursor_moves_forward_by_count():
    templates = _templates(21)
    state = CadenceState(mockup_template_cursor=0)

    result = advance_mockup_template_cursor(state, templates, count=5)

    assert result.mockup_template_cursor == 5


def test_advance_mockup_template_cursor_wraps():
    templates = _templates(21)
    state = CadenceState(mockup_template_cursor=19)

    result = advance_mockup_template_cursor(state, templates, count=5)

    assert result.mockup_template_cursor == (19 + 5) % 21


def test_advance_mockup_template_cursor_empty_list_leaves_cursor_unchanged():
    state = CadenceState(mockup_template_cursor=3)

    result = advance_mockup_template_cursor(state, [], count=5)

    assert result.mockup_template_cursor == 3


def test_select_and_advance_rotate_across_repeated_calls():
    """Two consecutive publishes should see different template sets, not
    the same 5 every time — the whole point of the rotation."""
    templates = _templates(21)
    state = CadenceState(mockup_template_cursor=0)

    first = select_mockup_templates(state, templates, count=5)
    state = advance_mockup_template_cursor(state, templates, count=5)
    second = select_mockup_templates(state, templates, count=5)

    assert [t.label for t in first] != [t.label for t in second]
