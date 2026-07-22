"""Ideogram API client: text-to-image generation + candidate image download.

Endpoint/auth/request shape per IMPLEMENTATION.md §6 (verify against
https://ideogram.ai/api if Ideogram changes their contract — this is the
one file to update).

Retry policy covers only transient failures (429/5xx) — 401/403 and 400 are
never retried (auth failures and rejected prompts are terminal, not
transient; see the Structured error taxonomy in IMPLEMENTATION.md §6/§10).

UNVERIFIED (stability sprint 2, 2026-07-08): the live pickleball dry run
showed all 4 `V_2` candidates come back with a baked-in colored/paper-texture
background despite `design_concept.py` asking for a transparent one in the
prompt text — `V_2`'s `/generate` endpoint has no dedicated alpha-channel/
transparent-background request field, only prompt-level instruction, which
this model does not reliably honor. If this keeps happening against the real
API, the fix is not another prompt tweak: switch `model` to `V_3` (verify it
has real alpha-channel output) or add a post-generation call to Ideogram's
`/remove-background` endpoint on each downloaded candidate before it reaches
QC Judge. Flagging here rather than silently trusting the prompt text.
"""

import asyncio
import json
import logging
import random
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

GENERATE_URL = "https://api.ideogram.ai/generate"
CANDIDATES_DIR = Path("output/candidates")
ERRORS_DIR = Path("logs/errors")

MAX_IMAGE_DOWNLOAD_BYTES = 10 * 1024 * 1024  # normal output is <2MB; bigger is suspicious
DOWNLOAD_TIMEOUT_SECONDS = 30.0
COST_PER_IMAGE_USD = 0.08  # V_2 pricing at time of build — verify current at ideogram.ai/api

MAX_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_FACTOR = 2.0
JITTER_FRACTION = 0.2
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class IdeogramError(Exception):
    """Base for all Ideogram client errors. Callers should catch this (not
    HTTP-specific exceptions) and skip the design — never crash the pipeline."""


class IdeogramAuthError(IdeogramError):
    """401/403 — bad or missing API key. Never retried."""


class IdeogramRateLimitError(IdeogramError):
    """429 that persisted through every retry."""


class IdeogramGenerationError(IdeogramError):
    """400 — Ideogram rejected the prompt itself. Never retried; fixing the
    prompt is the Design Concept Agent's job on the next run, not ours."""


class GeneratedImage(BaseModel):
    url: str
    local_path: Optional[Path] = None
    resolution: Optional[str] = None
    seed: Optional[int] = None


class IdeogramResult(BaseModel):
    run_id: str
    images: list[GeneratedImage] = Field(default_factory=list)
    cost_usd: float = 0.0


def _generate_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")


class IdeogramClient:
    def __init__(self, api_key: str, timeout: int = 60):
        if not api_key:
            raise IdeogramAuthError("IDEOGRAM_API_KEY is not set (check .env)")
        self.api_key = api_key
        self.timeout = timeout

    def _headers(self) -> dict:
        return {"Api-Key": self.api_key}

    async def generate(
        self,
        prompt: str,
        negative_prompt: str = "",
        num_images: int = 6,
        aspect_ratio: str = "ASPECT_1_1",
        model: str = "V_2",
        style_type: str = "DESIGN",
        magic_prompt_option: str = "ON",
        run_id: Optional[str] = None,
    ) -> IdeogramResult:
        # style_type="DESIGN" (better badge/text handling than "GENERAL") —
        # stability sprint 2 default (2026-07-08), still holds.
        #
        # magic_prompt_option has flipped three times:
        # - Stability sprint 2 (2026-07-08) set it to "ON": the live pickleball
        #   dry run with "OFF" produced badly misspelled badge text, and
        #   magic_prompt's own text-accuracy pass was expected to help. This
        #   was back when Ideogram was still asked to render the badge's
        #   actual decorative text itself.
        # - Prompt tweak 1 (2026-07-09) flipped it back to "OFF": the endgame
        #   text-reliability fix (2026-07-08) had moved ALL text rendering out
        #   of Ideogram entirely, so magic_prompt_option="ON"'s "helpful
        #   enhancement" behavior became a liability instead of a help — live
        #   verification showed it was a contributor to Ideogram inventing its
        #   own badge text despite the explicit no-text instruction.
        # - 2026-07-09 revert flipped it back to "ON": user preferred
        #   Ideogram-rendered badge text after visual comparison — magic_prompt
        #   boosts Ideogram's text accuracy on badge designs. Occasional
        #   misspellings caught by QC + retry.
        # Caller-overridable per-call throughout.
        # num_images default bumped 4 -> 6 in the same revert: more candidates
        # per design raises the odds a good winner survives rembg, the
        # contrast check, and QC (+$0.16/design at $0.08/image).
        run_id = run_id or _generate_run_id()
        payload = {
            "image_request": {
                "prompt": prompt,
                "aspect_ratio": aspect_ratio,
                "model": model,
                "magic_prompt_option": magic_prompt_option,
                "style_type": style_type,
                "negative_prompt": negative_prompt,
                "num_images": num_images,
            }
        }

        data = await self._generate_with_retry(payload)

        out_dir = CANDIDATES_DIR / run_id
        out_dir.mkdir(parents=True, exist_ok=True)

        images: list[GeneratedImage] = []
        for i, item in enumerate(data.get("data", [])):
            local_path = out_dir / f"candidate_{i}.png"
            await self._download_image(item["url"], local_path)
            images.append(
                GeneratedImage(
                    url=item["url"],
                    local_path=local_path,
                    resolution=item.get("resolution"),
                    seed=item.get("seed"),
                )
            )

        return IdeogramResult(
            run_id=run_id, images=images, cost_usd=round(num_images * COST_PER_IMAGE_USD, 4)
        )

    async def _generate_with_retry(self, payload: dict) -> dict:
        attempt = 1
        while True:
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    resp = await client.post(GENERATE_URL, json=payload, headers=self._headers())
            except httpx.HTTPError as exc:
                if attempt >= MAX_ATTEMPTS:
                    self._log_error(
                        f"Ideogram generate request failed after {attempt} attempts: {exc}"
                    )
                    raise IdeogramError(f"Ideogram request failed: {exc}") from exc
                await self._sleep_backoff(attempt)
                attempt += 1
                continue

            if resp.status_code in (401, 403):
                raise IdeogramAuthError(
                    f"Ideogram auth failed: HTTP {resp.status_code} — {resp.text[:200]}"
                )
            if resp.status_code == 400:
                raise IdeogramGenerationError(self._extract_error_message(resp))
            if resp.status_code in RETRYABLE_STATUS:
                if attempt >= MAX_ATTEMPTS:
                    self._log_error(
                        f"Ideogram generate failed after {attempt} attempts: "
                        f"HTTP {resp.status_code} — {resp.text[:200]}"
                    )
                    if resp.status_code == 429:
                        raise IdeogramRateLimitError(
                            f"Ideogram rate-limited after {attempt} attempts"
                        )
                    raise IdeogramError(
                        f"Ideogram HTTP {resp.status_code} after {attempt} attempts: "
                        f"{resp.text[:200]}"
                    )
                await self._sleep_backoff(attempt)
                attempt += 1
                continue
            if resp.status_code >= 400:
                self._log_error(
                    f"Ideogram generate failed: HTTP {resp.status_code} — {resp.text[:200]}"
                )
                raise IdeogramError(f"Ideogram HTTP {resp.status_code}: {resp.text[:200]}")

            try:
                return resp.json()
            except ValueError as exc:
                raise IdeogramError(f"Ideogram non-JSON response: {exc}") from exc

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
            for key in ("error", "message", "detail"):
                if data.get(key):
                    return str(data[key])
        return resp.text[:200]

    async def _download_image(self, url: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        total = 0
        try:
            async with (
                httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT_SECONDS) as client,
                client.stream("GET", url) as resp,
            ):
                resp.raise_for_status()
                with dest.open("wb") as f:
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > MAX_IMAGE_DOWNLOAD_BYTES:
                            raise IdeogramError(
                                f"Image at {url} exceeded "
                                f"{MAX_IMAGE_DOWNLOAD_BYTES}-byte download cap"
                            )
                        f.write(chunk)
        except Exception as exc:
            dest.unlink(missing_ok=True)
            self._log_error(f"Ideogram image download failed for {url}: {exc}")
            if isinstance(exc, IdeogramError):
                raise
            raise IdeogramError(f"Ideogram image download failed for {url}: {exc}") from exc

    @staticmethod
    def _log_error(message: str) -> None:
        ERRORS_DIR.mkdir(parents=True, exist_ok=True)
        log_path = ERRORS_DIR / f"ideogram_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "client": "ideogram",
            "message": message,
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        logger.error(message)
