"""One-time extraction: pulls the background photo + design-placement
geometry out of each mug mockup PSD in a purchased bundle into
`assets/mockup_templates/` — `src/pipeline/mockup_compositor.py` consumes
the result at runtime; this script is NOT part of the pipeline itself.

Not a runtime dependency: `psd-tools` isn't in pyproject.toml — install it
just for this script (`pip install psd-tools`) if you need to re-run it
(e.g. to add more templates from a new bundle).

Usage:
    python scripts/extract_mockup_templates.py /path/to/psd/folder

Each PSD must have a "Background" layer (the photo) and a "Change Design"
smart-object layer (the design placement) — this is the shape every
template in the 2026-07-19 21-mockup bundle used; a differently-authored
bundle may need adjusting the layer names below.

Warp handling (see src/pipeline/mockup_compositor.py's module docstring for
the full rationale): Photoshop's `warpCylinder` preset is read directly from
its bend parameter; the far more common `warpCustom` (arbitrary bezier mesh)
is NOT replicated exactly — instead this measures how much the mesh's edge
columns deviate from a regular grid and converts that into a calibrated
`theta_max` for the same cylindrical approximation `warpCylinder` uses. This
was visually validated against the bundle's own reference renders (see
HANDOFF.md), not mathematically exact.
"""

import argparse
import glob
import json
import os

from psd_tools import PSDImage
from psd_tools.psd.tagged_blocks import Tag

ASSETS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "mockup_templates")

# Calibration constant derived from a warpCylinder template (bend=0.136),
# visually validated to produce a convincing result at theta_max=0.5 — see
# HANDOFF.md for the validation description.
CYLINDER_BEND_TO_THETA = 0.5 / 0.136


def _theta_from_cylinder(warp: dict) -> float:
    bend = abs(warp[b"warpValues"][4])
    return min(1.2, bend * CYLINDER_BEND_TO_THETA)


def _theta_from_custom_mesh(warp: dict) -> float:
    bounds = warp[b"bounds"]
    width = bounds[b"Rght"] - bounds[b"Left"]
    if width <= 0:
        return 0.0
    hrzn = warp[b"customEnvelopeWarp"][b"meshPoints"][b"Hrzn"].values
    cols = 4  # uOrder — matches every template observed (4x4 grid)
    rows = len(hrzn) // cols
    left_vals = [hrzn[r * cols + 0] for r in range(rows)]
    right_vals = [hrzn[r * cols + (cols - 1)] for r in range(rows)]
    left_dev = sum(abs(v - bounds[b"Left"]) for v in left_vals) / len(left_vals)
    right_dev = sum(abs(bounds[b"Rght"] - v) for v in right_vals) / len(right_vals)
    compression_frac = ((left_dev + right_dev) / 2) / (width / 2)
    return min(1.2, compression_frac * CYLINDER_BEND_TO_THETA * 0.136 * 4)


def extract_one(path: str, assets_dir: str) -> dict:
    name = os.path.splitext(os.path.basename(path))[0].replace(" ", "_").lower()
    psd = PSDImage.open(path)
    bg_layer = [layer for layer in psd if layer.name == "Background"][0]
    design_layer = [layer for layer in psd if layer.name == "Change Design"][0]

    bg_img = bg_layer.composite()
    bg_img.save(os.path.join(assets_dir, f"{name}.png"))

    tb = design_layer._record.tagged_blocks
    placed = tb.get_data(Tag.PLACED_LAYER2)
    quad = placed.transform  # 4 (x, y) corner pairs, flattened

    warp = placed.warp
    style = warp[b"warpStyle"].enum if warp else b"warpNone"
    if style == b"warpCylinder":
        theta_max = _theta_from_cylinder(warp)
    elif style == b"warpCustom" and warp.get(b"customEnvelopeWarp"):
        theta_max = _theta_from_custom_mesh(warp)
    else:
        theta_max = 0.0

    xs = quad[0::2]
    ys = quad[1::2]
    return {
        "label": name,
        "background_image": f"{name}.png",
        "canvas_width": psd.width,
        "canvas_height": psd.height,
        "quad": [min(xs), min(ys), max(xs), max(ys)],
        "warp_style": style.decode(),
        "theta_max": round(theta_max, 4),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_folder", help="Folder containing the purchased .psd mockup files")
    args = parser.parse_args()

    os.makedirs(ASSETS_DIR, exist_ok=True)
    templates = []
    for path in sorted(glob.glob(os.path.join(args.source_folder, "*.psd"))):
        try:
            data = extract_one(path, ASSETS_DIR)
            templates.append(data)
            print(f"{data['label']:20s} theta_max={data['theta_max']:.3f} style={data['warp_style']}")
        except Exception as exc:
            print(os.path.basename(path), "FAILED:", exc)

    manifest_path = os.path.join(ASSETS_DIR, "templates.json")
    with open(manifest_path, "w") as f:
        json.dump({"templates": templates}, f, indent=2)
    print(f"\nwrote {len(templates)} templates to {manifest_path}")


if __name__ == "__main__":
    main()
