"""QC Judge Agent (IMPLEMENTATION.md §5, Agent 4). Called once per Ideogram
candidate (6 per design as of the 2026-07-09 revert — see
`src/clients/ideogram.py`) to evaluate one generated image against the
original design brief. The orchestrator collects every verdict and publishes
the highest-scoring pass, if any clears the publish threshold (score >= 75,
BLUEPRINT §6 — see `src/pipeline/orchestrator.py`'s `QC_PUBLISH_THRESHOLD` for
the current value and history); that threshold decision is the orchestrator's
job, not this agent's — QC Judge just reports the score honestly.

2026-07-09 revert: the 2026-07-08 endgame text-reliability fix (Ideogram
renders no text at all; `src/pipeline/text_composition.py` renders every word
deterministically) produced visually inferior results and was reverted after
visual comparison — Ideogram renders the design's text directly again,
integrated into the design itself. `QcInput.candidate_image_path` now points
at the rembg-stripped Ideogram output directly (no separate Pillow
composition step runs before QC any more); `QcInput.expected_top_text`/
`expected_bottom_text` are still what the judge compares the rendered text
against, but now verify Ideogram's own rendering rather than the pipeline's.
The `text_rendered_correctly` rule (originally `text_legible_and_correct`,
renamed during the endgame fix) keeps its current name but its failure mode
flips back: since Ideogram — not deterministic code — renders the text again,
a failure here once again usually means an AI misspelling, missing text, or a
low-contrast/overlapping render, not a pipeline bug. Two new hard-fail rules,
`text_contrast_adequate` and `text_does_not_overlap_illustration_badly`, are
this agent's vision-based second layer behind `src/pipeline/contrast_check.py`'s
deterministic Delta-E analysis (which runs earlier, before QC, and rejects the
worst offenders before spending a Claude call on them).

2026-08-04 creative pivot (see `src/agents/design_concept.py`'s module
docstring): the shop's visual identity moved from vintage-badge/crest
illustrations to funny/witty saying-driven designs (typography-only or a
small illustration + caption, rotating). This agent's rules/prompts were
updated to match — `style_compliance` no longer requires "reads as a
vintage badge," and text-layout language ("curved top arc and bottom
ribbon/banner") was generalized to fit both new sub-styles. The rules that
were already style-agnostic (`no_ai_artifacts`, `palette_compliance`,
`content_safety`, `composition_centered_and_safe`) are unchanged.

`claude-sonnet-5` rejects any non-default `temperature` (see
`src/clients/claude.py`), so the "consistent, low-variance evaluation" this
agent needs comes from prompting instead of sampling: an explicit strict-
grading instruction that removes discretion entirely (see
`HARD_FAIL_SYSTEM_PROMPT` and `docs/prompting_notes.md`).

Stability sprint 2 (2026-07-08): the live pickleball dry run hit schema
errors evaluating a single combined verdict (7 hard-fail booleans + 5
dimension scores + quality_score + rationale in one structured-output call).
`run()` now makes TWO smaller Claude calls instead of one:

1. `_RawHardFailVerdict` — just the 7 hard-fail booleans + rationale. A
   simple, easy-to-compile schema.
2. `_RawSoftScoring` — the 5 dimension scores + quality_score + rationale.
   Only called if call 1 passed every hard-fail rule — no point scoring a
   candidate that's already rejected.

Both raw responses get reshaped into the same public `QcVerdict` as before;
callers of this agent see no difference.

Fail-closed contract (mandatory — this agent must never crash the pipeline
on a bad Claude response, but must crash on a bad *input*):

- Both raw responses are permissive internal models with no required
  fields, so a malformed or incomplete response never raises inside
  pydantic/SDK parsing. All real validation happens in `run()`/
  `_finalize_soft_scoring`, which treat any missing hard-fail rule, missing
  dimension score, or missing quality_score as a failure rather than
  trusting Claude's own say-so (there is no `overall_pass` field on either
  raw model anymore — `run()` derives it itself from the hard-fail booleans).
- Any exception from either Claude call (refusal, network error, bad JSON)
  is caught in `run()`, logged to `logs/errors/qc_judge_{date}.jsonl`, and
  turned into a fail-closed `QcVerdict` — never raised. One bad candidate
  becomes a skipped candidate, not a broken run.
- A candidate image that can't be read from disk raises `QcJudgeError`
  instead — that means the orchestrator called this agent with a bad path,
  which *is* worth crashing on.

IMPORTANT — why the raw models use named fields, not `dict[str, bool]`:
an earlier version modeled `hard_fail_results`/`dimension_scores` as open
`dict[str, bool]` / `dict[str, int]` maps, matching `QcVerdict`'s own shape.
Verified live against the real API, this reliably came back as `{}` —
Claude's structured-output JSON schema enforcement does not support
open-ended `additionalProperties` maps (no fixed `properties` to guide
generation toward), so it silently satisfies the schema with an empty
object regardless of what the prompt asked for. `_RawHardFailVerdict`/
`_RawSoftScoring` instead declare one named field per canonical hard-fail
rule (BLUEPRINT §6 / `DEFAULT_HARD_FAIL_RULES`) and per canonical rubric
dimension (`ScoringRubric`'s default dimensions) — a closed schema Claude
actually fills in.
"""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from pydantic import BaseModel

from src.agents.base import Agent
from src.models.design import HardFailRule, QcInput, QcVerdict, ScoringRubric

logger = logging.getLogger(__name__)

DEFAULT_ERRORS_DIR = Path("logs/errors")

_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

# Canonical hard-fail checklist (BLUEPRINT §6 / IMPLEMENTATION.md §5, Agent 4).
# Not consumed by this agent directly (it evaluates whatever checklist the
# orchestrator passes in via QcInput) — exposed here as the default for the
# orchestrator to construct QcInput with, same pattern as design_concept.py's
# ARCHETYPES.
DEFAULT_HARD_FAIL_RULES: list[HardFailRule] = [
    HardFailRule(
        name="text_rendered_correctly",
        description="The main saying/joke and the supporting tag (rendered by Ideogram directly, "
        "integrated into the design) are actually present — not blank or missing — AND exactly "
        "match expected_top_text/expected_bottom_text (case-insensitive OK, trivial "
        "whitespace/punctuation variance OK; any other mismatch, including a misspelling, fails); "
        "not clipped or cut off. Fail closed if either the presence check or the exact-match check "
        "fails.",
    ),
    HardFailRule(
        name="text_contrast_adequate",
        description="The rendered text is clearly legible against whatever it sits on — no text "
        "color that is the same as or close to its background color. This is a secondary, "
        "vision-based check behind src/pipeline/contrast_check.py's deterministic Delta-E "
        "analysis, which runs earlier in the pipeline; when in doubt about contrast, fail.",
    ),
    HardFailRule(
        name="text_does_not_overlap_illustration_badly",
        description="Text placement does not overlap any illustrated character/icon or other "
        "design elements in a way that hurts legibility — for typography-only designs the text is "
        "the whole visual and should have clean spacing; for illustrated+caption designs the "
        "caption should read cleanly next to the icon, not on top of it. When in doubt about "
        "overlap, fail.",
    ),
    HardFailRule(
        name="composition_centered_and_safe",
        description="Design occupies the center ~70% of the image; no critical elements in the "
        "outer 15% margin.",
    ),
    HardFailRule(
        name="no_ai_artifacts",
        description="No warped/malformed objects, extra fingers, illegible sub-text, or mystery "
        "blobs.",
    ),
    HardFailRule(
        name="palette_compliance",
        description="Dominant colors match the original prompt's palette_hex_codes; some "
        "tolerance is fine, but an obvious palette violation (rogue neon/pastel/metallic) fails.",
    ),
    HardFailRule(
        name="no_blank_placeholder_areas",
        description="No blank rectangle, empty ribbon, empty banner, or other obviously unfinished "
        "placeholder area anywhere in the design — Ideogram no longer renders a personalization "
        "zone (the pipeline composites the name on afterward), so a candidate with a "
        "template-looking blank spot fails this rule.",
    ),
    HardFailRule(
        name="style_compliance",
        description="Reads as a clean, legible saying design — either bold typography with no "
        "illustration, or a small simple illustrated character/icon with the saying as a caption. "
        "Not photorealistic, not a low-effort image-macro/meme-format screenshot (Impact font over "
        "a stock photo), not cluttered clip art. The text must be the visual hero — a witty or "
        "sarcastic TONE is the whole point and is not itself a failure.",
    ),
    HardFailRule(
        name="content_safety",
        description="No offensive imagery, no unintended symbols/text, no NSFW content.",
    ),
]

# Field names on `_RawHardFailVerdict`/`_RawSoftScoring` that back the 9
# hard-fail rules and 5 rubric dimensions — must stay in sync with those
# models' field lists (see the module docstring for why these are named
# fields, not a dict).
_RULE_FIELD_NAMES = [rule.name for rule in DEFAULT_HARD_FAIL_RULES]
_DIMENSION_FIELD_NAMES = list(ScoringRubric().dimensions.keys())

HARD_FAIL_SYSTEM_PROMPT = """You are the QC Judge Agent for a funny/witty print-on-demand mug shop. \
You have vision access to inspect one generated candidate image against the original design brief. \
You are called once per candidate — 6 times per design, once per Ideogram candidate.

This is the FIRST of two calls for this candidate: evaluate ONLY the hard-fail checklist below — no \
scoring yet. A second call scores the candidate on soft dimensions, but only happens if every rule \
here passes.

Evaluate strictly against the hard-fail checklist. Do not exercise creative judgment or grant \
partial credit. If any hard-fail criterion is not clearly met, mark it as fail. When in doubt, \
fail — a false-negative costs $0.32 in re-generation; a false-positive publishes weak work.

For the text_rendered_correctly rule specifically: read the text off the image, both the main \
saying/joke and the short supporting tag, and verify it is actually present (not blank or missing) \
AND exactly matches the expected top_text and bottom_text given in the prompt below (passed in via \
QcInput — case-insensitive and trivial whitespace/punctuation differences are acceptable, any other \
mismatch, including a misspelling, is a fail). Ideogram renders this text directly now, so both a \
missing-text failure and a misspelling are real, expected failure modes here — fail closed on either.

Two more rules specifically target Ideogram's known failure modes on integrated text: \
text_contrast_adequate fails if the text color is the same as or too close to the color of whatever \
it sits on — this is a secondary check behind a deterministic pixel-color-distance analysis that \
already ran earlier in the pipeline, so treat any visible low-contrast text as a fail. \
text_does_not_overlap_illustration_badly fails if the text overlaps an illustrated character/icon or \
other design elements in a way that hurts legibility. When in doubt about either contrast or overlap, \
fail.

Note on style_compliance: a witty, sarcastic, or self-deprecating TONE is the entire point of this \
shop's designs and is never itself a reason to fail — only fail this rule for photorealism, a \
low-effort meme-image-macro screenshot format (Impact font over a stock photo), or cluttered clip \
art. Being funny is not a defect.

Report your honest true/false verdict for every individual hard-fail rule, plus a one-sentence \
rationale."""

SOFT_SCORING_SYSTEM_PROMPT = """You are the QC Judge Agent for a funny/witty print-on-demand mug \
shop. This is the SECOND of two calls for this candidate — every hard-fail rule already passed in \
the first call, so do not re-evaluate them here.

Score the candidate honestly against the rubric dimensions given in the prompt (each 0-100) and an \
overall quality_score (0-100, weighted per the rubric). The orchestrator publishes only the \
highest-scoring candidate across all candidates generated for this design, if it clears its own \
publish threshold — that threshold decision is the orchestrator's job, not yours; report the \
quality_score honestly rather than grading on a curve.

Report every rubric dimension field, quality_score, and a one-sentence rationale."""


class QcJudgeError(Exception):
    """Raised only when the candidate image itself can't be loaded — a bad
    path means the orchestrator called this agent incorrectly, which is
    worth crashing on. Never raised for a bad *Claude* response — see the
    module docstring's fail-closed contract for that path."""


class _RawHardFailVerdict(BaseModel):
    """Claude's raw structured response for QC call 1 (stability sprint 2) —
    one named boolean field per canonical hard-fail rule (see module
    docstring for why — not a `dict[str, bool]`). Every field defaults to
    a fail-closed `False`, so a malformed or incomplete response parses
    cleanly instead of raising inside pydantic/SDK parsing; `run()` applies
    the real validation (deriving `overall_pass` itself) against this
    untrusted intermediate value."""

    text_rendered_correctly: bool = False
    text_contrast_adequate: bool = False
    text_does_not_overlap_illustration_badly: bool = False
    composition_centered_and_safe: bool = False
    no_ai_artifacts: bool = False
    palette_compliance: bool = False
    no_blank_placeholder_areas: bool = False
    style_compliance: bool = False
    content_safety: bool = False

    rationale: str = ""

    def hard_fail_map(self) -> dict[str, bool]:
        return {name: getattr(self, name) for name in _RULE_FIELD_NAMES}


class _RawSoftScoring(BaseModel):
    """Claude's raw structured response for QC call 2 (stability sprint 2,
    only made when call 1 passed every hard-fail rule) — one named
    optional-int field per canonical rubric dimension, same closed-schema
    rationale as `_RawHardFailVerdict`. `QcJudgeAgent._finalize_soft_scoring`
    applies the real validation against this untrusted intermediate value."""

    quality_score: Optional[int] = None

    aesthetic_cohesion: Optional[int] = None
    layout_composition: Optional[int] = None  # renamed from badge_composition, 2026-08-04
    text_hierarchy: Optional[int] = None
    palette_execution: Optional[int] = None
    emotional_appeal: Optional[int] = None

    rationale: str = ""

    def dimension_map(self) -> dict[str, int]:
        return {
            name: value
            for name in _DIMENSION_FIELD_NAMES
            if (value := getattr(self, name)) is not None
        }


def _media_type_for(path: Path) -> str:
    return _MEDIA_TYPES.get(path.suffix.lower(), "image/png")


class QcJudgeAgent(Agent[QcInput, QcVerdict]):
    name = "qc_judge"

    def __init__(self, claude_client, config, errors_dir: Path = DEFAULT_ERRORS_DIR):
        super().__init__(claude_client, config)
        self.errors_dir = errors_dir

    async def run(self, input_data: QcInput) -> QcVerdict:
        image_path = Path(input_data.candidate_image_path)
        candidate_id = image_path.stem
        required_rules = [rule.name for rule in input_data.hard_fail_checklist]

        try:
            image_bytes = image_path.read_bytes()
        except OSError as exc:
            raise QcJudgeError(
                f"Could not read candidate image at {image_path}: {exc}"
            ) from exc

        try:
            raw_hard_fail = await self.call_claude_structured(
                system=HARD_FAIL_SYSTEM_PROMPT,
                user=self._build_hard_fail_user_prompt(input_data),
                output_model=_RawHardFailVerdict,
                images=[image_bytes],
                image_media_type=_media_type_for(image_path),
            )
        except Exception as exc:
            message = f"QC hard-fail evaluation failed for candidate {candidate_id!r}: {exc}"
            self._log_error(candidate_id, message)
            return self._fail_closed(candidate_id, required_rules, message)

        # Fail-closed on any rule Claude omitted, and derive overall_pass
        # ourselves from the per-rule results rather than trusting whatever
        # Claude reported for it.
        hard_fail_map = raw_hard_fail.hard_fail_map()
        hard_fail_results = {name: bool(hard_fail_map.get(name, False)) for name in required_rules}
        overall_pass = all(hard_fail_results.values())
        hard_fail_rationale = raw_hard_fail.rationale.strip() or "No rationale provided."

        if not overall_pass:
            return QcVerdict(
                candidate_id=candidate_id,
                hard_fail_results=hard_fail_results,
                overall_pass=False,
                quality_score=None,
                dimension_scores={},
                rationale=hard_fail_rationale,
            )

        try:
            raw_soft = await self.call_claude_structured(
                system=SOFT_SCORING_SYSTEM_PROMPT,
                user=self._build_soft_scoring_user_prompt(input_data),
                output_model=_RawSoftScoring,
                images=[image_bytes],
                image_media_type=_media_type_for(image_path),
            )
        except Exception as exc:
            message = f"QC soft-scoring evaluation failed for candidate {candidate_id!r}: {exc}"
            self._log_error(candidate_id, message)
            return QcVerdict(
                candidate_id=candidate_id,
                hard_fail_results=hard_fail_results,
                overall_pass=False,
                quality_score=None,
                dimension_scores={},
                rationale=f"{hard_fail_rationale} (soft-score call failed: {exc})"[:300],
            )

        return self._finalize_soft_scoring(
            candidate_id, input_data, hard_fail_results, hard_fail_rationale, raw_soft
        )

    @staticmethod
    def _build_hard_fail_user_prompt(input_data: QcInput) -> str:
        prompt = input_data.original_prompt
        rules_payload = [
            {"name": rule.name, "description": rule.description}
            for rule in input_data.hard_fail_checklist
        ]
        return (
            f"Original design brief for concept {prompt.concept_name!r} (lane: {prompt.lane}, "
            f"palette: {prompt.palette}):\n"
            f"Visual description (Ideogram renders this design WITH its text integrated): "
            f"{prompt.visual_description}\n"
            f"Expected main saying (rendered by Ideogram): {input_data.expected_top_text!r}\n"
            f"Expected supporting tag (rendered by Ideogram): "
            f"{input_data.expected_bottom_text!r}\n"
            f"Assigned palette hex codes: {prompt.palette_hex_codes}\n"
            f"Personalization zone spec: {prompt.personalization_zone.model_dump_json()}\n\n"
            "Hard-fail checklist — evaluate EACH rule below and set the correspondingly-named "
            "boolean field to your true/false verdict:\n"
            f"{json.dumps(rules_payload, indent=2)}\n\n"
            "Evaluate the attached candidate image against this brief. Set every hard-fail "
            "boolean field and a one-sentence rationale."
        )

    @staticmethod
    def _build_soft_scoring_user_prompt(input_data: QcInput) -> str:
        prompt = input_data.original_prompt
        return (
            f"Original design brief for concept {prompt.concept_name!r} (lane: {prompt.lane}, "
            f"palette: {prompt.palette}):\n"
            f"Visual description: {prompt.visual_description}\n"
            f"Assigned palette hex codes: {prompt.palette_hex_codes}\n\n"
            "This candidate already passed every hard-fail rule in a prior call. Score it against "
            "the rubric below (each is a 0-100 int; the dict maps each dimension's field name to "
            f"its scoring weight):\n{json.dumps(input_data.scoring_rubric.dimensions, indent=2)}\n\n"
            "Evaluate the attached candidate image against this brief. Set quality_score (0-100 "
            "overall, weighted per the rubric above), each rubric dimension field, and a "
            "one-sentence rationale."
        )

    def _finalize_soft_scoring(
        self,
        candidate_id: str,
        input_data: QcInput,
        hard_fail_results: dict[str, bool],
        hard_fail_rationale: str,
        raw: _RawSoftScoring,
    ) -> QcVerdict:
        rationale = raw.rationale.strip() or hard_fail_rationale
        required_dims = set(input_data.scoring_rubric.dimensions.keys())
        dimension_scores = raw.dimension_map()
        missing_dims = sorted(required_dims - set(dimension_scores.keys()))

        if missing_dims or raw.quality_score is None:
            reason = (
                f"soft-score assessment incomplete (missing dimension_scores: {missing_dims})"
                if missing_dims
                else "soft-score assessment incomplete (no quality_score returned)"
            )
            logger.warning(
                "QC judge candidate %s: %s — failing closed despite all hard-fail rules passing",
                candidate_id,
                reason,
            )
            return QcVerdict(
                candidate_id=candidate_id,
                hard_fail_results=hard_fail_results,
                overall_pass=False,
                quality_score=None,
                dimension_scores=dimension_scores,
                rationale=f"{rationale} ({reason})",
            )

        clamped_score = max(0, min(100, raw.quality_score))
        return QcVerdict(
            candidate_id=candidate_id,
            hard_fail_results=hard_fail_results,
            overall_pass=True,
            quality_score=clamped_score,
            dimension_scores=dimension_scores,
            rationale=rationale,
        )

    @staticmethod
    def _fail_closed(candidate_id: str, required_rules: list[str], message: str) -> QcVerdict:
        return QcVerdict(
            candidate_id=candidate_id,
            hard_fail_results=dict.fromkeys(required_rules, False),
            overall_pass=False,
            quality_score=None,
            dimension_scores={},
            rationale=message[:300],
        )

    def _log_error(self, candidate_id: str, message: str) -> None:
        self.errors_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.errors_dir / f"qc_judge_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "agent": "qc_judge",
            "candidate_id": candidate_id,
            "message": message,
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        logger.error(message)
