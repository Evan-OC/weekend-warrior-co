import asyncio
import base64
import os
from typing import Generic, Optional, TypeVar

import anthropic
from anthropic import AsyncAnthropic
from pydantic import BaseModel, ValidationError

from src.models.config import RetryConfig

T = TypeVar("T", bound=BaseModel)
ContentT = TypeVar("ContentT")

DEFAULT_RETRY = RetryConfig(
    max_attempts=3,
    backoff_base_seconds=2.0,
    backoff_factor=2.0,
    retry_on_status=[429, 500, 502, 503, 504],
)


class ClaudeClientError(Exception):
    """Raised when Claude's response can't be parsed into the expected structured output."""


class ClaudeCallResult(BaseModel, Generic[ContentT]):
    """Wraps a Claude response with the token usage the SDK reported (Message.usage),
    so callers can feed real counts to Agent.record_token_usage() instead of
    discarding them. `content` is the text (call_text) or parsed model (call_structured)."""

    content: ContentT
    input_tokens: int
    output_tokens: int


class ClaudeClient:
    def __init__(self, api_key: Optional[str] = None, retry_config: Optional[RetryConfig] = None):
        api_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise ClaudeClientError("ANTHROPIC_API_KEY is not set (check .env)")
        # max_retries=0: we own retry/backoff via retry_config below, so the
        # SDK's built-in retries don't stack on top of ours.
        self._client = AsyncAnthropic(api_key=api_key, max_retries=0)
        self.retry_config = retry_config or DEFAULT_RETRY

    async def _with_retry(self, fn):
        attempt = 0
        delay = self.retry_config.backoff_base_seconds
        last_exc: Optional[Exception] = None
        while attempt < self.retry_config.max_attempts:
            try:
                return await fn()
            except anthropic.RateLimitError as exc:
                last_exc = exc
            except anthropic.APIConnectionError as exc:
                last_exc = exc
            except anthropic.APIStatusError as exc:
                if exc.status_code not in self.retry_config.retry_on_status:
                    raise
                last_exc = exc
            attempt += 1
            if attempt >= self.retry_config.max_attempts:
                break
            await asyncio.sleep(delay)
            delay *= self.retry_config.backoff_factor
        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _image_block(image_bytes: bytes, media_type: str = "image/png") -> dict:
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": base64.standard_b64encode(image_bytes).decode("ascii"),
            },
        }

    async def call_text(
        self, *, system: str, user: str, model: str, max_tokens: int
    ) -> ClaudeCallResult[str]:
        # No `temperature` param: claude-sonnet-5 (and the rest of the current
        # model family) rejects any non-default sampling value with a 400.
        # config/model_config.yaml's per-agent temperature is not forwarded.
        async def _call():
            return await self._client.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
            )

        response = await self._with_retry(_call)
        text = "".join(block.text for block in response.content if block.type == "text")
        return ClaudeCallResult(
            content=text,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )

    async def call_structured(
        self,
        *,
        system: str,
        user: str,
        output_model: type[T],
        model: str,
        max_tokens: int,
        images: Optional[list[bytes]] = None,
        image_media_type: str = "image/png",
    ) -> ClaudeCallResult[T]:
        content: list[dict] = [self._image_block(img, image_media_type) for img in (images or [])]
        content.append({"type": "text", "text": user})

        async def _call():
            return await self._client.messages.parse(
                model=model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": content}],
                output_format=output_model,
            )

        try:
            response = await self._with_retry(_call)
        except ValidationError as exc:
            # The SDK's messages.parse() raises this directly (rather than
            # setting parsed_output=None) when the model's JSON response is
            # truncated or otherwise malformed — most commonly because
            # max_tokens ran out mid-response for a large structured output.
            # Verified live: a 3-candidate design-concept batch got cut off
            # mid-string at max_tokens=2048. Normalizing this into
            # ClaudeClientError (instead of letting a raw pydantic error
            # escape) is what lets Agent.call_claude_structured_with_fallback's
            # simplified-schema retry recognize this as the same
            # "parse-shaped failure" as a refusal or an empty parsed_output.
            raise ClaudeClientError(
                f"Claude's response for {output_model.__name__} failed to parse "
                f"(likely truncated — check max_tokens): {exc}"
            ) from exc
        if response.stop_reason == "refusal":
            raise ClaudeClientError(f"Claude refused the request for {output_model.__name__}")
        if response.parsed_output is None:
            raise ClaudeClientError(f"Claude did not return a parsed {output_model.__name__}")
        return ClaudeCallResult(
            content=response.parsed_output,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )
