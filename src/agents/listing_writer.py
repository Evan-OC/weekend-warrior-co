"""Listing Writer Agent (IMPLEMENTATION.md §5, Agent 5). Runs once per approved
design and turns it into a publish-ready `ListingContent` — title, tags,
description, Etsy structured attributes, price, and personalization settings.

BLUEPRINT §5 lists this agent's tools as "None (pure LLM reasoning)" — unlike
QC Judge, it does not inspect the rendered image; `approved_image_path` is
carried through `ListingWriterInput` for pipeline bookkeeping (e.g. attaching
to the Printify/Etsy publish call) but is never sent to Claude.

Everything *measurable* about a listing is computed programmatically instead
of trusted from Claude's response, the same principle `qc_judge.py` applies
to hard-fail rules:
- Title: assembled from a deterministic 2-segment `[Primary Keyword (Lane)
  Mug] | [Concept Name], [Style] Saying Design` formula (2026-07-21, matching
  Etsy's own title-recommendation feature; "Saying Design"/style options
  updated 2026-08-04 for the funny-saying creative pivot, see
  `src/agents/design_concept.py`) — `ka.primary` and `design_brief.concept_name`
  come straight from already-computed inputs, and `style` is the one Claude
  judgment call folded in. The primary keyword opens the title (and therefore
  sits in the first 40 chars) by construction rather than by validating
  Claude's freeform title after the fact.
- Tags: the 3 broad / 7 long-tail / 3 buyer-intent split (BLUEPRINT §5) is
  built the same way — 3 broad and 5 of the 7 long-tail tags come straight
  from `KeywordAllocation`; Claude only supplies 2 extra long-tail phrases and
  3 buyer-intent phrases. Every candidate is then truncated to a valid,
  multi-word, <=20-char Etsy tag and deduplicated programmatically.
- Attributes: `occasion`, `recipient`, and `style` require an actual judgment
  call, so Claude picks them (validated against the fixed option lists below,
  never trusted raw). `holiday` is *derived* from the resolved occasion
  (Father's Day/Christmas occasion => matching holiday, else none) rather than
  asked of Claude, since it's fully determined by `occasion`. `primary_color`
  /`secondary_color` are derived from the design's lane palette
  (`config/shop_brand.yaml`), `personalization_type`/`craft_type` from the
  personalization track, and `material`/`capacity`/`room` are shop-wide
  constants — none of these are creative decisions, so none of them are
  fields on `_RawListingContent` at all. This is a deliberate step further
  than `qc_judge.py`'s pattern: instead of asking Claude to fill a field and
  overriding it, we just don't ask when the answer is fully determined by
  other inputs.
- Price: looked up from the `PRICE_*_USD` env vars by personalization track
  (BLUEPRINT §8) — never asked of Claude at all.

`_RawListingContent` only exists to carry the handful of fields that
genuinely need Claude's judgment; it has no open `dict[str, str]` fields for
exactly the reason documented in `docs/prompting_notes.md` and
`qc_judge.py`'s module docstring: Claude's structured-output schema
enforcement reliably returns `{}` for open dict maps, silently discarding
whatever the prompt asked for.

Fail-closed contract: any exception from the Claude call (refusal, network
error, malformed/incomplete response) is caught in `run()`, logged to
`logs/errors/listing_writer_{date}.jsonl`, and replaced with a generic but
fully valid `_RawListingContent` built from `_fallback_raw()` — the rest of
the pipeline (tags, title, attributes, price) still runs deterministically on
top of that fallback, so a bad Claude response degrades listing quality
instead of crashing the run. A bad *input* (unknown lane, or a
`dropdown_overlay` track requested for a lane with no configured dropdown
options) raises `ListingWriterError` instead — that's an orchestrator bug
worth crashing on, not a Claude flake.
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field

from src.agents.base import Agent
from src.models.config import (
    LaneConfig,
    ShopBrand,
    SportLanesConfig,
    load_fixed_name_variants,
    load_shop_brand,
    load_sport_lanes,
)
from src.models.design import PersonalizationZone
from src.models.listing import (
    ListingContent,
    ListingWriterInput,
    PersonalizationSettings,
)
from src.pipeline.text_composition import personalization_zone_top_y

logger = logging.getLogger(__name__)

DEFAULT_ERRORS_DIR = Path("logs/errors")

# Etsy structured-attribute option sets this agent is allowed to choose from
# (task spec). Claude's raw picks are validated against these; anything that
# doesn't match falls back to a safe default rather than being trusted as-is.
OCCASION_OPTIONS = [
    "Birthday",
    "Father's Day",
    "Christmas",
    "Retirement",
    "Just Because",
    "Anniversary",
]
RECIPIENT_OPTIONS = ["Dad", "Mom", "Grandpa", "Grandma", "Uncle", "Him", "Her", "Friend"]
HOLIDAY_OPTIONS = ["Father's Day", "Christmas"]
# 2026-08-04 saying-style pivot (was ["Vintage", "Retro"] for the badge era).
STYLE_OPTIONS = ["Funny", "Witty"]

# Substrings that mark a tag as signaling buyer intent (BLUEPRINT §5 examples:
# "gift for", "for dad", "personalized").
BUYER_INTENT_MARKERS = [
    "gift",
    "present",
    "personalized",
    "custom",
    "for dad",
    "for mom",
    "for him",
    "for her",
    "for grandpa",
    "for grandma",
    "for friend",
    "for uncle",
]

AI_DISCLOSURE = (
    "Designs created with AI-assisted illustration tools, curated and quality-checked "
    "by the shop owner."
)

_PRICE_ENV_BY_TRACK = {
    "fixed": ("PRICE_FIXED_VARIANT_USD", 22.0),
    "overlay": ("PRICE_BUYER_PERSONALIZED_USD", 24.0),
    "dropdown_overlay": ("PRICE_DROPDOWN_PERSONALIZED_USD", 26.0),
    # Same $22 list price as Track A (2026-07-10): no personalization means
    # no customization premium either, same rationale as "fixed"'s price.
    "none": ("PRICE_FIXED_VARIANT_USD", 22.0),
}

# Personalization tracks whose buyer never types free text into the listing:
# "none" has no name at all; "fixed" (2026-07-21) is a preset dropdown of
# pre-rendered names (Dad/Mom/Grandpa/...) selected like a size/color variant,
# not a buyer-typed overlay. Title/description/tags must never imply either
# one can be customized — same rule, same reason, so they share one set
# rather than "none"'s original special-casing being duplicated for "fixed".
NO_CUSTOMIZATION_LANGUAGE_TRACKS = frozenset({"fixed", "none"})

# Words/phrases that signal free-text personalization/customization — banned
# from tags, title, and description wherever NO_CUSTOMIZATION_LANGUAGE_TRACKS
# applies, since neither track lets the buyer type anything in.
_CUSTOMIZATION_LANGUAGE_MARKERS = (
    "custom",  # also catches "customizable"/"customization"
    "personalize",  # also catches "personalized"/"personalization"
    "add your name",
    "add a name",
    "add name",
    "your name here",
    "type your name",
    "enter your name",
)


def _has_customization_language(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _CUSTOMIZATION_LANGUAGE_MARKERS)


def _is_personalization_tag(tag: str) -> bool:
    return _has_customization_language(tag)

SYSTEM_PROMPT = """You are the Listing Writer Agent for a funny/witty print-on-demand mug shop. You \
have no external tools — pure creative writing from the design brief and SEO keyword allocation given \
to you. You do NOT decide the title, tags, price, or most Etsy attributes yourself — those are \
assembled programmatically from deterministic inputs (the SEO keyword allocation, the shop's pricing \
table, and its palette/lane configuration) because they're measurable facts, not creative choices. \
Your job is narrower: supply the specific creative pieces that genuinely need judgment.

Return exactly these fields:
- occasion: the single best fit from the allowed occasion list given below.
- recipient: the single best fit from the allowed recipient list given below.
- style: "Funny" or "Witty" — whichever better matches the design brief's visual description.
- extra_long_tail_tags: exactly 2 additional long-tail Etsy tag phrases (multi-word, specific, under \
20 characters each), distinct from the keyword allocation given below.
- buyer_intent_tags: exactly 3 short buyer-intent Etsy tag phrases (multi-word, under 20 characters \
each) that clearly signal purchase intent (contain "gift", "personalized", "custom", or "for \
[someone]").
- opening_hook: one compelling sentence (under ~120 characters) that continues naturally right after \
the primary keyword to open the listing description. Gift-focused and warm, never salesy-desperate.
- perfect_for_bullets: 3-5 short bullet lines (no leading dash) for a "Perfect for:" section.
- features_bullets: 3-5 short bullet lines (no leading dash) for a "Features:" section — concrete \
product facts.
- closing_note: an optional one-sentence closer reinforcing gift-worthiness (empty string if nothing \
to add beyond the bullets).

Brand voice is witty and a little sarcastic — dry, self-aware humor that makes someone smile or \
laugh out loud, never negging, crude, or mean-spirited toward the reader. Naturally reinforce the \
primary and secondary keywords 1-2 more times across your bullets/hook without keyword-stuffing."""

SIMPLIFIED_RETRY_NOTE = """

IMPORTANT — this is a simplified retry: your previous response for this request failed to parse. \
Return ONLY occasion, recipient, style, and opening_hook this time — the tag lists and bullet \
sections are not needed for this retry."""


class ListingWriterError(Exception):
    """Programmer-facing failure: an unknown lane, or a `dropdown_overlay`
    personalization track requested for a lane whose `sport_lanes.yaml` entry
    has no dropdown with populated options. Both mean the orchestrator called
    this agent with bad input — worth crashing on, unlike a bad Claude
    response (see module docstring's fail-closed contract for that path)."""


class _RawListingContent(BaseModel):
    """Claude's raw structured response — only the fields that need real
    judgment (see module docstring for why measurable fields like colors,
    material, or price aren't asked of Claude at all)."""

    occasion: str
    recipient: str
    style: str
    extra_long_tail_tags: list[str] = Field(min_length=2, max_length=2)
    buyer_intent_tags: list[str] = Field(min_length=3, max_length=3)
    opening_hook: str
    perfect_for_bullets: list[str] = Field(min_length=3, max_length=5)
    features_bullets: list[str] = Field(min_length=3, max_length=5)
    closing_note: str = ""


def _fallback_raw(input_data: ListingWriterInput) -> _RawListingContent:
    """Generic-but-valid stand-in used when the Claude call itself fails (see
    fail-closed contract in the module docstring). Every field is populated
    from deterministic inputs already on hand so the rest of the pipeline
    (title/tags/description/attributes) still produces a usable listing."""
    lane_words = input_data.lane.replace("_", " ")
    return _RawListingContent(
        occasion=input_data.design_brief.occasion or "Just Because",
        recipient="Him",
        style="Funny",
        extra_long_tail_tags=[f"{lane_words} gift idea", f"custom {lane_words} mug"],
        buyer_intent_tags=["gift for him", "gift for her", "personalized gift"],
        opening_hook=f"a funny {lane_words} mug your favorite gift recipient will actually laugh at.",
        perfect_for_bullets=["Birthdays", "Holidays", "Just because"],
        features_bullets=[
            "11oz ceramic mug",
            "Vivid, dishwasher-safe print",
            "Witty saying design",
        ],
        closing_note="",
    )


class _SimpleListingContent(BaseModel):
    """Simplified retry schema (stability sprint Phase 3): only the fields
    that most need Claude's judgment — drops the tag/bullet lists, which are
    smaller wins for the retry to fail on than the core creative fields."""

    occasion: str
    recipient: str
    style: str
    opening_hook: str


def _upgrade_simple_raw(simple: BaseModel, input_data: ListingWriterInput) -> _RawListingContent:
    """Reshapes a `_SimpleListingContent` retry response into a full
    `_RawListingContent` by filling the fields it didn't ask for with the
    same deterministic template `_fallback_raw` uses — no second Claude call,
    and Claude's genuine picks for the fields it did supply are kept."""
    assert isinstance(simple, _SimpleListingContent)
    template = _fallback_raw(input_data)
    return _RawListingContent(
        occasion=simple.occasion,
        recipient=simple.recipient,
        style=simple.style,
        extra_long_tail_tags=template.extra_long_tail_tags,
        buyer_intent_tags=template.buyer_intent_tags,
        opening_hook=simple.opening_hook,
        perfect_for_bullets=template.perfect_for_bullets,
        features_bullets=template.features_bullets,
        closing_note=template.closing_note,
    )


# --- small deterministic helpers (title/tags/description/attributes) -------


def _match_option(value: str, options: list[str]) -> Optional[str]:
    value_norm = value.strip().lower()
    for option in options:
        if option.lower() == value_norm:
            return option
    return None


def _resolve_occasion(raw_occasion: str, brief_occasion: Optional[str]) -> str:
    if brief_occasion:
        matched = _match_option(brief_occasion, OCCASION_OPTIONS)
        if matched:
            return matched
    return _match_option(raw_occasion, OCCASION_OPTIONS) or "Just Because"


def _resolve_recipient(raw_recipient: str) -> str:
    return _match_option(raw_recipient, RECIPIENT_OPTIONS) or "Friend"


def _resolve_style(raw_style: str) -> str:
    return _match_option(raw_style, STYLE_OPTIONS) or "Funny"


def _resolve_holiday(occasion: str) -> Optional[str]:
    return occasion if occasion in HOLIDAY_OPTIONS else None


def _palette_color_names(shop_brand: ShopBrand, palette: str) -> list[str]:
    palette_def = getattr(shop_brand.palettes, palette, None)
    if palette_def is None:
        return []
    return [name.replace("_", " ").title() for name in palette_def.hex_codes]


def _primary_secondary_colors(shop_brand: ShopBrand, palette: str) -> tuple[str, str]:
    names = _palette_color_names(shop_brand, palette)
    if not names:
        return "Multicolor", "Multicolor"
    primary = names[0]
    secondary = names[1] if len(names) > 1 else names[0]
    return primary, secondary


def _personalization_type(track: str, lane_config: LaneConfig) -> str:
    if track == "none":
        return "None"
    if track == "dropdown_overlay":
        dropdown = lane_config.personalization.dropdowns[0]
        return f"Name + {dropdown.name.replace('_', ' ').title()}"
    return "Name"


def _craft_type(track: str) -> str:
    return "Printing" if track in ("fixed", "none") else "Custom"


def _resolve_price(track: str) -> float:
    env_name, default = _PRICE_ENV_BY_TRACK[track]
    return float(os.environ.get(env_name, default))


def _truncate_title(title: str, max_len: int = 140) -> str:
    if len(title) <= max_len:
        return title
    truncated = title[:max_len]
    if " " in truncated:
        truncated = truncated.rsplit(" ", 1)[0]
    return truncated.rstrip(" |").strip()


def _safe_or_fallback(text: str, banned: bool, fallback: str) -> str:
    text = text.strip()
    if banned and _has_customization_language(text):
        return fallback
    return text or fallback


def _title_case(text: str) -> str:
    """`str.title()` mis-capitalizes the letter after an apostrophe (e.g.
    "dad's" -> "Dad'S") — fixed up here since keyword phrases occasionally
    contain one (e.g. an occasion-flavored SEO keyword)."""
    return re.sub(r"'(\w)", lambda m: "'" + m.group(1).lower(), text.title())


def _ensure_lane_word(primary: str, lane_words: str) -> str:
    """Etsy's own title-recommendation feature inserted the lane name into a
    primary keyword that didn't already contain it (e.g. "dink responsibly
    mug" -> "dink responsibly pickleball mug") — replicated here rather than
    trusting the raw SEO keyword phrase alone to be lane-specific. Skipped if
    any word of the (possibly multi-word) lane name is already present, to
    avoid something like "fishing dad freshwater fishing mug"."""
    primary_words_lower = {w.lower() for w in primary.split()}
    if any(part in primary_words_lower for part in lane_words.lower().split()):
        return primary
    words = primary.split()
    if words and words[-1].lower() == "mug":
        return " ".join([*words[:-1], lane_words, "mug"])
    return f"{primary} {lane_words}"


def _greedy_word_window(words: list[str], start: int, max_len: int) -> list[str]:
    kept = [words[start]]
    length = len(words[start])
    for word in words[start + 1 :]:
        candidate_len = length + 1 + len(word)
        if candidate_len > max_len:
            break
        kept.append(word)
        length = candidate_len
    return kept


def _truncate_to_tag(phrase: str, max_len: int = 20, filler: str = "mug") -> str:
    """Fits a keyword phrase into a valid Etsy tag: <=max_len chars, always
    multi-word (single-word tags are wasted slots per BLUEPRINT §5)."""
    words = [w for w in phrase.split() if w]
    if not words:
        return filler
    if len(words) == 1:
        words = [words[0], filler]

    kept = _greedy_word_window(words, 0, max_len)
    if len(kept) < 2:
        # The leading word alone is too long to pair with a second whole
        # word (common with long-tail phrases like "personalized ___ mug").
        # Drop it and try starting from the second word instead of splicing
        # partial words together.
        alt = _greedy_word_window(words, 1, max_len)
        if len(alt) >= 2:
            kept = alt

    if len(kept) >= 2:
        return " ".join(kept)

    # Still stuck with one word (e.g. only two words total and the first is
    # very long) — split the character budget across the first two words so
    # the tag still reads as multi-word.
    half = (max_len - 1) // 2
    return f"{words[0][:half]} {words[1][: max_len - half - 1]}".strip()


def _ensure_buyer_intent(tag: str, recipient: str) -> str:
    if any(marker in tag.lower() for marker in BUYER_INTENT_MARKERS):
        return tag
    return f"gift for {recipient.lower()}"


def _fallback_tag_pool(lane: str, recipient: str, *, personalized: bool = True) -> list[str]:
    lane_words = lane.replace("_", " ")
    pool = [
        _truncate_to_tag(f"{lane_words} mug gift"),
        _truncate_to_tag(f"gift for {recipient.lower()}"),
        _truncate_to_tag("funny saying mug"),
        _truncate_to_tag("witty mug gift"),
        _truncate_to_tag(f"{lane_words} lover gift"),
    ]
    # The 6th slot is the only pool entry that ever mentions personalization
    # — swapped for a non-personalization-flavored one for track "none"
    # (BLUEPRINT §3's 4th track) rather than dropped, so the pool still has
    # 6 usable replacement candidates either way.
    pool.append(
        _truncate_to_tag("personalized mug gift")
        if personalized
        else _truncate_to_tag(f"funny {lane_words} mug")
    )
    return pool


def _finalize_unique_tags(
    candidates: list[str], lane: str, recipient: str, *, personalized: bool = True
) -> list[str]:
    """Deduplicates case-insensitively, swapping any repeat for the next
    unused fallback candidate so the final list still has 13 usable tags.
    For `personalized=False` (track "none"), also swaps out any candidate
    that itself reads as personalization/customization language (BLUEPRINT
    §3: no "custom name mug"/"personalized dink" for a non-personalized
    design) — replaced, not dropped, so the tag count never shrinks."""
    seen: set[str] = set()
    result: list[str] = []
    pool = iter(_fallback_tag_pool(lane, recipient, personalized=personalized))
    for tag in candidates:
        key = tag.lower()
        needs_replacement = key in seen or (not personalized and _is_personalization_tag(tag))
        if needs_replacement:
            replacement = next(pool, tag)
            tag, key = replacement, replacement.lower()
        seen.add(key)
        result.append(tag)
    return result


def _sentence_case(text: str) -> str:
    text = text.strip()
    return text[:1].upper() + text[1:] if text else text


class ListingWriterAgent(Agent[ListingWriterInput, ListingContent]):
    name = "listing_writer"

    def __init__(
        self,
        claude_client,
        config,
        shop_brand: Optional[ShopBrand] = None,
        sport_lanes: Optional[SportLanesConfig] = None,
        errors_dir: Path = DEFAULT_ERRORS_DIR,
    ):
        super().__init__(claude_client, config)
        self._shop_brand = shop_brand
        self._sport_lanes = sport_lanes
        self.errors_dir = errors_dir

    @property
    def shop_brand(self) -> ShopBrand:
        if self._shop_brand is None:
            self._shop_brand = load_shop_brand()
        return self._shop_brand

    @property
    def sport_lanes(self) -> SportLanesConfig:
        if self._sport_lanes is None:
            self._sport_lanes = load_sport_lanes()
        return self._sport_lanes

    async def run(self, input_data: ListingWriterInput) -> ListingContent:
        lane_config = self._require_lane_config(input_data.lane)
        if input_data.personalization_track == "dropdown_overlay":
            self._require_dropdown_options(lane_config, input_data.lane)

        def _on_degraded(exc: Exception) -> None:
            message = (
                f"Listing writer Claude call failed for lane {input_data.lane!r} "
                f"(track {input_data.personalization_track!r}): {exc}"
            )
            self._log_error(input_data.lane, message)
            logger.warning(message)

        raw, degraded = await self.call_claude_structured_with_fallback(
            system=SYSTEM_PROMPT,
            user=self._build_user_prompt(input_data, lane_config),
            output_model=_RawListingContent,
            fallback=lambda: _fallback_raw(input_data),
            simplified_model=_SimpleListingContent,
            upgrade_simplified=lambda s: _upgrade_simple_raw(s, input_data),
            simplified_system=SYSTEM_PROMPT + SIMPLIFIED_RETRY_NOTE,
            on_degraded=_on_degraded,
        )

        occasion = _resolve_occasion(raw.occasion, input_data.design_brief.occasion)
        recipient = _resolve_recipient(raw.recipient)
        style = _resolve_style(raw.style)
        holiday = _resolve_holiday(occasion)

        no_custom_language = input_data.personalization_track in NO_CUSTOMIZATION_LANGUAGE_TRACKS
        lane_words = input_data.lane.replace("_", " ")
        fallback_hook = f"a funny {lane_words} mug your favorite gift recipient will actually laugh at."

        title = self._build_title(input_data, raw)
        tags = self._build_tags(input_data, raw, recipient)
        description = self._build_description(
            raw, input_data.keyword_allocation.primary, no_custom_language, fallback_hook
        )
        attributes = self._build_attributes(
            input_data, lane_config, occasion, recipient, style, holiday
        )
        price = _resolve_price(input_data.personalization_track)
        personalization_settings = self._build_personalization_settings(input_data, lane_config)

        return ListingContent(
            title=title,
            description=description,
            tags=tags,
            attributes=attributes,
            recommended_price_usd=price,
            personalization_settings=personalization_settings,
            degraded=degraded,
        )

    def _require_lane_config(self, lane: str) -> LaneConfig:
        lane_config = self.sport_lanes.lanes.get(lane)
        if lane_config is None:
            raise ListingWriterError(f"Unknown lane {lane!r} — not found in sport_lanes.yaml")
        return lane_config

    @staticmethod
    def _require_dropdown_options(lane_config: LaneConfig, lane: str) -> None:
        dropdowns = lane_config.personalization.dropdowns
        if not dropdowns or not dropdowns[0].options:
            raise ListingWriterError(
                f"personalization_track='dropdown_overlay' requested for lane {lane!r}, but its "
                "sport_lanes.yaml entry has no dropdown with populated options"
            )

    @staticmethod
    def _build_user_prompt(input_data: ListingWriterInput, lane_config: LaneConfig) -> str:
        brief = input_data.design_brief
        ka = input_data.keyword_allocation
        track = input_data.personalization_track
        if track == "none":
            non_personalized_note = (
                "\n\nIMPORTANT — this design has NO personalization (no buyer name, no custom text "
                "anywhere on it): do not mention adding a name, personalizing, or customizing anywhere "
                "in opening_hook, perfect_for_bullets, features_bullets, or closing_note. Lead with the "
                "design/visual story instead (what it depicts, why it's a great gift as-is). "
                "buyer_intent_tags must still signal gift-giving intent but must NOT use the words "
                "'custom' or 'personalized.'"
            )
        elif track == "fixed":
            non_personalized_note = (
                "\n\nIMPORTANT — this design's name comes from a FIXED preset dropdown (Dad, Mom, "
                "Grandpa, etc.) chosen at checkout like a size or color — the buyer never types their "
                "own text in. Never say 'custom,' 'personalize,' 'add your name,' or anything implying "
                "free-text customization anywhere in opening_hook, perfect_for_bullets, "
                "features_bullets, or closing_note. It's fine to mention it comes in different family-"
                "member options. buyer_intent_tags must still signal gift-giving intent but must NOT "
                "use the words 'custom' or 'personalized.'"
            )
        else:
            non_personalized_note = ""
        return (
            f"Lane: {input_data.lane}\n"
            f"Palette: {brief.palette}\n"
            f"Personalization track: {input_data.personalization_track}\n"
            f"Design concept: {brief.concept_name or '(unnamed)'}\n"
            f"Visual description: {brief.visual_description or '(none)'}\n"
            f"Theme: {brief.theme or '(none)'}\n"
            f"Design brief occasion (if already set, treat as authoritative): {brief.occasion or '(none)'}\n\n"
            f"SEO keyword allocation:\n"
            f"  primary: {ka.primary!r}\n"
            f"  secondary: {ka.secondary}\n"
            f"  long_tails: {ka.long_tails}\n"
            f"  rationale: {ka.rationale}\n\n"
            f"Allowed occasion values: {OCCASION_OPTIONS}\n"
            f"Allowed recipient values: {RECIPIENT_OPTIONS}\n"
            f"Allowed style values: {STYLE_OPTIONS}\n\n"
            "Do not include the mandatory AI-disclosure sentence yourself — it is appended "
            "programmatically. Do not restate the title formula — only supply the specific fields "
            f"requested in the system prompt.{non_personalized_note}"
        )

    def _build_title(self, input_data: ListingWriterInput, raw: _RawListingContent) -> str:
        # 2026-07-21: Evan asked for titles shaped like Etsy's own
        # title-recommendation feature — two clean, Title Case segments,
        # "[Primary Keyword (Lane) Mug] | [Concept Name], [Style] Saying
        # Design", e.g. "Dink Responsibly Pickleball Mug | Serve's Up So Is
        # My Trash Talk, Funny Saying Design" — replacing the old 4-segment
        # keyword-stuffed formula (secondary keyword + occasion phrase +
        # padding out to a 120-char floor). No more length-padding: short
        # and clear now beats maximizing character count. "Saying
        # Design"/style options updated 2026-08-04 for the funny-saying
        # creative pivot (was "Badge Design"/Vintage/Retro).
        ka = input_data.keyword_allocation
        no_custom = input_data.personalization_track in NO_CUSTOMIZATION_LANGUAGE_TRACKS
        lane_words = input_data.lane.replace("_", " ")

        primary = _safe_or_fallback(ka.primary, no_custom, f"{lane_words} mug")
        segment1 = _title_case(_ensure_lane_word(primary, lane_words))

        concept_name = (input_data.design_brief.concept_name or "").strip()
        if no_custom and _has_customization_language(concept_name):
            concept_name = ""
        style = _resolve_style(raw.style)
        segment2 = (
            f"{concept_name}, {style} Saying Design" if concept_name else f"{style} Saying Design"
        )

        title = _truncate_title(f"{segment1} | {segment2}")
        # segment1 (which always opens the title) may grow past 40 chars once
        # the lane word is folded in — that's fine, but flag it since Etsy
        # weighs a title's first ~40 chars most heavily for search.
        if len(segment1) > 40:
            logger.warning(
                "Primary keyword segment %r exceeds the first-40-chars SEO guidance (title: %r)",
                segment1,
                title,
            )
        return title

    def _build_tags(
        self, input_data: ListingWriterInput, raw: _RawListingContent, recipient: str
    ) -> list[str]:
        ka = input_data.keyword_allocation
        broad = [ka.primary, ka.secondary[0], ka.secondary[1]]
        long_tail = [*ka.long_tails, *raw.extra_long_tail_tags]
        buyer_intent = [_ensure_buyer_intent(t, recipient) for t in raw.buyer_intent_tags]

        candidates = [_truncate_to_tag(t) for t in (*broad, *long_tail, *buyer_intent)]
        personalized = input_data.personalization_track not in NO_CUSTOMIZATION_LANGUAGE_TRACKS
        return _finalize_unique_tags(candidates, input_data.lane, recipient, personalized=personalized)

    @staticmethod
    def _build_description(
        raw: _RawListingContent,
        primary_keyword: str,
        no_custom_language: bool,
        fallback_hook: str,
    ) -> str:
        # Backstop for NO_CUSTOMIZATION_LANGUAGE_TRACKS, same pattern as
        # design_concept.py's _strip_reserved_zone_sentences(): the prompt
        # tells Claude not to mention customizing/personalizing, but that
        # instruction isn't 100% reliable, so anything that slips through
        # gets dropped/replaced programmatically rather than trusted.
        opening_hook = raw.opening_hook.strip()
        perfect_for = raw.perfect_for_bullets
        features = raw.features_bullets
        closing_note = raw.closing_note.strip()
        if no_custom_language:
            if _has_customization_language(opening_hook):
                opening_hook = fallback_hook
            perfect_for = [b for b in perfect_for if not _has_customization_language(b)]
            features = [b for b in features if not _has_customization_language(b)]
            if _has_customization_language(closing_note):
                closing_note = ""

        opening = f"{_sentence_case(primary_keyword)} — {opening_hook}".strip()
        if not opening.endswith((".", "!", "?")):
            opening += "."

        lines = [opening, ""]
        if perfect_for:
            lines.append("Perfect for:")
            lines.extend(f"- {b.strip()}" for b in perfect_for if b.strip())
            lines.append("")
        if features:
            lines.append("Features:")
            lines.extend(f"- {b.strip()}" for b in features if b.strip())
            lines.append("")
        if closing_note:
            lines.append(closing_note)
            lines.append("")
        lines.append(AI_DISCLOSURE)
        return "\n".join(lines).strip()

    def _build_attributes(
        self,
        input_data: ListingWriterInput,
        lane_config: LaneConfig,
        occasion: str,
        recipient: str,
        style: str,
        holiday: Optional[str],
    ) -> dict[str, str]:
        primary_color, secondary_color = _primary_secondary_colors(
            self.shop_brand, input_data.design_brief.palette
        )
        attributes = {
            "occasion": occasion,
            "recipient": recipient,
            "style": style,
            "primary_color": primary_color,
            "secondary_color": secondary_color,
            "personalization_type": _personalization_type(
                input_data.personalization_track, lane_config
            ),
            "material": "Ceramic",
            "capacity": "11oz",
            "room": "Kitchen",
            "craft_type": _craft_type(input_data.personalization_track),
        }
        if holiday:
            attributes["holiday"] = holiday
        return attributes

    def _build_personalization_settings(
        self, input_data: ListingWriterInput, lane_config: LaneConfig
    ) -> Optional[PersonalizationSettings]:
        track = input_data.personalization_track

        if track == "none":
            return None

        if track == "fixed":
            return PersonalizationSettings(
                track=track,
                fixed_variant_names=load_fixed_name_variants().common_gift_names,
                overlay_zone=None,
                dropdown_name=None,
                dropdown_options=None,
            )

        # Pillow (Track A) and Printify overlay engine (Tracks B/C) MUST
        # agree on position — pass through the same detected badge-bottom
        # coordinate text_composition.compose_final_badge() derives its own
        # zone from, so a buyer-typed name (Printify's live overlay) lands
        # where our sample-name renders (Pillow) showed it would.
        overlay_zone = PersonalizationZone(
            detected_bottom_y_px=personalization_zone_top_y(Path(input_data.approved_image_path))
        )
        if track == "overlay":
            return PersonalizationSettings(
                track=track,
                fixed_variant_names=None,
                overlay_zone=overlay_zone,
                dropdown_name=None,
                dropdown_options=None,
            )

        dropdown = lane_config.personalization.dropdowns[0]
        return PersonalizationSettings(
            track=track,
            fixed_variant_names=None,
            overlay_zone=overlay_zone,
            dropdown_name=dropdown.name,
            dropdown_options=dropdown.options,
        )

    def _log_error(self, lane: str, message: str) -> None:
        self.errors_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.errors_dir / f"listing_writer_{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "agent": "listing_writer",
            "lane": lane,
            "message": message,
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        logger.error(message)
