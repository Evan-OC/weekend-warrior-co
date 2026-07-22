# Etsy Mug Shop — Automated POD Pipeline

Automated Etsy Print-On-Demand mug shop targeting outdoor-hobby niches (pickleball, golf, fishing, boating, hunting, skiing, camping/hiking). Vintage-badge visual style, prideful-identity voice, three-track personalization, fully automated pipeline via Ideogram + Printify orchestrated on your Mac in VS Code via Claude Code.

---

## For a Fresh Claude Code Session Picking This Up

**Read these docs in order — do NOT skip.**

1. **[BLUEPRINT.md](BLUEPRINT.md)** — Design decisions locked in. Shop identity, visual system, palettes, sport lanes, personalization mechanics, agent architecture, QC criteria, cadence & governance. **This is the source of truth for "what."** Do not relitigate anything in Sections 1-7. Section 8 is the only Open Decisions list.

2. **[IMPLEMENTATION.md](IMPLEMENTATION.md)** — Technical build spec. Tech stack, file structure, config schemas, agent I/O contracts, API integration details, orchestrator design, CLI commands, bootstrap sequence. **This is the source of truth for "how."** Section 12 is the exact build order — follow it.

3. **This README** — Bootstrap steps + runbook + quick reference.

**Build order:** Follow IMPLEMENTATION.md §12 exactly. Do NOT jump ahead. Models → Claude client → SEO scraper → Agent base → SEO Agent → external clients → remaining agents → orchestrator → CLI.

---

## Current Status

- Design phase: **complete** (BLUEPRINT locked)
- Implementation phase: **not started** (all `src/` code TBD)
- **Blocked on user:** API keys (Ideogram, Printify), shop name selection

See BLUEPRINT.md §8 for the full Open Decisions list.

---

## First-day Etsy shop settings (do BEFORE first listing publishes)

1. **Opt out of Offsite Ads.** Shop Manager → Marketing → Offsite Ads → "Do not participate." This is only available to shops under $10k/year. Once you cross that threshold, participation becomes mandatory and takes 12–15% of every ad-driven sale. Opt out while you can.
2. **Configure the 20% shop-wide sale.** Shop Manager → Marketing → Sales & Coupons → create a running sale for 20% off, no end date. This is what creates the strikethrough pricing (`~~$22~~ $17.60 · 20% OFF`) that drives conversions. List prices in the pipeline are $22 / $24 / $26; buyers see the discounted effective prices.
3. **Enable free shipping.** Shop Manager → Shipping Settings → Free Shipping Guarantee. Etsy's algorithm strongly favors free-shipping listings; Printify shipping cost is already baked into your list prices.
4. **Add an AI disclosure to shop policies.** Shop Manager → Policies. One sentence: "Designs are created with AI-assisted illustration tools, curated and quality-checked by the shop owner before publication." Redundant with the per-listing disclosure but strengthens compliance posture.

## Quick Start (once API keys land)

```bash
# 0. OCR baked-text filter dependency (defense-in-depth fix, 2026-07-09) —
#    src/pipeline/text_detection.py needs the tesseract BINARY, not just the
#    pytesseract Python wrapper `pip install -e ".[dev]"` below installs.
#    Not installed? `python -m src.cli setup` still passes (this is a
#    warning, not a gate) — the OCR filter just skips itself and QC Judge
#    remains the fallback catch for baked-in text.
brew install tesseract

# 1. Environment
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# 2. Secrets
cp .env.template .env
# Edit .env with: IDEOGRAM_API_KEY, PRINTIFY_API_KEY, PRINTIFY_SHOP_ID, ANTHROPIC_API_KEY,
#                 ETSY_API_KEY, ETSY_SHARED_SECRET, SHOP_NAME

# 3. Sanity check
python -m src.cli setup

# 3.5 One-time Etsy OAuth authorization — NOT needed yet. SEO Agent's
#     competition-proxy data works today with just ETSY_API_KEY + ETSY_SHARED_SECRET
#     (composite x-api-key header, no OAuth). Run this later, once Sales Analyst
#     (Agent 6) needs private shop/order data. Opens a browser + a local callback
#     server on localhost:8000; stores tokens in state/etsy_tokens.json.
# python -m src.cli etsy-auth

# 4. Bootstrap keyword bank (first weekly SEO run, ~15 min)
python -m src.cli seo weekly

# 5. Dry-run pipeline (no publish, real Ideogram calls, ~$1)
python -m src.cli daily --dry-run --lane pickleball

# 6. First live publish (single listing to inspect)
python -m src.cli daily --lane pickleball

# 7. Enable full cadence (once step 6 looks clean on Etsy)
# Add launchd/cron entries — see "Scheduling" below
```

---

## Runbook

### Daily cadence (weeks 1-2)

- **3 listings/day**, rotating across lanes
- **One lane max per day** (rotation cursor in `state/cadence_state.json`)
- **Manual invocation** during week 1 to babysit output quality
- **Automated invocation** starting week 3 via launchd

**Daily commands:**
```bash
python -m src.cli status               # check today's progress + health
python -m src.cli daily                # publish 3 (respects cadence guardrails)
python -m src.cli daily --lane golf    # force a specific lane
```

### Weekly cadence

**Every Sunday evening:**
```bash
python -m src.cli weekly
# Runs: Sales Analyst → SEO Agent (bank refresh) → Market Research
# Produces: kill list, updated keyword_bank.yaml, trend briefs
# Snapshot saved to logs/seo_snapshots/{yyyy-ww}.yaml
```

### Fallback protocols (from BLUEPRINT §7)

| Trigger | Response |
|---|---|
| Etsy sends any warning or removes a listing | Immediately: `python -m src.cli status`, set `fallback_mode: true` in cadence_state.json, cap at 1/day, audit last 5 published |
| 1-star review citing "AI generated / low quality" | Pause new listings 48h, re-tune QC prompts |
| QC pass rate drops below 40% | Pause pipeline, re-tune Design Concept prompts |
| Any pipeline crash | Check `logs/errors/`, fix, resume (never restart from scratch) |

---

## Scheduling (production)

Once week 1-2 manual runs prove clean, schedule with launchd on macOS:

```bash
# ~/Library/LaunchAgents/com.mugshop.daily.plist
# Runs daily at 09:00 local
```

(A stub `scripts/install_launchd.sh` should be generated during implementation.)

**Never use screen sleep or lid-close to prevent runs** — use `caffeinate` or `pmset` if the Mac is dedicated to this. If the Mac isn't dedicated, run manually.

---

## File Map

```
Etsy Mug Shop/
├── README.md              ← You are here
├── BLUEPRINT.md           ← Design decisions (WHAT)
├── IMPLEMENTATION.md      ← Technical spec (HOW)
├── pyproject.toml         ← Dependencies
├── .env.template          ← Secrets contract
├── config/                ← YAML configs (brand, lanes, models, keywords, names)
├── src/                   ← All Python code (see IMPLEMENTATION §3)
├── output/                ← Candidates, approved, published, rejected
├── logs/                  ← Run logs, SEO snapshots, errors
├── prompts/               ← Seed prompts + Design Concept Agent output history
└── tests/                 ← pytest
```

---

## Cost Budget

| Item | Monthly |
|---|---|
| Ideogram (4 candidates × 3 designs × 30 days × $0.08) | ~$30 |
| Claude API (agent calls, tokens) | ~$15-25 |
| Printify (per-order fulfillment cost, buyer pays shipping) | pass-through |
| Etsy listing fees ($0.20 × 90 new listings/month) | ~$18 |
| SEO tooling | **$0** (DIY scraper) |
| **Total operating** | **~$65-75/month** |

Break-even: ~7-10 mug sales/month at recommended pricing.

---

## Where to Look When Something Breaks

| Symptom | Look here |
|---|---|
| QC failing everything | `output/rejected/` — read the rationales; probably prompt drift |
| Ideogram all 4 candidates failing | Check `logs/errors/` for API errors; verify prompt didn't exceed length limits |
| Etsy scraper returning empty | Etsy changed HTML — inspect `logs/etsy_cache/` and fix selectors in `src/clients/etsy_scraper.py` |
| Printify publish failing | Verify shop is still connected in Printify dashboard; check API token hasn't expired |
| Same lane published twice in one day | Bug in `src/pipeline/rotation.py` — check cadence_state.json cursor logic |
| Weekly SEO run took hours | Rate limit hit — reduce weekly_query_cap in config or add more delay |

---

## Contact / Ownership

- **Shop owner / decisions:** Evan (eoconno9@vols.utk.edu)
- **Design + engineering:** Claude Code, on Evan's Mac
- **All state is local** — nothing depends on external servers other than the APIs listed
