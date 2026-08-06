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
3. **Deterministic saying-template + sub-style rotation** — two independent
   cursors in `state/cadence_state.json` (`saying_template_cursors[lane]`,
   `saying_substyle_cursors[lane]`) cycle through proven joke structures
   (`SAYING_TEMPLATES`) and visual sub-styles (`SAYING_SUBSTYLES`) per lane,
   passed to Claude as required structural constraints.

After Claude responds, three programmatic checks run before a candidate can
ship: palette-hex compliance (corrected, not just rejected, when possible),
personalization-zone shape (hard non-negotiable — Printify overlay
compatibility), and concept-name non-duplication against `published_history`.
Candidates are tried in preference order (winner first, then the rest by
score) until one clears both hard-fail checks; if none do, `DesignConceptError`
is raised rather than shipping a design that violates brand rules.

2026-07-09 revert (context that still holds after the 2026-08-04 style
pivot below): the endgame text-reliability fix (2026-07-08, moving ALL
text out of Ideogram into deterministic Pillow rendering) produced visually
inferior results — flat, low-contrast text competing with the illustration
instead of integrated into it. Ideogram-rendered text, with its own
contrast-aware placement, looked much better despite occasional
misspellings. Reverted: Ideogram renders the design WITH its text
integrated again (see `INTEGRATED_TEXT_CLAUSE` below) —
`top_text_content`/`bottom_text_content` are now both the literal phrases
Ideogram is instructed to render AND what QC Judge verifies its output
against (see `src/agents/qc_judge.py`). Misspellings are an accepted
trade-off, managed with layered automated defenses instead of a human
approval gate: `src/pipeline/contrast_check.py`'s deterministic ΔE analysis,
QC Judge's `text_contrast_adequate`/`text_does_not_overlap_illustration_badly`
hard-fail rules, a raised publish threshold, and more candidates per design
(see `src/pipeline/orchestrator.py`, `src/clients/ideogram.py`). See
`docs/prompting_notes.md` for the full reasoning.

2026-08-04 creative pivot: replaced the vintage-badge/crest visual identity
with funny/witty saying-driven mugs, full replacement across all 8 lanes
(not a hybrid) — competitive research showed real top-selling shops in this
niche winning heavily with typography-forward humor built on a handful of
reusable joke templates, reskinned per hobby, while the shop's badge
designs had zero sales/reviews to date. `SAYING_TEMPLATES` replaces the old
`ARCHETYPES` list (joke structures instead of badge shapes);
`SAYING_SUBSTYLES` is a new second rotation axis (`typography_only` vs.
`illustrated_caption`) since both were explicitly wanted as rotating
variants rather than one fixed look. `BLUEPRINT.md` and this project's
session memory have been updated to match — this was a deliberate reversal
of a previously "Locked" decision, not an oversight.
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

# Saying templates to rotate through per lane (2026-08-04 creative pivot,
# replaces the old badge ARCHETYPES list — see module docstring). Each is a
# proven joke STRUCTURE found in competitive research (real top-selling
# shops in this niche reuse a small set of these across every hobby), not a
# specific pre-written joke — Claude fills in lane-specific wording each
# run, same "forced structural directive, free-form otherwise" pattern the
# old archetype system used. Values are short descriptions injected
# directly into the system prompt (see `_build_system_prompt`).
SAYING_TEMPLATES: dict[str, str] = {
    "thinking_about_me_too": (
        "A wistful, self-aware one-liner wondering whether a piece of hobby gear/equipment is "
        "thinking about the owner too — e.g. 'My boat thinks about me too.' Keep it this "
        "compressed (under 8 words) even though the natural phrasing runs longer."
    ),
    "important_choices": (
        "Deadpan mock-seriousness about a trivial hobby decision, framed as if it were a major "
        "life choice — e.g. 'Golf is full of important choices.'"
    ),
    "tears_of_opponents": (
        "A confident brag about winning, phrased as if the mug literally contains defeated "
        "rivals' tears — e.g. 'Tears of the people I beat at pickleball.'"
    ),
    "not_retired_hard_work": (
        "A wry excuse reframing a leisure hobby as a demanding full-time job — e.g. 'I'm not "
        "retired, deer season is hard work.'"
    ),
    "warning_will_talk_about": (
        "A self-aware admission of being obsessed/overly enthusiastic about the hobby — e.g. "
        "'Warning: will absolutely talk about camping.'"
    ),
    "self_aware_brag": (
        "A short, confident brag or backhanded compliment about being good (or stubbornly bad) "
        "at the hobby — e.g. 'Caught bigger than your excuse.'"
    ),
    "personalized_pun": (
        "A pun built around a relational name (Dad/Mom/Grandpa/Grandma/Papa/Uncle) and the "
        "hobby — e.g. 'Best Bucking Grandpa Ever' for hunting. Designed to pair with the "
        "pipeline's own name-personalization overlay."
    ),
}

# Visual sub-styles, a second independent rotation axis (2026-08-04) — both
# were explicitly wanted as rotating variants rather than a single fixed
# look. Values are short descriptions injected into the system prompt.
SAYING_SUBSTYLES: list[str] = ["typography_only", "illustrated_caption"]
SAYING_SUBSTYLE_DESCRIPTIONS: dict[str, str] = {
    "typography_only": (
        "Bold typography poster design. No illustrated character or scene — the saying itself, "
        "in large confident lettering, IS the entire design."
    ),
    "illustrated_caption": (
        "A small, simple illustrated character or icon (e.g. a cartoon fish, golf ball, hiking "
        "boot) paired with the saying as a caption — the illustration supports the joke, it "
        "doesn't replace it."
    ),
}

# 2026-07-09 revert: Ideogram renders the design's text again (see the
# module docstring). `NEGATIVE_TEXT_TERMS` below replaces the endgame fix's
# NO_TEXT_CLAUSE/all-text-banned negative terms — appended to every prompt
# (Claude-authored or fallback) via `_augment_ideogram_prompt_string`/
# `_augment_negative_prompt`, so the contrast-and-spelling guidance holds
# regardless of what Claude writes. `top_text_content`/`bottom_text_content`
# are collected from Claude (or the fallback template) as plain strings
# that are BOTH quoted directly into the Ideogram-facing prompt (what
# Ideogram is told to render) AND passed to QC Judge as
# `expected_top_text`/`expected_bottom_text` (what the judge verifies the
# rendered image against) — see `src/agents/qc_judge.py`.
TRANSPARENT_BACKGROUND_CLAUSE = (
    "Transparent background. Design floats on empty transparent canvas with no "
    "background color. PNG with alpha channel."
)
NEGATIVE_BACKGROUND_TERMS = (
    "cream background, tan background, colored background, background frame, "
    "background border, paper texture background, solid background rectangle"
)

# Text-integration clause, one per SAYING_SUBSTYLES entry (2026-08-04 —
# replaces the single badge-shaped INTEGRATED_TEXT_CLAUSE_TEMPLATE). Picked
# by `_augment_ideogram_prompt_string` based on this run's rotated
# sub-style. `top_text` is always the main saying/joke (the hero text);
# `bottom_text` is always a short 1-3 word supporting tag/label.
_TEXT_CLAUSE_TEMPLATES: dict[str, str] = {
    "typography_only": (
        'Render as a bold typography-forward poster design: the main phrase "{top_text}" as '
        'large, central hero text, and the short tag "{bottom_text}" smaller beneath it. Spell '
        "both EXACTLY as given. No illustrated character or scene — text is the entire visual, "
        "laid out with strong hierarchy and generous spacing. The text color must strongly "
        "contrast the background it sits on."
    ),
    "illustrated_caption": (
        'Render as a small illustrated character or icon with the phrase "{top_text}" as a '
        'caption placed near it, and the short tag "{bottom_text}" beneath. Spell both EXACTLY '
        "as given, in bold, legible lettering. The text color must strongly contrast the "
        "background/shape it sits on."
    ),
}
NEGATIVE_TEXT_TERMS = (
    "misspelled text, garbled text, invisible text, low contrast text, cream text on cream "
    "background, matching color text and background, illegible text"
)

# Fix 2 (2026-07-08 production-blocking issue): Ideogram was being asked for a
# blank personalization rectangle and every candidate — including QC-approved
# winners — shipped with an obviously template-generated blank spot. Personalization
# is composited by `src/pipeline/text_composition.py` after QC approval instead, so
# Ideogram must produce a COMPLETE, self-contained design — the saying/caption text
# above carries its own integrated text, but no separate blank reserved sub-region
# anywhere in the composition for the buyer's name.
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


def _augment_ideogram_prompt_string(prompt_string: str, top_text: str, bottom_text: str, substyle: str) -> str:
    text_clause = _TEXT_CLAUSE_TEMPLATES[substyle].format(top_text=top_text, bottom_text=bottom_text)
    parts = [prompt_string.strip(), text_clause, TRANSPARENT_BACKGROUND_CLAUSE]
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
# NEGATIVE_YEAR_TERMS), so it must be clean by construction, not by luck.
# Rewritten 2026-08-04 for the saying-style pivot — generic enough to apply
# to any lane without lane-specific wit (a zero-Claude fallback can't be
# clever), lane flavor comes from visual_description instead.
_FALLBACK_TEXT_HOOKS = [
    ("OBSESSED, NOT SORRY", "IT'S A LIFESTYLE"),
    ("ASK ME ABOUT IT", "I WON'T STOP"),
    ("ZERO REGRETS HERE", "TRUE STORY"),
]


def _fallback_candidate(
    input_data: "DesignConceptInput", template_key: str, substyle: str, palette_hexes: list[str], variant: int
) -> _ConceptCandidate:
    """One deterministic, guaranteed-valid template candidate — no Claude
    call. Used only when both the full and simplified Claude calls fail (see
    `_fallback_batch`); "degraded but shipped" beats "lane skipped for the
    day" (stability sprint Phase 2)."""
    lane_title = input_data.lane.replace("_", " ").title()
    top_hook, bottom_hook = _FALLBACK_TEXT_HOOKS[variant % len(_FALLBACK_TEXT_HOOKS)]
    suffix = f" {['I', 'II', 'III'][variant]}" if variant > 0 else ""
    if substyle == "typography_only":
        visual_description = (
            f"Bold typography poster design for the {lane_title} lane, anchored to "
            f"'{input_data.target_keyword}': the saying rendered large and centered, no "
            "illustrated character, a complete self-contained design with no blank or reserved "
            "space anywhere."
        )
        ideogram_prompt_string = (
            f'Bold typography poster mug design, {lane_title} theme, colors {palette_hexes}. Main '
            f'phrase "{top_hook}" as large central hero text, smaller tag "{bottom_hook}" beneath, '
            "both in a color that strongly contrasts the background."
        )
    else:
        visual_description = (
            f"Small illustrated {lane_title.lower()} icon with a caption for the {lane_title} "
            f"lane, anchored to '{input_data.target_keyword}': a simple character/icon and the "
            "saying as a caption, a complete self-contained design with no blank or reserved "
            "space anywhere."
        )
        ideogram_prompt_string = (
            f'Small illustrated {lane_title.lower()} icon mug design, colors {palette_hexes}. '
            f'Caption "{top_hook}" near the icon, smaller tag "{bottom_hook}" beneath, both in a '
            "color that strongly contrasts the background."
        )
    return _ConceptCandidate(
        concept_name=f"{template_key.replace('_', ' ').title()} — {input_data.target_keyword.title()}{suffix}",
        visual_description=visual_description,
        top_text_content=top_hook,
        bottom_text_content=bottom_hook,
        palette_hex_codes=list(palette_hexes),
        personalization_zone=PersonalizationZone(),
        ideogram_prompt_string=ideogram_prompt_string,
        negative_prompt="no photorealism, no gradients, no extra limbs, no warped hands",
        relevance_score=50,
        distinctiveness_score=50,
        buyer_appeal_score=50,
        recommended=(variant == 0),
    )


def _fallback_batch(
    input_data: "DesignConceptInput", template_key: str, substyle: str, palette_hexes: list[str]
) -> _ConceptCandidateBatch:
    """Zero-Claude-call fallback factory for `call_claude_structured_with_fallback`.
    Three near-identical template variants (only the field values differ) so
    the batch satisfies `_ConceptCandidateBatch`'s exactly-3 shape unchanged;
    realistically only the first (recommended) one is ever used."""
    return _ConceptCandidateBatch(
        candidates=[
            _fallback_candidate(input_data, template_key, substyle, palette_hexes, i) for i in range(3)
        ]
    )


SYSTEM_PROMPT_INTRO = """You are the Design Concept Agent for a funny/witty print-on-demand mug shop. \
You have no tools — pure creative reasoning. Every concept you produce must be built around a short, \
genuinely funny or relatable saying about the hobby — think dry, self-aware, a little sarcastic, the \
kind of one-liner someone would actually laugh at and buy as a gift. Never generic, never a vague \
"proud fan" statement — the saying IS the product. Strictly follow the brand rules given below.

Generate exactly 3 DISTINCT concept candidates — not 3 minor variations of one idea. Each candidate \
must differ from the others in joke angle, composition, and text hook. For each candidate, score it \
0-100 on three dimensions: `relevance_score` (fit to the target keyword), `distinctiveness_score` \
(difference from the published history below), and `buyer_appeal_score` (how funny and gift-worthy \
it actually is). Set `recommended: true` on exactly the one candidate you would ship — the strongest \
overall blend of the three scores."""

NO_YEAR_REFERENCES_RULE = """NEVER include "Est.", "Established", "Since [year]", or any year/founding-date \
references in `top_text_content` or `bottom_text_content`. These make no sense on a shop selling to many \
buyers. If your concept would naturally include a founding year, drop it — the saying stands on its own \
without one."""

TEXT_RULES = """Text rules (Ideogram renders the design's text directly again, integrated into the \
design itself — reverted 2026-07-09 after Ideogram-integrated text visually outperformed \
Pillow-rendered text; occasional AI misspellings are an accepted trade-off, managed downstream by a \
contrast check, QC Judge, and a retry, not by avoiding text): each candidate must specify exactly 2 \
short pieces of text — `top_text_content` (the main saying/joke — the whole point of the design, \
built from common, easy-to-spell words, short enough to read at a glance — 8 WORDS MAXIMUM, aim for \
5-7; a longer sentence multiplies the odds Ideogram garbles or drops a word, so if a joke template \
naturally wants to run long, tighten the phrasing rather than keeping every word) and \
`bottom_text_content` (a short 1-3 word supporting tag or label, e.g. the hobby name) — describing \
what SHOULD appear on the finished design. These phrases ARE sent to Ideogram as literal render \
instructions (quoted directly into `ideogram_prompt_string`), so keep both SHORT and simple — \
shorter, simpler phrases are less likely to come back misspelled. `visual_description` and \
`ideogram_prompt_string` must describe \
the COMPLETE design with both phrases integrated per the forced sub-style directive below, and must \
call for a text color that strongly CONTRASTS whatever it sits on — never a color close to its \
background. Do NOT ask for a blank rectangle, empty placeholder, or any other obviously \
reserved/unfinished zone anywhere in the design — personalization (a buyer's name) is composited on \
afterward by the pipeline, so never leave room for it."""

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
        template_key, substyle = self._rotate_saying(input_data.lane)

        palette_hexes = list(_palette_hex_map(input_data.brand_config, input_data.palette).values())
        if not palette_hexes:
            raise DesignConceptError(
                f"No hex codes configured for palette {input_data.palette!r} in brand_config — "
                "cannot verify or correct candidate colors"
            )

        system = self._build_system_prompt(input_data, template_key, substyle)
        user = (
            f"Generate 3 distinctly different funny-saying mug design concepts for the "
            f"{input_data.lane} lane, anchored to the target keyword '{input_data.target_keyword}'."
        )

        def _on_degraded(exc: Exception) -> None:
            message = (
                f"Design concept Claude call failed for lane {input_data.lane!r} "
                f"(saying template {template_key!r}, sub-style {substyle!r}, target keyword "
                f"{input_data.target_keyword!r}): {exc}"
            )
            self._log_error(input_data.lane, message)
            logger.warning(message)

        batch, degraded = await self.call_claude_structured_with_fallback(
            system=system,
            user=user,
            output_model=_ConceptCandidateBatch,
            fallback=lambda: _fallback_batch(input_data, template_key, substyle, palette_hexes),
            simplified_model=_ConceptCandidateBatchSimple,
            upgrade_simplified=_upgrade_simple_batch,
            simplified_system=system + SIMPLIFIED_RETRY_NOTE,
            simplified_user=(
                f"Generate 1 funny-saying mug design concept for the {input_data.lane} lane, "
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
                clean_prompt_string, chosen.top_text_content, chosen.bottom_text_content, substyle
            ),
            negative_prompt=_augment_negative_prompt(chosen.negative_prompt),
            lane=input_data.lane,
            palette=input_data.palette,
            degraded=degraded,
        )

    @staticmethod
    def _build_system_prompt(input_data: DesignConceptInput, template_key: str, substyle: str) -> str:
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
            f"Forced saying template for this run (REQUIRED — every candidate must build its joke "
            f"around this structure, adapted to the {input_data.lane} lane's actual gear/culture): "
            f"{template_key} — {SAYING_TEMPLATES[template_key]}\n\n"
            f"Forced visual sub-style for this run (REQUIRED): {substyle} — "
            f"{SAYING_SUBSTYLE_DESCRIPTIONS[substyle]}\n\n"
            f"Trend brief for this lane:\n{json.dumps(trend_payload, indent=2)}\n\n"
            f"Target keyword this concept must be anchored to: {input_data.target_keyword!r}\n\n"
            f"{exclusion}\n\n"
            "Return exactly 3 candidates matching the required schema: concept_name, "
            "visual_description (the complete design WITH both text pieces integrated per the "
            "sub-style above — see the text rules above), top_text_content (the main saying/joke, "
            "quoted directly into ideogram_prompt_string for Ideogram to render), "
            "bottom_text_content (the short supporting tag, same deal), palette_hex_codes (drawn "
            "only from the palette hex codes given above), personalization_zone (geometry only, for "
            "where the pipeline composites the buyer's name onto the finished design afterward — "
            "shape MUST be 'horizontal_rectangle', non-negotiable for Printify overlay "
            "compatibility; this is NOT something Ideogram renders), ideogram_prompt_string (the "
            "final, fully assembled prompt ready to send to Ideogram, incorporating the template, "
            "sub-style, palette, brand voice, and the integrated text with a contrasting color "
            "instruction per the text rules above), negative_prompt, relevance_score, "
            "distinctiveness_score, buyer_appeal_score, and recommended."
        )

    def _rotate_saying(self, lane: str) -> tuple[str, str]:
        """Loads the cursor, selects this run's saying template + visual
        sub-style, and persists both advanced cursors — all before the
        Claude call, so both are considered "consumed" for this run
        regardless of whether the generated candidates later pass
        verification. Two independent rotation axes (2026-08-04 pivot),
        replacing the single badge-archetype cursor."""
        state = self._load_cadence_state()

        template_keys = list(SAYING_TEMPLATES.keys())
        template_cursor = state.saying_template_cursors.get(lane, 0)
        template_index = template_cursor % len(template_keys)
        template_key = template_keys[template_index]
        state.saying_template_cursors[lane] = (template_index + 1) % len(template_keys)

        substyle_cursor = state.saying_substyle_cursors.get(lane, 0)
        substyle_index = substyle_cursor % len(SAYING_SUBSTYLES)
        substyle = SAYING_SUBSTYLES[substyle_index]
        state.saying_substyle_cursors[lane] = (substyle_index + 1) % len(SAYING_SUBSTYLES)

        self.cadence_state_path.parent.mkdir(parents=True, exist_ok=True)
        self.cadence_state_path.write_text(state.model_dump_json(indent=2))
        return template_key, substyle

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
