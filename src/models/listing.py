from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

from src.models.design import DesignBrief, PersonalizationZone

# "none" (added 2026-07-10): the design is not personalized at all — rolled
# per-lane per-design against LaneConfig.personalization.personalization_probability
# in src/pipeline/orchestrator.py. No Pillow overlay, no Track A variants, no
# Printify personalization config.
PersonalizationTrack = Literal["fixed", "overlay", "dropdown_overlay", "none"]


class KeywordAllocation(BaseModel):
    primary: str
    secondary: list[str]
    long_tails: list[str]
    attributes: dict[str, str] = Field(default_factory=dict)
    rationale: str
    # True when Claude's structured-output call failed/hallucinated and this
    # allocation came from SeoAgent's deterministic top-N-by-score fallback
    # instead — see call_claude_structured_with_fallback in src/agents/base.py.
    degraded: bool = False

    @field_validator("secondary")
    @classmethod
    def exactly_two_secondary(cls, v: list[str]) -> list[str]:
        if len(v) != 2:
            raise ValueError(f"secondary must have exactly 2 items, got {len(v)}")
        return v

    @field_validator("long_tails")
    @classmethod
    def exactly_five_long_tails(cls, v: list[str]) -> list[str]:
        if len(v) != 5:
            raise ValueError(f"long_tails must have exactly 5 items, got {len(v)}")
        return v


class PersonalizationSettings(BaseModel):
    track: PersonalizationTrack
    fixed_variant_names: Optional[list[str]] = None
    overlay_zone: Optional[PersonalizationZone] = None
    dropdown_name: Optional[str] = None
    dropdown_options: Optional[list[str]] = None


class ListingContent(BaseModel):
    title: str
    description: str
    tags: list[str]
    attributes: dict[str, str] = Field(default_factory=dict)
    recommended_price_usd: float
    # None only for personalization_track == "none" — there is nothing to
    # configure (no Pillow overlay, no Track A variants, no Printify
    # personalization payload) for a non-personalized design.
    personalization_settings: Optional[PersonalizationSettings]
    # True when Claude's structured-output call failed and this content came
    # from ListingWriterAgent's deterministic `_fallback_raw()` template
    # instead — see call_claude_structured_with_fallback in src/agents/base.py.
    degraded: bool = False

    @field_validator("title")
    @classmethod
    def title_length(cls, v: str) -> str:
        if len(v) > 140:
            raise ValueError(f"title must be <=140 chars, got {len(v)}")
        return v

    @field_validator("tags")
    @classmethod
    def tag_rules(cls, v: list[str]) -> list[str]:
        if len(v) != 13:
            raise ValueError(f"tags must have exactly 13 items, got {len(v)}")
        for tag in v:
            if len(tag) > 20:
                raise ValueError(f"tag {tag!r} exceeds 20 chars")
            if " " not in tag:
                raise ValueError(f"tag {tag!r} is a single word (wasted slot)")
        return v


class ListingWriterInput(BaseModel):
    approved_image_path: str
    design_brief: DesignBrief
    keyword_allocation: KeywordAllocation
    lane: str
    personalization_track: PersonalizationTrack
