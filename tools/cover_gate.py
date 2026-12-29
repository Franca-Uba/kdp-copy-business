#!/usr/bin/env python3
"""
Gate 2  —  the cover gate.

The cover is repeatedly cited as the single biggest determinant of whether a
colouring book sells, because it is judged at thumbnail scale in a grid of
competitors. So this gate sits BEFORE interior generation: killing a concept
here costs a few image generations, killing it after 50 composed pages costs
far more.

WHAT THIS TOOL HONESTLY DOES

It renders each cover at the sizes Amazon actually shows, computes objective
legibility signals, and builds a contact sheet for a human to judge.

WHAT IT DELIBERATELY DOES NOT DO

The documented thumbnail test composites your cover into a screenshot of the
real search grid for your keyword. We do not do that, because it means taking
Amazon's product imagery, and this project decided not to scrape Amazon
(AK-2 / AK-4). So the measurements below are legibility IN ISOLATION. They
catch a cover that is illegible on its own; they cannot tell you whether it
stands out against the specific twenty books it will sit beside.

That is a real limit, not a rounded-off one. the owner looking at the sheet is
the actual gate. The numbers only stop obviously-bad covers reaching her.

Usage:
    python cover_gate.py <covers_dir> --out sheet.png [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import os
import sys

try:
    from PIL import Image, ImageDraw, ImageFont, ImageFilter
    import numpy as np
except ImportError:
    sys.exit("Needs pillow and numpy:  pip install --break-system-packages pillow numpy")

# Amazon shows search-grid thumbnails around here. The small one is the
# honest test: if it fails at 160px it fails in the grid.
THUMB_SMALL, THUMB_LARGE = 160, 320

# Thresholds are explicitly calibration-pending. They are set to catch
# obviously-bad covers, not to make the judgement. Revise once we have real
# covers and real click data (see AK-5's outcome feedback stage).
MIN_CONTRAST = 38.0        # std-dev of luminance at thumbnail scale
MIN_DETAIL_SURVIVAL = 0.22 # edge energy kept when scaled down
MAX_BUSYNESS = 0.42        # proportion of thumbnail that is high-frequency
# AK-8 fix: colourfulness (Hasler & Suesstrunk 2003) at grid size. Uncoloured line art scores <15
# (Love Letters' three FLUX options: 8.7-9.2); every coloured cover we have scores >35.
# colour_spread below is kept for old reports but it is brightness spread, not colour:
# black lines on white paper scored 41 there and passed.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from flat_colour import MIN_COLOURFULNESS, colourfulness  # noqa: E402


def edge_energy(a: np.ndarray) -> float:
    gx = np.abs(np.diff(a.astype(np.int16), axis=1)).mean()
    gy = np.abs(np.diff(a.astype(np.int16), axis=0)).mean()
    return float((gx + gy) / 2)


# A cover must be at least this wide for the measurements to mean anything.
# KDP wants 300 DPI; an 8.5in-wide front cover is 2550px. Anything near
# thumbnail size cannot be tested for detail survival, because the test
# compares full size against a thumbnail - and it would already BE one.
MIN_SOURCE_WIDTH = 900

# Pixel width alone is not enough: a 149px thumbnail blown up to 2550px passes
# a width check while holding no more detail than the thumbnail (AK-19 found
# this by feeding exactly that in). So we also estimate how much the image was
# enlarged: shrink it by f and blow it back up; if almost nothing changes, the
# detail was never there at full size. Tuned on 2026-11-07 against a real
# 2550px Canva export (scale 1-1.5), the same export pre-shrunk 2x and 4x
# (2, 4), and the old thumbnails enlarged 17x (8-12).
# A KDP front cover is 8.5 x 11 in at trim (0.7727), or 8.625 x 11.25 with
# bleed (0.7667). The first test covers were 3:4 (0.75): a 3% difference that
# means cropping the title or adding bars. Anything else - e.g. an old contact
# sheet left in the folder - is not a cover at all.
COVER_ASPECTS = (8.5 / 11, 8.625 / 11.25)
ASPECT_TOLERANCE = 0.005


def aspect_ok(w: int, h: int) -> bool:
    return any(abs(w / h - a) <= ASPECT_TOLERANCE for a in COVER_ASPECTS)


UPSCALE_FACTORS = (1.5, 2, 3, 4, 6, 8, 12, 16)
UPSCALE_TOLERANCE = 4.0   # 99.5th-percentile grey-level change, out of 255


def upscale_factor(im: Image.Image) -> float:
    """Roughly how many times this image was enlarged from its true detail.
    1.0 means native. Returns the largest factor it survives unchanged."""
    g = im.convert("L")
    w, h = g.size
    a = np.asarray(g).astype(np.float32)
    best = 1.0
    for f in UPSCALE_FACTORS:
        small = g.resize((max(8, round(w / f)), max(8, round(h / f))), Image.LANCZOS)
        back = np.asarray(small.resize((w, h), Image.LANCZOS)).astype(np.float32)
        if float(np.percentile(np.abs(a - back), 99.5)) <= UPSCALE_TOLERANCE:
            best = f
        else:
            break
    return best


def measure(path: str) -> dict:
    im = Image.open(path).convert("RGB")
    full = np.asarray(im.convert("L")).astype(np.float32)

    w, h = im.size
    th = im.resize((THUMB_SMALL, max(1, round(THUMB_SMALL * h / w))), Image.LANCZOS)
    t = np.asarray(th.convert("L")).astype(np.float32)

    contrast = float(t.std())
    survival = edge_energy(t) / edge_energy(full) if edge_energy(full) > 0 else 0.0

    # busyness: how much of the thumbnail is fine detail that will read as mush
    blur = np.asarray(th.convert("L").filter(ImageFilter.GaussianBlur(1.6))).astype(np.float32)
    busy = float((np.abs(t - blur) > 10).mean())

    # colour spread — a cover that is one flat tone disappears in a grid
    arr = np.asarray(th).reshape(-1, 3).astype(np.float32)
    colour_spread = float(arr.std(axis=0).mean())
    colourful = colourfulness(th, width=0)

    scale = upscale_factor(im) if w >= MIN_SOURCE_WIDTH else 1.0
    effective_w = round(w / scale)
    low_res = effective_w < MIN_SOURCE_WIDTH

    fails = []
    wrong_shape = not aspect_ok(w, h)
    if wrong_shape:
        fails.append(f"shape {w / h:.4f} is not an 8.5x11 cover (0.7727, or 0.7667 with bleed) "
                     "- it would have to be cropped or padded")
    if low_res:
        # Refuse to report a number we know is meaningless.
        survival = None
    if contrast < MIN_CONTRAST:
        fails.append(f"contrast {contrast:.1f} below {MIN_CONTRAST} — washes out at thumbnail size")
    if survival is not None and survival < MIN_DETAIL_SURVIVAL:
        fails.append(f"detail survival {survival:.2f} below {MIN_DETAIL_SURVIVAL} — "
                     "the design disappears when scaled down")
    if busy > MAX_BUSYNESS:
        fails.append(f"busyness {busy:.2f} above {MAX_BUSYNESS} — reads as mush in a grid")
    no_colour = colourful < MIN_COLOURFULNESS
    if no_colour:
        fails.append(f"colourfulness {colourful:.1f} below {MIN_COLOURFULNESS:g} — an uncoloured cover "
                     "disappears in the search grid")

    return {
        "file": os.path.basename(path),
        "size": f"{w}x{h}",
        "aspect": round(w / h, 4),
        "contrast": round(contrast, 1),
        "detail_survival": (round(survival, 3) if survival is not None else None),
        "source_too_small": low_res,
        "upscale_factor": scale,
        "effective_width": effective_w,
        "busyness": round(busy, 3),
        "colour_spread": round(colour_spread, 1),
        "colourfulness": round(colourful, 1),
        "auto_flags": fails,
        "auto_verdict": ("WRONG-SHAPE" if wrong_shape else
                         "CANNOT-ASSESS" if low_res else
                         "NO-COLOUR" if no_colour else
                         ("REVIEW" if not fails else "WEAK")),
    }


FONT_CANDIDATES = {
    True: ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
           "C:/Windows/Fonts/arialbd.ttf", "/Library/Fonts/Arial Bold.ttf"],
    False: ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "C:/Windows/Fonts/arial.ttf", "/Library/Fonts/Arial.ttf"],
}


def load_font(bold: bool, size: int):
    """First font that exists on this machine. The sheet was first built on
    Linux; on Windows the DejaVu path is missing and the labels fell back to a
    tiny bitmap font."""
    for path in FONT_CANDIDATES[bold]:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def contact_sheet(paths: list[str], results: list[dict], out: str) -> None:
    """Variants at true thumbnail scale, side by side, for a human to judge."""
    pad, label_h, gap = 28, 62, 22
    cols = len(paths)
    cell_w = THUMB_LARGE

    # Size the canvas from the ACTUAL rendered heights. Portrait covers are
    # taller than THUMB_LARGE, so using the width here silently truncated the
    # sheet and cut off the labels - which are the part the owner reads.
    big_h = small_h = 0
    for p_ in paths:
        w_, h_ = Image.open(p_).size
        big_h = max(big_h, round(THUMB_LARGE * h_ / w_))
        small_h = max(small_h, round(THUMB_SMALL * h_ / w_))

    W = pad * 2 + cols * cell_w + (cols - 1) * gap
    H = 82 + big_h + gap + small_h + label_h + pad

    sheet = Image.new("RGB", (W, H), (248, 247, 245))
    d = ImageDraw.Draw(sheet)
    f_t, f_s = load_font(True, 19), load_font(False, 13)

    d.text((pad, 20), "Cover variants at the sizes Amazon actually shows", fill=(20, 20, 20), font=f_t)
    d.text((pad, 46), "Large = product page. Small = search grid, which is where the decision happens. "
                      "Judge the small one.", fill=(110, 110, 110), font=f_s)

    y0 = 82
    for i, (p, r) in enumerate(zip(paths, results)):
        x = pad + i * (cell_w + gap)
        im = Image.open(p).convert("RGB")
        w, h = im.size

        big = im.resize((THUMB_LARGE, max(1, round(THUMB_LARGE * h / w))), Image.LANCZOS)
        sheet.paste(big, (x, y0))
        d.rectangle([x, y0, x + big.size[0], y0 + big.size[1]], outline=(205, 203, 200))

        sy = y0 + big.size[1] + gap
        small = im.resize((THUMB_SMALL, max(1, round(THUMB_SMALL * h / w))), Image.LANCZOS)
        sx = x + (cell_w - THUMB_SMALL) // 2
        sheet.paste(small, (sx, sy))
        d.rectangle([sx, sy, sx + small.size[0], sy + small.size[1]], outline=(205, 203, 200))

        ly = sy + small.size[1] + 12
        ok = not r["auto_flags"]
        lbl = ("wrong shape" if r["auto_verdict"] == "WRONG-SHAPE"
               else "low-res source" if r.get("source_too_small")
               else ("passes checks" if ok else "FLAGGED"))
        d.text((x, ly), f"{chr(65 + i)}.  {lbl}",
               fill=(40, 110, 60) if ok else (165, 60, 60), font=f_t)
        d.text((x, ly + 24),
               f"contrast {r['contrast']}  detail "
               f"{r['detail_survival'] if r['detail_survival'] is not None else 'n/a'}  "
               f"busy {r['busyness']}",
               fill=(110, 110, 110), font=f_s)

    sheet.save(out)


def main() -> int:
    ap = argparse.ArgumentParser(description="Gate 2 — cover legibility at thumbnail scale")
    ap.add_argument("covers_dir")
    ap.add_argument("--out", default="cover_sheet.png")
    ap.add_argument("--json")
    args = ap.parse_args()

    exts = (".png", ".jpg", ".jpeg", ".webp")
    # Never ingest our own output. If the sheet is written into the folder we
    # scan, a second run reads it back as a "variant" and quietly pollutes
    # every result after it.
    out_abs = os.path.abspath(args.out)
    paths = [os.path.join(args.covers_dir, f)
             for f in sorted(os.listdir(args.covers_dir))
             if f.lower().endswith(exts)
             and os.path.abspath(os.path.join(args.covers_dir, f)) != out_abs]
    if not paths:
        print(f"no cover images in {args.covers_dir}")
        return 1

    results = [measure(p) for p in paths]
    contact_sheet(paths, results, args.out)

    print(f"\n  {len(results)} variant(s) measured\n")
    for i, r in enumerate(results):
        tag = chr(65 + i)
        print(f"  {tag}. {r['file']}  ({r['size']}, aspect {r['aspect']})")
        ds = r['detail_survival'] if r['detail_survival'] is not None else "n/a"
        print(f"     contrast {r['contrast']}   detail survival {ds}   "
              f"busyness {r['busyness']}")
        if r.get("source_too_small"):
            print(f"     CANNOT ASSESS detail: source is {r['size']} but holds only about "
                  f"{r['effective_width']}px of real detail. A cover must be "
                  f">= {MIN_SOURCE_WIDTH}px wide to test. Route it through a Canva design "
                  f"and export at 2550px before gating.")
        for f in r["auto_flags"]:
            print(f"     FLAG: {f}")
        print()

    print(f"  contact sheet -> {args.out}\n")
    print("  These checks only remove obviously-bad covers. They do NOT decide.")
    print("  the owner looks at the small thumbnails and picks one, or rejects all.")
    print("  Rejecting all is a valid outcome: the concept returns to the backlog")
    print("  as concept-only and can be re-covered later. A gate that cannot")
    print("  return 'none of these' is not a gate.\n")

    if args.json:
        with open(args.json, "w") as fh:
            json.dump({"variants": results,
                       "sheet": args.out,
                       "limitation": "Legibility measured in isolation, not against "
                                     "the real competitive grid. Human judgement is the gate."},
                      fh, indent=2)
        print(f"  -> {args.json}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
