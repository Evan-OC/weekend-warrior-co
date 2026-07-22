"""Weekly SEO + Market Research + Sales Analyst pipeline run
(IMPLEMENTATION.md §7). Thin wrapper around `PipelineOrchestrator.run_weekly`
— the CLI's `pipeline weekly` command (IMPLEMENTATION.md §12 step 10, not yet
built) will call this."""

from typing import Optional

from src.pipeline.orchestrator import (
    PipelineOrchestrator,
    WeeklyRunResult,
    build_default_orchestrator,
)


async def run_weekly(
    *,
    dry_run: bool = False,
    orchestrator: Optional[PipelineOrchestrator] = None,
) -> WeeklyRunResult:
    orchestrator = orchestrator or build_default_orchestrator()
    return await orchestrator.run_weekly(dry_run=dry_run)
