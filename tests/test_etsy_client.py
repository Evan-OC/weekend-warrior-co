import json
from datetime import datetime, timedelta, timezone

import pytest

import src.clients.etsy_client as etsy_client_module
from src.clients.etsy_client import EtsyClient, EtsyClientError


class _FakeResponse:
    def __init__(self, status_code=200, json_data=None, text=""):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text or (json.dumps(json_data) if json_data is not None else "")

    def json(self):
        if self._json_data is None:
            raise ValueError("no json body")
        return self._json_data


class _FakeAsyncClient:
    def __init__(self, responses, calls):
        self._responses = responses
        self._calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url, headers=None, params=None):
        self._calls.append({"method": "GET", "url": url, "headers": headers, "params": params})
        return self._responses.pop(0)

    async def post(self, url, headers=None, files=None, data=None, json=None):
        self._calls.append(
            {"method": "POST", "url": url, "headers": headers, "files": files, "data": data, "json": json}
        )
        return self._responses.pop(0)

    async def patch(self, url, headers=None, json=None):
        self._calls.append({"method": "PATCH", "url": url, "headers": headers, "json": json})
        return self._responses.pop(0)


def _patch_httpx(monkeypatch, responses=None):
    responses = responses if responses is not None else []
    calls: list[dict] = []

    def factory(*args, **kwargs):
        return _FakeAsyncClient(responses, calls)

    monkeypatch.setattr(etsy_client_module.httpx, "AsyncClient", factory)
    return responses, calls


@pytest.fixture
def client(tmp_path):
    return EtsyClient(
        etsy_api_key="test-key",
        etsy_shared_secret="test-secret",
        cache_path=tmp_path / "cache.sqlite3",
        state_path=tmp_path / "state.json",
        token_path=tmp_path / "tokens.json",
    )


def _write_valid_token(client: EtsyClient) -> None:
    expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    client.token_path.write_text(
        json.dumps(
            {
                "access_token": "valid-access-token",
                "refresh_token": "valid-refresh-token",
                "expires_at": expires_at.isoformat(),
            }
        )
    )


async def test_get_listing_returns_raw_response(client, monkeypatch):
    _, calls = _patch_httpx(
        monkeypatch,
        responses=[_FakeResponse(json_data={"listing_id": 4537996790, "shop_id": 66805487})],
    )

    result = await client.get_listing(4537996790)

    assert result["shop_id"] == 66805487
    assert len(calls) == 1
    assert calls[0]["url"].endswith("/listings/4537996790")
    assert calls[0]["headers"]["x-api-key"] == "test-key:test-secret"


async def test_get_listing_raises_on_404(client, monkeypatch):
    _patch_httpx(monkeypatch, responses=[_FakeResponse(status_code=404, text="not found")])

    with pytest.raises(EtsyClientError):
        await client.get_listing(999999)


async def test_upload_listing_image_sends_binary_multipart_with_oauth_token(client, monkeypatch):
    _write_valid_token(client)
    _, calls = _patch_httpx(monkeypatch, responses=[_FakeResponse(json_data={"listing_image_id": 111})])

    result = await client.upload_listing_image(
        shop_id=66805487,
        listing_id=4537996790,
        image_bytes=b"fake-image-bytes",
        file_name="front.webp",
        content_type="image/webp",
        rank=1,
    )

    assert result["listing_image_id"] == 111
    assert len(calls) == 1
    call = calls[0]
    assert call["method"] == "POST"
    assert call["url"].endswith("/shops/66805487/listings/4537996790/images")
    assert call["headers"]["Authorization"] == "Bearer valid-access-token"
    assert call["headers"]["x-api-key"] == "test-key:test-secret"
    assert call["files"]["image"] == ("front.webp", b"fake-image-bytes", "image/webp")
    assert call["data"] == {"rank": "1"}


async def test_upload_listing_image_without_rank_omits_it(client, monkeypatch):
    _write_valid_token(client)
    _, calls = _patch_httpx(monkeypatch, responses=[_FakeResponse(json_data={"listing_image_id": 112})])

    await client.upload_listing_image(
        shop_id=66805487, listing_id=4537996790, image_bytes=b"bytes"
    )

    assert calls[0]["data"] is None


async def test_upload_listing_image_raises_on_403_from_missing_scope(client, monkeypatch):
    """The most likely real-world failure: an existing OAuth token that
    predates the listings_w scope. Must raise, not silently degrade — the
    caller (orchestrator) decides how to handle a failed mockup upload."""
    _write_valid_token(client)
    _patch_httpx(
        monkeypatch,
        responses=[_FakeResponse(status_code=403, text="insufficient scope: listings_w required")],
    )

    with pytest.raises(EtsyClientError, match="403"):
        await client.upload_listing_image(
            shop_id=66805487, listing_id=4537996790, image_bytes=b"bytes"
        )


async def test_upload_listing_image_raises_without_tokens_at_all(client):
    with pytest.raises(EtsyClientError, match="No Etsy OAuth tokens"):
        await client.upload_listing_image(
            shop_id=66805487, listing_id=4537996790, image_bytes=b"bytes"
        )


async def test_list_shop_sections_uses_composite_key_only_no_oauth_needed(client, monkeypatch):
    """Read-only sections endpoint works with just the composite x-api-key —
    no token file needs to exist at all, unlike the write methods below."""
    _, calls = _patch_httpx(
        monkeypatch,
        responses=[_FakeResponse(json_data={"count": 2, "results": [{"shop_section_id": 1}, {"shop_section_id": 2}]})],
    )

    result = await client.list_shop_sections(66805487)

    assert len(result) == 2
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"].endswith("/shops/66805487/sections")
    assert calls[0]["headers"]["x-api-key"] == "test-key:test-secret"


async def test_create_shop_section_posts_title_with_oauth_token(client, monkeypatch):
    _write_valid_token(client)
    _, calls = _patch_httpx(
        monkeypatch, responses=[_FakeResponse(json_data={"shop_section_id": 42, "title": "Pickleball"})]
    )

    result = await client.create_shop_section(66805487, "Pickleball")

    assert result["shop_section_id"] == 42
    call = calls[0]
    assert call["method"] == "POST"
    assert call["url"].endswith("/shops/66805487/sections")
    assert call["headers"]["Authorization"] == "Bearer valid-access-token"
    assert call["json"] == {"title": "Pickleball"}


async def test_create_shop_section_raises_on_403_from_missing_scope(client, monkeypatch):
    """The real-world failure this was built against: an existing OAuth
    token that predates the shops_w scope — verified live, 2026-07-28."""
    _write_valid_token(client)
    _patch_httpx(
        monkeypatch,
        responses=[
            _FakeResponse(
                status_code=403,
                text="Access token lacks scope for this request (requires scope: shops_w).",
            )
        ],
    )

    with pytest.raises(EtsyClientError, match="403"):
        await client.create_shop_section(66805487, "Pickleball")


async def test_set_listing_section_patches_shop_scoped_endpoint(client, monkeypatch):
    _write_valid_token(client)
    _, calls = _patch_httpx(monkeypatch, responses=[_FakeResponse(json_data={"listing_id": 4545625993})])

    result = await client.set_listing_section(
        shop_id=66805487, listing_id=4545625993, shop_section_id=42
    )

    assert result["listing_id"] == 4545625993
    call = calls[0]
    assert call["method"] == "PATCH"
    assert call["url"].endswith("/shops/66805487/listings/4545625993")
    assert call["headers"]["Authorization"] == "Bearer valid-access-token"
    assert call["json"] == {"shop_section_id": 42}
