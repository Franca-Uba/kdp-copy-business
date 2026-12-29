#!/usr/bin/env python3
"""
Interior composer  —  artwork in, KDP-ready interior out.

Takes generated colouring artwork and lays it out on true 8.5x11 pages at
300 DPI, then writes a print-ready PDF.

Two decisions are baked in, both from AK-3's measurements:

1. WE DRAW THE FRAME, the generator does not.
   A generated border lands in a slightly different place every time
   (measured: ratio 0.7347 with 70/60/66/60px asymmetric padding, and an
   18px stroke on one side against 17px on the others). Across 24+ pages
   that drift is visible when you flip them and reads as amateur. Worse, a
   baked-in frame makes the gutter uncontrollable, which is the whole point
   of the exercise. A drawn frame is identical on every page, mirrors
   cleanly for verso, and costs nothing to change.

2. WE LETTERBOX, NEVER CROP.
   Artwork background is white and the page is white, so letterboxing is
   literally invisible - it is just more white space. Cropping risks
   clipping artwork. There is no visual cost and a real safety gain.

Usage:
    python compose_interior.py <art_dir> <out_dir> [--pdf interior.pdf]
                               [--pages 24] [--title-page]
"""
from __future__ import annotations

import argparse
import math
import os
import sys

try:
    from PIL import Image, ImageDraw
    import numpy as np
except ImportError:
    sys.exit("Needs pillow and numpy:  pip install --break-system-packages pillow numpy")

DPI = 300
TRIM_W_IN, TRIM_H_IN = 8.5, 11.0
PAGE_W, PAGE_H = round(TRIM_W_IN * DPI), round(TRIM_H_IN * DPI)   # 2550 x 3300

# Recipe B (AK-3): clears every KDP minimum by >=50% while giving up only ~3%
# of linear art size. Chosen over the tighter Recipe A so the layout absorbs
# KDP's trim tolerance instead of sitting exactly on the legal floor.
BOX_W, BOX_H = 2286, 3048          # exactly 3:4
BOX_Y = 126
BOX_X_RECTO = 150                  # gutter on the LEFT  (odd pages)
BOX_X_VERSO = 113                  # gutter on the RIGHT (even pages)

FRAME_STROKE = 12                  # = 2.88pt, well over KDP's 0.75pt minimum
INNER_PAD = 60                     # breathing room between frame and artwork

WHITE_CLAMP, BLACK_CLAMP = 250, 8  # compression-haze removal, not thresholding

GUTTER_TABLE = [(24, 150, 0.375), (151, 300, 0.5), (301, 500, 0.625),
                (501, 700, 0.75), (701, 828, 0.875)]


def gutter_for(pages: int) -> float | None:
    for lo, hi, g in GUTTER_TABLE:
        if lo <= pages <= hi:
            return g
    return None


def clamp(a: np.ndarray) -> np.ndarray:
    """Pull compression haze to paper white and near-black to solid ink.

    Deliberately NOT a threshold at 128: that would flatten the anti-aliased
    edge ramps that make the curves look smooth, for no print benefit.
    """
    a = a.copy()
    a[a >= WHITE_CLAMP] = 255
    a[a <= BLACK_CLAMP] = 0
    return a


def contain(img: Image.Image, max_w: int, max_h: int) -> Image.Image:
    """Scale to fit inside the box, preserving aspect. Never crops."""
    w, h = img.size
    scale = min(max_w / w, max_h / h)
    return img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)


def compose_page(art_path: str | None, recto: bool) -> Image.Image:
    page = Image.new("L", (PAGE_W, PAGE_H), 255)
    draw = ImageDraw.Draw(page)
    bx = BOX_X_RECTO if recto else BOX_X_VERSO

    # the frame, drawn identically on every page
    draw.rectangle([bx, BOX_Y, bx + BOX_W, BOX_Y + BOX_H],
                   outline=0, width=FRAME_STROKE)

    if art_path is None:
        return page   # deliberate blank, e.g. to make the count even

    art = Image.open(art_path).convert("L")
    art = Image.fromarray(clamp(np.asarray(art)))

    inner_w = BOX_W - 2 * (INNER_PAD + FRAME_STROKE)
    inner_h = BOX_H - 2 * (INNER_PAD + FRAME_STROKE)
    art = contain(art, inner_w, inner_h)

    # centre inside the frame; surplus is white on white, so invisible
    ox = bx + (BOX_W - art.size[0]) // 2
    oy = BOX_Y + (BOX_H - art.size[1]) // 2
    page.paste(art, (ox, oy))
    return page


def main() -> int:
    ap = argparse.ArgumentParser(description="Compose a KDP interior from artwork")
    ap.add_argument("art_dir", help="directory of artwork images, sorted = page order")
    ap.add_argument("out_dir", help="where composed pages are written")
    ap.add_argument("--pdf", help="also write a print-ready PDF here")
    ap.add_argument("--pages", type=int, default=0,
                    help="pad with blanks to reach this count (0 = just the artwork)")
    ap.add_argument("--single-sided", action="store_true",
                    help="AK-43: every design on a recto with a plain white (unframed) back, "
                         "so markers can't spoil the next design")
    ap.add_argument("--front", nargs="*", default=[],
                    help="AK-43: full-page front-matter images (exactly 2550x3300), placed first, "
                         "unframed; use an even count so the first design lands on a recto")
    ap.add_argument("--back", nargs="*", default=[],
                    help="AK-134: full-page back-matter images (exactly 2550x3300), placed LAST after any "
                         "padding, unframed (the review-request page, tools/review_request.py)")
    args = ap.parse_args()

    exts = (".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff")
    art = sorted(f for f in os.listdir(args.art_dir) if f.lower().endswith(exts))
    if not art:
        print(f"no artwork found in {args.art_dir}")
        return 1
    for f in args.front:
        with Image.open(f) as fm:
            if fm.size != (PAGE_W, PAGE_H):
                print(f"REFUSING: front page {f} is {fm.size[0]}x{fm.size[1]}, needs {PAGE_W}x{PAGE_H}")
                return 1
    for f in args.back:
        try:
            with Image.open(f) as bm:
                if bm.size != (PAGE_W, PAGE_H):
                    print(f"REFUSING: back page {f} is {bm.size[0]}x{bm.size[1]}, needs {PAGE_W}x{PAGE_H}")
                    return 1
        except (OSError, ValueError) as e:
            print(f"REFUSING: back page {f} can't be read: {e}")
            return 1
    if args.single_sided and len(args.front) % 2:
        print("REFUSING: an odd number of front pages would put every design on a verso")
        return 1

    os.makedirs(args.out_dir, exist_ok=True)

    # The page plan: ("front", path) | ("art", path) | ("blank", None) | ("pad", None)
    plan = [("front", f) for f in args.front]
    for f in art:
        plan.append(("art", os.path.join(args.art_dir, f)))
        if args.single_sided:
            plan.append(("blank", None))

    # AK-134: a single-sided book already ends on a blank back-of-design; the back page takes that blank's
    # place instead of adding a sheet (a wasted page also widens the spine and changes the cover wrap).
    trailing = 0
    while trailing < len(args.back) and trailing < len(plan) and plan[-1 - trailing][0] == "blank":
        trailing += 1
    if trailing:
        del plan[-trailing:]
    target = max(args.pages, len(plan) + len(args.back))
    if target % 2:
        target += 1            # KDP rounds up; choose where the blank goes ourselves
    if target < 24:
        print(f"WARNING: {target} pages is below KDP's 24-page minimum. "
              f"Padding to 24 so the book is publishable.")
        target = 24

    g = gutter_for(target)
    if g is None:
        print(f"no gutter rule covers {target} pages")
        return 1

    used_gutter_in = BOX_X_RECTO / DPI
    if used_gutter_in < g:
        print(f"REFUSING: {target} pages needs a {g}in gutter, but the layout "
              f"uses {used_gutter_in:.3f}in. Crossing a page-count boundary "
              f"changes the requirement — re-lay out at the wider gutter.")
        return 1

    plan += [("pad", None)] * (target - len(plan) - len(args.back))
    plan += [("front", f) for f in args.back]       # back matter is the very last page(s)
    written = []
    for i, (kind, src) in enumerate(plan):
        if kind == "front":
            p = Image.open(src).convert("L")
        elif kind == "blank":
            p = Image.new("L", (PAGE_W, PAGE_H), 255)   # the back of a design: plain paper
        else:
            p = compose_page(src, recto=(i % 2 == 0))   # page 1 is recto
        out = os.path.join(args.out_dir, f"page_{i + 1:03d}.png")
        p.save(out)
        written.append(out)
        del p   # one page in memory at a time (106 pages would need ~0.9 GB)

    blanks = target - len(art) - len(args.front) - len(args.back)
    print(f"composed {target} pages ({len(art)} artwork, {blanks} blank"
          f"{f', {len(args.back)} back-matter' if args.back else ''})")
    print(f"  {PAGE_W}x{PAGE_H} px = {TRIM_W_IN}x{TRIM_H_IN} in @ {DPI} DPI")
    print(f"  gutter required {g}in, used {used_gutter_in:.3f}in")
    print(f"  frame {FRAME_STROKE}px ({FRAME_STROKE / DPI * 72:.2f}pt), inner pad {INNER_PAD}px")
    print(f"  -> {args.out_dir}")

    if args.pdf:
        # Grayscale, flattened, no transparency — KDP names unflattened
        # transparency as a common cause of upload failure.
        # AK-43: built page by page and merged, so memory stays at one page.
        from pypdf import PdfWriter
        writer = PdfWriter()
        import safe_tmp as ST  # AK-130
        with ST.tmp_dir("interior_") as tmp:
            for n, path in enumerate(written):
                one = os.path.join(tmp, f"{n:04d}.pdf")
                with Image.open(path) as im:
                    im.convert("L").save(one, "PDF", resolution=DPI)
                writer.append(one)
            with open(args.pdf, "wb") as fh:
                writer.write(fh)
        mb = os.path.getsize(args.pdf) / 1e6
        print(f"  -> {args.pdf}  ({mb:.1f} MB, limit 650 MB)")

    print("\nRun kdp_compliance.py against the output directory before handing off.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
