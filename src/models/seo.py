from datetime import datetime
from typing import TYPE_CHECKING, Literal, Optional

from pydantic import BaseModel, Field, RootModel

if TYPE_CHECKING:
    from src.models.design import DesignBrief

Season = Literal["spring", "summer", "fall", "winter"]


class KeywordBankEntry(BaseModel):
    term: str
    autocomplete_rank: int
    result_count: int
    top_titles: list[str] = Field(default_factory=list)
    suggested_variants: list[str] = Field(default_factory=list)
    week_over_week_delta: Optional[float] = None
    score: float


class KeywordBankLane(BaseModel):
    updated_at: datetime
    keywords: list[KeywordBankEntry] = Field(default_factory=list)


class KeywordBank(RootModel[dict[str, KeywordBankLane]]):
    """Top-level dict keyed by lane name, mirroring config/keyword_bank.yaml."""

    def lane(self, name: str) -> Optional[KeywordBankLane]:
        return self.root.get(name)


class WeeklySeoInput(BaseModel):
    lanes: list[str]
    previous_bank: Optional[KeywordBank] = None
    current_season: Season
    upcoming_holidays: list[str] = Field(default_factory=list)


class WeeklySeoOutput(BaseModel):
    updated_bank: KeywordBank


class PerListingSeoInput(BaseModel):
    design_brief: "DesignBrief"
    lane: str


class TrendBrief(BaseModel):
    lane: str
    top_selling_themes: list[str] = Field(default_factory=list)
    emerging_phrases: list[str] = Field(default_factory=list)
    saturation_signals: list[str] = Field(default_factory=list)
    opportunity_gaps: list[str] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=datetime.utcnow)
    # True when Claude's structured-output call failed for this lane and this
    # brief reused the previous week's themes/phrases instead — see
    # call_claude_structured_with_fallback in src/agents/base.py.
    degraded: bool = False


class MarketResearchInput(BaseModel):
    lanes: list[str]
    previous_trend_briefs: list[TrendBrief] = Field(default_factory=list)
    keyword_bank: KeywordBank


class MarketResearchOutput(BaseModel):
    briefs: list[TrendBrief] = Field(default_factory=list)


class SeoSnapshot(BaseModel):
    week: str  # "yyyy-ww"
    captured_at: datetime = Field(default_factory=datetime.utcnow)
    bank: KeywordBank
