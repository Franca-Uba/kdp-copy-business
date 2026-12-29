#!/usr/bin/env python3
"""
KDP interior compliance checker  —  Gate 3.

This is the last reversible checkpoint before an irreversible act. KDP locks
trim size on publish; correcting it later needs a new edition and a new ISBN.
So this stage is arithmetic and pixel measurement only. No model judgement,
no "looks fine to me" — every check returns a number or a boolean.

Usage:
    python kdp_compliance.py <pages_dir> [--trim 8.5x11] [--json out.json]

<pages_dir> holds the interior pages as PNG/JPG, named so that sorting them
lexicographically gives page order (page_001.png, page_002.png, ...).

Exit code 0 if every check passes, 1 otherwise.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
from dataclasses import dataclass, field, asdict

try:
    from PIL import Image
    import numpy as np
except ImportError:
    sys.exit("Needs pillow and numpy:  pip install --break-system-packages pillow numpy")

# ---------------------------------------------------------------- KDP spec
# Every number below is from kdp.amazon.com help pages, verified 2026-11-07
# (AK-3). They are data, not prose, so the checker can enforce them.

DPI = 300
MIN_PAGES = 24            # black ink on white paper
MAX_PAGES = 590           # 8.5x11 black ink on white
MIN_OUTSIDE_IN = 0.25     # no-bleed outside/top/bottom minimum
MIN_LINE_PT = 0.75        # minimum line weight in graphics
MIN_GREY_FILL = 0.10      # grey fills must be >= 10% grayscale

# Gutter is a function of TOTAL page count, and KDP counts every page
# including blanks, rounding odd counts up. Getting this wrong is invisible
# until a reviewer catches it — or doesn't.
GUTTER_TABLE = [
    (24, 150, 0.375),
    (151, 300, 0.500),
    (301, 500, 0.625),
    (501, 700, 0.750),
    (701, 828, 0.875),
]

# Clamp thresholds from the AK-3 measurement: generated pages carry
# compression haze at L=253-254 rather than true white.
WHITE_CLAMP = 250
BLACK_CLAMP = 8


def gutter_for(page_count: int) -> float | None:
    for lo, hi, g in GUTTER_TABLE:
        if lo <= page_count <= hi:
            return g
    return None


@dataclass
class Defect:
    page: str
    check: str
    detail: str

    def __str__(self) -> str:
        where = f"[{self.page}] " if self.page else ""
        return f"{where}{self.check}: {self.detail}"


@dataclass
class Report:
    pages_dir: str
    trim: str
    page_count: int = 0
    required_gutter_in: float | None = None
    expected_px: tuple[int, int] = (0, 0)
    defects: list[Defect] = field(default_factory=list)
    measurements: dict = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return not self.defects

    def fail(self, page: str, check: str, detail: str) -> None:
        self.defects.append(Defect(page, check, detail))


def content_bbox(arr: np.ndarray, thresh: int = 200) -> tuple[int, int, int, int] | None:
    """Bounding box of non-white content. Returns (left, top, right, bottom)."""
    ink = arr < thresh
    cols = np.where(ink.any(axis=0))[0]
    rows = np.where(ink.any(axis=1))[0]
    if cols.size == 0 or rows.size == 0:
        return None
    return int(cols[0]), int(rows[0]), int(cols[-1]), int(rows[-1])


FRAME_RUN = 0.5           # AK-113: a row/column more than half inked across the page is a frame line
FRAME_CLEAR_PX = 30       # text and art must keep 0.1in clear of the frame's inner edge
FRAME_CORNER_PX = 90      # rounded frame corners curve into the clear band; skip that square


def _runs(idx: np.ndarray) -> list[tuple[int, int]]:
    out = []
    for i in idx.tolist():
        if out and i == out[-1][1] + 1:
            out[-1] = (out[-1][0], i)
        else:
            out.append((i, i))
    return out


def find_frame(ink: np.ndarray):
    """Outer and inner edges of a drawn page frame, or None when the page has no frame.

    AK-113: the outermost groups of near-full-length rows and columns. Art inside a frame can also hold a
    long line (a horizon), but it is never outside the frame, so the outermost groups are the frame.
    """
    h, w = ink.shape

    def unbroken(lines: np.ndarray, length: int) -> np.ndarray:
        # a frame line is one unbroken stroke; a grid of boxes adds up to as much ink but in pieces
        keep = []
        for i in np.where(lines.sum(axis=1) > FRAME_RUN * length)[0]:
            v = np.concatenate(([0], lines[i].astype(np.int8), [0]))
            d = np.diff(v)
            if (np.where(d == -1)[0] - np.where(d == 1)[0]).max() > FRAME_RUN * length:
                keep.append(i)
        return np.array(keep, dtype=int)

    rows = _runs(unbroken(ink, w))
    cols = _runs(unbroken(ink.T, h))
    if len(rows) < 2 or len(cols) < 2:
        return None
    (t0, t1), (b0, b1) = rows[0], rows[-1]
    (l0, l1), (r0, r1) = cols[0], cols[-1]
    if b0 - t1 < h * 0.3 or r0 - l1 < w * 0.3:
        return None
    return {"outer": (l0, t0, r1, b1), "inner": (l1 + 1, t1 + 1, r0 - 1, b0 - 1)}


def check_frame(a: np.ndarray, thresh: int = 200) -> list[str]:
    """AK-113: on a framed page, nothing may be drawn outside the frame or within FRAME_CLEAR_PX inside it.

    The safe-area check only measures against the trim, so on 16 Nov a subtitle that ran straight through
    the title page's frame passed Gate 3 and went to print. This measures the pixels, whatever drew them.
    """
    ink = a < thresh
    fr = find_frame(ink)
    if fr is None:
        return []
    out = []
    L, T, R, B = fr["outer"]
    outside = ink.copy()
    outside[T:B + 1, L:R + 1] = False
    n = int(outside.sum())
    if n:
        ys, xs = np.where(outside)
        out.append(f"{n} inked px outside the frame (x {xs.min()}-{xs.max()}, y {ys.min()}-{ys.max()}): "
                   "text or art spills past the border")
    il, it, ir, ib = fr["inner"]
    c = FRAME_CLEAR_PX
    band = np.zeros_like(ink)
    band[it:ib + 1, il:ir + 1] = True
    band[it + c:ib + 1 - c, il + c:ir + 1 - c] = False
    k = FRAME_CORNER_PX
    for y0, x0 in ((it, il), (it, ir + 1 - k), (ib + 1 - k, il), (ib + 1 - k, ir + 1 - k)):
        band[y0:y0 + k, x0:x0 + k] = False
    m = int((ink & band).sum())
    if m:
        ys, xs = np.where(ink & band)
        out.append(f"{m} inked px within {c}px inside the frame (x {xs.min()}-{xs.max()}, y {ys.min()}-{ys.max()}): "
                   "text or art touches or crosses the border")
    return out


def check_pages(pages_dir: str, trim_w: float, trim_h: float) -> Report:
    rep = Report(pages_dir=pages_dir, trim=f"{trim_w}x{trim_h}")
    exp_w, exp_h = round(trim_w * DPI), round(trim_h * DPI)
    rep.expected_px = (exp_w, exp_h)

    exts = (".png", ".jpg", ".jpeg", ".tif", ".tiff")
    files = sorted(f for f in os.listdir(pages_dir) if f.lower().endswith(exts))
    if not files:
        rep.fail("", "pages", f"no image files found in {pages_dir}")
        return rep

    rep.page_count = len(files)

    # ---- book-level checks -------------------------------------------------
    if rep.page_count % 2 != 0:
        rep.fail("", "page count",
                 f"{rep.page_count} pages is odd. KDP rounds up, so the book is "
                 f"really {rep.page_count + 1} pages — add a blank deliberately "
                 "rather than letting KDP decide where it goes")
    if rep.page_count < MIN_PAGES:
        rep.fail("", "page count",
                 f"{rep.page_count} is below KDP's minimum of {MIN_PAGES} — "
                 "this book cannot be published")
    if rep.page_count > MAX_PAGES:
        rep.fail("", "page count",
                 f"{rep.page_count} exceeds {MAX_PAGES} for this trim/ink combination")

    effective = rep.page_count + (rep.page_count % 2)
    gutter = gutter_for(effective)
    rep.required_gutter_in = gutter
    if gutter is None:
        rep.fail("", "gutter", f"no gutter rule covers {effective} pages")
        return rep

    # Minimums must round UP. round() is half-to-even, so round(0.375*300)
    # gives 112px = 0.3733in, silently below KDP's 0.375in floor.
    gutter_px = math.ceil(gutter * DPI)
    outside_px = math.ceil(MIN_OUTSIDE_IN * DPI)

    # Warn loudly about the 150-page cliff: crossing it silently changes the
    # required gutter and invalidates every page already laid out.
    if 140 <= effective <= 150:
        rep.measurements["gutter_cliff_warning"] = (
            f"{effective} pages is within 10 of the 150-page boundary. At 151 "
            f"the required gutter jumps from 0.375in to 0.5in and every page "
            f"must be re-laid out. Do not add designs without re-running this.")

    # ---- per-page checks ---------------------------------------------------
    grey_total = black_total = white_total = px_total = 0
    hashes: dict[str, str] = {}
    tight = []

    for idx, fn in enumerate(files, start=1):
        path = os.path.join(pages_dir, fn)
        recto = (idx % 2 == 1)          # odd pages are right-hand: gutter on the LEFT
        try:
            im = Image.open(path)
        except Exception as e:
            rep.fail(fn, "readable", f"could not open: {e}")
            continue

        w, h = im.size
        if (w, h) != (exp_w, exp_h):
            rep.fail(fn, "dimensions",
                     f"{w}x{h} px, expected {exp_w}x{exp_h} "
                     f"({w / trim_w:.1f} DPI vs required {DPI})")
            continue

        g = im.convert("L")
        a = np.asarray(g)

        # duplicate detection — a repeated page is a real and easy mistake
        # AK-43: a page with no ink at all is a deliberate blank (the back of a
        # single-sided design) and may repeat; that exemption used to come after
        # this check, so every single-sided book failed as "duplicate".
        digest = hashlib.sha1(a.tobytes()).hexdigest()
        if content_bbox(a) is None:
            pass
        elif digest in hashes:
            rep.fail(fn, "duplicate", f"identical to {hashes[digest]}")
        else:
            hashes[digest] = fn

        # ink distribution
        px = a.size
        blk = int((a <= 32).sum())
        wht = int((a >= 223).sum())
        mid = px - blk - wht
        px_total += px; black_total += blk; white_total += wht; grey_total += mid

        # safe-area: content must sit inside the margins, gutter side depends
        # on whether the page is recto or verso
        bbox = content_bbox(a)
        if bbox is None:
            continue  # a deliberate blank page is legal
        for msg in check_frame(a):          # AK-113
            rep.fail(fn, "inside frame", msg)
        l, t, r, b = bbox
        left_req = gutter_px if recto else outside_px
        right_req = outside_px if recto else gutter_px

        side = "recto (gutter left)" if recto else "verso (gutter right)"
        if l < left_req:
            rep.fail(fn, "safe area",
                     f"{side}: content starts {l}px from the left, needs >= {left_req}px "
                     f"({l / DPI:.3f}in vs {left_req / DPI:.3f}in)")
        if (w - 1 - r) < right_req:
            rep.fail(fn, "safe area",
                     f"{side}: content ends {w - 1 - r}px from the right, needs >= {right_req}px")
        if t < outside_px:
            rep.fail(fn, "safe area",
                     f"content starts {t}px from the top, needs >= {outside_px}px")
        if (h - 1 - b) < outside_px:
            rep.fail(fn, "safe area",
                     f"content ends {h - 1 - b}px from the bottom, needs >= {outside_px}px")

        # flag pages that only just clear the margin — these survive the check
        # but will look wrong next to pages with proper breathing room
        slack = min(l - left_req, (w - 1 - r) - right_req, t - outside_px, (h - 1 - b) - outside_px)
        if 0 <= slack < 30:
            tight.append((fn, slack))

    # ---- measured, reported, NOT enforced ----------------------------------
    # AK-3 measured anti-aliasing at ~2.8% on a real page and concluded no
    # binarisation is needed. We report the number so a change shows up,
    # rather than encoding a guess as a hard rule.
    if px_total:
        rep.measurements["ink_coverage_pct"] = round(100 * black_total / px_total, 2)
        rep.measurements["midtone_pct"] = round(100 * grey_total / px_total, 2)
        rep.measurements["white_pct"] = round(100 * white_total / px_total, 2)
        rep.measurements["midtone_note"] = (
            "Anti-aliasing on line edges is expected and fine. A large jump here "
            "means real grey fills crept in — KDP requires grey >= 10% grayscale.")
    if tight:
        rep.measurements["tight_margins"] = [
            {"page": f, "slack_px": int(s)} for f, s in tight]

    return rep


def clamp_page(path: str, out_path: str) -> dict:
    """Remove compression haze without destroying anti-aliasing.

    Do NOT hard-threshold at 128: that would flatten the edge ramps that make
    the curves look smooth, for no print benefit. This only pulls near-white
    to paper white and near-black to solid ink.
    """
    im = Image.open(path).convert("L")
    a = np.asarray(im).copy()
    before_white = int((a == 255).sum())
    a[a >= WHITE_CLAMP] = 255
    a[a <= BLACK_CLAMP] = 0
    after_white = int((a == 255).sum())
    Image.fromarray(a).save(out_path)
    return {"src": path, "out": out_path,
            "pure_white_before_pct": round(100 * before_white / a.size, 2),
            "pure_white_after_pct": round(100 * after_white / a.size, 2)}


def check_cover(rep: "Report", path: str) -> None:
    """AK-8 fix: a cover with no colour fails Gate 3. `path` is a front PNG or a wrap PDF (front = right half)."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from flat_colour import MIN_COLOURFULNESS, colourfulness
    try:
        if path.lower().endswith(".pdf"):
            from pypdf import PdfReader
            page = PdfReader(path).pages[0]
            im = list(page.images)[0].image.convert("RGB")
            w_in = float(page.mediabox.width) / 72
            im = im.crop((im.width - round(im.width * 8.5 / w_in), 0, im.width, im.height))
        else:
            im = Image.open(path).convert("RGB")
    except Exception as e:   # unreadable cover is a defect, not a crash
        rep.fail("cover", "colour", f"could not read {path}: {e}")
        return
    cf = colourfulness(im)
    rep.measurements["cover_colourfulness"] = round(cf, 1)
    if cf < MIN_COLOURFULNESS:
        rep.fail("cover", "colour", f"the front cover has no colour (colourfulness {cf:.1f}, needs "
                 f"{MIN_COLOURFULNESS:g}+). Uncoloured covers disappear in Amazon search; colour it with "
                 f"tools/recolour_cover.py")


def main() -> int:
    ap = argparse.ArgumentParser(description="KDP interior compliance checker (Gate 3)")
    ap.add_argument("pages_dir")
    ap.add_argument("--trim", default="8.5x11", help="trim size in inches, e.g. 8.5x11")
    ap.add_argument("--json", help="write the full report to this path")
    ap.add_argument("--cover", help="also check the cover (front PNG or wrap PDF) has colour")
    args = ap.parse_args()

    m = re.fullmatch(r"\s*([\d.]+)\s*x\s*([\d.]+)\s*", args.trim)
    if not m:
        print(f"bad --trim {args.trim!r}; expected WxH like 8.5x11")
        return 1
    trim_w, trim_h = float(m.group(1)), float(m.group(2))

    rep = check_pages(args.pages_dir, trim_w, trim_h)
    if args.cover:
        check_cover(rep, args.cover)

    print(f"KDP compliance — {rep.pages_dir}")
    print(f"  trim {rep.trim} in   expected {rep.expected_px[0]}x{rep.expected_px[1]} px @ {DPI} DPI")
    print(f"  pages {rep.page_count}   required gutter "
          f"{rep.required_gutter_in if rep.required_gutter_in is not None else '?'} in")
    if rep.measurements:
        print("  measured:")
        for k, v in rep.measurements.items():
            print(f"    {k}: {v}")
    print()

    if rep.passed:
        print(f"PASS — {rep.page_count} pages, no defects.")
    else:
        print(f"FAIL — {len(rep.defects)} defect(s):")
        for i, d in enumerate(rep.defects, 1):
            print(f"  {i:2d}. {d}")

    if args.json:
        payload = asdict(rep)
        payload["passed"] = rep.passed
        payload["verdict"] = "PASS" if rep.passed else "FAIL"   # AK-43: the dashboard's book page reads "verdict"
        with open(args.json, "w") as fh:
            json.dump(payload, fh, indent=2)
        print(f"\nreport -> {args.json}")

    return 0 if rep.passed else 1


if __name__ == "__main__":
    sys.exit(main())
