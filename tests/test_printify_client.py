import base64
import json
import os
from unittest.mock import AsyncMock

import pytest

import src.clients.printify as printify_module
from src.clients.printify import (
    DEFAULT_PUBLISH_FLAGS,
    PrintifyAuthError,
    PrintifyClient,
    PrintifyValidationError,
    _personalization_payload,
)
from src.models.printify import (
    CreatedProduct,
    MugVariant,
    PersonalizationConfig,
    PlaceholderImage,
    PlacementZone,
    PrintArea,
    PrintAreaPlaceholder,
    ProductImage,
    ProductSpec,
    UploadedImage,
    VariantConfig,
)


class _FakeResponse:
    def __init__(self, status_code=200, json_data=None, text=""):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text or (json.dumps(json_data) if json_data is not None else "")
        self.content = self.text.encode() if self.text else b""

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

    async def request(self, method, url, json=None, headers=None):
        self._calls.append({"method": method, "url": url, "json": json, "headers": headers})
        return self._responses.pop(0)


def _patch_httpx(monkeypatch, responses=None):
    responses = responses if responses is not None else []
    calls: list[dict] = []

    def factory(*args, **kwargs):
        return _FakeAsyncClient(responses, calls)

    monkeypatch.setattr(printify_module.httpx, "AsyncClient", factory)
    return responses, calls


@pytest.fixture(autouse=True)
def redirect_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(printify_module, "ERRORS_DIR", tmp_path / "errors")
    return tmp_path


@pytest.fixture
def client():
    return PrintifyClient(api_key="test-key", shop_id="shop123", blueprint_id=68, provider_id=99)


def _product_spec(is_draft=True) -> ProductSpec:
    return ProductSpec(
        title="Certified Pickleball Dad Mug",
        description="A vintage badge mug for pickleball dads.",
        tags=["pickleball mug", "pickleball dad gift"],
        blueprint_id=68,
        print_provider_id=99,
        variants=[VariantConfig(id=12100, price=2200, is_enabled=True)],
        print_areas=[
            PrintArea(
                variant_ids=[12100],
                placeholders=[
                    PrintAreaPlaceholder(
                        position="front",
                        images=[PlaceholderImage(id="upload-abc")],
                    )
                ],
            )
        ],
        is_draft=is_draft,
    )


# --- happy paths ------------------------------------------------------------


async def test_upload_image_happy_path(client, monkeypatch, tmp_path):
    image_path = tmp_path / "design.png"
    image_bytes = b"fake-png-bytes"
    image_path.write_bytes(image_bytes)

    responses, calls = _patch_httpx(
        monkeypatch,
        responses=[
            _FakeResponse(
                json_data={
                    "id": "abc123",
                    "file_name": "design.png",
                    "preview_url": "https://images.printify.com/abc123.png",
                }
            )
        ],
    )

    result = await client.upload_image(image_path, "design.png")

    assert isinstance(result, UploadedImage)
    assert result.id == "abc123"
    assert result.file_name == "design.png"
    assert result.preview_url == "https://images.printify.com/abc123.png"

    assert calls[0]["method"] == "POST"
    assert calls[0]["url"].endswith("/uploads/images.json")
    assert calls[0]["json"]["file_name"] == "design.png"
    assert calls[0]["json"]["contents"] == base64.b64encode(image_bytes).decode("ascii")
    assert calls[0]["headers"]["Authorization"] == "Bearer test-key"


async def test_get_variants_happy_path_and_cached(client, monkeypatch):
    _, calls = _patch_httpx(
        monkeypatch,
        responses=[
            _FakeResponse(
                json_data={
                    "id": 68,
                    "variants": [
                        {
                            "id": 12100,
                            "title": "11oz White / White",
                            "options": {"color": "White", "size": "11oz"},
                            "placeholders": [
                                {"position": "front", "height": 1000, "width": 2400}
                            ],
                        }
                    ],
                }
            )
        ],
    )

    result = await client.get_variants()
    assert len(result) == 1
    variant = result[0]
    assert isinstance(variant, MugVariant)
    assert variant.id == 12100
    assert variant.options == {"color": "White", "size": "11oz"}
    assert variant.placeholders[0].position == "front"

    # Second call must be served from the instance cache — no second HTTP call.
    result_again = await client.get_variants()
    assert result_again == result
    assert len(calls) == 1
    assert calls[0]["url"].endswith(
        "/catalog/blueprints/68/print_providers/99/variants.json"
    )


async def test_create_product_draft_by_default_does_not_publish(client, monkeypatch):
    _, calls = _patch_httpx(
        monkeypatch,
        responses=[_FakeResponse(json_data={"id": 999, "title": "Certified Pickleball Dad Mug"})],
    )

    result = await client.create_product(_product_spec(is_draft=True))

    assert isinstance(result, CreatedProduct)
    assert result.id == "999"
    assert result.is_draft is True
    assert len(calls) == 1  # no publish call
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"].endswith("/shops/shop123/products.json")
    assert calls[0]["json"]["tags"] == ["pickleball mug", "pickleball dad gift"]


async def test_create_product_with_is_draft_false_also_publishes(client, monkeypatch):
    _, calls = _patch_httpx(
        monkeypatch,
        responses=[
            _FakeResponse(json_data={"id": 999, "title": "Certified Pickleball Dad Mug"}),
            _FakeResponse(json_data={}),
        ],
    )

    result = await client.create_product(_product_spec(is_draft=False))

    assert result.is_draft is False
    assert len(calls) == 2
    assert calls[1]["method"] == "POST"
    assert calls[1]["url"].endswith("/shops/shop123/products/999/publish.json")
    assert calls[1]["json"] == DEFAULT_PUBLISH_FLAGS


async def test_create_product_sends_angle_as_json_integer_not_float(client, monkeypatch):
    """Regression test for a live publish failure: Printify's OpenAPI schema
    (developers.printify.com/openapi.json) documents
    print_areas[].placeholders[].images[].angle as strictly `"integer"` —
    unlike x/y/scale, which are `"number"`/`"float"`. The real publish
    attempt failed with "angle must be an integer" (code 8150) because a
    Python float 0.0 serializes to JSON as `0.0`, which Printify's validator
    rejects even though it's numerically whole. See
    src/models/printify.py's PlaceholderImage.angle."""
    _, calls = _patch_httpx(
        monkeypatch,
        responses=[_FakeResponse(json_data={"id": 999, "title": "Certified Pickleball Dad Mug"})],
    )

    await client.create_product(_product_spec(is_draft=True))

    image = calls[0]["json"]["print_areas"][0]["placeholders"][0]["images"][0]
    assert isinstance(image["angle"], int)
    assert not isinstance(image["angle"], bool)

    # The actual bug only shows up after a real JSON round-trip (Python's
    # json module renders float 0.0 as literal "0.0", int 0 as literal "0")
    # — a plain isinstance check on the pre-serialization dict wouldn't have
    # caught the original float-typed field either, so round-trip it too.
    reparsed_image = json.loads(json.dumps(calls[0]["json"]))["print_areas"][0]["placeholders"][0][
        "images"
    ][0]
    assert isinstance(reparsed_image["angle"], int)

    # x/y/scale are legitimately float per Printify's own schema — confirms
    # this fix didn't overcorrect and coerce them to int too.
    assert isinstance(image["x"], float)
    assert isinstance(image["y"], float)
    assert isinstance(image["scale"], float)


async def test_update_product_happy_path(client, monkeypatch):
    _, calls = _patch_httpx(monkeypatch, responses=[_FakeResponse(json_data={})])

    await client.update_product("999", {"title": "New Title"})

    assert calls[0]["method"] == "PUT"
    assert calls[0]["url"].endswith("/shops/shop123/products/999.json")
    assert calls[0]["json"] == {"title": "New Title"}


async def test_publish_product_defaults_to_all_true_flags(client, monkeypatch):
    _, calls = _patch_httpx(monkeypatch, responses=[_FakeResponse(json_data={})])

    await client.publish_product("999")

    assert calls[0]["method"] == "POST"
    assert calls[0]["url"].endswith("/shops/shop123/products/999/publish.json")
    assert calls[0]["json"] == DEFAULT_PUBLISH_FLAGS


async def test_get_product_happy_path(client, monkeypatch):
    raw_product = {"id": "999", "title": "Certified Pickleball Dad Mug", "visible": False}
    _, calls = _patch_httpx(monkeypatch, responses=[_FakeResponse(json_data=raw_product)])

    result = await client.get_product("999")

    assert result == raw_product
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"].endswith("/shops/shop123/products/999.json")


# --- mockups (2026-07-12 fix) -------------------------------------------------


_RAW_MOCKUP_IMAGES = [
    {
        "src": "https://images.printify.com/mockup/abc/33719/1/mug-11oz-white.jpg",
        "variant_ids": [33719],
        "position": "front",
        "is_default": True,
    },
    {
        "src": "https://images.printify.com/mockup/abc/33719/2/mug-11oz-lifestyle.jpg",
        "variant_ids": [33719],
        "position": "front",
        "is_default": False,
    },
]


async def test_get_product_mockups_parses_images_array(client, monkeypatch):
    raw_product = {"id": "999", "title": "Certified Pickleball Dad Mug", "images": _RAW_MOCKUP_IMAGES}
    _patch_httpx(monkeypatch, responses=[_FakeResponse(json_data=raw_product)])

    mockups = await client.get_product_mockups("999")

    assert mockups == [
        ProductImage(
            src="https://images.printify.com/mockup/abc/33719/1/mug-11oz-white.jpg",
            variant_ids=[33719],
            position="front",
            is_default=True,
        ),
        ProductImage(
            src="https://images.printify.com/mockup/abc/33719/2/mug-11oz-lifestyle.jpg",
            variant_ids=[33719],
            position="front",
            is_default=False,
        ),
    ]


async def test_get_product_mockups_empty_images_array(client, monkeypatch):
    _patch_httpx(monkeypatch, responses=[_FakeResponse(json_data={"id": "999", "images": []})])

    mockups = await client.get_product_mockups("999")

    assert mockups == []


async def test_get_product_mockups_missing_images_key(client, monkeypatch):
    """Defensive: a product response with no `images` key at all (rather
    than an empty list) must not raise."""
    _patch_httpx(monkeypatch, responses=[_FakeResponse(json_data={"id": "999"})])

    mockups = await client.get_product_mockups("999")

    assert mockups == []


async def test_wait_for_mockups_returns_immediately_when_already_enough(client, monkeypatch):
    _, calls = _patch_httpx(
        monkeypatch, responses=[_FakeResponse(json_data={"id": "999", "images": _RAW_MOCKUP_IMAGES})]
    )

    mockups = await client.wait_for_mockups("999", min_count=1, delay_seconds=0)

    assert len(mockups) == 2
    assert len(calls) == 1  # no polling needed


async def test_wait_for_mockups_polls_until_min_count_reached(client, monkeypatch):
    """Models the exact failure mode this fix targets: mockups generate
    asynchronously, so the first GET right after product creation can come
    back with fewer images than the eventual full set."""
    _, calls = _patch_httpx(
        monkeypatch,
        responses=[
            _FakeResponse(json_data={"id": "999", "images": _RAW_MOCKUP_IMAGES[:1]}),
            _FakeResponse(json_data={"id": "999", "images": _RAW_MOCKUP_IMAGES[:1]}),
            _FakeResponse(json_data={"id": "999", "images": _RAW_MOCKUP_IMAGES}),
        ],
    )

    mockups = await client.wait_for_mockups("999", min_count=2, max_attempts=5, delay_seconds=0)

    assert len(mockups) == 2
    assert len(calls) == 3


async def test_wait_for_mockups_gives_up_after_max_attempts_without_raising(client, monkeypatch):
    """Fail-open: if mockups never reach min_count in time, return whatever
    was last fetched (even empty) rather than raising — a slow mockup
    pipeline degrades the listing's photo count, it never blocks the publish."""
    _patch_httpx(
        monkeypatch,
        responses=[_FakeResponse(json_data={"id": "999", "images": []}) for _ in range(3)],
    )

    mockups = await client.wait_for_mockups("999", min_count=1, max_attempts=3, delay_seconds=0)

    assert mockups == []


async def test_wait_for_etsy_sync_returns_external_once_populated(client, monkeypatch):
    """Models the real async-sync behavior: `external` is absent right
    after create/publish, then appears once Printify finishes syncing to
    the connected Etsy sales channel."""
    _, calls = _patch_httpx(
        monkeypatch,
        responses=[
            _FakeResponse(json_data={"id": "999"}),
            _FakeResponse(
                json_data={
                    "id": "999",
                    "external": {"id": "4537996790", "handle": "https://www.etsy.com/listing/4537996790/x"},
                }
            ),
        ],
    )

    external = await client.wait_for_etsy_sync("999", max_attempts=5, delay_seconds=0)

    assert external == {"id": "4537996790", "handle": "https://www.etsy.com/listing/4537996790/x"}
    assert len(calls) == 2


async def test_wait_for_etsy_sync_gives_up_after_max_attempts_without_raising(client, monkeypatch):
    _patch_httpx(
        monkeypatch,
        responses=[_FakeResponse(json_data={"id": "999"}) for _ in range(3)],
    )

    external = await client.wait_for_etsy_sync("999", max_attempts=3, delay_seconds=0)

    assert external is None


async def test_publish_product_accepts_mockup_image_ids_without_sending_them(client, monkeypatch):
    """Verified against Printify's public OpenAPI spec: the publish request
    body has no field for selecting mockups (it's an all-boolean
    publish_flags payload) — mockup_image_ids must not be smuggled into the
    request body; it's an orchestrator-side audit trail only."""
    _, calls = _patch_httpx(monkeypatch, responses=[_FakeResponse(json_data={})])

    await client.publish_product("999", mockup_image_ids=["https://images.printify.com/mockup/1.jpg"])

    assert len(calls) == 1
    assert calls[0]["json"] == DEFAULT_PUBLISH_FLAGS


async def test_publish_product_mockup_image_ids_defaults_to_none(client, monkeypatch):
    _, calls = _patch_httpx(monkeypatch, responses=[_FakeResponse(json_data={})])

    await client.publish_product("999")

    assert calls[0]["json"] == DEFAULT_PUBLISH_FLAGS


# --- retry / error taxonomy --------------------------------------------------


async def test_upload_image_retries_on_429_then_succeeds(client, monkeypatch, tmp_path):
    monkeypatch.setattr(client, "_sleep_backoff", AsyncMock())
    image_path = tmp_path / "design.png"
    image_path.write_bytes(b"fake-png-bytes")

    _, calls = _patch_httpx(
        monkeypatch,
        responses=[
            _FakeResponse(status_code=429, text="rate limited"),
            _FakeResponse(json_data={"id": "abc123", "file_name": "design.png"}),
        ],
    )

    result = await client.upload_image(image_path, "design.png")

    assert result.id == "abc123"
    assert len(calls) == 2
    client._sleep_backoff.assert_awaited_once()


async def test_401_raises_auth_error_without_retry(client, monkeypatch):
    _, calls = _patch_httpx(
        monkeypatch, responses=[_FakeResponse(status_code=401, text="bad key")]
    )

    with pytest.raises(PrintifyAuthError):
        await client.get_product("999")

    assert len(calls) == 1  # exactly one attempt — no retry


async def test_400_validation_error_surfaces_api_message(client, monkeypatch):
    _patch_httpx(
        monkeypatch,
        responses=[
            _FakeResponse(
                status_code=400,
                json_data={
                    "error": "Validation failed",
                    "errors": {"variants": ["variant 12100 is invalid for this blueprint"]},
                },
            )
        ],
    )

    with pytest.raises(PrintifyValidationError, match="variant 12100 is invalid"):
        await client.create_product(_product_spec())


# --- personalization ----------------------------------------------------------


async def test_configure_personalization_put_shape(client, monkeypatch):
    _, calls = _patch_httpx(monkeypatch, responses=[_FakeResponse(json_data={})])

    config = PersonalizationConfig(
        enabled=True,
        field_name="Name",
        max_chars=20,
        placement_zone=PlacementZone(x=0.5, y=0.8, width=0.65),
    )

    await client.configure_personalization("999", config)

    assert calls[0]["method"] == "PUT"
    assert calls[0]["url"].endswith("/shops/shop123/products/999.json")
    assert calls[0]["json"] == _personalization_payload(config)
    assert calls[0]["json"]["print_details"]["personalization"]["enabled"] is True
    assert calls[0]["json"]["print_details"]["personalization"]["input_label"] == "Name"
    assert calls[0]["json"]["print_details"]["personalization"]["placement"]["width"] == 0.65


async def test_configure_personalization_includes_dropdown_options_for_track_c(
    client, monkeypatch
):
    _, calls = _patch_httpx(monkeypatch, responses=[_FakeResponse(json_data={})])

    config = PersonalizationConfig(
        enabled=True,
        placement_zone=PlacementZone(x=0.5, y=0.8, width=0.65),
        dropdown_options=["Center Console", "Bay Boat", "Pontoon"],
    )

    await client.configure_personalization("999", config)

    sent = calls[0]["json"]["print_details"]["personalization"]
    assert sent["dropdown_options"] == ["Center Console", "Bay Boat", "Pontoon"]


# --- optional live test -------------------------------------------------------


@pytest.mark.skipif(
    not (
        os.environ.get("PRINTIFY_API_KEY")
        and os.environ.get("PRINTIFY_SHOP_ID")
        and os.environ.get("PRINTIFY_BLUEPRINT_ID")
        and os.environ.get("PRINTIFY_PROVIDER_ID")
    ),
    reason="requires real PRINTIFY_API_KEY/SHOP_ID/BLUEPRINT_ID/PROVIDER_ID in .env",
)
async def test_get_variants_live_call_is_read_only_and_succeeds():
    """Hits the real Printify API once — read-only, side-effect-free. Proves
    auth + connectivity. Does NOT create or publish anything."""
    live_client = PrintifyClient(
        api_key=os.environ["PRINTIFY_API_KEY"],
        shop_id=os.environ["PRINTIFY_SHOP_ID"],
        blueprint_id=int(os.environ["PRINTIFY_BLUEPRINT_ID"]),
        provider_id=int(os.environ["PRINTIFY_PROVIDER_ID"]),
    )

    variants = await live_client.get_variants()

    assert isinstance(variants, list)
    assert len(variants) >= 1
    assert all(isinstance(v, MugVariant) for v in variants)
