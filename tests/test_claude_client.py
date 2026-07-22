import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel, ValidationError

from src.clients.claude import ClaudeCallResult, ClaudeClient, ClaudeClientError


class Greeting(BaseModel):
    message: str


def _fake_text_response(text: str, input_tokens: int, output_tokens: int) -> SimpleNamespace:
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)],
        usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens),
    )


def _fake_parsed_response(
    parsed_output: BaseModel, input_tokens: int, output_tokens: int, stop_reason: str = "end_turn"
) -> SimpleNamespace:
    return SimpleNamespace(
        parsed_output=parsed_output,
        stop_reason=stop_reason,
        usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens),
    )


@pytest.fixture
def client() -> ClaudeClient:
    return ClaudeClient(api_key="sk-ant-test-key")


async def test_call_text_wraps_content_and_token_usage(client):
    client._client.messages.create = AsyncMock(
        return_value=_fake_text_response("hello there", input_tokens=12, output_tokens=4)
    )

    result = await client.call_text(system="s", user="u", model="claude-sonnet-5", max_tokens=100)

    assert isinstance(result, ClaudeCallResult)
    assert result.content == "hello there"
    assert result.input_tokens == 12
    assert result.output_tokens == 4


async def test_call_structured_wraps_content_and_token_usage(client):
    parsed = Greeting(message="hi")
    client._client.messages.parse = AsyncMock(
        return_value=_fake_parsed_response(parsed, input_tokens=20, output_tokens=8)
    )

    result = await client.call_structured(
        system="s", user="u", output_model=Greeting, model="claude-sonnet-5", max_tokens=100
    )

    assert isinstance(result, ClaudeCallResult)
    assert result.content == parsed
    assert result.input_tokens == 20
    assert result.output_tokens == 8


async def test_call_structured_refusal_raises(client):
    client._client.messages.parse = AsyncMock(
        return_value=_fake_parsed_response(
            None, input_tokens=5, output_tokens=1, stop_reason="refusal"
        )
    )

    with pytest.raises(ClaudeClientError, match="refused"):
        await client.call_structured(
            system="s", user="u", output_model=Greeting, model="claude-sonnet-5", max_tokens=100
        )


async def test_call_structured_normalizes_truncated_json_validation_error(client):
    """Regression test for a real live failure (stability sprint, 2026-07-08):
    the SDK's messages.parse() raises a raw pydantic ValidationError directly
    — not a graceful parsed_output=None — when the model's JSON response gets
    cut off mid-string (e.g. max_tokens ran out). That must come out of
    call_structured as ClaudeClientError, same as every other "Claude gave us
    something we couldn't use" case, so callers (and
    Agent.call_claude_structured_with_fallback's retry-with-simpler-schema
    logic) only ever have one exception type to handle."""
    try:
        Greeting.model_validate_json('{"message": "unterminated')
    except ValidationError as exc:
        truncated_json_error = exc

    client._client.messages.parse = AsyncMock(side_effect=truncated_json_error)

    with pytest.raises(ClaudeClientError, match="failed to parse"):
        await client.call_structured(
            system="s", user="u", output_model=Greeting, model="claude-sonnet-5", max_tokens=100
        )


@pytest.mark.live
@pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_API_KEY"), reason="requires a real ANTHROPIC_API_KEY in .env"
)
async def test_call_text_live_call_reports_real_token_usage():
    """Hits the real Claude API once — verifies ClaudeCallResult carries
    genuine token counts from Message.usage, not stubbed/zero values."""
    live_client = ClaudeClient()

    result = await live_client.call_text(
        system="Reply with exactly one word.",
        user="Say hello.",
        model="claude-sonnet-5",
        max_tokens=100,
    )

    assert isinstance(result, ClaudeCallResult)
    assert result.content.strip() != ""
    assert result.input_tokens > 0
    assert result.output_tokens > 0
