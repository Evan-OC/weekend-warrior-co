"""Daily 3-listing pipeline run (IMPLEMENTATION.md §7). Thin wrapper around
`PipelineOrchestrator.run_daily` — the CLI's `pipeline daily` command
(IMPLEMENTATION.md §12 step 10, not yet built) will call this."""

from typing import Optional

from src.pipeline.orchestrator import (
    DailyRunResult,
    PipelineOrchestrator,
    build_default_orchestrator,
)


async def run_daily(
    *,
    dry_run: bool = False,
    lane: Optional[str] = None,
    orchestrator: Optional[PipelineOrchestrator] = None,
) -> DailyRunResult:
    orchestrator = orchestrator or build_default_orchestrator()
    return await orchestrator.run_daily(dry_run=dry_run, lane=lane)
