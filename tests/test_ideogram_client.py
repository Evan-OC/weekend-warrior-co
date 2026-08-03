import json
import os
from unittest.mock import AsyncMock

import pytest

import src.clients.ideogram as ideogram_module
from src.clients.ideogram import (
    IdeogramAuthError,
    IdeogramBudgetExceededError,
    IdeogramClient,
    IdeogramError,
    IdeogramGenerationError,
    IdeogramResult,
)


class _FakeResponse:
    def __init__(self, status_code=200, json_data=None, text="", chunks=None):
        self.status_code = status_code
        self._json_data = json_data if json_data is not None else {}
        self.text = text
        self._chunks = chunks if chunks is not None else [b"fake-image-bytes"]

    def json(self):
        return self._json_data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


class _FakeStreamCM:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeAsyncClient:
    def __init__(self, post_queue, stream_response, captured=None):
        self._post_queue = post_queue
        self._stream_response = stream_response
        self._captured = captured

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, json=None, headers=None):
        if self._captured is not None:
            self._captured.append(json)
        return self._post_queue.pop(0)

    def stream(self, method, url, **kwargs):
        return _FakeStreamCM(self._stream_response)


def _patch_httpx(monkeypatch, post_queue=None, stream_response=None, captured=None):
    post_queue = post_queue if post_queue is not None else []
    stream_response = stream_response if stream_response is not None else _FakeResponse()

    def factory(*args, **kwargs):
        return _FakeAsyncClient(post_queue, stream_response, captured=captured)

    monkeypatch.setattr(ideogram_module.httpx, "AsyncClient", factory)
    return post_queue


def _generate_response(num_images=4):
    return _FakeResponse(
        status_code=200,
        json_data={
            "data": [
                {
                    "url": f"https://ideogram.ai/img/{i}.png",
                    "resolution": "1024x1024",
                    "seed": 1000 + i,
                }
                for i in range(num_images)
            ]
        },
    )


@pytest.fixture(autouse=True)
def redirect_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(ideogram_module, "CANDIDATES_DIR", tmp_path / "candidates")
    monkeypatch.setattr(ideogram_module, "ERRORS_DIR", tmp_path / "errors")
    return tmp_path


@pytest.fixture
def client(tmp_path):
    return IdeogramClient(api_key="test-key", usage_state_path=tmp_path / "ideogram_usage_state.json")


async def test_generate_happy_path_parses_and_downloads_all_candidates(client, monkeypatch):
    _patch_httpx(
        monkeypatch,
        post_queue=[_generate_response(4)],
        stream_response=_FakeResponse(chunks=[b"fake-bytes"]),
    )

    result = await client.generate(prompt="a badge mug design", num_images=4, run_id="testrun")

    assert isinstance(result, IdeogramResult)
    assert result.run_id == "testrun"
    assert len(result.images) == 4
    assert result.cost_usd == pytest.approx(0.32)
    for image in result.images:
        assert image.local_path is not None
        assert image.local_path.exists()
        assert image.local_path.read_bytes() == b"fake-bytes"
        assert image.resolution == "1024x1024"
        assert image.seed is not None


async def test_generate_default_payload_uses_design_style_and_magic_prompt_on(client, monkeypatch):
    """2026-07-09 revert: magic_prompt_option defaults to "ON" again — user
    preferred Ideogram-rendered badge text after visual comparison, and
    magic_prompt boosts Ideogram's text accuracy on badge designs. Occasional
    misspellings are caught by QC + retry, not avoided by disabling this."""
    captured: list = []
    _patch_httpx(
        monkeypatch,
        post_queue=[_generate_response(1)],
        stream_response=_FakeResponse(chunks=[b"fake-bytes"]),
        captured=captured,
    )

    await client.generate(prompt="a badge mug design", num_images=1, run_id="styletest")

    assert len(captured) == 1
    image_request = captured[0]["image_request"]
    assert image_request["style_type"] == "DESIGN"
    assert image_request["magic_prompt_option"] == "ON"


async def test_generate_default_num_images_is_six(client, monkeypatch):
    """2026-07-09 revert: num_images defaults to 6 (up from 4) — more shots
    on goal raises the odds a good winner survives rembg, the contrast
    check, and the raised QC threshold."""
    captured: list = []
    _patch_httpx(
        monkeypatch,
        post_queue=[_generate_response(6)],
        stream_response=_FakeResponse(chunks=[b"fake-bytes"]),
        captured=captured,
    )

    await client.generate(prompt="a badge mug design", run_id="countdefaulttest")

    assert len(captured) == 1
    assert captured[0]["image_request"]["num_images"] == 6


async def test_generate_style_type_and_magic_prompt_option_are_overridable(client, monkeypatch):
    captured: list = []
    _patch_httpx(
        monkeypatch,
        post_queue=[_generate_response(1)],
        stream_response=_FakeResponse(chunks=[b"fake-bytes"]),
        captured=captured,
    )

    await client.generate(
        prompt="a badge mug design",
        num_images=1,
        run_id="styletest2",
        style_type="GENERAL",
        magic_prompt_option="OFF",
    )

    image_request = captured[0]["image_request"]
    assert image_request["style_type"] == "GENERAL"
    assert image_request["magic_prompt_option"] == "OFF"


async def test_generate_retries_on_429_then_succeeds(client, monkeypatch):
    monkeypatch.setattr(client, "_sleep_backoff", AsyncMock())
    _patch_httpx(
        monkeypatch,
        post_queue=[_FakeResponse(status_code=429, text="rate limited"), _generate_response(1)],
        stream_response=_FakeResponse(chunks=[b"fake-bytes"]),
    )

    result = await client.generate(prompt="a badge mug design", num_images=1, run_id="retryrun")

    assert len(result.images) == 1
    client._sleep_backoff.assert_awaited_once()


async def test_generate_401_raises_auth_error_without_retry(client, monkeypatch):
    post_queue = _patch_httpx(
        monkeypatch, post_queue=[_FakeResponse(status_code=401, text="bad key")]
    )

    with pytest.raises(IdeogramAuthError):
        await client.generate(prompt="a badge mug design")

    assert post_queue == []  # exactly one attempt consumed — no retry queued


async def test_generate_400_raises_generation_error_with_reason(client, monkeypatch):
    _patch_httpx(
        monkeypatch,
        post_queue=[
            _FakeResponse(
                status_code=400,
                json_data={"error": "Prompt violates content policy"},
                text=json.dumps({"error": "Prompt violates content policy"}),
            )
        ],
    )

    with pytest.raises(IdeogramGenerationError, match="Prompt violates content policy"):
        await client.generate(prompt="something not allowed")


async def test_download_image_exceeding_cap_raises_and_writes_no_file(
    client, monkeypatch, tmp_path
):
    big_chunk = b"x" * (6 * 1024 * 1024)  # two 6MB chunks = 12MB > 10MB cap
    _patch_httpx(monkeypatch, stream_response=_FakeResponse(chunks=[big_chunk, big_chunk]))
    dest = tmp_path / "oversized.png"

    with pytest.raises(IdeogramError):
        await client._download_image("https://ideogram.ai/big.png", dest)

    assert not dest.exists()
    error_logs = list((tmp_path / "errors").glob("*.jsonl"))
    assert len(error_logs) == 1


async def test_generate_raises_budget_exceeded_before_sending_request(tmp_path, monkeypatch):
    """2026-07-27: hard daily cap added after a 102-image ($8.16) day with no
    ceiling. A call that would push usage over the limit must never reach
    Ideogram at all — no post_queue entries means no HTTP request was made."""
    client = IdeogramClient(
        api_key="test-key",
        daily_image_limit=3,
        usage_state_path=tmp_path / "ideogram_usage_state.json",
    )
    post_queue = _patch_httpx(monkeypatch, post_queue=[_generate_response(6)])

    with pytest.raises(IdeogramBudgetExceededError, match="0/3"):
        await client.generate(prompt="a badge mug design", num_images=6, run_id="over-budget")

    assert len(post_queue) == 1  # never popped — no HTTP request was made


async def test_generate_budget_accumulates_across_calls_same_client(monkeypatch, tmp_path):
    client = IdeogramClient(
        api_key="test-key",
        daily_image_limit=10,
        usage_state_path=tmp_path / "ideogram_usage_state.json",
    )
    _patch_httpx(
        monkeypatch,
        post_queue=[_generate_response(6), _generate_response(4)],
        stream_response=_FakeResponse(chunks=[b"fake-bytes"]),
    )

    await client.generate(prompt="first", num_images=6, run_id="a")
    with pytest.raises(IdeogramBudgetExceededError, match="6/10"):
        await client.generate(prompt="second", num_images=6, run_id="b")


async def test_generate_budget_persists_across_separate_client_instances(monkeypatch, tmp_path):
    """The whole point: the cap has to hold across separate process
    invocations (scheduled runs, manual test runs), not just in-memory."""
    usage_path = tmp_path / "ideogram_usage_state.json"
    client1 = IdeogramClient(api_key="test-key", daily_image_limit=10, usage_state_path=usage_path)
    _patch_httpx(
        monkeypatch,
        post_queue=[_generate_response(6)],
        stream_response=_FakeResponse(chunks=[b"fake-bytes"]),
    )
    await client1.generate(prompt="first", num_images=6, run_id="a")

    client2 = IdeogramClient(api_key="test-key", daily_image_limit=10, usage_state_path=usage_path)
    with pytest.raises(IdeogramBudgetExceededError):
        await client2.generate(prompt="second", num_images=6, run_id="b")


async def test_generate_failed_request_does_not_count_against_budget(client, monkeypatch):
    """A request Ideogram itself rejects (bad auth, insufficient balance,
    disallowed prompt) never actually generated anything — it must not
    consume the daily budget, or a billing-side failure would silently
    lock out the rest of the day too."""
    _patch_httpx(monkeypatch, post_queue=[_FakeResponse(status_code=401, text="bad key")])

    with pytest.raises(IdeogramAuthError):
        await client.generate(prompt="a badge mug design", num_images=6)

    state = json.loads(client.usage_state_path.read_text()) if client.usage_state_path.exists() else {"images_used": 0}
    assert state.get("images_used", 0) == 0


async def test_generate_budget_resets_on_a_new_day(monkeypatch, tmp_path):
    usage_path = tmp_path / "ideogram_usage_state.json"
    usage_path.write_text(json.dumps({"date": "2020-01-01", "images_used": 10}))
    client = IdeogramClient(api_key="test-key", daily_image_limit=10, usage_state_path=usage_path)
    _patch_httpx(
        monkeypatch,
        post_queue=[_generate_response(6)],
        stream_response=_FakeResponse(chunks=[b"fake-bytes"]),
    )

    result = await client.generate(prompt="a badge mug design", num_images=6, run_id="newday")

    assert len(result.images) == 6


async def test_daily_image_limit_defaults_to_18(monkeypatch, tmp_path):
    monkeypatch.delenv("IDEOGRAM_DAILY_IMAGE_LIMIT", raising=False)
    client = IdeogramClient(api_key="test-key", usage_state_path=tmp_path / "ideogram_usage_state.json")
    assert client.daily_image_limit == 18


async def test_daily_image_limit_overridable_via_env_var(monkeypatch, tmp_path):
    monkeypatch.setenv("IDEOGRAM_DAILY_IMAGE_LIMIT", "12")
    client = IdeogramClient(api_key="test-key", usage_state_path=tmp_path / "ideogram_usage_state.json")
    assert client.daily_image_limit == 12


@pytest.mark.live
@pytest.mark.skipif(
    not os.environ.get("IDEOGRAM_API_KEY"), reason="requires a real IDEOGRAM_API_KEY in .env"
)
async def test_generate_live_call_creates_file_and_cost(tmp_path, monkeypatch):
    monkeypatch.setattr(ideogram_module, "CANDIDATES_DIR", tmp_path / "candidates")
    live_client = IdeogramClient(api_key=os.environ["IDEOGRAM_API_KEY"])

    result = await live_client.generate(
        prompt="vintage circular badge coffee mug design, forest green and cream, test",
        num_images=1,
    )

    assert len(result.images) == 1
    assert result.images[0].local_path is not None
    assert result.images[0].local_path.exists()
    assert result.cost_usd == pytest.approx(0.08)
