# Pickleball — v1 Seed Prompts

**Purpose:** Hand-crafted seed prompts for first-run pipeline validation. Use these to verify Ideogram → QC Judge → Listing Writer → Printify works end-to-end before the Design Concept Agent takes over generation.

**After first successful daily run**, Design Concept Agent generates all subsequent prompts. These files become reference-only.

Each concept ships with an SEO anchor keyword — the term the design is optimized to rank for.

---

## Concept 1 — Certified Pickleball Menace

**SEO anchor keyword:** `personalized pickleball mug for dad`

**Personalization track:** Track A (fixed variants) + Track B (buyer overlay)

**Ideogram prompt:**
```
Vintage circular badge illustration for a ceramic coffee mug design. Retro national-park-poster style. Two crossed pickleball paddles at the center with a pickleball resting in front. A laurel wreath border surrounds the crossed paddles. Top curved arc text reads "CERTIFIED PICKLEBALL MENACE" in a retro condensed slab-serif. Bottom flat horizontal banner (unobstructed rectangle, 65% badge width) contains the placeholder text "[NAME]" in condensed sans-serif. Subtle halftone screen-print texture, 15% opacity, aged and vintage. Color palette: forest green #2C5F3F, cream #F4EBD4, warm rust #B25A3E, mustard yellow #D4A24C. Centered composition, single badge, transparent or cream background. High-contrast for print on white ceramic mug. Print-safe area, no critical elements in outer 15% margin.
```

**Negative prompt:**
```
photorealistic, watercolor, modern flat, gradient, neon, pastel pink, meme font, comic sans, warped hands, extra fingers, digital cyan, chrome, metallic, cluttered background, three-dimensional
```

---

## Concept 2 — Kitchen Violation Task Force

**SEO anchor keyword:** `funny pickleball mug`

**Personalization track:** Track A + Track B

**Ideogram prompt:**
```
Vintage police-shield style badge illustration for a coffee mug design. Retro emblem with riveted metal border effect. Center element: a single pickleball paddle crossed diagonally with a vintage warning sign that reads "NO ENTRY — KITCHEN". Above center, a banner ribbon curves across reading "KITCHEN VIOLATION" in vintage condensed sans. Below the shield, a flat horizontal banner (unobstructed rectangle, 65% badge width) contains "TASK FORCE — OFFICER [NAME]" in condensed sans-serif. Subtle halftone screen-print texture, 15% opacity. Color palette: navy #1D3557, mustard yellow #D4A24C, cream #F4EBD4, warm rust #B25A3E accents. Centered composition, single shield, print-safe area.
```

**Negative prompt:**
```
photorealistic, modern flat, gradient, neon, pastel, meme font, warped hands, digital, cluttered background, aggressive militaristic imagery, weapons, blood
```

---

## Concept 3 — Home Court Est.

**SEO anchor keyword:** `personalized pickleball gift`

**Personalization track:** Track A + Track B (name-only; this is the pure identity play)

**Ideogram prompt:**
```
Vintage varsity-style shield badge illustration for a coffee mug design. Classic collegiate crest silhouette with a banner ribbon draped horizontally across the middle of the shield. Simple minimalist pickleball court diagram rendered inside the shield below the banner. The banner reads "[NAME]'S PICKLEBALL COURT" in vintage condensed sans-serif, all caps. Below the shield, small text reads "EST. [YEAR]". Subtle halftone screen-print texture, 15% opacity. Color palette: cream #F4EBD4, forest green #2C5F3F, navy #1D3557 accents. Centered composition, single crest, transparent or cream background, print-safe area.
```

**Negative prompt:**
```
photorealistic, watercolor, modern flat, gradient, neon, pastel pink, meme font, digital cyan, chrome, cluttered, gothic, medieval, actual college logos or trademarks
```

---

## First-run validation plan

1. Send Concept 1's Ideogram prompt with `num_images: 4`
2. Run QC Judge on all 4 candidates — verify:
   - It reads text correctly (should identify "CERTIFIED PICKLEBALL MENACE" + "[NAME]" placeholder)
   - It scores palette correctly (should identify forest green + cream + rust)
   - It flags any legibility failures
3. If ≥1 candidate scores ≥75, feed to Listing Writer
4. Verify Listing Writer produces:
   - Title with "personalized pickleball mug for dad" in first 40 chars
   - 13 tags with correct 3-4/6-7/2-3 allocation
   - Description with Etsy AI disclosure line
   - All Etsy attributes filled
5. Verify Printify upload + product creation + Etsy publish succeeds
6. Manually inspect the live Etsy listing before running Concepts 2 and 3

**If any step fails:** log the failure, do NOT proceed to next concept. Fix, then retry.
