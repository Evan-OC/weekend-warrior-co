"""Shared `PublishedListingRecord` contract for `output/published/*.json`
files. The pipeline orchestrator (`src/pipeline/orchestrator.py`) writes one
of these per successful publish; the Sales Analyst Agent
(`src/agents/sales_analyst.py`) reads them back for weekly performance
analysis. Lives here — not in either of those modules — so both sides import
the same shape instead of one importing a model out of the other's file.
"""

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field

from src.models.design import DesignBrief
from src.models.listing import KeywordAllocation, PersonalizationTrack

logger = logging.getLogger(__name__)


class PublishedListingRecord(BaseModel):
    """One `output/published/{printify_product_id}.json` file. Keyed by
    `printify_product_id` when loaded (see `load_published_listings`), which
    is also the identifier Printify order line items reference and the one
    the orchestrator unpublishes by.

    Personalization output paths (pipeline fix — Ideogram no longer bakes a
    blank zone or a name into anything itself; see
    `src/pipeline/personalization_overlay.py`) differ by track:
    - Track A (fixed): `variant_paths` holds every pre-rendered
      `output/approved/{design_id}/variants/{name}.png`; `print_base_path`/
      `listing_photo_path` are unused (None) — one of the variants (default
      "Dad") doubles as the listing photo, so there's nothing separate to
      point at.
    - Track B/C (overlay/dropdown_overlay): `print_base_path` is the raw
      transparent badge (no name) uploaded to Printify as the print
      template; `listing_photo_path` is the same badge with a sample name
      composited on, used as the Etsy listing's main photo. `variant_paths`
      is empty.
    - Track "none" (2026-07-10): no personalization at all — `design_path`
      is the single un-personalized `output/approved/{design_id}/design.png`;
      `variant_paths` is empty, `print_base_path`/`listing_photo_path` are
      both None.

    `mockup_image_urls` (2026-07-12): the `src` URLs of every Printify
    auto-generated mockup (product shot, lifestyle scenes, etc. — see
    `PrintifyClient.get_product_mockups()`) present at publish time — an
    audit trail, not a Printify request parameter; Printify's public API has
    no documented mechanism to select a subset of its own auto-generated
    mockups (every image in the product's `images` array syncs to Etsy when
    the publish call's `images` flag is `True`).
    """

    printify_product_id: str
    etsy_url: Optional[str] = None
    lane: str
    personalization_track: PersonalizationTrack
    design_brief: DesignBrief
    keyword_allocation: KeywordAllocation
    published_at: datetime
    variant_paths: dict[str, Path] = Field(default_factory=dict)
    print_base_path: Optional[Path] = None
    listing_photo_path: Optional[Path] = None
    design_path: Optional[Path] = None
    mockup_image_urls: list[str] = Field(default_factory=list)


def load_published_listings(published_dir: Path) -> dict[str, PublishedListingRecord]:
    """Loads every `*.json` file in `published_dir` into a dict keyed by
    `printify_product_id`. A missing directory just means nothing has been
    published yet (empty dict, not an error). A file that fails to parse is
    logged and skipped — data drift (a hand-edited or half-written file), not
    fatal."""
    records: dict[str, PublishedListingRecord] = {}
    if not published_dir.exists():
        return records
    for path in sorted(published_dir.glob("*.json")):
        try:
            record = PublishedListingRecord.model_validate(json.loads(path.read_text()))
        except Exception as exc:
            logger.warning("Skipping unreadable published listing %s: %s", path, exc)
            continue
        records[record.printify_product_id] = record
    return records
