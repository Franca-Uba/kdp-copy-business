#!/usr/bin/env python3
"""
Colour an uncoloured line-art cover in place of regenerating it (AK-8 fix).

    python tools/recolour_cover.py FRONT.png --out FRONT-coloured.png [--recipe tools/cover_recipes/X.json]
                                    [--top 440] [--compare compare.png]

With a recipe: the hand-picked colours in it (reproducible, same output every run).
Without: flat_colour's automatic palette (sky / ground / walls / accents by position and size).
--top keeps the title band's letters untouched (only its paper-white is tinted).
--compare writes old vs new side by side at Amazon search-grid size (160 px) and at 320 px.
Free, offline, no model, no AI call.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from PIL import Image, ImageDraw

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flat_colour as fc  # noqa: E402


def recolour(front: Image.Image, recipe: dict | None = None, top: int = 0) -> Image.Image:
    if recipe:
        return fc.flat_colour(front, [tuple(s) for s in recipe["seeds"]], top=int(recipe.get("top", top)),
                              band_tint=tuple(recipe["band_tint"]) if recipe.get("band_tint") else None,
                              cuts=recipe.get("cuts"),
                              default=tuple(recipe["default"]) if recipe.get("default") else None)
    pal = fc.WINTER_VALENTINE
    return fc.flat_colour(front, palette=pal, top=top, band_tint=pal["sky"] if top else None)


def find_top(front: Image.Image) -> int:
    """First blank row after the title block: where the art starts (0 if there is no band)."""
    import numpy as np
    a = np.asarray(front.convert("L"))
    inked = (a < fc.INK_LUM).sum(axis=1) > 0
    h = len(inked)
    y = 0
    while y < h // 4 and not inked[y]:      # paper above the title
        y += 1
    if y >= h // 4:
        return 0
    seen_text = False
    run = 0
    for yy in range(y, h // 3):
        if inked[yy]:
            seen_text, run = True, 0
        else:
            run += 1
            if seen_text and run > h // 40:   # a clear gap after the title and subtitle
                return yy
    return 0


def compare(old: Image.Image, new: Image.Image, out: str) -> None:
    """Old vs new at the sizes Amazon shows: 160 px (search grid) and 320 px."""
    tiles = []
    for w in (160, 320):
        for im in (old, new):
            t = im.convert("RGB").resize((w, round(w * im.height / im.width)), Image.LANCZOS)
            tiles.append(t)
    pad, label_h = 24, 34
    W = pad + sum(t.width + pad for t in tiles)
    H = label_h + max(t.height for t in tiles) + 2 * pad
    sheet = Image.new("RGB", (W, H), (234, 237, 237))   # Amazon's grid is light grey/white
    d = ImageDraw.Draw(sheet)
    x = pad
    for i, t in enumerate(tiles):
        d.text((x, 8), ("OLD" if i % 2 == 0 else "NEW") + f"  {t.width}px", fill=(30, 30, 30))
        sheet.paste(t, (x, label_h + pad))
        x += t.width + pad
    sheet.save(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("front")
    ap.add_argument("--out", required=True)
    ap.add_argument("--recipe")
    ap.add_argument("--top", type=int, help="title band height in px (default: found automatically)")
    ap.add_argument("--compare")
    a = ap.parse_args(argv)
    if os.path.abspath(a.out) == os.path.abspath(a.front):
        sys.exit("refusing to overwrite the original front; give a new --out")
    front = Image.open(a.front).convert("RGB")
    recipe = None
    if a.recipe:
        with open(a.recipe, encoding="utf-8") as fh:
            recipe = json.load(fh)
    top = a.top if a.top is not None else find_top(front)
    new = recolour(front, recipe, top)
    new.save(a.out, dpi=(300, 300))
    before, after = fc.colourfulness(front), fc.colourfulness(new)
    print(f"colourfulness {before:.1f} -> {after:.1f} (needs >= {fc.MIN_COLOURFULNESS}); saved {a.out}")
    if a.compare:
        compare(front, new, a.compare)
        print(f"compare sheet: {a.compare}")
    return 0 if after >= fc.MIN_COLOURFULNESS else 1


if __name__ == "__main__":
    sys.exit(main())
