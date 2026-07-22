"""Printify API client: image upload, catalog variants, product create/update/publish.

Endpoint/auth/request shape per IMPLEMENTATION.md §6 (verify against
https://developers.printify.com if Printify changes their contract).

Retry policy covers only transient failures (429/5xx) — same shape as
src/clients/ideogram.py. 401/403 and 400/422 are never retried (auth
failures and rejected payloads are terminal, not transient).

Draft-by-default: ProductSpec.is_draft defaults to True, and create_product()
is the ONLY thing that calls publish_product() in this pipeline — it does so
*itself*, internally, when the caller sets is_draft=False; nothing else
should ever call publish_product() a second time on the same product.
That second-call pattern used to exist in src/pipeline/orchestrator.py's
_publish_to_printify() (both as the original 2026-07-14 incident, where it
ran unconditionally regardless of is_draft and produced an active,
purchasable Etsy listing during a supposedly-safe draft test, and again as a
redundant call for a real publish, removed 2026-07-21 after it started
intermittently failing with "Product is disabled for editing" (code 8252) —
Printify locks a product once its own internal publish_product() call
(inside create_product()) has already run, so a second explicit call from
the orchestrator was both pointless and occasionally rejected). The real
safety gate is orchestrator.py's `printify_draft` parameter (threaded from
run_daily()/the CLI's --printify-draft flag), which is set onto
ProductSpec.is_draft and is the only thing that decides whether
create_product() publishes. If you're adding a new caller of this client,
never call publish_product() explicitly after create_product() — it either
already happened (is_draft=False) or was correctly skipped (is_draft=True).

Mockups (2026-07-12): `get_product_mockups()`/`wait_for_mockups()` surface
the `images` array Printify auto-generates per product (product shot,
lifestyle scenes, etc.) — see their docstrings for the verified (against
Printify's public OpenAPI spec) shape and, critically, for what is NOT
possible: there is no documented endpoint or request field to select a
*subset* of Printify's auto-generated mockups. `publish_product()`'s
`mockup_image_ids` parameter is an audit-trail hook for a caller that wants
one (recorded onto `PublishedListingRecord` if a caller has real mockup data
at the point it calls publish_product()) — not a real Printify request
parameter, and not currently exercised by anything in this pipeline since
create_product()'s internal call happens before any mockups exist yet.
"""

import asyncio
import base64
import json
import logging
import random
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx

from src.models.printify import (
    CreatedProduct,
    MugVariant,
    OrderLineItem,
    PersonalizationConfig,
    PrintifyOrder,
    ProductImage,
    ProductSpec,
    UploadedImage,
    VariantPlaceholder,
)

logger = logging.getLogger(__name__)

BASE_URL = "https://api.printify.com/v1"
ERRORS_DIR = Path("logs/errors")

MAX_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_FACTOR = 2.0
JITTER_FRACTION = 0.2
RETRYABLE_STATUS = {429, 500, 502, 503, 504}

# Body flags for publish_product() — any field set to False will NOT sync to
# Etsy on that call. All-true is the sensible default; the orchestrator only
# needs to override this for partial re-syncs (e.g. price-only updates).
DEFAULT_PUBLISH_FLAGS = {
    "title": True,
    "description": True,
    "images": True,
    "variants": True,
    "tags": True,
    "keyFeatures": True,
    "shipping_template": True,
}


class PrintifyError(Exception):
    """Base for all Printify client errors. Callers should catch this (not
    HTTP-specific exceptions) and skip/retry-next-run — never crash the pipeline."""


class PrintifyAuthError(PrintifyError):
    """401/403 — bad or missing API key. Never retried."""


class PrintifyValidationError(PrintifyError):
    """400/422 — Printify rejected the payload itself. Never retried; surfaces
    the API's own validation message so the caller can fix the spec."""


class PrintifyRateLimitError(PrintifyError):
    """429 that persisted through every retry."""


def _personalization_payload(config: PersonalizationConfig) -> dict:
    """Builds the PUT body for configure_personalization().

    UNVERIFIED SHAPE: Printify's public docs do not fully specify the
    personalization/options schema as of build time. This `print_details.
    personalization` block is a best-effort guess based on the general shape
    Printify uses elsewhere (nested print_details on the product). It has NOT
    been validated against a real create+update round-trip.

    Before depending on this in production:
    - Create a real (draft) product against the sandbox/live API, PUT this
      payload, then GET the product back and diff what actually stuck.
    - Track C (dropdown → Etsy variation) in particular may require the
      dropdown to be expressed via the product's top-level `options` /
      `variants` arrays (Etsy-side variations) rather than — or in addition
      to — this personalization block. `dropdown_options` is included here
      as a first guess only; do not assume it round-trips correctly.
    """
    personalization: dict = {
        "enabled": config.enabled,
        "input_label": config.field_name,
        "max_chars": config.max_chars,
        "placement": {
            "x": config.placement_zone.x,
            "y": config.placement_zone.y,
            "width": config.placement_zone.width,
            "font_family": config.placement_zone.font_family,
            "alignment": config.placement_zone.alignment,
        },
    }
    if config.dropdown_options:
        personalization["dropdown_options"] = config.dropdown_options
    return {"print_details": {"personalization": personalization}}


class PrintifyClient:
    def __init__(
        self,
        api_key: str,
        shop_id: str,
        blueprint_id: int,
        provider_id: int,
        timeout: int = 30,
    ):
        if not api_key:
            raise PrintifyAuthError("PRINTIFY_API_KEY is not set (check .env)")
        self.api_key = api_key
        self.shop_id = shop_id
        self.blueprint_id = blueprint_id
        self.provider_id = provider_id
        self.timeout = timeout
        self._variants_cache: Optional[list[MugVariant]] = None

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}"}

    async def upload_image(self, local_path: Path, file_name: str) -> UploadedImage:
        contents = base64.b64encode(local_path.read_bytes()).decode("ascii")
        data = await self._request(
            "POST", "/uploads/images.json", json={"file_name": file_name, "contents": contents}
        )
        return UploadedImage(
            id=data["id"], file_name=data["file_name"], preview_url=data.get("preview_url")
        )

    async def get_variants(self) -> list[MugVariant]:
        """Cached per client instance — mug catalog variants rarely change."""
        if self._variants_cache is not None:
            return self._variants_cache

        path = (
            f"/catalog/blueprints/{self.blueprint_id}"
            f"/print_providers/{self.provider_id}/variants.json"
        )
        data = await self._request("GET", path)
        variants = [
            MugVariant(
                id=v["id"],
                title=v["title"],
                options=v.get("options") or {},
                placeholders=[
                    VariantPlaceholder(
                        position=p["position"], height=p.get("height"), width=p.get("width")
                    )
                    for p in v.get("placeholders", [])
                ],
            )
            for v in data.get("variants", [])
        ]
        self._variants_cache = variants
        return variants

    async def create_product(self, product_spec: ProductSpec) -> CreatedProduct:
        body = {
            "title": product_spec.title,
            "description": product_spec.description,
            "tags": product_spec.tags,
            "blueprint_id": product_spec.blueprint_id,
            "print_provider_id": product_spec.print_provider_id,
            "variants": [v.model_dump() for v in product_spec.variants],
            "print_areas": [pa.model_dump() for pa in product_spec.print_areas],
        }
        data = await self._request("POST", f"/shops/{self.shop_id}/products.json", json=body)
        product_id = str(data["id"])

        if not product_spec.is_draft:
            await self.publish_product(product_id)

        return CreatedProduct(
            id=product_id,
            title=data.get("title", product_spec.title),
            is_draft=product_spec.is_draft,
        )

    async def update_product(self, product_id: str, updates: dict) -> None:
        await self._request(
            "PUT", f"/shops/{self.shop_id}/products/{product_id}.json", json=updates
        )

    async def publish_product(
        self,
        product_id: str,
        mockup_image_ids: Optional[list[str]] = None,
        publish_flags: Optional[dict] = None,
    ) -> None:
        """POSTs the publish trigger. `publish_flags` are Printify's real
        request body — verified against Printify's public OpenAPI spec, each
        value is a per-field boolean toggle for what syncs to the sales
        channel (`DEFAULT_PUBLISH_FLAGS` turns everything on, including
        `images`, which syncs Printify's whole auto-generated mockup set).

        `mockup_image_ids` is NOT sent to Printify — verified against the
        same spec, the publish endpoint has no field for selecting a subset
        of mockups (nor does product create/update); every image in the
        product's `images` array syncs wholesale when the `images` flag is
        on. This parameter exists purely so the orchestrator can record
        which mockups (see `get_product_mockups()`'s `.src` URLs) were live
        at publish time onto `PublishedListingRecord.mockup_image_urls` — an
        audit trail, not a curation mechanism. Logged, not discarded, so
        that trail isn't silently lost if a caller passes it.
        """
        if mockup_image_ids:
            logger.info(
                "Publishing product %s with %d mockup(s) on record: %s",
                product_id,
                len(mockup_image_ids),
                mockup_image_ids,
            )
        flags = publish_flags if publish_flags is not None else DEFAULT_PUBLISH_FLAGS
        await self._request(
            "POST", f"/shops/{self.shop_id}/products/{product_id}/publish.json", json=flags
        )

    async def get_product(self, product_id: str) -> dict:
        return await self._request(
            "GET", f"/shops/{self.shop_id}/products/{product_id}.json"
        )

    async def get_product_mockups(self, product_id: str) -> list[ProductImage]:
        """Parses the `images` array off `get_product()`'s raw response into
        typed `ProductImage`s — Printify auto-generates these (product shot,
        lifestyle scenes, etc.) as soon as the product exists; there is no
        separate "fetch mockups" endpoint (verified against Printify's
        public OpenAPI spec — no path or schema anywhere mentions "mockup").
        May return an empty list immediately after `create_product()` if
        generation hasn't finished yet — see `wait_for_mockups()`."""
        data = await self.get_product(product_id)
        return [
            ProductImage(
                src=img["src"],
                variant_ids=img.get("variant_ids") or [],
                position=img.get("position") or "",
                is_default=img.get("is_default", False),
            )
            for img in data.get("images", [])
        ]

    async def wait_for_mockups(
        self,
        product_id: str,
        min_count: int = 5,
        max_attempts: int = 8,
        delay_seconds: float = 10.0,
    ) -> list[ProductImage]:
        """Polls `get_product_mockups()` until at least `min_count` mockups
        are present or `max_attempts` is exhausted — Printify generates
        mockups asynchronously after product creation, and confirmed
        real-world behavior is that the full set takes ~45-60s to render
        regardless of product type, with partial (often single-image) sets
        visible in the meantime. Sleeps *before* each check (the array is
        reliably empty/partial for the first several seconds, so checking
        immediately just burns an attempt) and requires `min_count` (default
        5, matching this shop's typical full mockup set) rather than
        stopping at the first non-empty result. Default budget is 8 × 10s =
        80s, comfortably past the observed 45-60s render window. Never
        raises: returns whatever was last fetched (possibly a partial set)
        if generation never finishes in time, so a slow mockup pipeline
        degrades the listing's photo count rather than blocking or crashing
        the publish."""
        mockups: list[ProductImage] = []
        for _ in range(max_attempts):
            await asyncio.sleep(delay_seconds)
            mockups = await self.get_product_mockups(product_id)
            if len(mockups) >= min_count:
                return mockups
        return mockups

    async def wait_for_etsy_sync(
        self,
        product_id: str,
        max_attempts: int = 6,
        delay_seconds: float = 10.0,
    ) -> Optional[dict]:
        """Polls `get_product()` until its `external` field (the synced Etsy
        listing — `{"id": ..., "handle": ..., ...}`) appears, or gives up
        after the budget. Printify's sync to a connected sales channel is
        asynchronous, not immediate at publish time — confirmed live
        2026-07-14/16 while investigating the mockup-upload pipeline (see
        `PublishedListingRecord.etsy_url`'s docstring in
        src/pipeline/orchestrator.py, which already documented this).
        Never raises: a slow or failed Etsy sync degrades the mockup-upload
        step (see `PipelineOrchestrator._upload_mockups_to_etsy`) to zero
        extra photos rather than blocking or crashing the publish. Default
        budget is 6 × 10s = 60s."""
        for _ in range(max_attempts):
            await asyncio.sleep(delay_seconds)
            data = await self.get_product(product_id)
            external = data.get("external")
            if external and external.get("id"):
                return external
        return None

    async def list_orders(self, limit: int = 100) -> list[PrintifyOrder]:
        """GET /shops/{shop_id}/orders.json — used by Sales Analyst (Agent 6)
        for weekly revenue cross-referencing.

        UNVERIFIED SHAPE (same caveat as `_personalization_payload` above):
        Printify's public docs describe a paginated envelope (top-level
        `data` list) where each line item's *sale* price lives under
        `line_items[].metadata.price` (cents) — `line_items[].cost` is print
        cost, not revenue. Not yet validated against a real order round-trip;
        verify against `data.get("data", [])` before trusting this in
        production, same as the personalization payload note.
        """
        data = await self._request("GET", f"/shops/{self.shop_id}/orders.json?limit={limit}")
        orders = []
        for raw in data.get("data", []):
            line_items = [
                OrderLineItem(
                    product_id=str(li["product_id"]),
                    quantity=li.get("quantity", 1),
                    price_cents=(li.get("metadata") or {}).get("price"),
                )
                for li in raw.get("line_items", [])
            ]
            orders.append(
                PrintifyOrder(
                    id=str(raw["id"]),
                    status=raw.get("status", ""),
                    created_at=raw["created_at"],
                    line_items=line_items,
                )
            )
        return orders

    async def configure_personalization(
        self, product_id: str, config: PersonalizationConfig
    ) -> None:
        await self.update_product(product_id, _personalization_payload(config))

    async def _request(self, method: str, path: str, json: Optional[dict] = None) -> dict:
        url = f"{BASE_URL}{path}"
        attempt = 1
        while True:
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    resp = await client.request(method, url, json=json, headers=self._headers())
            except httpx.HTTPError as exc:
                if attempt >= MAX_ATTEMPTS:
                    self._log_error(
                        f"Printify {method} {path} failed after {attempt} attempts: {exc}"
                    )
                    raise PrintifyError(f"Printify request failed: {exc}") from exc
                await self._sleep_backoff(attempt)
                attempt += 1
                continue

            if resp.status_code in (401, 403):
                raise PrintifyAuthError(
                    f"Printify auth failed: HTTP {resp.status_code} — {resp.text[:200]}"
                )
            if resp.status_code in (400, 422):
                raise PrintifyValidationError(self._extract_error_message(resp))
            if resp.status_code in RETRYABLE_STATUS:
                if attempt >= MAX_ATTEMPTS:
                    self._log_error(
                        f"Printify {method} {path} failed after {attempt} attempts: "
                        f"HTTP {resp.status_code} — {resp.text[:200]}"
                    )
                    if resp.status_code == 429:
                        raise PrintifyRateLimitError(
                            f"Printify rate-limited after {attempt} attempts"
                        )
                    raise PrintifyError(
                        f"Printify HTTP {resp.status_code} after {attempt} attempts: "
                        f"{resp.text[:200]}"
                    )
                await self._sleep_backoff(attempt)
                attempt += 1
                continue
            if resp.status_code >= 400:
                self._log_error(
                    f"Printify {method} {path} failed: HTTP {resp.status_code} — "
                    f"{resp.text[:200]}"
                )
                raise PrintifyError(f"Printify HTTP {resp.status_code}: {resp.text[:200]}")

            if not resp.content:
                return {}
            try:
                return resp.json()
            except ValueError as exc:
                raise PrintifyError(f"Printify non-JSON response: {exc}") from exc

    async def _sleep_backoff(self, attempt: int) -> None:
        delay = BACKOFF_BASE_SECONDS * (BACKOFF_FACTOR ** (attempt - 1))
        jitter = delay * random.uniform(-JITTER_FRACTION, JITTER_FRACTION)
        await asyncio.sleep(max(delay + jitter, 0.0))

    @staticmethod
    def _extract_error_message(resp) -> str:
        try:
            data = resp.json()
        except ValueError:
            return resp.text[:200]
        if isinstance(data, dict):
            if data.get("errors"):
                return f"{data.get('error', 'Validation failed')}: {data['errors']}"
            for key in ("error", "message", "detail"):
                if data.get(key):
                    return str(data[key])
        return resp.text[:200]

    @staticmethod
    def _log_error(message: str) -> None:
        ERRORS_DIR.mkdir(parents=True, exist_ok=True)
        log_path = ERRORS_DIR / f"printify_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "client": "printify",
            "message": message,
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        logger.error(message)
