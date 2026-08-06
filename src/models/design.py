from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from pydantic import BaseModel, Field, field_validator

if TYPE_CHECKING:
    from src.models.seo import TrendBrief


class PersonalizationZone(BaseModel):
    """Geometry only — where the pipeline composites a name onto the
    finished badge afterward (Pillow overlay for Track A/listing photos,
    Printify's runtime overlay for Track B/C buyer purchases). Not something
    Ideogram renders: `src/agents/design_concept.py`'s `TEXT_RULES` requires
    every candidate to be a complete, self-contained badge with no blank
    space reserved for this."""

    width_pct_of_badge: float = 0.65
    position: str = "bottom_third"
    shape: str = "horizontal_rectangle"
    max_chars: int = 20
    single_line: bool = True
    # Per-design detected pixel Y (0-1024), set by src/agents/listing_writer.py
    # via src/pipeline/text_composition.py's personalization_zone_top_y() run
    # against this design's actual approved illustration. `position`'s fixed
    # bottom_third/center/top_third buckets were a guess at where a name
    # should land; this is measured per design instead, and is what
    # src/pipeline/orchestrator.py's _placement_zone() uses for Printify's
    # Track B/C runtime overlay when present — Pillow (Track A) and
    # Printify's overlay engine (Tracks B/C) MUST agree on position. None on
    # the concept-time PersonalizationZone (IdeogramPrompt.personalization_zone),
    # built before the image exists to measure.
    detected_bottom_y_px: Optional[int] = None


class DesignBrief(BaseModel):
    """Stub (lane + palette + theme) before a target keyword exists; fully
    populated once the Design Concept Agent runs (see IdeogramPrompt.brief)."""

    lane: str
    palette: str  # "woodsy" | "nautical"
    theme: Optional[str] = None
    occasion: Optional[str] = None
    concept_name: Optional[str] = None
    visual_description: Optional[str] = None
    seo_anchor_keyword: Optional[str] = None


class DesignConceptInput(BaseModel):
    lane: str
    palette: str  # "woodsy" | "nautical"
    brand_config: dict
    trend_brief: "TrendBrief"
    target_keyword: str
    published_history: list[str] = Field(default_factory=list)


class IdeogramPrompt(BaseModel):
    concept_name: str
    seo_anchor_keyword: str
    visual_description: str
    # Rendered directly by Ideogram (reverted 2026-07-09, see
    # src/agents/design_concept.py's module docstring) — top_text_content is
    # the main saying/joke, bottom_text_content a short supporting tag
    # (2026-08-04 saying-style pivot; previously a curved top-arc phrase and
    # bottom banner phrase for the vintage-badge style).
    top_text_content: str
    bottom_text_content: str
    palette_hex_codes: list[str]
    personalization_zone: PersonalizationZone
    ideogram_prompt_string: str
    negative_prompt: str
    lane: str
    palette: str
    # True when the Claude structured-output call failed (parse error, refusal,
    # or exhausted retries) and this concept came from DesignConceptAgent's
    # deterministic template fallback instead — see call_claude_structured_with_fallback
    # in src/agents/base.py. Lets the orchestrator log/report a degraded run
    # without skipping the lane.
    degraded: bool = False

    @property
    def brief(self) -> DesignBrief:
        return DesignBrief(
            lane=self.lane,
            palette=self.palette,
            concept_name=self.concept_name,
            visual_description=self.visual_description,
            seo_anchor_keyword=self.seo_anchor_keyword,
        )


class HardFailRule(BaseModel):
    name: str
    description: str


class ScoringRubric(BaseModel):
    dimensions: dict[str, float] = Field(
        default_factory=lambda: {
            "aesthetic_cohesion": 0.30,
            "layout_composition": 0.25,  # renamed from badge_composition, 2026-08-04 saying-style pivot
            "text_hierarchy": 0.20,
            "palette_execution": 0.15,
            "emotional_appeal": 0.10,
        }
    )


class QcInput(BaseModel):
    # Points at the raw rembg-stripped Ideogram candidate image (see
    # src/pipeline/orchestrator.py's QC call site) — text is rendered
    # directly by Ideogram (reverted 2026-07-09), so there's no separate
    # compositing step before QC. compose_final_badge() is personalization-only
    # now, applied after QC approval, not before.
    candidate_image_path: str
    original_prompt: IdeogramPrompt
    hard_fail_checklist: list[HardFailRule]
    scoring_rubric: ScoringRubric
    # What compose_final_badge() was asked to render onto this exact
    # candidate — the judge compares the image against these, not against
    # original_prompt's fields, since a design concept's canonical text
    # content lives on IdeogramPrompt.top_text_content/bottom_text_content
    # but callers (e.g. src/cli.py's ad-hoc `qc` command) may not always have
    # a real IdeogramPrompt to draw them from.
    expected_top_text: str
    expected_bottom_text: str


class QcVerdict(BaseModel):
    candidate_id: str
    hard_fail_results: dict[str, bool]
    overall_pass: bool
    quality_score: Optional[int] = None  # None if hard-failed
    dimension_scores: dict[str, int] = Field(default_factory=dict)
    rationale: str

    @field_validator("quality_score")
    @classmethod
    def score_range(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and not (0 <= v <= 100):
            raise ValueError("quality_score must be between 0 and 100")
        return v


class Candidate(BaseModel):
    candidate_id: str
    design_run_id: str
    # The COMPOSED image (illustration + top/bottom text baked in via
    # compose_final_badge(), no personalization) — what QC evaluated, and
    # what gets uploaded to Printify as the print file / copied to
    # print_base.png for every personalization track.
    image_path: str
    # The raw Ideogram illustration after rembg (no text at all) — kept so
    # the orchestrator can call compose_final_badge() again from scratch
    # once per fixed name (Track A) or with a sample name (Track B/C's
    # listing photo) without re-running Ideogram/rembg.
    illustration_path: str
    image_url: Optional[str] = None
    ideogram_prompt: IdeogramPrompt
    qc_verdict: Optional[QcVerdict] = None
    created_at: datetime = Field(default_factory=datetime.utcnow)


class ApprovedDesign(BaseModel):
    design_id: str
    lane: str
    candidate: Candidate
    personalization_track: str  # "fixed" | "overlay" | "dropdown_overlay" | "none"
    approved_at: datetime = Field(default_factory=datetime.utcnow)
    # Personalization output paths — see PublishedListingRecord in
    # src/models/published.py for the full per-track contract these mirror.
    variant_paths: dict[str, Path] = Field(default_factory=dict)
    print_base_path: Optional[Path] = None
    listing_photo_path: Optional[Path] = None
    # Track "none" only (2026-07-10): the single un-personalized design.png —
    # variant_paths/print_base_path/listing_photo_path all stay empty/None.
    design_path: Optional[Path] = None
