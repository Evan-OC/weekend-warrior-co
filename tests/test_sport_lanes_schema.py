import pytest
from pydantic import ValidationError

from src.models.config import LaneConfig, PersonalizationConfig, load_sport_lanes


def _lane_config(**personalization_overrides) -> LaneConfig:
    defaults = dict(fixed_variants=True, buyer_overlay=True, dropdowns=[])
    defaults.update(personalization_overrides)
    return LaneConfig(
        palette="woodsy",
        personalization=PersonalizationConfig(**defaults),
        season_peak=["spring"],
        seed_search_terms=["test mug"],
    )


# --- personalization_probability range validation (2026-07-10) -----------------


def test_personalization_probability_accepts_boundary_values():
    assert _lane_config(personalization_probability=0.0).personalization.personalization_probability == 0.0
    assert _lane_config(personalization_probability=1.0).personalization.personalization_probability == 1.0


def test_personalization_probability_accepts_mid_range_value():
    lane = _lane_config(personalization_probability=0.4)
    assert lane.personalization.personalization_probability == 0.4


def test_personalization_probability_rejects_below_zero():
    with pytest.raises(ValidationError):
        _lane_config(personalization_probability=-0.1)


def test_personalization_probability_rejects_above_one():
    with pytest.raises(ValidationError):
        _lane_config(personalization_probability=1.1)


def test_personalization_probability_defaults_to_one_when_omitted():
    """Backward compatibility: a lane/test fixture that doesn't set this
    explicitly keeps the pre-2026-07-10 behavior (always personalized)."""
    lane = _lane_config()
    assert lane.personalization.personalization_probability == 1.0


# --- real config/sport_lanes.yaml ------------------------------------------------


def test_real_sport_lanes_yaml_has_in_range_probability_for_every_lane():
    sport_lanes = load_sport_lanes()
    for lane_name, lane_config in sport_lanes.lanes.items():
        probability = lane_config.personalization.personalization_probability
        assert 0.0 <= probability <= 1.0, f"{lane_name}: {probability!r} out of [0.0, 1.0] range"


def test_real_sport_lanes_yaml_matches_the_documented_probability_mix():
    """Pins the exact per-lane values from the 2026-07-10 spec — catches an
    accidental edit to config/sport_lanes.yaml drifting from BLUEPRINT §3's
    documented mix."""
    expected = {
        "pickleball": 0.4,
        "golf": 0.5,
        "freshwater_fishing": 0.3,
        "saltwater_fishing": 0.3,
        "boating": 0.6,
        "hunting": 0.4,
        "skiing": 0.2,
        "camping_hiking": 0.2,
    }
    sport_lanes = load_sport_lanes()
    actual = {
        lane_name: lane_config.personalization.personalization_probability
        for lane_name, lane_config in sport_lanes.lanes.items()
    }
    assert actual == expected
