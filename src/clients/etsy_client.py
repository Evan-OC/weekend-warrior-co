"""Hybrid Etsy client: two independent data-source layers.

Layer A — DIY autocomplete (`suggestions_ajax.php`): no auth, no bot
protection observed. Used as the demand-proxy signal (autocomplete rank).

Layer B — Etsy Open API v3 (`openapi.etsy.com`, `x-api-key` auth): used for
the competition-proxy signal (matching-listing count + top-ranking listings).
This replaces HTML scraping of Etsy's `/search` page, which is behind
DataDome bot protection that a plain HTTP client cannot pass (verified: 403
CAPTCHA challenge even with browser-realistic headers, a warmed session
cookie, and TLS-fingerprint impersonation via curl_cffi). Headless-browser
automation or a paid unlocker service could probably get past it, but both
are a heavier architectural commitment than a "free DIY scraper" — the
official API is the right fix instead.

Cache backend: SQLite via the stdlib `sqlite3` module, one file at
`logs/etsy_cache/cache.sqlite3`, single table keyed by a namespaced string
(`autocomplete:{term}`, `listings:{term}:{limit}:{sort_on}`) so the two
layers can never read each other's cached rows. Chosen over per-query JSON
files for simpler TTL queries and no directory-listing overhead at ~200
rows/week.
"""

import asyncio
import base64
import hashlib
import http.server
import json
import logging
import os
import random
import secrets
import sqlite3
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# Every URL, query param name, and response-field name either layer depends
# on lives here. If Etsy changes shape, this is the one place to edit.
PATTERNS = {
    "autocomplete_url": "https://www.etsy.com/suggestions_ajax.php",
    "autocomplete_query_param": "search_query",
    "autocomplete_response_key": "results",
    "autocomplete_item_query_key": "query",
    "autocomplete_item_shop_flag_key": "shop_suggestion_item",
    "api_base_url": "https://openapi.etsy.com/v3/application",
    "listings_active_path": "/listings/active",
    "listings_count_key": "count",
    "listings_results_key": "results",
}

# Layer B is OAuth 2.0 Authorization Code + PKCE (Etsy requires PKCE; see
# run_oauth_authorization_flow() and EtsyClient._get_access_token()).
OAUTH_AUTHORIZE_URL = "https://www.etsy.com/oauth/connect"
OAUTH_TOKEN_URL = "https://api.etsy.com/v3/public/oauth/token"
OAUTH_REDIRECT_URI = "http://localhost:8000/callback"
# listings_r covers the SEO Agent; shops_r + transactions_r are requested now
# so the same one-time authorization also covers Sales Analyst (Agent 6) later.
# listings_w added 2026-07-16 for upload_listing_image() — mockup photos need
# to reach the Etsy listing directly since Printify's own `images` field was
# verified live to be read-only/unwritable (see
# src/pipeline/mockup_compositor.py).
# shops_w added 2026-07-28 for create_shop_section()/update_listing_section()
# (src/clients/etsy_client.py) — organizing listings into per-lane shop
# sections. Verified live: a create-section call with the old token set
# failed 403 "Access token lacks scope for this request (requires scope:
# shops_w)" before this was added.
# Adding a scope changes what the OAuth consent screen asks the user to
# approve, so this requires re-running run_oauth_authorization_flow() (a
# one-time, interactive step) even if tokens already exist from before.
OAUTH_SCOPES = ["listings_r", "listings_w", "shops_r", "shops_w", "transactions_r"]

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:127.0) Gecko/20100101 Firefox/127.0",
]

CacheSource = Literal["live", "cache", "unavailable"]


class EtsyClientError(Exception):
    """Internal — raised by the live-fetch helpers, always caught by the
    public methods and converted into a fail-closed (cache/unavailable) result."""


class AutocompleteResult(BaseModel):
    query: str
    suggestions: list[str] = Field(default_factory=list)
    fetched_at: datetime
    source: CacheSource


class EtsyListing(BaseModel):
    listing_id: Optional[int] = None
    title: str = ""
    tags: list[str] = Field(default_factory=list)
    price_amount: Optional[float] = None
    price_currency: Optional[str] = None
    num_favorers: Optional[int] = None


class ListingsSearchResult(BaseModel):
    query: str
    count: Optional[int] = None  # total matching listings; None means "unknown", never fake 0
    results: list[EtsyListing] = Field(default_factory=list)
    fetched_at: datetime
    source: CacheSource


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class EtsyClient:
    def __init__(
        self,
        etsy_api_key: Optional[str] = None,
        etsy_shared_secret: Optional[str] = None,
        cache_path: Path = Path("logs/etsy_cache/cache.sqlite3"),
        state_path: Path = Path("state/etsy_client_state.json"),
        token_path: Path = Path("state/etsy_tokens.json"),
        weekly_query_cap: Optional[int] = None,
        delay_range: tuple[float, float] = (2.0, 3.5),
        cache_ttl_hours: int = 168,
        timeout_seconds: float = 15.0,
    ):
        self.etsy_api_key = etsy_api_key or os.environ.get("ETSY_API_KEY")
        self.etsy_shared_secret = etsy_shared_secret or os.environ.get("ETSY_SHARED_SECRET")
        self.cache_path = cache_path
        self.state_path = state_path
        self.token_path = token_path
        self.weekly_query_cap = weekly_query_cap or int(os.environ.get("WEEKLY_QUERY_CAP", "200"))
        self.delay_range = delay_range
        self.cache_ttl_hours = cache_ttl_hours
        self.timeout_seconds = timeout_seconds
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_cache_db()

    # --- cache (SQLite) ---------------------------------------------------

    def _init_cache_db(self) -> None:
        with sqlite3.connect(self.cache_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cache (
                    cache_key TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    fetched_at TEXT NOT NULL
                )
                """
            )

    def _cache_get(self, cache_key: str) -> Optional[dict]:
        with sqlite3.connect(self.cache_path) as conn:
            row = conn.execute(
                "SELECT payload, fetched_at FROM cache WHERE cache_key = ?", (cache_key,)
            ).fetchone()
        if row is None:
            return None
        payload, fetched_at = row
        data = json.loads(payload)
        data["fetched_at"] = fetched_at
        return data

    def _cache_set(self, cache_key: str, payload: dict, fetched_at: datetime) -> None:
        with sqlite3.connect(self.cache_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO cache (cache_key, payload, fetched_at) VALUES (?, ?, ?)",
                (cache_key, json.dumps(payload), fetched_at.isoformat()),
            )

    def _is_fresh(self, fetched_at_iso: str) -> bool:
        fetched_at = datetime.fromisoformat(fetched_at_iso)
        return _utcnow() - fetched_at < timedelta(hours=self.cache_ttl_hours)

    @staticmethod
    def _autocomplete_cache_key(term: str) -> str:
        return f"autocomplete:{term.strip().lower()}"

    @staticmethod
    def _listings_cache_key(term: str, limit: int, sort_on: str) -> str:
        return f"listings:{term.strip().lower()}:{limit}:{sort_on}"

    # --- weekly query cap (state file) -------------------------------------

    @staticmethod
    def _current_week_key() -> str:
        year, week, _ = datetime.now(timezone.utc).isocalendar()
        return f"{year}-W{week:02d}"

    def _load_state(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text())
        return {"week_key": self._current_week_key(), "queries_used": 0}

    def _quota_available(self) -> bool:
        state = self._load_state()
        if state["week_key"] != self._current_week_key():
            return True
        return state["queries_used"] < self.weekly_query_cap

    def _increment_quota(self) -> None:
        state = self._load_state()
        current_week = self._current_week_key()
        if state["week_key"] != current_week:
            state = {"week_key": current_week, "queries_used": 0}
        state["queries_used"] += 1
        self.state_path.write_text(json.dumps(state))

    # --- politeness ---------------------------------------------------------

    @staticmethod
    def _random_user_agent() -> str:
        return random.choice(USER_AGENTS)

    async def _polite_delay(self) -> None:
        await asyncio.sleep(random.uniform(*self.delay_range))

    # --- Layer A: autocomplete (DIY, no auth) -------------------------------

    async def _fetch_autocomplete_live(self, term: str) -> list[str]:
        headers = {
            "User-Agent": self._random_user_agent(),
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "en-US,en;q=0.9",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"https://www.etsy.com/search?q={quote(term)}",
        }
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            resp = await client.get(
                PATTERNS["autocomplete_url"],
                params={PATTERNS["autocomplete_query_param"]: term},
                headers=headers,
            )
        if resp.status_code >= 400:
            raise EtsyClientError(f"autocomplete HTTP {resp.status_code} for {term!r}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise EtsyClientError(f"autocomplete non-JSON response for {term!r}") from exc

        items = data.get(PATTERNS["autocomplete_response_key"], [])
        suggestions = [
            item[PATTERNS["autocomplete_item_query_key"]]
            for item in items
            if isinstance(item.get(PATTERNS["autocomplete_item_query_key"]), str)
            and not item.get(PATTERNS["autocomplete_item_shop_flag_key"])
        ]
        return suggestions

    async def autocomplete(self, term: str) -> AutocompleteResult:
        cache_key = self._autocomplete_cache_key(term)
        cached = self._cache_get(cache_key)
        if cached and self._is_fresh(cached["fetched_at"]):
            return AutocompleteResult(
                query=term, suggestions=cached["suggestions"], fetched_at=cached["fetched_at"], source="cache"
            )

        if not self._quota_available():
            logger.warning("Weekly Etsy query cap reached; skipping live autocomplete(%r)", term)
            if cached:
                return AutocompleteResult(
                    query=term, suggestions=cached["suggestions"], fetched_at=cached["fetched_at"], source="cache"
                )
            return AutocompleteResult(query=term, suggestions=[], fetched_at=_utcnow(), source="unavailable")

        try:
            await self._polite_delay()
            suggestions = await self._fetch_autocomplete_live(term)
            self._increment_quota()
            fetched_at = _utcnow()
            self._cache_set(cache_key, {"query": term, "suggestions": suggestions}, fetched_at)
            return AutocompleteResult(query=term, suggestions=suggestions, fetched_at=fetched_at, source="live")
        except Exception as exc:  # noqa: BLE001 — fail closed, never crash the pipeline
            logger.warning("Etsy autocomplete live fetch failed for %r: %s", term, exc)
            if cached:
                return AutocompleteResult(
                    query=term, suggestions=cached["suggestions"], fetched_at=cached["fetched_at"], source="cache"
                )
            return AutocompleteResult(query=term, suggestions=[], fetched_at=_utcnow(), source="unavailable")

    def _composite_client_id(self) -> str:
        if not self.etsy_api_key or not self.etsy_shared_secret:
            raise EtsyClientError("ETSY_API_KEY and ETSY_SHARED_SECRET must both be set (check .env)")
        return f"{self.etsy_api_key}:{self.etsy_shared_secret}"

    # --- OAuth token storage + refresh -------------------------------------
    # Unused by search_listings() (composite x-api-key alone works there,
    # verified live); reserved for Sales Analyst's private shop/order data.

    def _load_tokens(self) -> Optional[dict]:
        if not self.token_path.exists():
            return None
        return json.loads(self.token_path.read_text())

    def _save_tokens(self, token_data: dict) -> None:
        expires_at = _utcnow() + timedelta(seconds=token_data["expires_in"])
        record = {
            "access_token": token_data["access_token"],
            "refresh_token": token_data["refresh_token"],
            "expires_at": expires_at.isoformat(),
        }
        self.token_path.write_text(json.dumps(record))

    async def _get_access_token(self) -> str:
        tokens = self._load_tokens()
        if tokens is None:
            raise EtsyClientError("No Etsy OAuth tokens found — run `pipeline etsy-auth` first")

        expires_at = datetime.fromisoformat(tokens["expires_at"])
        if _utcnow() < expires_at - timedelta(seconds=60):
            return tokens["access_token"]

        # Expired (or about to be) — refresh. Etsy rotates the refresh token
        # on every use, so the response's refresh_token replaces the old one.
        # Bug fix (2026-07-19): `client_id` on OAuth token requests must be
        # the bare keystring, NOT `_composite_client_id()`'s "key:secret"
        # form — that composite is only for the x-api-key header on regular
        # API calls (verified against Etsy's own docs after the authorize
        # step failed live with "application ... not recognized" using the
        # composite value as client_id).
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            resp = await client.post(
                OAUTH_TOKEN_URL,
                json={
                    "grant_type": "refresh_token",
                    "client_id": self.etsy_api_key,
                    "refresh_token": tokens["refresh_token"],
                },
            )
        if resp.status_code >= 400:
            raise EtsyClientError(f"Etsy token refresh failed: HTTP {resp.status_code} — {resp.text[:200]}")
        new_tokens = resp.json()
        self._save_tokens(new_tokens)
        return new_tokens["access_token"]

    # --- Layer C: Etsy Open API v3, OAuth-scoped writes (2026-07-16) --------
    # Added for the SudoMock mockup pipeline: SudoMock renders images, but
    # they only reach the storefront if uploaded directly to the Etsy
    # listing — Printify's product `images` field was verified live
    # (2026-07-14) to silently reject writes, so there's no way to get
    # mockups onto Etsy via Printify. Requires the `listings_w` OAuth scope
    # (see OAUTH_SCOPES above) on top of whatever scopes an existing token
    # already has — re-run run_oauth_authorization_flow() if upload_listing_image()
    # gets a 403 on an old, narrower-scoped token.

    async def get_listing(self, listing_id: int) -> dict:
        """GET /v3/application/listings/{listing_id} — the composite x-api-key
        alone is sufficient (same public, unauthenticated-beyond-the-key shape
        as search_listings()'s /listings/active call). Used to resolve
        `shop_id` from a `listing_id` (Printify's `external.id` on a
        published product — see src/pipeline/orchestrator.py) without needing
        a separately configured Etsy shop ID anywhere."""
        url = f"{PATTERNS['api_base_url']}/listings/{listing_id}"
        headers = {"x-api-key": self._composite_client_id()}
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            resp = await client.get(url, headers=headers)
        if resp.status_code >= 400:
            raise EtsyClientError(
                f"get_listing HTTP {resp.status_code} for listing {listing_id}: {resp.text[:200]}"
            )
        try:
            return resp.json()
        except ValueError as exc:
            raise EtsyClientError(f"get_listing non-JSON response for listing {listing_id}") from exc

    async def upload_listing_image(
        self,
        shop_id: int,
        listing_id: int,
        image_bytes: bytes,
        file_name: str = "mockup.png",
        content_type: str = "image/png",
        rank: Optional[int] = None,
    ) -> dict:
        """POST /v3/application/shops/{shop_id}/listings/{listing_id}/images —
        Etsy's upload endpoint takes the image as binary multipart form data,
        NOT a URL (verified against Etsy's public API reference, 2026-07-16) —
        so callers must download a SudoMock render (or any other image URL)
        into bytes first; this method won't fetch a URL itself.
        `rank` (1-10) controls display order among the listing's photos if
        given; Etsy appends to the end if omitted. Raises EtsyClientError on
        any failure (including a 403 from a token that predates the
        `listings_w` scope) — callers should catch this and degrade the
        mockup count for this listing rather than fail the whole publish,
        same fail-open contract `wait_for_mockups()`/SudoMockClient.render_mockups()
        already follow elsewhere in this pipeline."""
        access_token = await self._get_access_token()
        headers = {
            "x-api-key": self._composite_client_id(),
            "Authorization": f"Bearer {access_token}",
        }
        files = {"image": (file_name, image_bytes, content_type)}
        data = {"rank": str(rank)} if rank is not None else None
        url = f"{PATTERNS['api_base_url']}/shops/{shop_id}/listings/{listing_id}/images"
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            resp = await client.post(url, headers=headers, files=files, data=data)
        if resp.status_code >= 400:
            raise EtsyClientError(
                f"upload_listing_image HTTP {resp.status_code} for listing {listing_id}: "
                f"{resp.text[:300]}"
            )
        try:
            return resp.json()
        except ValueError as exc:
            raise EtsyClientError(
                f"upload_listing_image non-JSON response for listing {listing_id}"
            ) from exc

    # --- Layer D: shop sections (2026-07-28) ---------------------------------
    # Organizing listings into per-lane sections in the storefront. Requires
    # the `shops_w` OAuth scope on top of whatever a token already has — same
    # re-auth requirement as listings_w above; verified live: a create-section
    # call with the old token set failed 403 "Access token lacks scope for
    # this request (requires scope: shops_w)".

    async def list_shop_sections(self, shop_id: int) -> list[dict]:
        """GET /v3/application/shops/{shop_id}/sections — read-only, works with
        the composite x-api-key alone (no shops_w needed, verified live)."""
        url = f"{PATTERNS['api_base_url']}/shops/{shop_id}/sections"
        headers = {"x-api-key": self._composite_client_id()}
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            resp = await client.get(url, headers=headers)
        if resp.status_code >= 400:
            raise EtsyClientError(f"list_shop_sections HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            return resp.json().get("results", [])
        except ValueError as exc:
            raise EtsyClientError("list_shop_sections non-JSON response") from exc

    async def create_shop_section(self, shop_id: int, title: str) -> dict:
        """POST /v3/application/shops/{shop_id}/sections — requires shops_w."""
        access_token = await self._get_access_token()
        headers = {
            "x-api-key": self._composite_client_id(),
            "Authorization": f"Bearer {access_token}",
        }
        url = f"{PATTERNS['api_base_url']}/shops/{shop_id}/sections"
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            resp = await client.post(url, headers=headers, json={"title": title})
        if resp.status_code >= 400:
            raise EtsyClientError(
                f"create_shop_section HTTP {resp.status_code} for {title!r}: {resp.text[:300]}"
            )
        try:
            return resp.json()
        except ValueError as exc:
            raise EtsyClientError(f"create_shop_section non-JSON response for {title!r}") from exc

    async def set_listing_section(self, shop_id: int, listing_id: int, shop_section_id: int) -> dict:
        """PATCH /v3/application/shops/{shop_id}/listings/{listing_id} with
        shop_section_id — the shop-scoped listing-update endpoint (same one
        used for the one-off title/description/state fixes in earlier
        sessions, see HANDOFF.md's 2026-07-21/2026-07-26 entries), now given a
        real method since section assignment is a recurring publish-time
        operation, not a one-off manual fix. Requires shops_w."""
        access_token = await self._get_access_token()
        headers = {
            "x-api-key": self._composite_client_id(),
            "Authorization": f"Bearer {access_token}",
        }
        url = f"{PATTERNS['api_base_url']}/shops/{shop_id}/listings/{listing_id}"
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            resp = await client.patch(url, headers=headers, json={"shop_section_id": shop_section_id})
        if resp.status_code >= 400:
            raise EtsyClientError(
                f"set_listing_section HTTP {resp.status_code} for listing {listing_id}: {resp.text[:300]}"
            )
        try:
            return resp.json()
        except ValueError as exc:
            raise EtsyClientError(f"set_listing_section non-JSON response for listing {listing_id}") from exc

    # --- Layer B: Etsy Open API v3 (listings/active) ------------------------

    async def _fetch_listings_live(self, term: str, limit: int, sort_on: str) -> dict:
        # Composite "{api_key}:{shared_secret}" x-api-key is sufficient for
        # this public, read-only endpoint — no OAuth bearer token needed
        # (verified live: Etsy returns real count + results with this alone).
        url = PATTERNS["api_base_url"] + PATTERNS["listings_active_path"]
        headers = {
            "x-api-key": self._composite_client_id(),
            "User-Agent": self._random_user_agent(),
        }
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            resp = await client.get(
                url, params={"keywords": term, "limit": limit, "sort_on": sort_on}, headers=headers
            )
        if resp.status_code >= 400:
            raise EtsyClientError(
                f"listings/active HTTP {resp.status_code} for {term!r}: {resp.text[:200]}"
            )
        try:
            return resp.json()
        except ValueError as exc:
            raise EtsyClientError(f"listings/active non-JSON response for {term!r}") from exc

    @staticmethod
    def _parse_listing(raw: dict) -> EtsyListing:
        price = raw.get("price") or {}
        amount = price.get("amount")
        divisor = price.get("divisor")
        price_amount = (amount / divisor) if amount is not None and divisor else None
        return EtsyListing(
            listing_id=raw.get("listing_id"),
            title=raw.get("title") or "",
            tags=raw.get("tags") or [],
            price_amount=price_amount,
            price_currency=price.get("currency_code"),
            num_favorers=raw.get("num_favorers"),
        )

    async def search_listings(
        self, term: str, limit: int = 100, sort_on: str = "score"
    ) -> ListingsSearchResult:
        cache_key = self._listings_cache_key(term, limit, sort_on)
        cached = self._cache_get(cache_key)
        if cached and self._is_fresh(cached["fetched_at"]):
            return ListingsSearchResult(
                query=term,
                count=cached["count"],
                results=cached["results"],
                fetched_at=cached["fetched_at"],
                source="cache",
            )

        if not self._quota_available():
            logger.warning("Weekly Etsy query cap reached; skipping live search_listings(%r)", term)
            if cached:
                return ListingsSearchResult(
                    query=term,
                    count=cached["count"],
                    results=cached["results"],
                    fetched_at=cached["fetched_at"],
                    source="cache",
                )
            return ListingsSearchResult(query=term, count=None, results=[], fetched_at=_utcnow(), source="unavailable")

        try:
            await self._polite_delay()
            data = await self._fetch_listings_live(term, limit, sort_on)
            self._increment_quota()
            count = data.get(PATTERNS["listings_count_key"])
            results = [self._parse_listing(r) for r in data.get(PATTERNS["listings_results_key"], [])]
            fetched_at = _utcnow()
            self._cache_set(
                cache_key,
                {"query": term, "count": count, "results": [r.model_dump() for r in results]},
                fetched_at,
            )
            return ListingsSearchResult(query=term, count=count, results=results, fetched_at=fetched_at, source="live")
        except Exception as exc:  # noqa: BLE001 — fail closed, never crash the pipeline
            logger.warning("Etsy listings/active live fetch failed for %r: %s", term, exc)
            if cached:
                return ListingsSearchResult(
                    query=term,
                    count=cached["count"],
                    results=cached["results"],
                    fetched_at=cached["fetched_at"],
                    source="cache",
                )
            return ListingsSearchResult(query=term, count=None, results=[], fetched_at=_utcnow(), source="unavailable")


# --- One-time interactive OAuth authorization (invoked via `pipeline etsy-auth`) --------


def _generate_pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


class _OAuthCallbackHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler's naming convention
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        self.server.oauth_code = params.get("code", [None])[0]  # type: ignore[attr-defined]
        self.server.oauth_state = params.get("state", [None])[0]  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<html><body><h1>Authorized. You can close this tab.</h1></body></html>")

    def log_message(self, format: str, *args) -> None:  # noqa: A002 — silence default stderr logging
        pass


def run_oauth_authorization_flow(
    api_key: Optional[str] = None,
    shared_secret: Optional[str] = None,
    redirect_uri: str = OAUTH_REDIRECT_URI,
    scopes: Optional[list[str]] = None,
    token_path: Path = Path("state/etsy_tokens.json"),
) -> dict:
    """Blocking, interactive, one-time setup: opens a local callback server,
    prints the authorization URL for the user to open in a browser, exchanges
    the returned code for tokens (Authorization Code Grant + PKCE — Etsy
    requires PKCE), and persists them to `token_path`. Returns the token record.

    Not required for the SEO Agent (search_listings() works with just the
    composite x-api-key). This is for Sales Analyst's future private
    shop/order endpoints, which plausibly need real user-consented OAuth.
    """
    api_key = api_key or os.environ.get("ETSY_API_KEY")
    shared_secret = shared_secret or os.environ.get("ETSY_SHARED_SECRET")
    if not api_key or not shared_secret:
        raise EtsyClientError("ETSY_API_KEY and ETSY_SHARED_SECRET must both be set (check .env)")
    # Bug fix (2026-07-19): `client_id` on OAuth requests (both here and in
    # the token exchange below) must be the bare keystring — verified
    # against Etsy's own docs after a live authorize attempt failed with
    # "application ... not recognized" using the composite "key:secret"
    # value (that composite is only for the x-api-key header on regular API
    # calls, e.g. search_listings()/get_listing()/upload_listing_image()).
    # `shared_secret` is still required as an input (Etsy issues it
    # alongside the keystring and other call sites need it), just not used
    # for client_id here.
    scopes = scopes or OAUTH_SCOPES

    verifier, challenge = _generate_pkce_pair()
    state = secrets.token_urlsafe(16)

    auth_params = {
        "response_type": "code",
        "client_id": api_key,
        "redirect_uri": redirect_uri,
        "scope": " ".join(scopes),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    auth_url = f"{OAUTH_AUTHORIZE_URL}?{urllib.parse.urlencode(auth_params)}"

    print("Open this URL in your browser to authorize the Etsy app:")
    print(auth_url)
    print("\nWaiting for the redirect to", redirect_uri, "...")

    parsed_redirect = urllib.parse.urlparse(redirect_uri)
    server = http.server.HTTPServer((parsed_redirect.hostname, parsed_redirect.port), _OAuthCallbackHandler)
    server.oauth_code = None  # type: ignore[attr-defined]
    server.oauth_state = None  # type: ignore[attr-defined]
    server.handle_request()  # blocks until the single redirect request arrives
    server.server_close()

    if server.oauth_state != state:  # type: ignore[attr-defined]
        raise EtsyClientError("OAuth state mismatch (possible CSRF or stale redirect) — try again")
    code = server.oauth_code  # type: ignore[attr-defined]
    if not code:
        raise EtsyClientError("No authorization code received from Etsy redirect")

    resp = httpx.post(
        OAUTH_TOKEN_URL,
        json={
            "grant_type": "authorization_code",
            "client_id": api_key,
            "redirect_uri": redirect_uri,
            "code": code,
            "code_verifier": verifier,
        },
        timeout=15.0,
    )
    if resp.status_code >= 400:
        raise EtsyClientError(f"Etsy token exchange failed: HTTP {resp.status_code} — {resp.text}")
    token_data = resp.json()

    expires_at = _utcnow() + timedelta(seconds=token_data["expires_in"])
    record = {
        "access_token": token_data["access_token"],
        "refresh_token": token_data["refresh_token"],
        "expires_at": expires_at.isoformat(),
    }
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(json.dumps(record))
    print(f"\nAuthorization successful. Tokens saved to {token_path}.")
    return record
