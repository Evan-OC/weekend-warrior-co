"""Pure lane-rotation and cadence-enforcement helpers (IMPLEMENTATION.md §7,
BLUEPRINT.md §7). No I/O and no agent/client calls — `orchestrator.py` owns
loading/saving `state/cadence_state.json` and calls these as plain value
transforms, which is what keeps this module trivially unit-testable.
"""

from dataclasses import dataclass
from datetime import datetime

from src.models.config import SportLanesConfig
from src.models.mockup import MockupTemplate
from src.models.run import CadenceState

# Launch cadence (BLUEPRINT §7): 3/day normally, capped to 1/day whenever
# fallback_mode is set (Etsy warning/removal — see README's fallback table).
DEFAULT_DAILY_LIMIT = 3
FALLBACK_DAILY_LIMIT = 1


@dataclass(frozen=True)
class RemainingSlots:
    """How many more daily publishes are allowed right now."""

    limit: int
    published_today: int

    @property
    def remaining(self) -> int:
        return max(self.limit - self.published_today, 0)

    @property
    def exhausted(self) -> bool:
        return self.remaining <= 0


def check_fallback_mode(cadence_state: CadenceState) -> bool:
    return cadence_state.fallback_mode


def check_daily_limit(cadence_state: CadenceState) -> RemainingSlots:
    """Returns today's publish budget: 3 normally, 1 if fallback_mode is set."""
    limit = FALLBACK_DAILY_LIMIT if cadence_state.fallback_mode else DEFAULT_DAILY_LIMIT
    return RemainingSlots(limit=limit, published_today=cadence_state.published_today)


def reset_if_new_day(cadence_state: CadenceState, now: datetime) -> CadenceState:
    """Zeroes `published_today`/`lanes_published_today`/`qc_retry_count_today`
    the first time this is called on a calendar date later than the last
    recorded daily run. A cadence_state with no prior run (fresh install) has
    nothing to reset — its counters already start at zero."""
    if cadence_state.last_daily_run is None:
        return cadence_state
    if cadence_state.last_daily_run.date() == now.date():
        return cadence_state
    return cadence_state.model_copy(
        update={"published_today": 0, "lanes_published_today": [], "qc_retry_count_today": {}}
    )


def next_lanes(cadence_state: CadenceState, sport_lanes: SportLanesConfig, count: int) -> list[str]:
    """Returns up to `count` lanes, walking `sport_lanes.rotation_order`
    starting at the cursor and wrapping once, skipping any lane already
    published today. Never returns duplicates or more lanes than exist in
    the rotation."""
    order = sport_lanes.rotation_order
    if not order or count <= 0:
        return []
    already = set(cadence_state.lanes_published_today)
    n = len(order)
    cursor = cadence_state.lane_rotation_cursor % n
    selected: list[str] = []
    for i in range(n):
        lane = order[(cursor + i) % n]
        if lane in already:
            continue
        selected.append(lane)
        if len(selected) >= count:
            break
    return selected


def advance_cursor(
    cadence_state: CadenceState, sport_lanes: SportLanesConfig, lane: str
) -> CadenceState:
    """Advances the rotation cursor one step past `lane`, wrapping at the end
    of `rotation_order`. Called once per lane the orchestrator *attempts*,
    regardless of whether it ends up publishing — the rotation must move on
    either way so a skipped lane isn't retried immediately next run. Does not
    touch `published_today`/`lanes_published_today` — see `record_publish`."""
    order = sport_lanes.rotation_order
    if not order:
        return cadence_state
    n = len(order)
    try:
        idx = order.index(lane)
    except ValueError:
        # Unknown lane (e.g. a --lane override not present in rotation_order)
        # — nothing sensible to advance past; leave the cursor where it is.
        return cadence_state
    return cadence_state.model_copy(update={"lane_rotation_cursor": (idx + 1) % n})


def record_publish(cadence_state: CadenceState, lane: str) -> CadenceState:
    """Records one successful *live* publish for `lane`. Called only when a
    design actually reaches Printify/Etsy — never for a skipped, rejected,
    or dry-run design (dry-run never counts toward the daily limit)."""
    return cadence_state.model_copy(
        update={
            "published_today": cadence_state.published_today + 1,
            "lanes_published_today": [*cadence_state.lanes_published_today, lane],
        }
    )


def select_mockup_templates(
    cadence_state: CadenceState, templates: list[MockupTemplate], count: int = 5
) -> list[MockupTemplate]:
    """Returns up to `count` templates, walking `templates` starting at
    `mockup_template_cursor` and wrapping — so different listings cycle
    through different photo scenes over time instead of always using the
    same `count` templates, while keeping each listing's render/upload cost
    bounded regardless of how many templates the local library holds."""
    n = len(templates)
    if n == 0 or count <= 0:
        return []
    cursor = cadence_state.mockup_template_cursor % n
    return [templates[(cursor + i) % n] for i in range(min(count, n))]


def advance_mockup_template_cursor(
    cadence_state: CadenceState, templates: list[MockupTemplate], count: int = 5
) -> CadenceState:
    """Advances the mockup-template rotation cursor by `count`, wrapping at
    the end of `templates` — same split (select, then separately advance)
    as `next_lanes()`/`advance_cursor()` above. Called once per real publish
    that actually used the templates, not for a printify_draft/dry_run."""
    n = len(templates)
    if n == 0:
        return cadence_state
    new_cursor = (cadence_state.mockup_template_cursor + count) % n
    return cadence_state.model_copy(update={"mockup_template_cursor": new_cursor})
