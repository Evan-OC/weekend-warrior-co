from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field

RunType = Literal["daily", "weekly"]
RunStatus = Literal["running", "completed", "failed", "partial"]
LogLevel = Literal["info", "warning", "error"]


class PipelineRun(BaseModel):
    run_id: str
    run_type: RunType
    started_at: datetime = Field(default_factory=datetime.utcnow)
    completed_at: Optional[datetime] = None
    lanes: list[str] = Field(default_factory=list)
    dry_run: bool = False
    status: RunStatus = "running"


class RunLogEvent(BaseModel):
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    run_id: str
    event: str
    level: LogLevel = "info"
    data: dict = Field(default_factory=dict)


class CadenceState(BaseModel):
    last_daily_run: Optional[datetime] = None
    published_today: int = 0
    lane_rotation_cursor: int = 0
    fallback_mode: bool = False
    fallback_reason: Optional[str] = None
    last_weekly_run: Optional[datetime] = None
    # Design Concept Agent's saying-template and visual-sub-style rotation
    # (IMPLEMENTATION.md §5, Agent 3, "Layer 3"; renamed from
    # archetype_cursors in the 2026-08-04 saying-style pivot — see
    # src/agents/design_concept.py's module docstring). Next index per lane
    # into SAYING_TEMPLATES / SAYING_SUBSTYLES respectively, two independent
    # axes. Separate from lane_rotation_cursor (which rotates lanes
    # themselves, not creative content within a lane).
    saying_template_cursors: dict[str, int] = Field(default_factory=dict)
    saying_substyle_cursors: dict[str, int] = Field(default_factory=dict)
    # Lanes actually published today (IMPLEMENTATION.md §7): lets the
    # orchestrator's rotation.next_lanes() enforce "never more than one
    # publish per lane per day" from disk state alone, even across separate
    # process invocations (e.g. a --lane override run followed by a normal
    # cadence run later the same day). Reset alongside published_today when
    # the calendar date changes.
    lanes_published_today: list[str] = Field(default_factory=list)
    # Stability sprint 2 (2026-07-08): counts, per lane, how many times today
    # the orchestrator has retried a full design attempt (new Design Concept
    # -> 4 Ideogram candidates -> QC) after all 4 candidates failed QC.
    # PipelineOrchestrator._run_lane_pipeline caps this at 1 retry per lane
    # per day so a chronically-failing lane can't loop forever. Reset
    # alongside published_today/lanes_published_today when the calendar date
    # changes.
    qc_retry_count_today: dict[str, int] = Field(default_factory=dict)
    # Mockup-template rotation (2026-07-19, src/pipeline/mockup_compositor.py):
    # next index into the ~21-template local mockup library
    # (assets/mockup_templates/templates.json) to start from when picking 5
    # templates for a listing's photos — see
    # src/pipeline/rotation.py's select_mockup_templates()/
    # advance_mockup_template_cursor(). Global, not per-lane — mockup
    # background scenes aren't lane-specific. Never reset daily (unlike the
    # lane/archetype cursors above) since template variety should keep
    # rotating across days, not just within one.
    mockup_template_cursor: int = 0
