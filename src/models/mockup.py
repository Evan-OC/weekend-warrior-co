"""Local mug mockup templates (2026-07-19) — replaces the SudoMock
integration (removed same day: their public template library turned out to
have no real files behind any of the 18 mug listings, verified live —
`has_psd: false` and `download_count: 0` across the board). Evan bought a
real 21-mockup PSD bundle instead; `assets/mockup_templates/templates.json`
is a one-time-extracted manifest (see the extraction script referenced in
HANDOFF.md) of each PSD's background photo + design-placement geometry,
consumed by `src/pipeline/mockup_compositor.py` — no third-party API, no
per-render cost, no watermark.
"""

import json
from pathlib import Path

from pydantic import BaseModel, Field

DEFAULT_ASSETS_DIR = Path("assets/mockup_templates")
DEFAULT_MANIFEST_PATH = DEFAULT_ASSETS_DIR / "templates.json"


class MockupTemplate(BaseModel):
    """One mug mockup PSD's extracted placement data. `quad` is the
    axis-aligned design-placement box `[x0, y0, x1, y1]` on the
    `canvas_width` x `canvas_height` background photo. `theta_max` (radians)
    is the calibrated cylindrical-warp bend strength approximating the
    original PSD's warp (see mockup_compositor.py's module docstring for why
    this is an approximation, not a pixel-exact replication, for the
    majority of templates that used Photoshop's custom-mesh warp rather than
    its cylinder preset)."""

    label: str
    background_image: str
    canvas_width: int
    canvas_height: int
    quad: list[float] = Field(min_length=4, max_length=4)
    warp_style: str
    theta_max: float = 0.0


class MockupTemplateManifest(BaseModel):
    templates: list[MockupTemplate] = Field(default_factory=list)


def load_mockup_templates(path: Path = DEFAULT_MANIFEST_PATH) -> list[MockupTemplate]:
    """Returns an empty list (not an error) if the manifest is missing —
    src/pipeline/orchestrator.py's mockup-upload step degrades gracefully to
    zero extra mockups when none are configured, so a missing manifest
    shouldn't block the rest of the pipeline."""
    if not path.exists():
        return []
    data = json.loads(path.read_text())
    return MockupTemplateManifest.model_validate(data).templates
