from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class DesignMetric(BaseModel):
    listing_id: str
    lane: str
    impressions: int = 0
    clicks: int = 0
    sales: int = 0
    revenue_usd: float = 0.0
    days_live: int = 0
    personalization_track: Optional[str] = None  # "fixed" | "overlay" | "dropdown_overlay"
    ctr_pct: Optional[float] = None
    verdict: Optional[str] = None  # e.g. "converting", "kill_candidate"


class KeywordMetric(BaseModel):
    term: str
    lane: str
    impressions: int = 0
    ctr_pct: Optional[float] = None
    conversions: int = 0
    performance: Optional[str] = None  # "over_performing" | "under_performing"


class SeoFeedback(BaseModel):
    over_performing_keywords: list[str] = Field(default_factory=list)
    under_performing_keywords: list[str] = Field(default_factory=list)
    notes: str = ""


class SalesAnalystInput(BaseModel):
    lookback_days: int = 7
    published_listings_path: str = "output/published"
    # None means "use real wall-clock time" (production default). Tests pass a
    # fixed value so days-live/lookback-window math is deterministic instead
    # of racing the actual clock.
    current_time: Optional[datetime] = None


class SalesAnalystOutput(BaseModel):
    design_performance: list[DesignMetric] = Field(default_factory=list)
    keyword_performance: list[KeywordMetric] = Field(default_factory=list)
    kill_list: list[str] = Field(default_factory=list)
    seo_feedback_packet: SeoFeedback
    concept_direction_notes: str = ""
    generated_at: datetime = Field(default_factory=datetime.utcnow)
