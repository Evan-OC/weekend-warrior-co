import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import anthropic
import httpx
import pytest
from pydantic import BaseModel

import src.agents.base as base
from src.agents.base import Agent
from src.clients.claude import ClaudeCallResult, ClaudeClientError
from src.models.config import AgentModelConfig


class EchoInput(BaseModel):
    text: str


class EchoOutput(BaseModel):
    text: str


class EchoAgent(Agent[EchoInput, EchoOutput]):
    name = "echo"

    async def run(self, input_data: EchoInput) -> EchoOutput:
        return EchoOutput(text=input_data.text)


class SlowEchoAgent(EchoAgent):
    name = "slow_echo"

    async def run(self, input_data: EchoInput) -> EchoOutput:
        await asyncio.sleep(0.05)
        return await super().run(input_data)


class TokenReportingAgent(EchoAgent):
    name = "token_reporting_echo"

    async def run(self, input_data: EchoInput) -> EchoOutput:
        self.record_token_usage(5, 7)
        return await super().run(input_data)


class BoomAgent(EchoAgent):
    name = "boom"

    async def run(self, input_data: EchoInput) -> EchoOutput:
        raise ValueError("something broke")


class ClaudeTextCallingAgent(EchoAgent):
    name = "claude_text_calling_echo"

    async def run(self, input_data: EchoInput) -> EchoOutput:
        text = await self.call_claude_text(system="s", user=input_data.text)
        return EchoOutput(text=text)


class ClaudeStructuredCallingAgent(EchoAgent):
    name = "claude_structured_calling_echo"

    async def run(self, input_data: EchoInput) -> EchoOutput:
        parsed = await self.call_claude_structured(
            system="s", user=input_data.text, output_model=EchoOutput
        )
        return parsed


class FallbackResult(BaseModel):
    text: str
    degraded: bool


class FallbackCallingAgent(Agent[EchoInput, FallbackResult]):
    name = "fallback_calling_echo"

    def __init__(self, claude_client, config):
        super().__init__(claude_client, config)
        self.degraded_log: list[Exception] = []

    async def run(self, input_data: EchoInput) -> FallbackResult:
        result, degraded = await self.call_claude_structured_with_fallback(
            system="s",
            user=input_data.text,
            output_model=EchoOutput,
            fallback=lambda: EchoOutput(text="fallback"),
            simplified_model=EchoOutput,
            upgrade_simplified=lambda m: m,
            on_degraded=self.degraded_log.append,
        )
        return FallbackResult(text=result.text, degraded=degraded)


@pytest.fixture
def config() -> AgentModelConfig:
    return AgentModelConfig(model="claude-sonnet-5", temperature=1.0, max_tokens=100)


@pytest.fixture(autouse=True)
def redirect_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(base, "LOGS_DIR", tmp_path)
    return tmp_path


def _read_log_lines(tmp_path):
    log_path = tmp_path / f"{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
    with log_path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f]


async def test_execute_returns_output_and_logs_success(config, redirect_logs):
    agent = EchoAgent(claude_client=MagicMock(), config=config)

    result = await agent.execute(EchoInput(text="hello"))

    assert result == EchoOutput(text="hello")
    records = _read_log_lines(redirect_logs)
    assert len(records) == 1
    record = records[0]
    assert record["agent_name"] == "echo"
    assert "hello" in record["input_summary"]
    assert "hello" in record["output_summary"]
    assert record["status"] == "success"
    assert record["error"] is None
    assert record["tokens_used"] is None
    assert record["duration_ms"] >= 0


async def test_execute_reraises_and_logs_exception(config, redirect_logs):
    agent = BoomAgent(claude_client=MagicMock(), config=config)

    with pytest.raises(ValueError, match="something broke"):
        await agent.execute(EchoInput(text="hello"))

    records = _read_log_lines(redirect_logs)
    assert len(records) == 1
    record = records[0]
    assert record["status"] == "error"
    assert record["output_summary"] is None
    assert "something broke" in record["error"]
    assert record["error"].startswith("ValueError")


async def test_execute_timer_reflects_elapsed_time(config, redirect_logs):
    agent = SlowEchoAgent(claude_client=MagicMock(), config=config)

    await agent.execute(EchoInput(text="hello"))

    record = _read_log_lines(redirect_logs)[0]
    assert record["duration_ms"] >= 50


async def test_record_token_usage_tallies_at_session_level(config, redirect_logs):
    before = dict(Agent.session_tokens)
    agent = TokenReportingAgent(claude_client=MagicMock(), config=config)

    await agent.execute(EchoInput(text="hello"))

    record = _read_log_lines(redirect_logs)[0]
    assert record["tokens_used"] == {"input_tokens": 5, "output_tokens": 7}
    assert Agent.session_tokens["input_tokens"] == before["input_tokens"] + 5
    assert Agent.session_tokens["output_tokens"] == before["output_tokens"] + 7


async def test_call_claude_text_auto_records_token_usage(config, redirect_logs):
    claude_client = MagicMock()
    claude_client.call_text = AsyncMock(
        return_value=ClaudeCallResult(content="hello", input_tokens=11, output_tokens=3)
    )
    agent = ClaudeTextCallingAgent(claude_client=claude_client, config=config)
    before = dict(Agent.session_tokens)

    result = await agent.execute(EchoInput(text="hi"))

    assert result == EchoOutput(text="hello")
    claude_client.call_text.assert_awaited_once_with(
        system="s", user="hi", model=config.model, max_tokens=config.max_tokens
    )
    record = _read_log_lines(redirect_logs)[0]
    assert record["tokens_used"] == {"input_tokens": 11, "output_tokens": 3}
    assert Agent.session_tokens["input_tokens"] == before["input_tokens"] + 11
    assert Agent.session_tokens["output_tokens"] == before["output_tokens"] + 3


async def test_call_claude_structured_auto_records_token_usage(config, redirect_logs):
    parsed = EchoOutput(text="structured hello")
    claude_client = MagicMock()
    claude_client.call_structured = AsyncMock(
        return_value=ClaudeCallResult(content=parsed, input_tokens=25, output_tokens=9)
    )
    agent = ClaudeStructuredCallingAgent(claude_client=claude_client, config=config)

    result = await agent.execute(EchoInput(text="hi"))

    assert result == parsed
    claude_client.call_structured.assert_awaited_once_with(
        system="s",
        user="hi",
        output_model=EchoOutput,
        model=config.model,
        max_tokens=config.max_tokens,
        images=None,
        image_media_type="image/png",
    )
    record = _read_log_lines(redirect_logs)[0]
    assert record["tokens_used"] == {"input_tokens": 25, "output_tokens": 9}


def _api_status_error(status_code: int, message: str = "error") -> anthropic.APIStatusError:
    response = httpx.Response(
        status_code=status_code,
        request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"),
    )
    return anthropic.APIStatusError(message, response=response, body=None)


async def test_fallback_helper_success_path_makes_one_call_not_degraded(config, redirect_logs):
    claude_client = MagicMock()
    claude_client.call_structured = AsyncMock(
        return_value=ClaudeCallResult(content=EchoOutput(text="ok"), input_tokens=1, output_tokens=1)
    )
    agent = FallbackCallingAgent(claude_client=claude_client, config=config)

    result = await agent.execute(EchoInput(text="hi"))

    assert result == FallbackResult(text="ok", degraded=False)
    assert claude_client.call_structured.await_count == 1
    assert agent.degraded_log == []


async def test_fallback_helper_claude_client_error_retries_simplified_then_succeeds(
    config, redirect_logs
):
    claude_client = MagicMock()
    call_count = 0

    async def _call_structured(**kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise ClaudeClientError("Claude did not return a parsed EchoOutput")
        return ClaudeCallResult(content=EchoOutput(text="simplified ok"), input_tokens=1, output_tokens=1)

    claude_client.call_structured = AsyncMock(side_effect=_call_structured)
    agent = FallbackCallingAgent(claude_client=claude_client, config=config)

    result = await agent.execute(EchoInput(text="hi"))

    assert result == FallbackResult(text="simplified ok", degraded=False)
    assert call_count == 2
    assert agent.degraded_log == []


async def test_fallback_helper_claude_client_error_both_calls_fail_uses_fallback(
    config, redirect_logs
):
    claude_client = MagicMock()
    exc = ClaudeClientError("Claude did not return a parsed EchoOutput")
    claude_client.call_structured = AsyncMock(side_effect=exc)
    agent = FallbackCallingAgent(claude_client=claude_client, config=config)

    result = await agent.execute(EchoInput(text="hi"))

    assert result == FallbackResult(text="fallback", degraded=True)
    assert claude_client.call_structured.await_count == 2
    assert agent.degraded_log == [exc]


async def test_fallback_helper_400_status_error_is_treated_as_schema_shaped(config, redirect_logs):
    """Regression test for a real live failure (stability sprint, 2026-07-08):
    a 400 'Grammar compilation timed out' from Claude's structured-output
    grammar compiler must get the same simplified-schema retry chance as a
    ClaudeClientError, not skip straight to fallback."""
    claude_client = MagicMock()
    call_count = 0

    async def _call_structured(**kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise _api_status_error(400, "Grammar compilation timed out.")
        return ClaudeCallResult(content=EchoOutput(text="simplified ok"), input_tokens=1, output_tokens=1)

    claude_client.call_structured = AsyncMock(side_effect=_call_structured)
    agent = FallbackCallingAgent(claude_client=claude_client, config=config)

    result = await agent.execute(EchoInput(text="hi"))

    assert result == FallbackResult(text="simplified ok", degraded=False)
    assert call_count == 2


async def test_fallback_helper_non_400_status_error_skips_straight_to_fallback(
    config, redirect_logs
):
    """A 429/5xx has already exhausted ClaudeClient's own retry budget by the
    time it reaches here — not a schema problem, so a simplified-schema retry
    wouldn't help and shouldn't be attempted."""
    claude_client = MagicMock()
    exc = _api_status_error(500, "internal server error")
    claude_client.call_structured = AsyncMock(side_effect=exc)
    agent = FallbackCallingAgent(claude_client=claude_client, config=config)

    result = await agent.execute(EchoInput(text="hi"))

    assert result == FallbackResult(text="fallback", degraded=True)
    assert claude_client.call_structured.await_count == 1  # no simplified retry attempted
    assert agent.degraded_log == [exc]


async def test_fallback_helper_generic_exception_skips_straight_to_fallback(config, redirect_logs):
    claude_client = MagicMock()
    exc = RuntimeError("network down")
    claude_client.call_structured = AsyncMock(side_effect=exc)
    agent = FallbackCallingAgent(claude_client=claude_client, config=config)

    result = await agent.execute(EchoInput(text="hi"))

    assert result == FallbackResult(text="fallback", degraded=True)
    assert claude_client.call_structured.await_count == 1
    assert agent.degraded_log == [exc]


def test_subclass_without_name_raises(config):
    class NamelessAgent(Agent[EchoInput, EchoOutput]):
        async def run(self, input_data: EchoInput) -> EchoOutput:
            return EchoOutput(text=input_data.text)

    with pytest.raises(NotImplementedError):
        NamelessAgent(claude_client=MagicMock(), config=config)
