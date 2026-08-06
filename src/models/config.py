from pathlib import Path
from typing import Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field

Palette = Literal["woodsy", "nautical"]


# --- shop_brand.yaml ---------------------------------------------------


class VoiceConfig(BaseModel):
    tone: str
    emotional_register: str
    banned_registers: list[str] = Field(default_factory=list)
    approved_phrasings: list[str] = Field(default_factory=list)
    # 2026-07-11: "Est."/"Established"/"Since [year]"/any founding-year
    # reference — meaningless clutter on a shop selling to many buyers over
    # time. Flows into Design Concept Agent's brand-rules JSON blob
    # (src/agents/design_concept.py's _format_brand_rules); the programmatic
    # _contains_banned_year_reference() check is the fail-closed backstop.
    banned_phrasings: list[str] = Field(default_factory=list)


class DistressTexture(BaseModel):
    enabled: bool
    opacity: float
    type: str


class VisualConfig(BaseModel):
    style: str
    # Renamed from badge_variants, 2026-08-04 saying-style pivot — not
    # actually consumed by generation logic (src/agents/design_concept.py's
    # SAYING_SUBSTYLES is the real source of truth), kept here as
    # human-readable documentation that should stay in sync.
    saying_substyles: list[str] = Field(default_factory=list)
    distress_texture: DistressTexture
    banned_styles: list[str] = Field(default_factory=list)


class PaletteDef(BaseModel):
    """Hex color fields vary by palette (forest_green vs navy, etc.), so they're
    captured as extras; `used_for` is the one field common to every palette."""

    model_config = ConfigDict(extra="allow")

    used_for: list[str] = Field(default_factory=list)

    @property
    def hex_codes(self) -> dict[str, str]:
        return dict(self.model_extra or {})


class PalettesConfig(BaseModel):
    woodsy: PaletteDef
    nautical: PaletteDef


class PersonalizationZoneTypography(BaseModel):
    role: str
    style_family: str
    max_chars: int
    single_line: bool


class DecorativeTypography(BaseModel):
    role: str
    style_families: list[str] = Field(default_factory=list)
    reference_faces: list[str] = Field(default_factory=list)


class TypographyConfig(BaseModel):
    decorative: DecorativeTypography
    personalization_zone: PersonalizationZoneTypography


class CompositionPersonalizationZone(BaseModel):
    width_pct_of_badge: float
    position: str
    shape: str
    must_be_flat: bool = True


class CompositionConfig(BaseModel):
    badge_area_pct_of_mug_print_area: float
    safe_margin_pct: float
    personalization_zone: CompositionPersonalizationZone


class ShopBrand(BaseModel):
    shop_name: str
    positioning: str
    voice: VoiceConfig
    visual: VisualConfig
    palettes: PalettesConfig
    bridge_colors: list[str] = Field(default_factory=list)
    banned_colors: list[str] = Field(default_factory=list)
    typography: TypographyConfig
    composition: CompositionConfig
    etsy_ai_disclosure_line: str


# --- sport_lanes.yaml ----------------------------------------------------


class LaneDropdown(BaseModel):
    name: str
    required: bool = False
    options: Optional[list[str]] = None


class PersonalizationConfig(BaseModel):
    fixed_variants: bool
    buyer_overlay: bool
    dropdowns: list[LaneDropdown] = Field(default_factory=list)
    # Probability (2026-07-10) that a given day's design for this lane gets
    # personalized at all — rolled once per lane per design attempt in
    # src/pipeline/orchestrator.py; the complement lands on
    # PersonalizationTrack "none" (no Pillow overlay, no Track A variants, no
    # Printify personalization config). Defaults to 1.0 (always personalize)
    # so any lane/test fixture that doesn't set this explicitly keeps the
    # pre-2026-07-10 behavior unchanged.
    personalization_probability: float = Field(default=1.0, ge=0.0, le=1.0)


class LaneConfig(BaseModel):
    palette: Palette
    personalization: PersonalizationConfig
    season_peak: list[str]
    seed_search_terms: list[str]


class SportLanesConfig(BaseModel):
    lanes: dict[str, LaneConfig]
    rotation_order: list[str]


# --- model_config.yaml -----------------------------------------------------


class AgentModelConfig(BaseModel):
    model: str
    temperature: float
    max_tokens: int


class RetryConfig(BaseModel):
    max_attempts: int
    backoff_base_seconds: float
    backoff_factor: float
    retry_on_status: list[int]


class ModelConfig(BaseModel):
    agents: dict[str, AgentModelConfig]
    retry: RetryConfig


# --- fixed_name_variants.yaml ------------------------------------------


class FixedNameVariantsConfig(BaseModel):
    common_gift_names: list[str]


# --- shop_sections.yaml (2026-07-28) ----------------------------------------


class ShopSectionsConfig(BaseModel):
    """Lane -> Etsy shop_section_id (see HANDOFF.md's 2026-07-28 entry for
    the actual IDs and how they were created). Optional/best-effort, same
    posture as mockup templates: a missing file or an unmapped lane degrades
    to "skip section assignment for this listing," never fails a publish."""

    sections: dict[str, int] = Field(default_factory=dict)


# --- loaders ---------------------------------------------------------------

CONFIG_DIR = Path("config")


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if data is None:
        raise ValueError(f"Config file is empty: {path}")
    return data


def load_shop_brand(path: Path = CONFIG_DIR / "shop_brand.yaml") -> ShopBrand:
    return ShopBrand.model_validate(_load_yaml(path))


def load_sport_lanes(path: Path = CONFIG_DIR / "sport_lanes.yaml") -> SportLanesConfig:
    return SportLanesConfig.model_validate(_load_yaml(path))


def load_model_config(path: Path = CONFIG_DIR / "model_config.yaml") -> ModelConfig:
    return ModelConfig.model_validate(_load_yaml(path))


def load_fixed_name_variants(
    path: Path = CONFIG_DIR / "fixed_name_variants.yaml",
) -> FixedNameVariantsConfig:
    return FixedNameVariantsConfig.model_validate(_load_yaml(path))


def load_shop_sections(path: Path = CONFIG_DIR / "shop_sections.yaml") -> ShopSectionsConfig:
    """Returns an empty config (not an error) if the file is missing — same
    graceful-degrade posture as load_mockup_templates(), since a missing
    mapping just means new listings skip section assignment, not a pipeline
    failure."""
    if not path.exists():
        return ShopSectionsConfig()
    return ShopSectionsConfig.model_validate(_load_yaml(path))
