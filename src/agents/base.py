"""Agent base class: generic Input/Output contract, Claude client + model
config injection, and per-call instrumentation (timing, JSONL run log,
session-level token tally). Prompt engineering, tool orchestration, and
state management are subclass/orchestrator concerns, not this file's job.
Retries are handled by ClaudeClient and the external API clients — not here.
"""

import json
import logging
import time
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, ClassVar, Generic, Optional, TypeVar

import anthropic
from pydantic import BaseModel

from src.clients.claude import ClaudeClient, ClaudeClientError
from src.models.config import AgentModelConfig

logger = logging.getLogger(__name__)

InputT = TypeVar("InputT", bound=BaseModel)
OutputT = TypeVar("OutputT", bound=BaseModel)
ModelT = TypeVar("ModelT", bound=BaseModel)

LOGS_DIR = Path("logs/runs")
SUMMARY_MAX_CHARS = 300


def _summarize(model: Optional[BaseModel]) -> Optional[str]:
    """Truncated JSON preview of a pydantic model, safe to embed in a log line."""
    if model is None:
        return None
    text = model.model_dump_json()
    return text if len(text) <= SUMMARY_MAX_CHARS else text[: SUMMARY_MAX_CHARS - 3] + "..."


class Agent(ABC, Generic[InputT, OutputT]):
    """Subclass per agent (see IMPLEMENTATION.md §5). Set `name` and override
    `run()`; call `execute()` (not `run()` directly) to get instrumentation."""

    name: ClassVar[str]

    # Shared across every agent instance in the process — a running total for
    # the current session, not persisted between CLI invocations.
    session_tokens: ClassVar[dict[str, int]] = {"input_tokens": 0, "output_tokens": 0}

    def __init__(self, claude_client: ClaudeClient, config: AgentModelConfig):
        if not getattr(self, "name", None):
            raise NotImplementedError(f"{type(self).__name__} must set a class-level `name`")
        self.claude_client = claude_client
        self.config = config
        self._last_token_usage: Optional[dict[str, int]] = None

    @abstractmethod
    async def run(self, input_data: InputT) -> OutputT:
        """Subclasses implement the agent's actual logic here."""

    async def execute(self, input_data: InputT) -> OutputT:
        """Instrumented entry point. Times the call, logs a JSONL run record
        (success or failure), and re-raises any exception after logging it."""
        self._last_token_usage = None
        start = time.monotonic()
        output_data: Optional[OutputT] = None
        status = "error"
        error_message: Optional[str] = None
        try:
            output_data = await self.run(input_data)
            status = "success"
            return output_data
        except Exception as exc:
            error_message = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            duration_ms = (time.monotonic() - start) * 1000
            self._log_run(input_data, output_data, duration_ms, status, error_message)

    async def call_claude_text(self, *, system: str, user: str) -> str:
        """One-line wrapper around `claude_client.call_text` using this agent's
        configured model/max_tokens: records real token usage automatically
        and returns just the text. `run()` returns an arbitrary OutputT (not a
        ClaudeCallResult), and some agents make several Claude calls per run,
        so execute() can't auto-wire this generically — call this instead of
        `claude_client.call_text` directly whenever `run()` needs plain text."""
        result = await self.claude_client.call_text(
            system=system, user=user, model=self.config.model, max_tokens=self.config.max_tokens
        )
        self.record_token_usage(result.input_tokens, result.output_tokens)
        return result.content

    async def call_claude_structured(
        self,
        *,
        system: str,
        user: str,
        output_model: type[ModelT],
        images: Optional[list[bytes]] = None,
        image_media_type: str = "image/png",
    ) -> ModelT:
        """Structured counterpart to `call_claude_text` — same automatic
        record_token_usage wiring, returns the parsed pydantic model."""
        result = await self.claude_client.call_structured(
            system=system,
            user=user,
            output_model=output_model,
            model=self.config.model,
            max_tokens=self.config.max_tokens,
            images=images,
            image_media_type=image_media_type,
        )
        self.record_token_usage(result.input_tokens, result.output_tokens)
        return result.content

    async def call_claude_structured_with_fallback(
        self,
        *,
        system: str,
        user: str,
        output_model: type[ModelT],
        fallback: Callable[[], ModelT],
        simplified_model: Optional[type[BaseModel]] = None,
        upgrade_simplified: Optional[Callable[[BaseModel], ModelT]] = None,
        simplified_system: Optional[str] = None,
        simplified_user: Optional[str] = None,
        on_degraded: Optional[Callable[[Exception], None]] = None,
        images: Optional[list[bytes]] = None,
        image_media_type: str = "image/png",
    ) -> tuple[ModelT, bool]:
        """Never-raise counterpart to `call_claude_structured` (IMPLEMENTATION.md
        stability sprint, Phase 3): a Claude parse failure degrades the result
        instead of killing the whole lane/run. Returns `(value, degraded)`.

        A failure gets ONE retry against `simplified_model`, if the caller
        provided one, when it looks schema-shaped rather than infra-shaped:
        - `ClaudeClientError` — refusal, an empty `parsed_output` (the
          open-dict-schema failure mode documented in docs/prompting_notes.md),
          or a truncated/malformed JSON response normalized by
          `ClaudeClient.call_structured` (usually `max_tokens` running out on
          a large structured output — verified live against
          `_ConceptCandidateBatch`).
        - `anthropic.APIStatusError` with `status_code == 400` — verified live
          against `_RawKeywordAllocation`: "Grammar compilation timed out",
          Claude's structured-output grammar compiler choking specifically on
          `output_model`'s JSON schema. Not in `ClaudeClient`'s
          `retry_on_status` (a 400 isn't a transient infra blip to retry
          as-is), but a schema with fewer fields is exactly the thing worth
          trying next.
        A schema with fewer candidates/fields is more likely for Claude to
        satisfy (or compile) cleanly than the original. `upgrade_simplified`
        reshapes that simpler response back into `output_model`'s shape.
        `simplified_system`/`simplified_user` let the retry ask for the
        simplified shape explicitly instead of reusing the original prompt
        text verbatim (default: reuse `system`/`user` — the schema alone
        still constrains the response shape).

        Any other exception — rate limit exhausted, auth, network, a non-400
        `APIStatusError` — has already exhausted `ClaudeClient`'s own retry
        budget or isn't schema-shaped, so it skips straight to `fallback()`
        without wasting a second call that's unlikely to behave differently.

        `fallback()` is a zero-argument, no-Claude-call factory for a
        deterministic best-guess result; `on_degraded(exc)` — if given — lets
        the caller do its own error logging (e.g. an agent's
        `logs/errors/{agent}_{date}.jsonl` file) with the real exception,
        since only the caller knows that log's shape.
        """
        try:
            return (
                await self.call_claude_structured(
                    system=system,
                    user=user,
                    output_model=output_model,
                    images=images,
                    image_media_type=image_media_type,
                ),
                False,
            )
        except (ClaudeClientError, anthropic.APIStatusError) as exc:
            last_exc: Exception = exc
            schema_shaped = isinstance(exc, ClaudeClientError) or (
                isinstance(exc, anthropic.APIStatusError) and exc.status_code == 400
            )
            if schema_shaped and simplified_model is not None and upgrade_simplified is not None:
                try:
                    simplified = await self.call_claude_structured(
                        system=simplified_system or system,
                        user=simplified_user or user,
                        output_model=simplified_model,
                        images=images,
                        image_media_type=image_media_type,
                    )
                    return upgrade_simplified(simplified), False
                except Exception as retry_exc:
                    last_exc = retry_exc
        except Exception as exc:
            last_exc = exc

        if on_degraded is not None:
            on_degraded(last_exc)
        return fallback(), True

    def record_token_usage(
        self, input_tokens: Optional[int], output_tokens: Optional[int]
    ) -> None:
        """Call after a Claude request that exposed token usage — `call_claude_text`
        and `call_claude_structured` already do this for you; call directly only
        if you bypass those helpers (e.g. calling `claude_client` methods yourself).
        Tallies at session level and attaches to the next run log entry."""
        if input_tokens is None and output_tokens is None:
            return
        usage = {"input_tokens": input_tokens or 0, "output_tokens": output_tokens or 0}
        self._last_token_usage = usage
        for key, value in usage.items():
            Agent.session_tokens[key] = Agent.session_tokens.get(key, 0) + value

    def _log_run(
        self,
        input_data: InputT,
        output_data: Optional[OutputT],
        duration_ms: float,
        status: str,
        error: Optional[str],
    ) -> None:
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "agent_name": self.name,
            "input_summary": _summarize(input_data),
            "output_summary": _summarize(output_data),
            "duration_ms": round(duration_ms, 2),
            "tokens_used": self._last_token_usage,
            "status": status,
            "error": error,
        }
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        log_path = LOGS_DIR / f"{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
