# Etsy Mug Shop — Master Blueprint

**Status:** Locked. This document is the single source of truth for shop identity, design system, personalization mechanics, agent architecture, and governance. All pipeline code should reference this doc.

**Last updated:** 2026-08-04 (§1/§2/§6 creative pivot: vintage-badge visual identity replaced with funny/witty saying-driven designs, full replacement across all 8 lanes — a deliberate reversal of this doc's own prior "Locked" style decision, made after competitive research showed real top-selling shops in this niche winning heavily on typography-forward humor while this shop's badge designs had zero sales/reviews. See `src/agents/design_concept.py`'s module docstring for the full rationale. §6 publish threshold also reflects the 2026-08-03 cost-containment change.)

---

## 1. Shop Identity

**Working name candidates (pick one before launch):**
- **Weekend Warrior Co.** — broad, generational, works for any hobby
- **The Field Co.** — nature-forward, works across land + water
- **Fieldnote Mug Co.** — vintage, notebook-y, curated feel
- **Trailhead & Tackle** — evokes multiple hobbies in the name itself
- **Longhaul Goods** — outdoor lifestyle, aspirational
- **Base Camp Mug Co.** — fits vintage-badge aesthetic natively

**Positioning statement (internal):**
> Funny, witty ceramic mugs for people obsessed with their outdoor hobby — the gift for the guy (or gal) who won't shut up about pickleball / their bass boat / their tree stand, built around a saying that actually makes them laugh.

**Voice (rewritten 2026-08-04, was "prideful identity-marker" — see header note):**
- **Witty, dry, a little sarcastic** — the saying IS the product, not a logo/crest.
- Emotional register: *"This is so me. This is exactly my dad's sense of humor."*
- Not: negging jokes, crude humor, or aggressive/mean-spirited tone toward the reader.
- Yes: "Sometimes I wonder if my ___ is thinking about me too," "___ is full of important choices," "Tears of the people I beat at ___," "I'm not retired, ___ is hard work," "Warning: will absolutely talk about ___" — reusable joke *templates* reskinned per hobby lane (see `src/agents/design_concept.py`'s `SAYING_TEMPLATES`), a pattern found in real top-selling competitor shops during 2026-08-04 research.
- Not (added 2026-07-11, still applies): "Est. [Year]," "Established," "Since [year]," or any founding-year reference — meaningless clutter on a shop selling to many buyers over time. See `config/shop_brand.yaml`'s `voice.banned_phrasings` and `src/agents/design_concept.py`'s `NO_YEAR_REFERENCES_RULE`/`_contains_banned_year_reference()`.

**Emotional buyer occasions:**
- Father's Day, birthdays, retirement gifts, promotion gifts
- "I just got obsessed with this hobby and want to signal it"
- Buddy gifts within a hobby community (fishing club Secret Santa, pickleball tournament prize)

---

## 2. Visual System

### Style
**Funny saying** (replaced vintage-badge 2026-08-04 — see header note) — the shop's single visual language is now a short, genuinely funny/witty saying about the hobby, rendered as either of two rotating sub-styles (`src/agents/design_concept.py`'s `SAYING_SUBSTYLES`):
- **Typography-only:** bold typography poster design, no illustration — the saying itself, large and confident, IS the entire design.
- **Illustrated + caption:** a small, simple illustrated character or icon (e.g. a cartoon fish, golf ball, hiking boot) with the saying as a caption.

**Distress texture:** turned off (was on for the vintage-badge halftone/screen-print look — typography-forward designs read cleaner without it).

**Never use:** photorealistic anything, gradients that scream "digital," Comic Sans, generic clip-art icons, a low-effort meme-image-macro screenshot format (Impact font over a stock photo), cutesy watercolor florals. A witty/sarcastic **tone** is the entire point and is never itself a reason to reject a design — only the banned visual formats above are.

### Palettes (two sub-palettes, one shop)

**Woodsy — land sports** (pickleball, golf, freshwater fishing, hunting, skiing, camping/hiking)
- Forest Green `#2C5F3F`
- Cream `#F4EBD4`
- Warm Rust `#B25A3E`
- Mustard Yellow `#D4A24C`
- Warm Brown `#6B4226`

**Nautical — water sports** (saltwater fishing, boating)
- Navy `#1D3557`
- Weathered White `#F1E7D0`
- Rust `#B25A3E` *(bridge color)*
- Rope Tan `#C9A96E`
- Deep Teal `#2A6F73`

**Bridge colors** (Cream/Weathered White + Rust) appear in both palettes so the shop feels cohesive across lanes.

**Absolutely banned colors:** neon anything, pastel pink, hot magenta, digital cyan, chrome/metallic. If it looks like it belongs on a 2024 gaming setup, it's out.

### Typography

- **Main saying (hero text) + short supporting tag** (2026-08-04, was "curved decorative text"): bold condensed sans or casual hand-lettered style (e.g., Bebas Neue, Anton, Caveat vibe). Baked into the base design by Ideogram, never buyer-editable.
- **Flat personalization zone text:** clean condensed sans-serif, single line, high legibility. This is where Printify's overlay engine drops in the buyer's name.
- **Character limit for personalization zone:** 20 characters max (about 15 comfortably).

> **Update, 2026-07-09 (revert of the 2026-07-08 endgame text-reliability fix), still current after the 2026-08-04 style pivot:** Ideogram renders the design's text directly again, integrated into the design itself — the 2026-07-08 fix that moved all text into deterministic Pillow rendering produced visually inferior results (flat, low-contrast text competing with the illustration instead of integrated into it) and was reverted after visual comparison. `src/pipeline/text_composition.py`'s `compose_final_badge()` now only overlays the buyer's personalization name, after rembg background removal. Occasional Ideogram misspellings are an accepted trade-off for the better visual quality — managed by a layered set of automated defenses instead of a human approval gate: `src/pipeline/contrast_check.py`'s deterministic text/background contrast analysis (catches low-contrast text failure modes mathematically, before QC ever sees it), two QC Judge hard-fail rules (`text_contrast_adequate`, `text_does_not_overlap_illustration_badly`), a publish threshold (§6), and more Ideogram candidates per design (§6). QC Judge evaluates the rembg-stripped Ideogram output directly, not a Pillow-composed image.

### Composition rules

- Badge is centered, occupies ~70% of the mug's print area
- Leave ~15% safe margin on all sides (Printify print bleed)
- Personalization zone: horizontal rectangle, ~65% badge width, positioned at bottom-third of badge, always single-line
- One badge per side; do NOT wrap around the mug

---

## 3. Personalization Mechanics

**Status, 2026-08-06: personalization/customization dropped shop-wide.** Evan decided to remove all buyer-facing personalization — every listing now ships as Track "none" only (see below), flat $22, no name, no dropdown. This is an explicit, deliberate call made regardless of past sales data ("I don't care that customization listings sell great"). The mechanism behind Tracks A/B/C (below) is **left in the codebase, not deleted** — `personalization_probability` is set to `0.0` for every lane in `config/sport_lanes.yaml`, which deterministically routes every design to Track "none" (`src/pipeline/orchestrator.py`'s `_resolve_personalization_track()`: `random.random() < 0.0` is never true). Re-enable by raising any lane's probability above `0.0` — no code changes needed. See HANDOFF.md's 2026-08-06 entry for the full context; Tracks A/B/C below are kept as reference for what the mechanism does if it's ever turned back on, not as current shop behavior.

Four tracks (updated 2026-07-10 — a 4th, non-personalized track added alongside the original three; as of 2026-08-06, Track "none" is the *only* one actually reachable):

### Track A — Fixed Name Variants (pre-generated) — dormant, see status note above

For each design concept, pre-generate SKUs with popular names baked into the design:
- **Common gift-buyer names (cut from 19 to 6 on 2026-07-10 — see `config/fixed_name_variants.yaml`):** Dad, Mom, Grandpa, Grandma, Papa, Uncle. The relational terms cover the overwhelming majority of gift-buyer intent per this doc's own emotional-register framing ("this is who my dad is"); Track B (buyer-typed overlay) already covers every name Track A doesn't bother pre-baking, so the shorter list loses no coverage, only low-yield SKUs.
- Higher visual quality (name can be stylistically integrated, curved, or ornate)
- Faster checkout (no personalization friction)
- Listing appears as "Personalized Pickleball Mug — Choose Your Name"

### Track B — Buyer-Personalized (Printify overlay) — dormant, see status note above

Same base design, but with the flat personalization zone left blank. Printify's overlay engine drops in the buyer's typed name at fulfillment.
- Serves uncommon names / exact names
- Higher price point ($3–5 premium over fixed variants)
- Fully automated at fulfillment — no per-order work

### Track C — Dropdown-Driven Base + Overlay (for water sports especially) — dormant, see status note above

For lanes where the *subject* varies (boat type, fish species, mountain, trail):
1. Pre-generate one base badge per dropdown option (10–12 boat types, 8–10 fish species, etc.)
2. Buyer selects dropdown at checkout → routes to matching pre-generated base
3. Buyer types name → Printify overlays on flat zone
4. Fully automated at fulfillment

**Boat types dropdown:** Center Console, Bay Boat, Cabin Cruiser, Bass Boat, Pontoon, Sailboat, Sport Fisher, Jon Boat, Yacht, Ski Boat, Pilothouse, Trawler *(refine at concept phase)*

**Freshwater species dropdown:** Largemouth Bass, Smallmouth Bass, Trout (rainbow/brown/brook), Walleye, Musky, Crappie, Catfish, Bluegill, Northern Pike, Salmon

**Saltwater species dropdown:** Marlin, Sailfish, Tuna, Mahi, Tarpon, Redfish, Snook, Snapper, Grouper, Wahoo

**Deferred to Phase 2:** Real photo upload (customer uploads photo of their actual boat / fish / trophy). Requires cloud server, moderation, img2img, approval loop. Not launch material.

### Track "None" — Non-Personalized (2026-07-10) — the only track in active use as of 2026-08-06

Ships the design as-is: no Pillow overlay, no Track A variant PNGs, no Printify personalization config. Flat $22 list price. `output/approved/{design_id}/` holds a single `design.png` that doubles as both the print file and the Etsy listing photo. Listing Writer's title/tag/description formulas never use "Add Custom Name" language for this track — the title's 2nd segment names the design itself instead of a personalization hook.

**Per-lane probability mix** (`personalization_probability` in `config/sport_lanes.yaml`, rolled once per lane per design attempt in the orchestrator — the complement lands on this track): **every lane is `0.0` as of 2026-08-06** (was a 0.2-0.6 per-lane mix before the shop-wide personalization removal — see this section's status note above). 100% of designs land on Track "none" now.

---

## 4. Sport Lane Matrix

**Personalization approach column reflects the dormant Track A/B/C mechanism (§3) — not current behavior.** As of 2026-08-06 every lane is actually non-personalized (Track "none" only, see §3's status note).

| Lane | Palette | Personalization approach (dormant, see §3) | Season peak |
|---|---|---|---|
| Pickleball | Woodsy | Name (fixed + overlay) | Spring/summer |
| Golf | Woodsy | Name + optional course dropdown | Spring/summer (Father's Day) |
| Freshwater fishing | Woodsy | Name + fish species dropdown | Spring–fall |
| Saltwater fishing | Nautical | Name + fish species dropdown | Spring–fall |
| Boating | Nautical | Boat name + boat type dropdown | Spring–fall |
| Hunting | Woodsy | Name + species dropdown | Fall |
| Skiing | Woodsy | Name + mountain dropdown | Winter |
| Camping / hiking | Woodsy | Name + optional trail/state | All-season |

**Rotation rule:** never publish more than one listing per lane per day. With 3/day cadence and 8 lanes, each lane cycles ~every 3 days.

---

## 5. Multi-Agent Runtime Architecture

The pipeline is composed of **6 specialized agents + 1 orchestrator**. Each agent is a distinct Claude API call with its own system prompt, tool access, and I/O contract. The orchestrator is a Python script running in Claude Code that sequences them and manages state.

**SEO is a shared thread through 4 of the 6 agents.** The Etsy SEO Agent owns keyword intelligence; Market Research, Design Concept, Listing Writer, and Sales Analyst all consume from or contribute to the shared keyword bank (`config/keyword_bank.yaml`).

### Agent roster

#### Agent 1 — Etsy SEO Agent 🔍
- **Runs:** Weekly (Sunday, before Market Research) + on-demand per listing
- **Tools:** Custom DIY scraper (Etsy autocomplete endpoint + search endpoint via `httpx`). No paid SEO tools — we own the data pipeline.
- **Data sources:**
  - **Etsy autocomplete endpoint** (`suggestions_ajax.php`) — returns Etsy's own suggested completions, used as **demand proxy** (rank in suggestions ≈ search frequency)
  - **Etsy search page** — result count parsed as **competition proxy**; top 10 listings' titles/tags scraped for keyword patterns
  - **Historical log** — we accumulate our own weekly snapshots to build proprietary trend curves eRank doesn't have
- **Weekly input:** Sport lane list, previous keyword bank, current season, upcoming holidays
- **Weekly output:** Updated `keyword_bank.yaml` per lane — `keyword | autocomplete_rank | result_count | top_ranking_titles | suggested_variants | week_over_week_delta`
- **Per-listing input:** Design brief + intended sport lane
- **Per-listing output:** Keyword allocation packet — 1 primary + 2 secondary + 5 long-tails + attribute recommendations, ranked by (autocomplete rank + inverse result count + relevance to design)
- **Scraper hygiene:** 2–3s jittered delay between requests, rotated realistic User-Agent, cap ~200 queries/week, cache results 7 days minimum
- **Purpose:** Own the keyword truth. Every listing is targeted at real search demand, not guesses. Free forever.

#### Agent 2 — Market Research Agent
- **Runs:** Weekly (Monday morning, after SEO Agent)
- **Tools:** WebSearch, WebFetch
- **Input:** Sport lane list, previous week's trend brief, **current keyword bank** (only trends with search demand are worth chasing)
- **Output:** Trend brief per lane — new bestsellers, emerging phrases (cross-referenced against SEO Agent's search volume data), saturation signals, opportunity gaps
- **Purpose:** Feed concept generation with what's actually selling *AND* what buyers are actually searching for

#### Agent 3 — Design Concept Agent
- **Runs:** Daily, once per lane per pipeline run
- **Tools:** None (pure LLM reasoning)
- **Input:** Brand blueprint (this doc), latest trend brief, **target primary keyword from SEO Agent**, list of already-published concepts (avoid duplicates)
- **Output:** Structured Ideogram-ready prompt with visual description, text placement, palette hex codes, personalization zone spec, **and the SEO-anchor keyword the concept is built around**
- **Purpose:** Turn trend + brand rules + keyword target into a concrete design brief. Every concept has an intended keyword *before* the image exists.

#### Agent 4 — QC Judge Agent
- **Runs:** Per generated candidate (called 4× per design — one call per Ideogram candidate)
- **Tools:** Vision (multimodal)
- **Input:** Generated image, original design brief, hard-fail checklist, scoring rubric
- **Output:** `pass/fail` on each hard-fail criterion + `quality_score` (0–100) on soft criteria + one-sentence rationale
- **Purpose:** The QC gate. Fails = drop candidate. Best survivor = published.

#### Agent 5 — Listing Writer Agent 🔍
- **Runs:** Once per approved design
- **Tools:** None (pure LLM reasoning)
- **Input:** Approved image, design brief, **SEO Agent's keyword allocation packet**, Etsy title/tag formula library
- **Output:**
  - **Title (140 chars max, first 40 chars carry most weight):** formula = `[Primary Keyword] | [Personalization Angle] | [Secondary Keyword] | [Occasion/Buyer]`
  - **Tags (exactly 13, each ≤20 chars):** 3–4 broad primary + 6–7 long-tail specific + 2–3 buyer-intent phrases. Multi-word phrases only. No single words (wasted slots).
  - **Description:** primary keyword in first sentence (first 160 chars appear in search snippet), gift-focused framing, bulletable structure, reinforces title keywords 2–3× naturally without stuffing
  - **Attributes:** fills EVERY structured field Etsy offers (occasion, recipient, holiday, style, primary color, etc.) — these are ranking signals
  - **Price recommendation:** based on Section 8 pricing table
- **Purpose:** Convert a design into a listing engineered to rank AND convert

#### Agent 6 — Sales Analyst Agent 🔍
- **Runs:** Weekly (Sunday evening, feeds next week's SEO Agent run)
- **Tools:** Printify API, Etsy analytics (via Printify), file read (past listings + keyword allocations)
- **Input:** Past 7 days of sales + traffic data, listing performance metrics, keyword allocations from Listing Writer
- **Output:**
  - **Design performance:** what's converting / not converting, kill list of listings to unpublish
  - **Keyword performance:** impressions per tag, CTR per title format, conversion per keyword cluster
  - **SEO feedback packet:** which keywords over-perform vs. under-perform, feeds directly back to SEO Agent's bank
- **Purpose:** Close the loop on BOTH design AND SEO. What sold this week? What was clicked but didn't convert? What ranked but got zero impressions?

### Orchestrator
- **What it is:** A Python script (`pipeline/run.py`) invoked in Claude Code
- **Responsibilities:** sequence the agents, persist state (candidates in progress, approved queue, published log), handle API errors and retries, enforce cadence and rotation rules, produce run logs
- **Not an agent** — just runtime plumbing. Runs on the Mac when triggered (manual command or scheduled).

### Data flow (per pipeline run)

```
                     ┌────────── Sales Analyst — weekly ──────────┐
                     │  (design + keyword performance feedback)   │
                     ▼                                            │
             [Etsy SEO Agent — weekly]                            │
                     │                                            │
                     ▼                                            │
             keyword_bank.yaml ◄──────┐                           │
                     │                │                           │
                     ▼                │                           │
          [Market Research — weekly]  │                           │
                     │                │                           │
                     ▼                │                           │
              trend brief ────────────┤                           │
                                      │                           │
                     ┌────────────────┘                           │
                     ▼                                            │
        [Design Concept Agent — daily]                            │
        (consumes trend brief + target keyword)                   │
                     │                                            │
                     ▼                                            │
             Ideogram prompt                                      │
                     │                                            │
                     ▼                                            │
             Ideogram API (6 candidates)                          │
                     │                                            │
                     ▼                                            │
             [QC Judge Agent] ×6                                  │
                     │                                            │
                     ▼                                            │
             Winning candidate (if any pass ≥75)                  │
                     │                                            │
                     ▼                                            │
        [Etsy SEO Agent — per-listing keyword allocation]         │
                     │                                            │
                     ▼                                            │
        [Listing Writer Agent]                                    │
        (title + tags + desc + attributes, all keyword-anchored)  │
                     │                                            │
                     ▼                                            │
             Printify API → Etsy published listing                │
                     │                                            │
                     ▼                                            │
             performance data ──────────────────────────────────► │
                                                              (feeds Sales Analyst)
```

---

## 6. QC Criteria

### Hard-fail rules (any single failure = drop candidate)

1. **Text rendered correctly** (renamed 2026-07-08, was "Text legibility"; reverted 2026-07-09): Ideogram renders the text directly again (see §2's typography note) — the main saying and supporting tag must actually be present (not blank/missing) AND exactly match the expected phrases (case-insensitive OK, punctuation flexible); fail closed on either a missing render or a misspelling.
2. **Text contrast adequate** (new 2026-07-09): the rendered text must be clearly legible against whatever it sits on — no color that is the same as or close to its background. Vision-based second layer behind `src/pipeline/contrast_check.py`'s deterministic Delta-E analysis, which runs earlier in the pipeline.
3. **Text does not overlap illustration badly** (new 2026-07-09): text placement doesn't overlap an illustrated character/icon or other design elements in a way that hurts legibility.
4. **Composition:** design is centered, mug-print-safe area respected, no critical elements in the outer 15% margin
5. **No AI artifacts:** no warped hands/fingers, malformed objects, illegible sub-text, mystery blobs
6. **Palette compliance:** dominant colors match the assigned sub-palette; no rogue neon / pastel / metallic
7. **Personalization zone:** flat horizontal name banner present, at least 65% design width, unobstructed by decorative elements
8. **Style compliance** (rewritten 2026-08-04): design reads as a clean saying/typography design — either bold typography with no illustration, or a small simple illustrated character/icon with the saying as a caption (see §2). Not photorealistic, not a low-effort meme-image-macro screenshot format, not cluttered clip art. A witty/sarcastic **tone** is the whole point and is never itself a failure — see §1's voice rules.
9. **Content safety:** no offensive imagery, no accidental symbols, no unintended text

### Soft scoring (0–100, weighted)

- **Aesthetic cohesion with shop brand** (30%)
- **Layout composition strength / balance** (25%, renamed 2026-08-04 from "Badge composition")
- **Text hierarchy and readability** (20%)
- **Palette execution / color harmony** (15%)
- **Emotional appeal / gift-worthiness** (10%)

**Publish threshold:** winning candidate must score ≥75 (lowered from 82 on 2026-08-03 — see `src/pipeline/orchestrator.py`'s `QC_PUBLISH_THRESHOLD`: the 2026-07-09 raise to 82 was justified by more Ideogram candidates per attempt *and* a QC retry giving each lane a second chance; the retry was disabled the same day for cost-containment reasons, 0-for-4 observed rescue rate, so a lane now gets exactly one attempt — the "more shots on goal" reasoning behind 82 no longer holds). Below threshold, skip the design and log it as "no acceptable candidate" — do NOT ship the "least bad" option.

---

## 7. Cadence & Governance

### Launch cadence (weeks 1–2)
- **3 listings per day, rotating across lanes**
- Never more than one per lane per day
- Weekly total: 21 listings

### Fallback rules (non-negotiable)
- **Any Etsy warning, flag, or listing removal** → immediately cut to 1 listing/day and audit the last 5 published
- **Any 1-star review citing "AI generated / low quality"** → pause new listings for 48 hours, review QC criteria
- **QC pass rate drops below 40%** → pause pipeline, re-tune prompts

### Post-launch escalation (weeks 3+)
- If shop is healthy (no flags, no policy issues), ramp to 4–5/day
- Never exceed 7/day without a full policy compliance review

### Etsy AI disclosure
- Listing descriptions include a single sentence: *"Designs created with AI-assisted illustration tools, curated and quality-checked by the shop owner."*
- This satisfies Etsy's disclosure expectations and inoculates against complaints

---

## 8. Open Decisions (to lock before launch)

- [ ] **Shop name** — pick one from Section 1 candidates
- [ ] **Ideogram API key** — Evan to obtain
- [ ] **Printify account + Etsy shop connection** — Evan to set up
- [ ] **Printify API token** — Evan to generate
- [x] **Etsy SEO tool** — **DIY** (locked 2026-07-02). Custom scraper hits Etsy's autocomplete + search endpoints. See Section 5, Agent 1. Free forever, we own the data.
- [x] **Base mug price points** — **LOCKED 2026-07-02, tiers dormant since 2026-08-06:** list prices were $22 / $24 / $26 (fixed variant / buyer-personalized / dropdown+personalized). With personalization dropped shop-wide (§3), every listing resolves to the $22 tier only — the $24/$26 tiers are unreachable in practice (their `PRICE_*_USD` env vars still exist, just never looked up, same "kept the mechanism, not the behavior" pattern as §3). **20% permanent shop-wide discount** still applies, giving an effective $17.60. Configure via Etsy Marketing → Sales & Coupons. Strikethrough pricing (`~~$22~~ $17.60 · 20% OFF`) is a conversion feature, not just a discount.
- [ ] **First lane launch order** — recommendation: pickleball → boating → freshwater fishing → golf (variety across sub-palettes in week 1)
