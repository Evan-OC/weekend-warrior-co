# Session Handoff — 2026-07-19

**Purpose:** This doc captures the current in-progress state so a fresh Claude Desktop conversation (or fresh Claude Code session) can pick up exactly where the last session left off. Read this alongside `BLUEPRINT.md`, `IMPLEMENTATION.md`, and the auto-loaded memory files.

---

## READ THIS FIRST: how to safely test-run the pipeline

**`ProductSpec.is_draft` in `src/models/printify.py` is NOT a safety mechanism against publishing to Etsy.** Previous sessions (including this one, initially) believed setting it to `True` made a pipeline run safe to test — it does not. `src/pipeline/orchestrator.py`'s `_publish_to_printify()` used to hardcode `is_draft=True` while *unconditionally* calling `publish_product()` a few lines later regardless of that flag. This caused a real incident today: a "draft" verification run produced an **active, purchasable Etsy listing** that had to be manually deleted. This has been fixed in code (see "What changed today" below), but the mental model matters for anyone running commands by hand:

- **`python -m src.cli daily --lane pickleball --dry-run`** — skips Printify entirely. Generates + QCs a design, writes local files, never touches Printify or Etsy. Use this for pure design/QC iteration.
- **`python -m src.cli daily --lane pickleball --printify-draft`** — creates a real Printify product (so you can review design fit and mockups in the Printify dashboard) but **never calls Printify's publish endpoint**, so nothing syncs to Etsy. Safe to re-run same-lane same-day repeatedly (does not count against the daily lane-rotation limit). **This is the correct command for what previous sessions meant by "safe draft testing."**
- **`python -m src.cli daily --lane pickleball`** (no flags) — publishes live to Etsy. Only run this when you actually intend to publish.

---

## Where the project is right now

**Codebase status: 354 tests passing, ruff clean.** (One pre-existing unrelated `etsy_client.py` mypy error, long-standing, not blocking.)

**Shop status: LIVE on Etsy.** Shop name "Weekend Warrior Co.", connected to Printify.

**Design fit: confirmed working.** The badge composites correctly onto the mug's print area — verified visually by Evan. Not an open issue anymore.

**Mockup count: SOLVED — fully built, tested, and wired in, zero third-party dependency.** Root cause was never a code bug: Printify's blueprint 68 ("Mug 11oz") has exactly one variant/provider and its API auto-generates exactly one mockup image per product, with no workaround (verified live 2026-07-14). The fix isn't a Printify/SudoMock API at all — Evan bought a real 21-mockup PSD bundle and the pipeline now composites mockups locally (`src/pipeline/mockup_compositor.py`) and uploads them straight to the Etsy listing. See "Mockup pipeline (2026-07-19: complete)" below.

---

## What changed today (2026-07-14)

1. **Fixed `wait_for_mockups()` timing** (`src/clients/printify.py`) — turned out to be moot (see above), but the fix itself (wait longer, require a real count instead of returning at the first result) is still correct in principle and left in place.
2. **Fixed a real QC-rejection driver** (`src/agents/design_concept.py`) — `TEXT_RULES` tells Claude never to describe a blank/reserved personalization zone in `visual_description`/`ideogram_prompt_string`, but live output showed Claude ignoring that instruction in **~78% of rejected candidates**. Added `_strip_reserved_zone_sentences()`, a programmatic backstop (same pattern as `_contains_banned_year_reference()`) that strips any sentence describing a reserved zone before it reaches Ideogram/QC Judge.
3. **Fixed a cosmetic-but-noisy warning** (`src/pipeline/contrast_check.py`) — the `RuntimeWarning: divide by zero/overflow/invalid value in matmul` seen on every run is a benign NumPy 2.0.2 + Apple Accelerate BLAS quirk on macOS/arm64 (verified: computed values were always correct despite the warning). Swapped `@` for elementwise multiply+sum to avoid the BLAS code path that triggers it.
4. **Fixed the live-publish safety bug** (`src/pipeline/orchestrator.py`, `src/cli.py`) — see "READ THIS FIRST" above. Added a genuine `printify_draft` parameter threaded through `run_daily()` → `_process_lane()` → `_run_lane_pipeline()` → `_publish_to_printify()`, exposed as `--printify-draft` on the CLI. New `LaneOutcome.status` value `"printify_draft"` distinguishes this from `"published"` in output. Regression tests added in `tests/test_orchestrator.py`.
5. **Live-listing incident, resolved**: a `--dry-run`-less, `is_draft=True`-only test run this session produced Etsy listing `4537996790` ("dink responsibly mug | Five-Point Crest"), confirmed `state: active` via Etsy's own API. Evan deleted it manually via the Etsy dashboard (confirmed 404 afterward). Note: Printify's own `visible: false` update and its dedicated `/unpublish.json` endpoint were both tried first and **neither actually changed Etsy's listing state** even after ~60s — if this happens again, don't trust those API calls to have worked; verify against Etsy's API directly (`GET /v3/application/listings/{id}`, check `state`), and if still active, deactivate/delete directly on Etsy.

---

## What changed 2026-07-19

1. **OneDrive sync-conflict recovery**: a separate incident (OneDrive's own app lost track of its synced folder, unrelated to this codebase) caused a bunch of files' canonical paths to revert to stale July 2-3 content while the correct, current content got saved under conflict-renamed filenames (`-Evan's MacBook Air.ext`). All reconciled — see the auto-loaded memory's `feedback_onedrive_scope_boundary` for the standing rule this produced (Claude Code is now scoped to only touch files under `.../OneDrive-UniversityofTennessee/Claude/`, never other OneDrive folders).
2. **SudoMock investigated, built, then ripped out the same day.** Its public template library turned out to be non-functional (`has_psd: false`, `download_count: 0` on all 18 mug listings, verified live) — no real file behind any of the "browsable" templates. `src/clients/sudomock.py`/`src/models/sudomock.py`/`tests/test_sudomock_client.py`/`config/mockup_templates.yaml` (the old UUID-placeholder version) are all **deleted**. Its intended role (Etsy write access, listing-ID resolution) is filled by other pieces that survived the rip-out — see below.
3. **Two real Etsy OAuth bugs found and fixed** while live-authorizing `listings_w` (verified against Etsy's own docs after live failures, not guessed):
   - `client_id` on OAuth requests (`run_oauth_authorization_flow()`'s authorize URL + token exchange, and `_get_access_token()`'s refresh) was using `_composite_client_id()` (`"key:secret"`) — Etsy rejected this as "application not recognized." Fixed to use the bare `api_key` keystring; the composite form is correctly still used for the `x-api-key` header on regular API calls.
   - The redirect URL wasn't registered in Etsy's app settings — a one-time account fix at [etsy.com/developers/your-apps](https://www.etsy.com/developers/your-apps) (Callback URLs field), not a code fix.
   - `listings_w` is **live-authorized** — real token in `state/etsy_tokens.json`, refreshable.
4. **Mockup pipeline: built from scratch, fully local, zero third-party dependency — complete, not just wired.** See "Mockup pipeline (complete)" below for the full breakdown.

---

## Mockup pipeline (2026-07-19: complete)

Printify Premium's AI Mockups feature was investigated and rejected first (manual, dashboard-driven, prompt-per-image, 10/day, no API — would reintroduce a human-in-the-loop step Evan explicitly rejected). SudoMock was investigated, built, and then ripped out the same day (see above — its template library had no real files). The shipped solution: Evan bought a real 21-mockup PSD bundle (Etsy digital download, ~$5.50) and the pipeline composites mockups **locally** with Pillow — no API, no per-render cost, no watermark, no third-party account dependency at all.

**How it works, end to end:**
1. A one-time extraction (`scripts/extract_mockup_templates.py`, requires `pip install psd-tools` — not a runtime dependency) parsed all 21 purchased PSDs via `psd-tools`, pulling each one's flattened background photo (`assets/mockup_templates/*.png`) and its "Change Design" smart-object's placement quad + Photoshop warp data into `assets/mockup_templates/templates.json`.
2. `src/pipeline/mockup_compositor.py`'s `composite_mockup()` takes the real `print_ready_2700x1120.png` file (the exact pixels Printify prints — not a re-derived approximation), crops it to its actual non-transparent content, scales it by the **exact same badge-height : print-area-height ratio the real product has** (not "fill the mockup's placement box" — an earlier draft that did this rendered visibly larger than reality), applies a calibrated cylindrical-warp approximation (`_cylinder_warp_x()`), and MULTIPLY-blends it onto the template's background photo (matching every template PSD's own blend mode, so the mug's original highlights/shading show through — reads as printed ink, not a flat sticker). Visually validated against the bundle's own "hoo-ho-ho" reference render before shipping.
3. **Warp caveat, by design, not an oversight:** of the original 21 templates, only 3 use Photoshop's `warpCylinder` preset (replicated exactly); 2 use no warp; the other 16 use a fully custom bezier mesh (`warpCustom`). Implementing Photoshop's proprietary mesh-warp math exactly was judged too large/uncertain a lift — instead each `warpCustom` template's actual mesh deviation was measured and converted into a calibrated `theta_max` for the same cylindrical approximation. Visually reasonable (the measured deviations were consistently mild), not pixel-exact. **2026-07-21: `mug_02`, `mug_04`, `mug_14`, `mug_34`, `mug_37`, and `mug_38` were all permanently removed** — each depicts a different mug than the shop's actual 11oz ceramic product, found across two different live listings' actual uploaded photos. Active pool is now **14 templates**. See "What changed 2026-07-21" below.
4. `src/pipeline/orchestrator.py`'s `_upload_mockups_to_etsy()` (runs at the end of `_publish_to_printify()`, **only for a real publish, never `--printify-draft`**): resolves the Etsy `listing_id` (via Printify's `external.id`, `PrintifyClient.wait_for_etsy_sync()` — mirrors `wait_for_mockups()`'s async-polling pattern since Printify's Etsy sync isn't immediate) → resolves `shop_id` (via `EtsyClient.get_listing()`) → picks 5 of the ~21 templates via a rotating cursor (`src/pipeline/rotation.py`'s `select_mockup_templates()`/`advance_mockup_template_cursor()`, `CadenceState.mockup_template_cursor` — same pattern as the lane/archetype cursors, so different listings get different photo variety over time instead of the same 5 always) → composites them locally → uploads each to the Etsy listing (`EtsyClient.upload_listing_image()`, binary multipart — Etsy's endpoint takes bytes, not a URL). Every step degrades gracefully (returns `[]`/skips one bad template) rather than failing the publish.
5. `build_default_orchestrator()` auto-wires all of this: `mockup_templates` loaded from `assets/mockup_templates/templates.json` (empty list, not an error, if missing).

**Key files:**
- `assets/mockup_templates/*.png` + `templates.json` — the extracted template library (14 active templates as of 2026-07-21; `mug_02`, `mug_04`, `mug_14`, `mug_34`, `mug_37`, `mug_38` permanently excluded, see "What changed 2026-07-21")
- `scripts/extract_mockup_templates.py` — re-run only if adding more templates from a new PSD bundle
- `src/models/mockup.py` — `MockupTemplate` model + `load_mockup_templates()`
- `src/pipeline/mockup_compositor.py` — the actual compositing (`composite_mockup()`/`composite_mockups()`)
- `src/pipeline/rotation.py` — `select_mockup_templates()`/`advance_mockup_template_cursor()`
- `src/clients/etsy_client.py` — `get_listing()`, `upload_listing_image()`
- `src/clients/printify.py` — `wait_for_etsy_sync()`

**Test coverage:** `tests/test_mockup_model.py`, `tests/test_mockup_compositor.py`, `tests/test_etsy_client.py`, plus rotation tests in `tests/test_rotation.py` and orchestration tests in `tests/test_orchestrator.py` (full chain, partial-failure degradation, rotation-advances-between-publishes, printify_draft exclusion). 340 tests total, all passing.

**Live end-to-end test: DONE, 2026-07-20/21, verified.** Ran `python -m src.cli daily --lane pickleball` for real (no flags). Result: pickleball listing **4541195648** ("dink responsibly mug | Add Your Name | custom pickleball | Retirement Gift Idea", Printify product `6a5ed06f01e93623080aa328`) went live. Verified directly against Etsy's own API (not just internal success status, per the incident lesson above):
- `GET /v3/application/listings/4541195648` → `state: active`, real title/price/url.
- `GET /v3/application/listings/4541195648/images` → **6 images**, confirming all 5 locally-composited mockups uploaded successfully alongside Printify's 1 default mockup.
- Spot-checked one composited mockup (`output/mockups/6a5ed06f01e93623080aa328/mug_02.png`) visually — badge sizing, cylindrical warp, and multiply-blend all look correct on a real lifestyle photo background.

The full chain (real publish → Etsy sync → local composite → Etsy image upload) works end to end in production. This gap is closed.

---

## What changed 2026-07-21

1. **New rule: "fixed"-track listings must never use customization language.** Evan caught that the first live listing (published 2026-07-20/21, see above) said "Add Your Name" and "custom pickleball" in its title even though its personalization track is "fixed" — a preset dropdown of 6 relational names (Dad/Mom/Grandpa/...), not free-text customization. Fixed in `src/agents/listing_writer.py`:
   - New `NO_CUSTOMIZATION_LANGUAGE_TRACKS = {"fixed", "none"}` (previously only "none" got this treatment). Title/tags/description now filter out "custom"/"personalize"/"add your name"-type language for `fixed` too — including when it comes from the SEO keyword bank itself (e.g. a `secondary` keyword literally being `"custom pickleball mug"`, which is exactly what happened live), not just from Claude's creative fields.
   - New rule, all tracks (at the time): titles must use **at least 120 of Etsy's 140-char limit** (`_pad_title()`). **Superseded later the same day — see item 5 below; `_pad_title()` no longer exists.**
   - See `feedback_fixed_track_no_custom_language` in the auto-loaded memory for the customization-language rule (still current). 5 new tests added in `tests/test_agent_listing_writer.py` at the time.
2. **Live listing 4541195648 corrected in place** to the new rule's output (title/description/tags all regenerated via the fixed `ListingWriterAgent` and pushed live). While probing Etsy's update-listing endpoint shape, a one-off script briefly (~seconds) set the live title to a literal `"probe"` test string before being caught and corrected — no listing downtime beyond that, but flagging it in the incident-log spirit of this doc's "READ THIS FIRST" section. **Etsy API quirk learned in the process, not previously documented anywhere in this codebase:** updating a listing's title/description/tags is `PATCH` (not `PUT`) to the **shop-scoped** path `PATCH /v3/application/shops/{shop_id}/listings/{listing_id}` — the unscoped `GET /v3/application/listings/{listing_id}` that `EtsyClient.get_listing()` already uses only works for `GET`; both `PUT` and a shop-scoped `GET` 404. No `update_listing()` method was added to `src/clients/etsy_client.py` (this was a one-off manual fix, not built as a reusable pipeline feature) — if this needs to happen again, replicate the pattern from this session rather than guessing the HTTP method again.
3. **Mockup template `mug_02` permanently removed from the rotation pool.** Evan inspected the live listing's own thumbnail (Etsy image rank 1, confirmed by downloading and viewing it) and identified it depicts a different mug than the shop's actual 11oz ceramic product. Removed its entry from `assets/mockup_templates/templates.json` and deleted `assets/mockup_templates/mug_02.png`. Active pool is now **20 templates** (was 21) — `select_mockup_templates()`'s cursor is a plain `% len(mockup_templates)`, so this needed no migration of `cadence_state.json`'s `mockup_template_cursor`. See `src/pipeline/mockup_compositor.py`'s module docstring for the updated warp-style breakdown (2 `warpCylinder`, 2 no-warp, 16 `warpCustom`). **Do not re-add `mug_02` to the template library even if re-running the extraction script from a fresh copy of the PSD bundle** — it's excluded by design, not by accident.
4. **`mug_02`'s image also removed from the already-live listing 4541195648.** Excluding it from the template library (above) only stops *future* listings from getting it — the live listing already had it uploaded as image rank 1 (the thumbnail). Deleted via `DELETE /v3/application/shops/{shop_id}/listings/{listing_id}/images/{listing_image_id}` (204, verified via a follow-up `GET .../images` — 5 images remain, none are `mug_02`). Etsy auto-promoted the next image (`mug_04`) to rank 1/thumbnail; downloaded and visually confirmed it's a correct product photo. No `update_listing()`-style helper exists for this either — same one-off manual pattern as the title/description fix above.
5. **Title format changed again, same day: short 2-segment Etsy-recommendation style, no more length-padding.** Evan showed Etsy's own "Review new listing titles" dashboard feature rewriting the shop's title from `dink responsibly mug | Kitchen Rules Emblem | funny pickleball | Retirement Gift Idea | mom | coach | tournament | Lover` (the item-1 formula, padded to 120+ chars) into `Dink Responsibly Pickleball Mug | Kitchen Rules Emblem, Vintage Badge Design` — and asked for every lane's titles to match that shape going forward. This **replaces** item 1's 120-char-minimum rule (Evan explicitly chose to trust Etsy's own recommendation engine over a fixed character-count target).
   - New `src/agents/listing_writer.py::_build_title()` formula: `[Primary Keyword, lane name folded in if missing] Mug | [Concept Name], [Vintage/Retro] Badge Design`, Title Case throughout (`_title_case()`, `_ensure_lane_word()`). No secondary-keyword segment, no occasion-phrase segment, no padding tail.
   - Removed entirely (now unused): `_pad_title()`, `_title_padding_candidates()`, `_TITLE_FILLER_PHRASES`, `_dedupe_words_across_segments()`, `_first_safe_keyword()`, and the `personalization_angle`/`occasion_buyer_phrase` fields on `_RawListingContent`/`_SimpleListingContent` (both were title-only fields with no other use once the formula dropped them).
   - The customization-language rule (item 1) still applies to the new formula: `_safe_or_fallback()` on the primary keyword, and a check on `concept_name`, both still guard against "custom"/"personalized" leaking in from either source.
   - Verified against the actual live listing's real data: regenerating title from `output/published/6a5ed06f01e93623080aa328.json`'s design_brief/keyword_allocation produces `Dink Responsibly Pickleball Mug | Kitchen Rules Emblem, Vintage Badge Design` — an **exact match** to Etsy's own suggestion. Pushed live to listing 4541195648 via the same `PATCH` pattern as item 2.
   - See `feedback_title_format_etsy_recommendation_style` in the auto-loaded memory. Tests rewritten in `tests/test_agent_listing_writer.py` (the old 120-char test removed, new format-matching tests added); 347 passing, ruff clean.
6. **Daily automation ENABLED for the first time.** Previously every `daily` run (draft or live) was triggered by hand each session — IMPLEMENTATION.md §12 step 7 ("Enable full cadence") had never actually been done. A macOS `launchd` LaunchAgent now runs the real, live `daily` command automatically.
   - `~/Library/LaunchAgents/com.weekendwarrior.mugshop.daily.plist` — the LaunchAgent definition (lives outside this repo, in the user's home LaunchAgents dir, so it isn't visible in `git status`/a fresh checkout).
   - `scripts/run_daily_scheduled.sh` — the wrapper it invokes: activates the venv, runs `daily`, logs full output to `logs/scheduled_runs/<timestamp>.log`, and fires a macOS notification banner (`osascript display notification`, `Basso` sound) **only on a real failure** — `daily`'s own exit code is 0 even when a lane is QC-rejected (that's expected/normal, ~30-50% per HANDOFF's "Outstanding known issues"); it's only nonzero when a lane hits `"skipped_error"` (`src/cli.py`'s `if skipped: raise typer.Exit(code=1)`).
   - **To check it's registered:** `launchctl list | grep weekendwarrior` (shows `-` for PID when idle; a real PID while running). Full trigger detail: `launchctl print gui/$(id -u)/com.weekendwarrior.mugshop.daily`.
   - **To pause/undo:** `launchctl unload ~/Library/LaunchAgents/com.weekendwarrior.mugshop.daily.plist` (stops future runs; rerun the matching `launchctl load` to resume). Deleting the `.plist` file removes it permanently.
   - **This is now genuinely unattended, live, real-money automation** — no dry-run/printify-draft safety net, by design (that's the whole point of "enable full cadence"). If anything about the pipeline changes in a way that risks a bad publish (a new agent, a changed prompt, an untested code path), consider unloading the LaunchAgent first and testing with `--printify-draft` before re-enabling, rather than letting the next scheduled run find out.
7. **Spread to 3 separate runs/day (9:00 AM / 1:00 PM / 5:00 PM), 1 listing each — same day as item 6.** Evan asked for the 3 daily publishes to be spread across the day rather than all fired back-to-back from one 9am invocation.
   - New `--max-lanes` CLI flag (`src/cli.py`) threaded through to a new `max_lanes: Optional[int]` param on `OrchestratorEngine.run_daily()` (`src/pipeline/orchestrator.py`) — caps how many lanes *one invocation* processes; the actual daily budget (`DEFAULT_DAILY_LIMIT = 3` in `src/pipeline/rotation.py`) is unchanged, just no longer all consumed in a single call. `scripts/run_daily_scheduled.sh` now calls `daily --max-lanes 1`.
   - Confirmed safe by design, not just by testing: `state/cadence_state.json`'s `lane_rotation_cursor`/`published_today`/`lanes_published_today` already persist to disk between invocations (`rotation.advance_cursor()`/`record_publish()`), so 3 separate `--max-lanes 1` calls across the day correctly rotate through 3 different lanes with no risk of a repeat or of exceeding the daily cap — verified with 3 new tests in `tests/test_orchestrator.py` (`test_max_lanes_caps_a_single_invocation`, `test_max_lanes_one_across_three_separate_calls_publishes_three_different_lanes`, `test_max_lanes_never_exceeds_the_remaining_daily_budget`) plus a CLI test in `tests/test_cli.py`. 351 tests passing, ruff clean.
   - `StartCalendarInterval` in the plist is now an **array** of 3 `{Hour, Minute}` dicts (9/0, 13/0, 17/0) rather than a single dict — verified live via `launchctl print gui/$(id -u)/com.weekendwarrior.mugshop.daily` showing all 3 calendar-interval event triggers registered.
8. **First real day of unattended automation surfaced two genuine bugs, both fixed same day.** The 1:00 PM run (first live firing of the new schedule) silently produced nothing; investigating why led to a second, more serious bug.
   - **Bug A — macOS blocked the scheduled script from running at all.** `launchd`'s spawned `/bin/bash` process has no Full Disk Access, and this project lives under `~/Library/CloudStorage/OneDrive-.../` — a location macOS's TCC privacy protection treats like Desktop/Documents. Exit code 126, `Operation not permitted`, before the script's first line even ran. **Not a code bug** — fixed by Evan manually granting Full Disk Access to `/bin/bash` in System Settings → Privacy & Security (a system-permission change, which is outside what Claude Code can do on its own). **Side effect worth knowing:** because the script itself never started, the "notify on failure" `osascript` call (which lives inside `scripts/run_daily_scheduled.sh`) never fired either — a genuine failure can be silent if it happens before the script executes at all. No workaround built for this; it's expected to stop recurring now that the permission is granted.
   - **Bug B — a real, serious pipeline bug, found while manually verifying Bug A's fix.** `src/pipeline/orchestrator.py`'s `_publish_to_printify()` called `printify_client.publish_product()` explicitly — but `PrintifyClient.create_product()` **already** calls `publish_product()` internally whenever `is_draft=False` (see its own body). This made every real (non-draft) publish call `publish_product()` **twice**. Printify tolerated the redundant call most of the time, but on the verification run it failed the second call with `{'reason': 'Product is disabled for editing', 'code': 8252}` — Printify locks a product once it's been published. The orchestrator treated that failure as the *entire lane* failing (`skipped_error`), when in fact the *first* (internal) publish had already succeeded: **the "boating" listing was genuinely live on Etsy the whole time** (listing `4541560642`, confirmed via Etsy's own API, `state: active`), just misreported as failed. Consequences of the false report: the local-mockup-upload step never ran (only 1 Printify default photo, no local composites), `output/published/` had no record (sitting in `output/publish_queue/` instead, implying "not yet published" when it was), and `state/cadence_state.json`'s `published_today`/`lanes_published_today` didn't count it — the shop had 2 real live listings that day while the pipeline's own bookkeeping thought there was 1.
     - **Fix:** removed the redundant explicit `publish_product()` call from `_publish_to_printify()` entirely — `create_product()` is now the *only* thing that ever calls it, anywhere in this codebase. Added a real verification step in its place: `wait_for_etsy_sync()` (already existed, previously only used for the best-effort mockup-upload path) is now polled right after `create_product()`, and if it never returns a synced `external.id`, `_publish_to_printify()` raises `PrintifyError` — so "no exception" is never trusted alone as proof of a real publish, same lesson as the 2026-07-14 `is_draft` incident.
     - **Remediation of the actual live listing:** composited and uploaded the 5 missing local mockups to listing `4541560642` via `orch._upload_mockups_to_etsy()` (verified: Etsy now shows 6 images, matching every other live listing), wrote a proper `output/published/6a5fabe45a050445f905616f.json` record (keyword_allocation had to be reconstructed from the queued listing's title/tags — the original `KeywordAllocation` wasn't persisted anywhere reachable, only the derived `listing_content` was — this record's `rationale` field says so explicitly), deleted the stale `output/publish_queue/` entry, and corrected `state/cadence_state.json` (`published_today: 1→2`, added `"boating"` to `lanes_published_today`) to reflect the two listings that were actually live that day.
     - **Tests:** 4 new/updated tests in `tests/test_orchestrator.py` — `test_real_publish_never_calls_publish_product_directly`, `test_real_publish_fails_lane_if_etsy_sync_never_completes` (the key regression test: `wait_for_etsy_sync` returning `None` must produce `skipped_error`, not a silent false success), plus the shared `_make_printify_client()` fixture's default `wait_for_etsy_sync` return value changed from `None` to a real dict (it's now a hard gate on every real publish, not just an optional mockup-upload nicety, so most tests need it to succeed by default). 353 passing, ruff clean.
     - **If you're adding any new code that calls Printify's product APIs:** never call `publish_product()` explicitly after `create_product()` — see the updated module docstring in `src/clients/printify.py` for the full "why," and don't relitigate this; it's a settled, tested fix, not an area needing a fresh judgment call.
9. **Five more wrong-mug mockup templates found and removed: `mug_04`, `mug_14`, `mug_34`, `mug_37`, `mug_38`.** Same day as the incident above, in two rounds. Round 1: while reviewing the now-remediated "boating" listing (item 8), Evan spotted that its #1 and #2 photos (`mug_34`, `mug_38`) showed a mug that isn't the shop's actual 11oz ceramic product, same class of problem as `mug_02` (see item 3). Round 2: Evan then asked for `mug_04`, `mug_14`, `mug_37`, and `mug_48` removed too — `mug_37` was still live on the boating listing, `mug_04`/`mug_14` were live on the *other* listing (`4541195648`, the original pickleball one — `mug_04` had actually become that listing's new thumbnail after `mug_02` was removed in an earlier session), and `mug_48` wasn't live anywhere yet but was excluded from the template pool proactively.
   - Removed every affected image directly from both live listings (`DELETE /v3/application/shops/{shop_id}/listings/{listing_id}/images/{listing_image_id}`, 204 for each — verified via follow-up `GET .../images`: listing `4541195648` now has 3 images (`mug_07`, `mug_09`, Printify default), listing `4541560642` now has 3 images (`mug_26`, `mug_28`, Printify default)).
   - Removed all six entries (`mug_02`, `mug_04`, `mug_14`, `mug_34`, `mug_37`, `mug_38`) from `assets/mockup_templates/templates.json` and deleted their PNGs. **Active pool is now 14 templates** (was 21 originally): 1 `warpCylinder`, 2 no-warp, 11 `warpCustom`. `select_mockup_templates()`'s cursor is a plain `% len(mockup_templates)` — no state migration needed at any point in this process.
   - Updated both `output/published/*.json` records' `mockup_image_urls` to drop the removed entries, keeping the local audit trail accurate.
   - 353 tests still passing, ruff clean (none of the synthetic test fixtures reference the real template file).
   - **Claude proactively visually reviewed all 18 templates that remained after round 1** (before round 2's request) — all looked like plausible standard ceramic mugs, no obvious outliers spotted. Evan's round-2 list included several that had passed that visual check (`mug_04`, `mug_14`, `mug_37`), confirming the check has real limits: subtle mug-shape/capacity differences aren't reliably catchable from a photo alone without the real product for comparison. Treat any future visual self-check of these templates as a weak signal, not a guarantee.
   - **Do not re-add `mug_02`, `mug_04`, `mug_14`, `mug_34`, `mug_37`, or `mug_38` to the template library, ever — even from a fresh re-extraction of the PSD bundle.** All six are excluded by design. Given 6 of the original 21 templates (nearly a third) have now turned out to depict the wrong mug, **treat the remaining 14 with real suspicion too** — if another wrong-mug template surfaces on a future listing, that's an expected continuation of this pattern, not a new anomaly.
10. **Third real live-listing bug found and fixed, same day: personalization silently never landed, listing mispriced at $26 with no working dropdown.** Evan asked why the "boating" listing was $26 with no visible dropdown options. Etsy's own listing data confirmed it: `has_variations: false`, `is_personalizable: false` — neither the boat_type dropdown nor the buyer-name field was actually configured, despite the pipeline treating it as a full `"dropdown_overlay"` publish and pricing it at the $26 premium tier.
    - **Root cause:** `_publish_to_printify()` passed `is_draft=printify_draft` to `create_product()`, so for a real (non-draft) publish, `create_product()` auto-published *internally, immediately on creation* (see its own body: `if not is_draft: publish_product()`) — **before** `configure_personalization()` ever ran a few lines later. `configure_personalization()`'s PUT (already flagged in `src/clients/printify.py`'s `_personalization_payload()` docstring as an **unverified guess** at Printify's schema, never validated against a real round-trip) landed on a product that had already published and synced to Etsy — exactly the "PUT can silently no-op against Etsy's synced state" failure mode this doc's "Outstanding known issues" already warned about for a different endpoint. Nothing ever checked afterward whether it actually worked.
    - **Fix:** `product_spec.is_draft` is now **always `True`** at `create_product()` time, regardless of `printify_draft` — `create_product()` can no longer auto-publish internally, full stop. `configure_personalization()` now runs while the product is still a draft, genuinely before anything syncs to Etsy. The orchestrator then calls `publish_product()` itself **exactly once**, explicitly, only after personalization is configured (this also subsumes item 6's earlier fix — there is now exactly one call site for `publish_product()` in the whole codebase, full stop). A new `_verify_personalization_landed()` step checks the real synced Etsy listing (`has_variations`/`is_personalizable`) after publish and **raises `PrintifyError`** (→ `skipped_error`, written to the publish queue) if personalization was supposed to be there but isn't — never again silently treats an unconfirmed `configure_personalization()` call as success.
    - **Remediation of the live listing:** regenerated title/description/tags via the (already-fixed) `ListingWriterAgent` with `personalization_track="none"` (the listing's actual real-world capability), correcting the description's false "Add your own boat name via the dropdown personalization option" claim and swapping out personalization-implying tags. **Price corrected $26 → $22** — this required a second Etsy API discovery: the top-level `PATCH .../listings/{id}` `price` field is a **read-only rollup**, silently ignored on write (returned 200 but didn't change anything); the real price lives in Etsy's inventory/SKU system and must be set via `PUT /v3/application/listings/{listing_id}/inventory` (which itself required a `readiness_state_id` per offering, taken from a prior `GET .../inventory` — 400 "All offerings need readiness state" without it). Updated `output/published/6a5fabe45a050445f905616f.json`'s `personalization_track` to `"none"` to match.
    - **Tests:** `_make_etsy_client()`'s default `get_listing()` now includes `has_variations: True, is_personalizable: True` (this is now a hard gate on every real publish with personalization, not an optional nicety, so most tests need it to succeed by default). New test `test_real_publish_fails_lane_if_dropdown_personalization_never_landed` is the key regression test. `test_real_publish_never_calls_publish_product_directly` renamed to `test_real_publish_calls_publish_product_exactly_once_after_create_product` and rewritten — its old assertion (`publish_product` never called by the orchestrator) was **superseded**, not just extended: the orchestrator now correctly calls it, once, by design. 354 tests passing, ruff clean.
    - **If you're touching `_publish_to_printify()` again:** the ordering is load-bearing now — `create_product()` (always draft) → `configure_personalization()` → `wait_for_mockups()` → (`publish_product()` → `wait_for_etsy_sync()` → `_verify_personalization_landed()` → mockup upload), only for a real, non-draft publish. Don't reorder this without re-reading this item first.

---

## What changed 2026-07-22

1. **The 9am scheduled run sat frozen for ~6 hours because the Mac went to sleep mid-run — nothing published that morning, and the 1pm slot never fired at all.** Evan asked why nothing had published; investigation via `pmset -g log` showed the Mac woke from Deep Idle sleep at 14:59:50, and the stuck run's log picked back up seconds later. The `launchd` trigger genuinely fired correctly at 9:00:17 AM (the wrapper script's log filename embeds that start time) — the Mac just fell back asleep moments after the Python process started, freezing it until the lid was reopened hours later. `launchd` won't start a second instance of the same job while the first is still "running" (a frozen/asleep process counts), which is why the 1pm trigger was silently skipped too.
   - **Not a pipeline bug** — this is a laptop-sleep/power-management gap in the automation setup, not a code defect.
   - **Fix:** `scripts/run_daily_scheduled.sh` now wraps the actual `daily` invocation in `caffeinate -i`, holding a "prevent idle sleep" assertion for exactly the lifetime of that process. This prevents a run that has already started from being suspended partway through. **It does NOT guarantee the Mac is awake at 9am/1pm/5pm in the first place** — if the Mac is already asleep when a scheduled trigger time arrives, `caffeinate` can't help with that; keeping the Mac plugged in / not letting it sleep during business hours (via System Settings → Battery/Energy, or just not closing the lid) is the remaining piece, outside what this script can control.
   - No `launchctl` reload was needed — the LaunchAgent's `ProgramArguments` just points at the script's path, which is re-read fresh on every invocation, so the fix applies starting with the next scheduled run.
2. **Cloud-routine migration planned for 2026-07-23** (moving off the local `launchd` automation, which requires the Mac to be on/awake — see item 1) — Evan wants the new routine to publish all 3 daily listings together at **9:00 PM EST** in one run, instead of the current 3x/day spread. That's actually simpler: it means reverting to a bare `daily` call (no `--max-lanes 1`) once the migration happens, since a single invocation already publishes up to `DEFAULT_DAILY_LIMIT = 3`.
   - **State persistence set up same day, ahead of the actual migration:** this project is now a real git repo for the first time (`git init`, initial commit `b7d5728`, 105 files) — a prerequisite so a cloud routine has something to pull code + state from and commit state back to. Pushed to **`https://github.com/Evan-OC/weekend-warrior-co`** (private repo, authenticated via `gh auth login`'s device flow — Evan approved in his own browser, no credentials touched by Claude).
   - **What's tracked vs excluded, and why (see `.gitignore`):** source/config/tests as normal, plus `assets/mockup_templates/` (needed at runtime), `state/cadence_state.json` + `state/etsy_client_state.json` (the actual cross-run state — daily budget, lane rotation cursor, mockup template cursor, weekly Etsy query-cap counter), and the small `output/published/`/`output/publish_queue/` JSON audit records. Excluded: `.env` and `state/etsy_tokens.json` (real secrets — **still need a real secrets solution for the cloud routine, not solved by this commit**), `.venv/`, `logs/`, and the bulky generated-image directories (`output/candidates|approved|rejected|mockups` — regenerated every run, not needed for operation).
   - **One reversed decision worth knowing:** `config/keyword_bank.yaml` was previously deliberately gitignored ("essential — regenerated weekly," treated as disposable local state). It's now tracked, since a cloud routine's very first cold run would otherwise have no keyword bank until a weekly SEO job happened to populate one. If a future session finds this surprising, this is why.
   - **Not yet done:** the actual migration itself (setting up the cloud routine/schedule, wiring secrets into it, changing the trigger to 9pm EST, reverting the `--max-lanes 1` flag usage, and deciding whether to unload the local `launchd` LaunchAgent or run both in parallel for a bit). This commit only did the state-persistence prerequisite.

---

## Configuration state (locked/current)

### Pricing (from `.env`)
- `PRICE_FIXED_VARIANT_USD=22`
- `PRICE_BUYER_PERSONALIZED_USD=24`
- `PRICE_DROPDOWN_PERSONALIZED_USD=26`
- `SHOP_WIDE_DISCOUNT_PCT=20` (configured via Etsy Marketing → Sales & Coupons)

### Personalization mix per lane (`config/sport_lanes.yaml`)
| Lane | Probability personalized |
|---|---|
| Boating | 60% |
| Golf | 50% |
| Pickleball | 40% |
| Hunting | 40% |
| Freshwater fishing | 30% |
| Saltwater fishing | 30% |
| Skiing | 20% |
| Camping/hiking | 20% |

Complement rolls into `PersonalizationTrack.none` (standalone design, no name overlay, same $22 list price).

### Fixed name variants (`config/fixed_name_variants.yaml`)
6 relational names only: Dad, Mom, Grandpa, Grandma, Papa, Uncle.

### Model config (`config/model_config.yaml`)
All agents on `claude-sonnet-5`, max_tokens 4096 (except listing_writer at 2048 and qc_judge at 4096). Temperature values are documented-but-inert (sonnet-5 rejects non-default).

---

## Cost so far (rough estimate)

| Item | Approximate |
|---|---|
| Claude Code build sessions | $120–170 (added a full debugging/fix session 2026-07-14) |
| Live pipeline dry-runs / draft-runs (Ideogram + Claude) | $25–40 |
| Live publish attempts (incl. today's accidental one, deleted) | ~$3 |
| Etsy listing fees (deleted listings, since removed) | ~$0.60 |
| Homebrew + tesseract | free |
| **Total spent to launch-ready** | **~$150–210** |

Ongoing operating cost (once schedule is enabled): ~$45–50/month (Ideogram + Claude + Etsy listing fees), plus SudoMock if mockup integration ships (~$0–25/month depending on volume — see prior conversation).

---

## Full architecture recap

### 6 agents + orchestrator
1. **SEO Agent** — weekly keyword bank refresh + per-listing keyword allocation (Etsy Open API composite key auth)
2. **Market Research** — weekly trend brief
3. **Design Concept** — creative, produces Ideogram prompts (Ideogram renders full badge INCLUDING text)
4. **QC Judge** — vision-based, 9 hard-fail rules, publish threshold ≥82
5. **Listing Writer** — Etsy SEO title/description/tags, non-personalized branch when track is "none"
6. **Sales Analyst** — weekly close-the-loop (deferred until Sales Analyst has real data to analyze)

### Per-candidate pipeline order
1. Ideogram generates 6 candidates with integrated text (`magic_prompt=ON`, `style_type=DESIGN`)
2. rembg strips background (guarantees transparent PNG regardless of what Ideogram returned)
3. Contrast check via OCR + ΔE color distance (rejects cream-on-cream failures deterministically)
4. QC Judge evaluates composed image (9 hard-fails + soft scoring)
5. If passing candidate scores ≥82: Listing Writer generates content
6. Pillow overlays personalization name (Track A/B/C) OR skips (Track "none")
7. Printify create_product → wait_for_mockups → publish (unless `--printify-draft`, which stops before publish — see "READ THIS FIRST")

### Defense-in-depth (fully automated, no human gate)
Evan chose full automation over a human approval queue — accepts small % of imperfect prints. Defense layers documented in memory file.

### Key files
- `src/pipeline/orchestrator.py` — coordinator; `printify_draft` param is the real safety gate, not `ProductSpec.is_draft` alone
- `src/pipeline/print_canvas.py` — composes badge to Printify print area (confirmed working)
- `src/pipeline/background_removal.py` — rembg wrapper
- `src/pipeline/contrast_check.py` — deterministic ΔE check
- `src/pipeline/text_composition.py` — Pillow personalization overlay
- `src/agents/design_concept.py` — includes `NO_YEAR_REFERENCES_RULE`, `_contains_banned_year_reference()`, `_strip_reserved_zone_sentences()`
- `src/models/printify.py` — `ProductSpec` (`is_draft` field lives here — client-level only, see caveat above)
- `src/clients/printify.py` — includes `wait_for_mockups()`, `wait_for_etsy_sync()`
- `src/pipeline/mockup_compositor.py` — local mug mockup compositing (replaces SudoMock, removed same day)
- `src/models/mockup.py` — `MockupTemplate` model + `load_mockup_templates()` (reads `assets/mockup_templates/templates.json`)
- `assets/mockup_templates/` — 14 active extracted mockup templates (background photos + placement data); `mug_02`, `mug_04`, `mug_14`, `mug_34`, `mug_37`, `mug_38` permanently excluded 2026-07-21
- `scripts/extract_mockup_templates.py` — one-time extraction script, re-run only to add more templates
- `src/clients/etsy_client.py` — OAuth (`listings_w` live-authorized), `get_listing()`, `upload_listing_image()`

---

## Key iterations that shouldn't be re-litigated

Full list in the auto-loaded memory file. Highlights:
- Endgame "move all text to Pillow" (2026-07-09): tried, REVERTED — Ideogram-rendered integrated text was significantly better looking
- OCR filter (`src/pipeline/text_detection.py`): DELETED as part of the revert
- Human approval queue: user explicitly declined, wants full automation
- Codebase cleanup pass: user decided to skip until post-launch
- 19 fixed names → 6 relational names
- "Est. [Year]" / year references: banned across all outputs, three enforcement layers
- Printify Premium AI Mockups: evaluated and rejected (manual/dashboard-only, conflicts with full-automation goal)
- SudoMock: built, then ripped out the same day — public template library had no real files behind any mug listing. Don't re-evaluate it without first checking whether they've actually populated real PSDs (verify via their API's `has_psd`/`download_count` fields, not just the marketing copy on a listing page).

---

## Outstanding known issues (not blocking launch)

1. **Ideogram text spelling is probabilistic** — some candidates come back with misspellings. QC catches these, retry-once absorbs them. ~30-50% first-attempt candidate rejection is normal. Not fixable at prompt level. (The reserved-zone-language fix today addressed a *separate*, additional rejection driver — this one is still expected/inherent.)
2. **Boating specifically** hit "all candidates rejected" on one test run — nautical palette may be harder for Ideogram. Watched item, not blocking.
3. **Pre-existing mypy error in `src/clients/etsy_client.py`** — HTTPServer address-tuple typing issue in the OAuth flow. Unrelated to any recent work.
4. **`config/keyword_bank.yaml` is gitignored** but essential — regenerated by `python -m src.cli seo weekly` (~15 min).
5. **Printify write-endpoint reliability**: today's incident showed `PUT /products/{id}.json` and `POST /products/{id}/unpublish.json` can silently no-op against Etsy's actual synced state. If you ever need to change a live listing's state via Printify, verify against Etsy's API afterward — don't trust a 200 response alone.

---

## Immediate next session priorities

1. ~~Do one careful live end-to-end test of the full mockup chain~~ — done 2026-07-20/21, see "Mockup pipeline" section above. Listing 4541195648 is live with 6 real images.
2. ~~Decide whether to keep the resulting live listing~~ — Evan decided to keep it live (2026-07-20/21). It's the shop's first real listing published under the new local-mockup pipeline, not a test artifact to clean up.
3. Resume the normal daily cadence using `--printify-draft` for any further testing, never a bare `daily` command without a flag unless truly ready to go live.
