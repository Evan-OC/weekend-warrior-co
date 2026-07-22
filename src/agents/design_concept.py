"""Design Concept Agent (IMPLEMENTATION.md §5, Agent 3). Runs daily, once per
lane, and turns a trend brief + SEO target keyword into a fully assembled
`IdeogramPrompt` ready for `IdeogramClient.generate()`.

`claude-sonnet-5` rejects any non-default `temperature` (see `src/clients/claude.py`),
so the "creative variance" this agent needs comes from prompting instead of
sampling (see `docs/prompting_notes.md`). Three layers, all mandatory:

1. **Multi-shot with selection** — one Claude call returns 3 distinct concept
   candidates, each self-scored against the target keyword; the recommended
   (or highest-scoring, if none is flagged recommended) candidate wins.
2. **Explicit exclusion prompting** — `published_history` is embedded verbatim
   in the system prompt with an instruction to reject anything that reads as
   a variation of a listed concept.
3. **Deterministic archetype rotation** — a cursor in `state/cadence_state.json`
   (`archetype_cursors[lane]`) cycles through badge archetypes per lane,
   filtered by palette compatibility, and is passed to Claude as a required
   structural constraint.

After Claude responds, three programmatic checks run before a candidate can
ship: palette-hex compliance (corrected, not just rejected, when possible),
personalization-zone shape (hard non-negotiable — Printify overlay
compatibility), and concept-name non-duplication against `published_history`.
Candidates are tried in preference order (winner first, then the rest by
score) until one clears both hard-fail checks; if none do, `DesignConceptError`
is raised rather than shipping a design that violates brand rules.

2026-07-09 revert: the endgame text-reliability fix (2026-07-08, moving ALL
badge text out of Ideogram into deterministic Pillow rendering) produced
visually inferior badges — flat, low-contrast text competing with the
illustration instead of integrated into it. Ideogram-rendered badge text,
with its own contrast-aware placement on the shield/ribbon shapes, looked
much better despite occasional misspellings. Reverted: Ideogram renders the
badge WITH its top/bottom text integrated again (see `INTEGRATED_TEXT_CLAUSE`
below) — `top_text_content`/`bottom_text_content` are now both the literal
phrases Ideogram is instructed to render AND what QC Judge verifies its
output against (see `src/agents/qc_judge.py`). Misspellings are an accepted
trade-off, managed with layered automated defenses instead of a human
approval gate: `src/pipeline/contrast_check.py`'s deterministic ΔE analysis,
QC Judge's `text_contrast_adequate`/`text_does_not_overlap_illustration_badly`
hard-fail rules, a raised publish threshold, and more candidates per design
(see `src/pipeline/orchestrator.py`, `src/clients/ideogram.py`). See
`docs/prompting_notes.md` for the full reasoning.
"""

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field

from src.agents.base import Agent
from src.models.design import DesignConceptInput, IdeogramPrompt, PersonalizationZone
from src.models.run import CadenceState

logger = logging.getLogger(__name__)

DEFAULT_CADENCE_STATE_PATH = Path("state/cadence_state.json")
DEFAULT_ERRORS_DIR = Path("logs/errors")

# Badge archetypes to rotate through per lane (BLUEPRINT §2 + task spec).
# `nautical_emblem` is the one archetype restricted to the nautical palette;
# everything else is compatible with either sub-palette.
#
# Renamed 2026-07-09, pre-dating the same day's text-rendering revert above
# (prompt tweak 2, OCR-filter follow-up — the OCR reject-on-any-text filter
# itself was removed by the revert, since Ideogram is asked to render text
# again, but this identifier rename is harmless and left in place):
# `national_park_circular` -> `circular_outdoor_emblem` and `ranger_badge` ->
# `star_shaped_crest` keep the same intended visual shape/composition but
# drop the text-having-genre naming that seeds Ideogram's own prompt
# interpretation. No state migration needed: `archetype_cursors` stores an
# integer rotation INDEX per lane, not the archetype name itself (see
# `_rotate_archetype` below), and these are renamed in place at their same
# list positions (0 and 3) — old cursor values stay valid.
ARCHETYPES: list[str] = [
    "circular_outdoor_emblem",
    "varsity_shield_with_banner",
    "nautical_emblem",
    "star_shaped_crest",
    "vintage_sports_crest",
    "vintage_police_shield",
    "heraldic_emblem",
]
NAUTICAL_ONLY_ARCHETYPES = {"nautical_emblem"}

# 2026-07-09 revert: Ideogram renders the badge's top/bottom text again (see
# the module docstring). `INTEGRATED_TEXT_CLAUSE_TEMPLATE`/`NEGATIVE_TEXT_TERMS`
# below replace the endgame fix's NO_TEXT_CLAUSE/all-text-banned negative
# terms — appended to every prompt (Claude-authored or fallback) via
# `_augment_ideogram_prompt_string`/`_augment_negative_prompt`, so the
# contrast-and-spelling guidance holds regardless of what Claude writes.
# `top_text_content`/`bottom_text_content` are collected from Claude (or the
# fallback template) as plain strings that are BOTH quoted directly into the
# Ideogram-facing prompt (what Ideogram is told to render) AND passed to QC
# Judge as `expected_top_text`/`expected_bottom_text` (what the judge verifies
# the rendered image against) — see `src/agents/qc_judge.py`.
TRANSPARENT_BACKGROUND_CLAUSE = (
    "Transparent background. Badge floats on empty transparent canvas with no "
    "background color. PNG with alpha channel."
)
NEGATIVE_BACKGROUND_TERMS = (
    "cream background, tan background, colored background, background frame, "
    "background border, paper texture background, solid background rectangle"
)

INTEGRATED_TEXT_CLAUSE_TEMPLATE = (
    'Render the badge WITH integrated text: the top phrase "{top_text}" curved along the '
    'shield or outer arc, and the bottom phrase "{bottom_text}" on a ribbon or banner beneath '
    "it. Spell both phrases EXACTLY as given, in bold, legible lettering. The text color must "
    "strongly contrast the shape it sits on (e.g. cream text on a green shield, dark text on a "
    "rust ribbon) — text and its background must never be the same or a similar color."
)
NEGATIVE_TEXT_TERMS = (
    "misspelled text, garbled text, invisible text, low contrast text, cream text on cream "
    "background, matching color text and background, illegible text"
)

# Fix 2 (2026-07-08 production-blocking issue): Ideogram was being asked for a
# blank personalization rectangle and every candidate — including QC-approved
# winners — shipped with an obviously template-generated blank spot at the
# bottom. Personalization is composited by `src/pipeline/text_composition.py`
# after QC approval instead, so Ideogram must produce a COMPLETE,
# self-contained illustration — the top/bottom decorative ribbon/banner
# shapes carry their own integrated text (see INTEGRATED_TEXT_CLAUSE_TEMPLATE
# above), but no separate blank reserved sub-region anywhere in the
# composition for the buyer's name.
NEGATIVE_BLANK_ZONE_TERMS = (
    "blank rectangle, empty ribbon, empty banner, blank placeholder, empty text "
    "zone, unfinished text area"
)

# Brand cleanup (2026-07-11): a fixed founding year is meaningless clutter on
# a shop selling to many buyers over time — should never appear on any
# output. Three enforcement layers, all mandatory: NO_YEAR_REFERENCES_RULE
# (system prompt, see _build_system_prompt), NEGATIVE_YEAR_TERMS (here,
# discourages Ideogram from rendering one even if Claude's text somehow
# includes one), and _contains_banned_year_reference() (programmatic,
# fail-closed post-hoc rejection of any candidate whose text slips through
# both prompt-level defenses anyway).
NEGATIVE_YEAR_TERMS = "Est., Established, ESTD, Since, founding year, date, year number, YYYY, 2024, 2025"


class DesignConceptError(Exception):
    """Programmer-facing failure: every candidate from a multi-shot call failed
    post-hoc brand-rule verification, or the assigned palette has no hex codes
    to verify/correct against. Better to skip a design than ship one that
    violates brand rules."""


def _compatible_archetypes(palette: str) -> list[str]:
    if palette == "nautical":
        return list(ARCHETYPES)
    return [a for a in ARCHETYPES if a not in NAUTICAL_ONLY_ARCHETYPES]


def _palette_hex_map(brand_config: dict, palette: str) -> dict[str, str]:
    palette_block = brand_config.get("palettes", {}).get(palette, {}) or {}
    return {
        name: value
        for name, value in palette_block.items()
        if name != "used_for" and isinstance(value, str) and value.startswith("#")
    }


def _hex_to_rgb(hex_code: str) -> tuple[int, int, int]:
    h = hex_code.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _nearest_palette_hex(hex_code: str, palette_hexes: list[str]) -> str:
    try:
        target = _hex_to_rgb(hex_code)
    except (ValueError, IndexError):
        # Unparseable color from Claude — can't compute a distance, so fall
        # back to the first palette color rather than crashing the run.
        return palette_hexes[0]

    def _distance(candidate: str) -> int:
        r, g, b = _hex_to_rgb(candidate)
        tr, tg, tb = target
        return (r - tr) ** 2 + (g - tg) ** 2 + (b - tb) ** 2

    return min(palette_hexes, key=_distance)


def _correct_palette_hex_codes(hex_codes: list[str], palette_hexes: list[str]) -> list[str]:
    """Drop any color not in the assigned palette, replacing it with the
    nearest palette color so the design still ships with a full color set."""
    allowed = {h.lower(): h for h in palette_hexes}
    corrected = []
    for code in hex_codes:
        canonical = allowed.get(code.lower())
        corrected.append(canonical if canonical is not None else _nearest_palette_hex(code, palette_hexes))
    return corrected


# Case-insensitive, word-boundary-matched (not raw substring) tokens that
# flag a founding-year reference — matching bare "est" as a substring would
# also reject ordinary words like "BEST"/"TESTED"/"GREATEST", which have
# nothing to do with "Est." as an abbreviation.
_BANNED_YEAR_TOKENS = {"est", "estd", "established", "since"}
_YEAR_NUMBER_PATTERN = re.compile(r"\b(\d{4})\b")
_MIN_BANNED_YEAR = 1900
_MAX_BANNED_YEAR = 2100


def _contains_banned_year_reference(text: str) -> bool:
    """Brand cleanup (2026-07-11): true if `text` contains the standalone
    word "est"/"estd"/"established"/"since" (case-insensitive; e.g. "Est.",
    "EST", "Since" all match, but "BEST"/"TESTED" do not — those are
    substrings, not whole words) or any 4-digit number in
    [`_MIN_BANNED_YEAR`, `_MAX_BANNED_YEAR`]. The programmatic, fail-closed
    backstop behind `NO_YEAR_REFERENCES_RULE`/`NEGATIVE_YEAR_TERMS` — a fixed
    founding year is meaningless clutter on a shop selling to many buyers
    over time and should never appear on any output."""
    words = re.findall(r"[a-z]+", text.lower())
    if any(word in _BANNED_YEAR_TOKENS for word in words):
        return True
    return any(
        _MIN_BANNED_YEAR <= int(match.group(1)) <= _MAX_BANNED_YEAR
        for match in _YEAR_NUMBER_PATTERN.finditer(text)
    )


# Programmatic backstop (2026-07-14, root-caused after two consecutive
# pickleball QC failure streaks): TEXT_RULES already tells Claude "Do NOT
# ask for a blank rectangle, empty placeholder, or any other obviously
# reserved/unfinished zone" — personalization is composited on after QC, so
# Ideogram should never be asked to leave room for it. Verified against real
# output (logs/runs/, output/rejected/*.json), Claude ignores this instruction
# in the majority of candidates: `ideogram_prompt_string` routinely still
# contains a sentence like "reserved only as a clean rectangle for later
# personalization overlay". That sentence fights the NEGATIVE_BLANK_ZONE_TERMS
# negative prompt (contradictory positive + negative instructions), and the
# same language leaking into `visual_description` primes QC Judge's own
# grading context to half-expect a blank zone. Same pattern as
# `_contains_banned_year_reference`'s fail-closed backstop for year
# references, except here we strip the offending sentence rather than reject
# the whole candidate — rejecting would exhaust the 3-candidate pool too often
# given how common the violation is.
_RESERVED_ZONE_TRIGGER_PHRASES = (
    "reserved",
    "personalization overlay",
    "left plain",
    "left blank",
    "leave blank",
    "leave empty",
    "leave room",
    "empty space",
    "empty area",
    "blank rectangle",
    "blank space",
    "blank area",
    "unfinished",
    "placeholder",
)


def _strip_reserved_zone_sentences(text: str) -> str:
    """Drops any sentence containing a `_RESERVED_ZONE_TRIGGER_PHRASES` hit,
    case-insensitively. Falls back to the original text if stripping would
    empty it out entirely (degraded but non-empty beats a blank Ideogram
    prompt)."""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    kept = [
        s for s in sentences if not any(phrase in s.lower() for phrase in _RESERVED_ZONE_TRIGGER_PHRASES)
    ]
    stripped = " ".join(s for s in kept if s).strip()
    return stripped or text.strip()


def _augment_ideogram_prompt_string(prompt_string: str, top_text: str, bottom_text: str) -> str:
    integrated_text_clause = INTEGRATED_TEXT_CLAUSE_TEMPLATE.format(top_text=top_text, bottom_text=bottom_text)
    parts = [prompt_string.strip(), integrated_text_clause, TRANSPARENT_BACKGROUND_CLAUSE]
    return " ".join(part for part in parts if part)


def _augment_negative_prompt(negative_prompt: str) -> str:
    negative_prompt = negative_prompt.strip()
    extra = (
        f"{NEGATIVE_BACKGROUND_TERMS}, {NEGATIVE_BLANK_ZONE_TERMS}, {NEGATIVE_TEXT_TERMS}, "
        f"{NEGATIVE_YEAR_TERMS}"
    )
    if not negative_prompt:
        return extra
    return f"{negative_prompt}, {extra}"


class _ConceptCandidate(BaseModel):
    """One of the 3 multi-shot candidates Claude returns in a single call —
    not the final IdeogramPrompt, which is assembled after selection +
    verification (see DesignConceptAgent.run).

    `relevance_score`/`distinctiveness_score`/`buyer_appeal_score` are three
    named int fields, not a `scores: dict[str, int]` open map — see
    docs/prompting_notes.md and qc_judge.py's module docstring for why: an
    open dict here reliably came back as `{}` against the real API (verified
    live), silently discarding the multi-shot scoring this agent's whole
    "variance via selection" design depends on."""

    concept_name: str
    visual_description: str
    # Quoted directly into the Ideogram-facing prompt (see
    # INTEGRATED_TEXT_CLAUSE_TEMPLATE/_augment_ideogram_prompt_string above)
    # AND handed to QC Judge as expected_top_text/expected_bottom_text — see
    # module docstring.
    top_text_content: str
    bottom_text_content: str
    palette_hex_codes: list[str]
    personalization_zone: PersonalizationZone
    ideogram_prompt_string: str
    negative_prompt: str
    relevance_score: int = 0
    distinctiveness_score: int = 0
    buyer_appeal_score: int = 0
    recommended: bool = False


class _ConceptCandidateBatch(BaseModel):
    candidates: list[_ConceptCandidate] = Field(min_length=3, max_length=3)


class _ConceptCandidateBatchSimple(BaseModel):
    """Simplified retry schema (stability sprint Phase 3): ONE candidate
    instead of 3. Used for a single retry when the full 3-candidate ask
    fails to parse — a smaller response is more likely for Claude to satisfy
    cleanly. See DesignConceptAgent.run / call_claude_structured_with_fallback."""

    candidates: list[_ConceptCandidate] = Field(min_length=1, max_length=1)


def _total_score(candidate: _ConceptCandidate) -> int:
    return candidate.relevance_score + candidate.distinctiveness_score + candidate.buyer_appeal_score


def _pick_winner(candidates: list[_ConceptCandidate]) -> _ConceptCandidate:
    """The recommended candidate wins. If none (or more than one, ambiguously)
    is flagged recommended, fall back to the highest total score."""
    recommended = [c for c in candidates if c.recommended]
    pool = recommended or candidates
    return max(pool, key=_total_score)


def _upgrade_simple_batch(simple: BaseModel) -> _ConceptCandidateBatch:
    """Reshapes a `_ConceptCandidateBatchSimple` (one real candidate) into a
    full `_ConceptCandidateBatch` by padding with cheap local copies — no
    second Claude call — so `run()`'s winner-selection/verification loop
    doesn't need a separate single-candidate code path. Takes `BaseModel` (not
    the concrete simplified type) to match `Agent.call_claude_structured_with_fallback`'s
    generic `upgrade_simplified` callback signature."""
    assert isinstance(simple, _ConceptCandidateBatchSimple)
    winner = simple.candidates[0].model_copy(update={"recommended": True})
    return _ConceptCandidateBatch(candidates=[winner, winner.model_copy(), winner.model_copy()])


# Brand cleanup (2026-07-11): neither hook here may contain "Est."/
# "Established"/"Since [year]"/a founding year — this zero-Claude-call
# fallback path bypasses every prompt-level defense (NO_YEAR_REFERENCES_RULE,
# NEGATIVE_YEAR_TERMS), so it must be clean by construction, not by luck. (The
# original template used "EST." and "SINCE DAY ONE" here before this cleanup.)
_FALLBACK_TEXT_HOOKS = [
    ("PROUD SUPPORTER", "TRUE FAN"),
    ("HOME TEAM", "ALL IN"),
    ("CERTIFIED LEGEND", "GAME DAY"),
]


def _fallback_candidate(
    input_data: "DesignConceptInput", archetype: str, palette_hexes: list[str], variant: int
) -> _ConceptCandidate:
    """One deterministic, guaranteed-valid template candidate — no Claude
    call. Used only when both the full and simplified Claude calls fail (see
    `_fallback_batch`); "degraded but shipped" beats "lane skipped for the
    day" (stability sprint Phase 2)."""
    lane_title = input_data.lane.replace("_", " ").title()
    archetype_title = archetype.replace("_", " ").title()
    top_hook, bottom_hook = _FALLBACK_TEXT_HOOKS[variant % len(_FALLBACK_TEXT_HOOKS)]
    suffix = f" {['I', 'II', 'III'][variant]}" if variant > 0 else ""
    return _ConceptCandidate(
        concept_name=f"{archetype_title} — {input_data.target_keyword.title()}{suffix}",
        visual_description=(
            f"Vintage {archetype_title.lower()} badge illustration for the {lane_title} lane, "
            f"anchored to '{input_data.target_keyword}': a centered {lane_title.lower()} icon and "
            "halftone distress texture — a complete, self-contained illustration with the top and "
            "bottom text integrated onto the badge shapes, no blank or reserved space anywhere."
        ),
        top_text_content=top_hook,
        bottom_text_content=bottom_hook,
        palette_hex_codes=list(palette_hexes),
        personalization_zone=PersonalizationZone(),
        ideogram_prompt_string=(
            f'Vintage {archetype_title.lower()} badge illustration, {lane_title} theme, halftone '
            f'distress texture, colors {palette_hexes}. Top phrase "{top_hook}" curved on the '
            f'shield/outer arc, bottom phrase "{bottom_hook}" on a ribbon or banner, both in a '
            "color that contrasts the shape beneath them."
        ),
        negative_prompt="no photorealism, no gradients, no extra limbs, no warped hands",
        relevance_score=50,
        distinctiveness_score=50,
        buyer_appeal_score=50,
        recommended=(variant == 0),
    )


def _fallback_batch(
    input_data: "DesignConceptInput", archetype: str, palette_hexes: list[str]
) -> _ConceptCandidateBatch:
    """Zero-Claude-call fallback factory for `call_claude_structured_with_fallback`.
    Three near-identical template variants (only the field values differ) so
    the batch satisfies `_ConceptCandidateBatch`'s exactly-3 shape unchanged;
    realistically only the first (recommended) one is ever used."""
    return _ConceptCandidateBatch(
        candidates=[_fallback_candidate(input_data, archetype, palette_hexes, i) for i in range(3)]
    )


SYSTEM_PROMPT_INTRO = """You are the Design Concept Agent for a vintage-badge print-on-demand mug \
shop. You have no tools — pure creative reasoning. Every concept you produce must read as a vintage \
badge design and strictly follow the brand rules given below.

Generate exactly 3 DISTINCT concept candidates — not 3 minor variations of one idea. Each candidate \
must differ from the others in focal element, composition, and text hook. For each candidate, score \
it 0-100 on three dimensions: `relevance_score` (fit to the target keyword), `distinctiveness_score` \
(difference from the published history below), and `buyer_appeal_score` (gift-worthiness and \
emotional pull per the brand voice). Set `recommended: true` on exactly the one candidate you would \
ship — the strongest overall blend of the three scores."""

NO_YEAR_REFERENCES_RULE = """NEVER include "Est.", "Established", "Since [year]", or any year/founding-date \
references in `top_text_content` or `bottom_text_content`. These make no sense on a shop selling to many \
buyers. If your concept would naturally include a founding year, drop it — the badge stands on its own \
without one."""

TEXT_RULES = """Text rules (Ideogram renders the badge's decorative text directly again, integrated into \
the shield/ribbon shapes — reverted 2026-07-09 after Ideogram-integrated text visually outperformed \
Pillow-rendered text; occasional AI misspellings are an accepted trade-off, managed downstream by a \
contrast check, QC Judge, and a retry, not by avoiding text): each candidate must specify exactly 2 \
short phrases — `top_text_content` (a curved top-arc phrase) and `bottom_text_content` (a bottom banner \
phrase) — describing what SHOULD appear on the finished badge. These phrases ARE sent to Ideogram as \
literal render instructions (quoted directly into `ideogram_prompt_string`), so keep both SHORT (2-4 \
words) and built from common, easy-to-spell words — shorter, simpler phrases are less likely to come \
back misspelled. `visual_description` and `ideogram_prompt_string` must describe the COMPLETE \
illustration with both phrases integrated onto the badge's shapes (top phrase curved on the shield/outer \
arc, bottom phrase on a ribbon/banner) and must call for a text color that strongly CONTRASTS the shape \
it sits on — never a color close to its background. Do NOT ask for a blank rectangle, empty placeholder, \
or any other obviously reserved/unfinished zone anywhere else in the badge — personalization is \
composited onto the finished badge afterward by the pipeline, so never leave room for it (this rule is \
separate from and in addition to the top/bottom text, which Ideogram DOES render)."""

SIMPLIFIED_RETRY_NOTE = """

IMPORTANT — this is a simplified retry: your previous response for this request failed to parse. \
Generate exactly 1 concept candidate this time instead of 3 — the single strongest concept you have \
for this brief. All other requirements below still apply."""


class DesignConceptAgent(Agent[DesignConceptInput, IdeogramPrompt]):
    name = "design_concept"

    def __init__(
        self,
        claude_client,
        config,
        cadence_state_path: Path = DEFAULT_CADENCE_STATE_PATH,
        errors_dir: Path = DEFAULT_ERRORS_DIR,
    ):
        super().__init__(claude_client, config)
        self.cadence_state_path = cadence_state_path
        self.errors_dir = errors_dir

    async def run(self, input_data: DesignConceptInput) -> IdeogramPrompt:
        archetype = self._rotate_archetype(input_data.lane, input_data.palette)

        palette_hexes = list(_palette_hex_map(input_data.brand_config, input_data.palette).values())
        if not palette_hexes:
            raise DesignConceptError(
                f"No hex codes configured for palette {input_data.palette!r} in brand_config — "
                "cannot verify or correct candidate colors"
            )

        system = self._build_system_prompt(input_data, archetype)
        user = (
            f"Generate 3 distinctly different vintage-badge mug design concepts for the "
            f"{input_data.lane} lane, anchored to the target keyword '{input_data.target_keyword}'."
        )

        def _on_degraded(exc: Exception) -> None:
            message = (
                f"Design concept Claude call failed for lane {input_data.lane!r} "
                f"(archetype {archetype!r}, target keyword {input_data.target_keyword!r}): {exc}"
            )
            self._log_error(input_data.lane, message)
            logger.warning(message)

        batch, degraded = await self.call_claude_structured_with_fallback(
            system=system,
            user=user,
            output_model=_ConceptCandidateBatch,
            fallback=lambda: _fallback_batch(input_data, archetype, palette_hexes),
            simplified_model=_ConceptCandidateBatchSimple,
            upgrade_simplified=_upgrade_simple_batch,
            simplified_system=system + SIMPLIFIED_RETRY_NOTE,
            simplified_user=(
                f"Generate 1 vintage-badge mug design concept for the {input_data.lane} lane, "
                f"anchored to the target keyword '{input_data.target_keyword}'."
            ),
            on_degraded=_on_degraded,
        )

        winner = _pick_winner(batch.candidates)
        attempt_order = [winner, *sorted(
            (c for c in batch.candidates if c is not winner), key=_total_score, reverse=True
        )]

        published_lower = {p.strip().lower() for p in input_data.published_history}
        chosen: Optional[_ConceptCandidate] = None
        for candidate in attempt_order:
            if candidate.personalization_zone.shape != "horizontal_rectangle":
                logger.warning(
                    "Dropping candidate %r for lane %r: personalization_zone.shape %r != "
                    "horizontal_rectangle",
                    candidate.concept_name,
                    input_data.lane,
                    candidate.personalization_zone.shape,
                )
                continue
            if candidate.concept_name.strip().lower() in published_lower:
                logger.warning(
                    "Dropping candidate %r for lane %r: duplicates a published_history entry",
                    candidate.concept_name,
                    input_data.lane,
                )
                continue
            if _contains_banned_year_reference(candidate.top_text_content) or _contains_banned_year_reference(
                candidate.bottom_text_content
            ):
                logger.warning(
                    "Dropping candidate %r for lane %r: top/bottom text contains a banned "
                    "Est./founding-year reference (top=%r, bottom=%r)",
                    candidate.concept_name,
                    input_data.lane,
                    candidate.top_text_content,
                    candidate.bottom_text_content,
                )
                continue
            chosen = candidate
            break

        if chosen is None:
            raise DesignConceptError(
                f"All {len(batch.candidates)} candidates for lane {input_data.lane!r} failed "
                "post-hoc verification (personalization zone shape, duplicate concept name, or a "
                "banned Est./founding-year reference in top/bottom text) — skipping design rather "
                "than shipping a brand-rule violation."
            )

        corrected_hexes = _correct_palette_hex_codes(chosen.palette_hex_codes, palette_hexes)
        clean_visual_description = _strip_reserved_zone_sentences(chosen.visual_description)
        clean_prompt_string = _strip_reserved_zone_sentences(chosen.ideogram_prompt_string)

        return IdeogramPrompt(
            concept_name=chosen.concept_name,
            seo_anchor_keyword=input_data.target_keyword,
            visual_description=clean_visual_description,
            top_text_content=chosen.top_text_content,
            bottom_text_content=chosen.bottom_text_content,
            palette_hex_codes=corrected_hexes,
            personalization_zone=chosen.personalization_zone,
            ideogram_prompt_string=_augment_ideogram_prompt_string(
                clean_prompt_string, chosen.top_text_content, chosen.bottom_text_content
            ),
            negative_prompt=_augment_negative_prompt(chosen.negative_prompt),
            lane=input_data.lane,
            palette=input_data.palette,
            degraded=degraded,
        )

    @staticmethod
    def _build_system_prompt(input_data: DesignConceptInput, archetype: str) -> str:
        brand_rules = _format_brand_rules(input_data.brand_config, input_data.palette)
        trend_payload = input_data.trend_brief.model_dump(mode="json")
        exclusion = (
            f"These concepts have already been used for this lane: {input_data.published_history}. "
            "Your output must be distinctly different in visual composition, focal element, and "
            "text hook. If your candidate feels like a variation of any listed concept, reject it "
            "and generate a new one instead."
        )
        return (
            f"{SYSTEM_PROMPT_INTRO}\n\n"
            f"{NO_YEAR_REFERENCES_RULE}\n\n"
            f"{TEXT_RULES}\n\n"
            f"Brand rules (must be followed exactly):\n{brand_rules}\n\n"
            f"Forced badge archetype for this run (REQUIRED — every candidate must use this "
            f"archetype as its structural/compositional basis): {archetype}\n\n"
            f"Trend brief for this lane:\n{json.dumps(trend_payload, indent=2)}\n\n"
            f"Target keyword this concept must be anchored to: {input_data.target_keyword!r}\n\n"
            f"{exclusion}\n\n"
            "Return exactly 3 candidates matching the required schema: concept_name, "
            "visual_description (the complete illustration WITH the top/bottom text integrated onto "
            "the badge shapes — see the text rules above), top_text_content (the top curved-arc "
            "phrase, quoted directly into ideogram_prompt_string for Ideogram to render), "
            "bottom_text_content (the bottom banner phrase, same deal), palette_hex_codes (drawn only "
            "from the palette hex codes given above), personalization_zone (geometry only, for where "
            "the pipeline composites the buyer's name onto the finished badge afterward — shape MUST "
            "be 'horizontal_rectangle', non-negotiable for Printify overlay compatibility; this is NOT "
            "something Ideogram renders), ideogram_prompt_string (the final, fully assembled prompt "
            "ready to send to Ideogram, incorporating the archetype, palette, brand style, and the "
            "integrated top/bottom text with a contrasting color instruction per the text rules above), "
            "negative_prompt, relevance_score, distinctiveness_score, buyer_appeal_score, and "
            "recommended."
        )

    def _rotate_archetype(self, lane: str, palette: str) -> str:
        """Loads the cursor, selects this run's archetype, and persists the
        advanced cursor — all before the Claude call, so the archetype is
        considered "consumed" for this run regardless of whether the
        generated candidates later pass verification."""
        state = self._load_cadence_state()
        filtered = _compatible_archetypes(palette)
        cursor = state.archetype_cursors.get(lane, 0)
        index = cursor % len(filtered)
        archetype = filtered[index]
        state.archetype_cursors[lane] = (index + 1) % len(filtered)
        self.cadence_state_path.parent.mkdir(parents=True, exist_ok=True)
        self.cadence_state_path.write_text(state.model_dump_json(indent=2))
        return archetype

    def _load_cadence_state(self) -> CadenceState:
        if not self.cadence_state_path.exists():
            return CadenceState()
        data = json.loads(self.cadence_state_path.read_text())
        return CadenceState.model_validate(data)

    def _log_error(self, lane: str, message: str) -> None:
        self.errors_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.errors_dir / f"design_concept_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "agent": "design_concept",
            "lane": lane,
            "message": message,
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        logger.error(message)


def _format_brand_rules(brand_config: dict, palette: str) -> str:
    visual = brand_config.get("visual", {}) or {}
    typography = brand_config.get("typography", {}) or {}
    composition = brand_config.get("composition", {}) or {}
    voice = brand_config.get("voice", {}) or {}
    payload = {
        "palette_name": palette,
        "palette_hex_codes": _palette_hex_map(brand_config, palette),
        "style": visual.get("style"),
        "banned_styles": visual.get("banned_styles", []),
        "banned_colors": brand_config.get("banned_colors", []),
        "distress_texture": visual.get("distress_texture"),
        "typography": typography,
        "composition": composition,
        "voice": voice,
    }
    return json.dumps(payload, indent=2)
