from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field, field_validator


class UploadedImage(BaseModel):
    id: str
    file_name: str
    preview_url: Optional[str] = None


class VariantPlaceholder(BaseModel):
    position: str  # "front" | "back"
    height: Optional[int] = None
    width: Optional[int] = None


class MugVariant(BaseModel):
    id: int
    title: str
    options: dict[str, str] = Field(default_factory=dict)
    placeholders: list[VariantPlaceholder] = Field(default_factory=list)


class VariantConfig(BaseModel):
    id: int
    price: int  # cents
    is_enabled: bool = True


class PlaceholderImage(BaseModel):
    id: str  # UploadedImage.id
    x: float = 0.5
    y: float = 0.5
    scale: float = 1.0
    # Printify's OpenAPI schema (developers.printify.com/openapi.json)
    # documents x/y/scale as "number"/"float" but angle as strictly
    # "integer" — a live publish failed with "angle must be an integer"
    # (code 8150) because model_dump() -> json.dumps() serializes a Python
    # float 0.0 as JSON `0.0`, which Printify's validator rejects even
    # though it's numerically a whole number. `angle` is never set to
    # anything but this literal default anywhere in the codebase (no
    # rotation logic exists yet), so a plain `int` is the clean fix — no
    # serializer needed unless variable rotation math is added later.
    angle: int = 0


class PrintAreaPlaceholder(BaseModel):
    position: str  # "front" | "back"
    images: list[PlaceholderImage]


class PrintArea(BaseModel):
    variant_ids: list[int]
    placeholders: list[PrintAreaPlaceholder]


class ProductSpec(BaseModel):
    title: str
    description: str
    tags: list[str]
    blueprint_id: int
    print_provider_id: int
    variants: list[VariantConfig]
    print_areas: list[PrintArea]
    is_draft: bool = False

    @field_validator("tags")
    @classmethod
    def max_13_tags(cls, v: list[str]) -> list[str]:
        if len(v) > 13:
            raise ValueError(f"tags must have at most 13 items, got {len(v)}")
        return v


class CreatedProduct(BaseModel):
    id: str
    title: str
    is_draft: bool


class ProductImage(BaseModel):
    """One entry in a product's `images` array (auto-generated mockups —
    product shot, lifestyle scenes, etc.) — see `PrintifyClient.get_product_mockups()`.
    Shape verified against Printify's public OpenAPI spec
    (developers.printify.com/openapi.json): `src`/`variant_ids`/`position`/
    `is_default` are the only documented fields — there is no per-image `id`,
    and no field for selecting/deselecting individual mockups (see that
    method's docstring for what that means for mockup curation)."""

    src: str
    variant_ids: list[int] = Field(default_factory=list)
    position: str = ""
    is_default: bool = False


class PlacementZone(BaseModel):
    x: float
    y: float
    width: float
    font_family: str = "condensed_sans"
    alignment: str = "center"


class PersonalizationConfig(BaseModel):
    """PUT payload shape is best-effort — see `_personalization_payload()` in
    src/clients/printify.py for the uncertainty this carries (Track B/C)."""

    enabled: bool
    field_name: str = "Name"
    max_chars: int = 20
    placement_zone: PlacementZone
    dropdown_options: Optional[list[str]] = None


class OrderLineItem(BaseModel):
    """Shape is best-effort — see `PrintifyClient.list_orders()` for the same
    kind of unverified-against-a-live-order caveat as `PersonalizationConfig`
    above. `price_cents` is the per-unit sale price (Printify's documented
    `line_items[].metadata.price`), not `cost` (print cost, not revenue)."""

    product_id: str
    quantity: int = 1
    price_cents: Optional[int] = None


class PrintifyOrder(BaseModel):
    id: str
    status: str
    created_at: datetime
    line_items: list[OrderLineItem] = Field(default_factory=list)

    @property
    def revenue_usd(self) -> float:
        cents = sum((li.price_cents or 0) * li.quantity for li in self.line_items)
        return round(cents / 100, 2)
