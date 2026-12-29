#!/usr/bin/env python3
"""
Front cover in, print-ready KDP paperback wrap PDF out (back + spine + front),
and a checker for any wrap PDF, however it was made.

    python tools/cover_wrap.py spec  --pages 100
    python tools/cover_wrap.py build front.png --pages 100 --concept concept.json --out cover-wrap.pdf
    python tools/cover_wrap.py check cover-wrap.pdf --pages 100

`build` exits 1 and writes nothing if the front cover would not print properly.
`check` exits 1 if the PDF does not match KDP's size for that page count.

KDP SPEC  (read on kdp.amazon.com on 2026-11-07; the pages carry no revision date)
  G201953020 "Create a Paperback Cover":
    spine (white paper)  = pages x 0.002252 in
    bleed                = 0.125 in on top, bottom and outside edges
    cover width          = bleed + back + spine + front + bleed
    cover height         = bleed + trim height + bleed
    text                 >= 0.125 in inside the trim lines; minimum 7 pt
    spine text           only with at least 79 pages (G201857950 says "more than
                         79"); we require 80. Keep >= 0.0625 in from each spine edge.
    fold variance        0.0625 in either side of each fold line
    file                 one PDF with back, spine and front as one image, 300 DPI
                         minimum, images in CMYK, flattened, <= 40 MB recommended
                         (650 MB hard limit)
  G201857950 "Paperback Submission Guidelines":
    anything not meant to be trimmed off >= 0.25 in from the outside edge.
    We use the stricter 0.25 in everywhere.
  G5HDYGP4BXLX4RUW "Barcodes":
    2 x 1.2 in (minimum 1.4 x 0.8), at least 0.25 in from the spine and the trim,
    with nothing printed in that space.

The INTERIOR has no bleed (AK-3). The COVER always has bleed. They are different
files with different rules.

Front covers come from Canva at 2550 x 3300 (8.5 x 11 at 300 DPI, no bleed). We
add the bleed by mirroring the edge pixels outward. Nothing is scaled or
cropped, so the title stays exactly where the designer put it.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import textwrap

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cover_gate import upscale_factor  # noqa: E402  (same folder)
from flat_colour import MIN_COLOURFULNESS, colourfulness  # noqa: E402  AK-8 fix: no-colour check

try:
    from PIL import Image, ImageDraw, ImageFont
    import numpy as np
except ImportError:
    sys.exit("Needs pillow and numpy:  pip install -r requirements.txt")

DPI = 300
TRIM_W, TRIM_H = 8.5, 11.0
BLEED = 0.125
SAFE = 0.25                 # G201857950, stricter than the 0.125 text rule
SPINE_GAP = 0.0625          # text to spine edge, and fold variance
SPINE_TEXT_MIN_PAGES = 80
MIN_TEXT_PT = 7
BARCODE_W, BARCODE_H = 2.0, 1.2
PAPER = {"white": 0.002252, "cream": 0.0025}
KDP_PAGES = (24, 590)       # 8.5x11, black ink, white paper (G201857950)
PRODUCT_PAGES = (100, 110)  # our spec: flat print cost band (HANDOVER §3)
MAX_UPSCALE_FAIL = 4.0      # blown up more than this = soft print, refuse
MAX_UPSCALE_WARN = 2.0
SIZE_TOL_IN = 0.01          # how far a checked PDF may be from the spec size

FRONT_PX = (round(TRIM_W * DPI), round(TRIM_H * DPI))                       # 2550 x 3300
FRONT_BLEED_PX = (round((TRIM_W + BLEED) * DPI), round((TRIM_H + 2 * BLEED) * DPI))  # 2588 x 3375


# ---------------------------------------------------------------- geometry

def spine_in(pages: int, paper: str = "white") -> float:
    return pages * PAPER[paper]


def geometry(pages: int, paper: str = "white") -> dict:
    """Every boundary in inches, measured from the left edge of the bleed."""
    s = spine_in(pages, paper)
    g = {
        "pages": pages, "paper": paper, "spine": s,
        "width": 2 * BLEED + 2 * TRIM_W + s,
        "height": 2 * BLEED + TRIM_H,
        "back_x0": BLEED, "back_x1": BLEED + TRIM_W,
        "spine_x0": BLEED + TRIM_W, "spine_x1": BLEED + TRIM_W + s,
        "front_x0": BLEED + TRIM_W + s, "front_x1": BLEED + 2 * TRIM_W + s,
        "trim_y0": BLEED, "trim_y1": BLEED + TRIM_H,
    }
    g["spine_text_room"] = s - 2 * SPINE_GAP
    # barcode: bottom-right of the back cover, SAFE from spine and bottom trim
    g["barcode"] = (g["back_x1"] - SAFE - BARCODE_W, g["trim_y1"] - SAFE - BARCODE_H,
                    g["back_x1"] - SAFE, g["trim_y1"] - SAFE)
    return g


def px(v: float) -> int:
    return int(round(v * DPI))


def spec_lines(pages: int, paper: str = "white") -> list[str]:
    g = geometry(pages, paper)
    room_pt = g["spine_text_room"] * 72
    return [
        f"{pages} pages, {paper} paper, 8.5 x 11 in trim",
        f"  spine        {g['spine']:.4f} in  ({g['spine'] * DPI:.1f} px)",
        f"  full cover   {g['width']:.4f} x {g['height']:.4f} in  "
        f"= {px(g['width'])} x {px(g['height'])} px at {DPI} DPI",
        f"  bleed        {BLEED} in on every outside edge (the interior has none)",
        f"  safe zone    {SAFE} in inside every trim line",
        f"  spine text   {'allowed' if pages >= SPINE_TEXT_MIN_PAGES else 'NOT allowed'}"
        f" (>= {SPINE_TEXT_MIN_PAGES} pages); text band {g['spine_text_room']:.4f} in"
        f" = {room_pt:.1f} pt tall after {SPINE_GAP} in each side",
        f"  barcode box  {BARCODE_W} x {BARCODE_H} in, back cover bottom-right, "
        f"{SAFE} in from spine and bottom trim; leave it empty",
    ]


# ---------------------------------------------------------------- fonts

FONTS = {
    "serif-bold": ["C:/Windows/Fonts/georgiab.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
                   "/Library/Fonts/Georgia Bold.ttf"],
    "serif": ["C:/Windows/Fonts/georgia.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
              "/Library/Fonts/Georgia.ttf"],
}


def font(kind: str, size_px: int):
    for p in FONTS[kind]:
        if os.path.exists(p):
            return ImageFont.truetype(p, size_px)
    sys.exit(f"no {kind} font found; tried {FONTS[kind]}")


def pt_to_px(pt: float) -> int:
    return round(pt / 72 * DPI)


# ---------------------------------------------------------------- front checks

def load_front(path: str, problems: list, warnings: list):
    """Return the front with bleed on top, bottom and outside edge, or None."""
    im = Image.open(path)
    im.load()
    im = im.convert("RGB")
    w, h = im.size
    ratio = w / h
    trim_ratio, bleed_ratio = TRIM_W / TRIM_H, (TRIM_W + BLEED) / (TRIM_H + 2 * BLEED)

    if abs(ratio - trim_ratio) <= 0.004:
        kind, need = "trim", FRONT_PX
    elif abs(ratio - bleed_ratio) <= 0.004:
        kind, need = "bleed", FRONT_BLEED_PX
    else:
        problems.append(
            f"front is {w}x{h} (shape {ratio:.4f}). A front cover must be 8.5x11 "
            f"(shape {trim_ratio:.4f}, e.g. 2550x3300) or 8.625x11.25 with bleed "
            f"(shape {bleed_ratio:.4f}). Not cropping or stretching it: that would cut "
            f"or squash the title. Re-export from Canva as US Letter portrait.")
        return None

    if w < need[0]:
        problems.append(
            f"front is {w}x{h}: only {w / ((TRIM_W + (BLEED if kind == 'bleed' else 0))):.0f} DPI. "
            f"KDP needs {DPI} DPI, i.e. at least {need[0]}x{need[1]}. Export from Canva at "
            f"{need[0]}x{need[1]}.")
        return None

    scale = upscale_factor(im)
    if scale > MAX_UPSCALE_FAIL:
        problems.append(
            f"front is {w}x{h} pixels but holds only about {round(w / scale)}px of real detail "
            f"(enlarged ~{scale:g}x). It would print blurred. Regenerate at full size; "
            f"don't enlarge a thumbnail.")
        return None
    if scale >= MAX_UPSCALE_WARN:
        warnings.append(f"front looks enlarged ~{scale:g}x from smaller art; it may print soft. "
                        f"Look at it at 100% before using it.")

    cf = colourfulness(im)
    if cf < MIN_COLOURFULNESS:
        problems.append(
            f"front has no colour (colourfulness {cf:.1f}, needs {MIN_COLOURFULNESS:g}+ at search-grid size). "
            f"An uncoloured line-art cover disappears among coloured ones in Amazon search. Colour it first: "
            f"python tools/recolour_cover.py FRONT.png --out FRONT-coloured.png")
        return None

    if (w, h) != need:
        im = im.resize(need, Image.LANCZOS)   # only ever a downsample here

    if kind == "trim":
        b = (FRONT_BLEED_PX[0] - FRONT_PX[0], (FRONT_BLEED_PX[1] - FRONT_PX[1]) // 2)
        a = np.asarray(im)
        a = np.pad(a, ((b[1], FRONT_BLEED_PX[1] - FRONT_PX[1] - b[1]), (0, b[0]), (0, 0)),
                   mode="symmetric")
        im = Image.fromarray(a)
    return im, kind


def edge_detail(front_trim: np.ndarray) -> dict:
    """Share of pixels in each 0.25 in band inside the trim that are on a
    hard edge (text, outlines). A title or border sitting in the band shows up
    here. So does full-bleed artwork, which is fine; that is why this only
    warns and the preview is what you judge."""
    g = front_trim.astype(np.int16)
    mag = np.zeros(g.shape, dtype=np.int16)
    mag[:, 1:] = np.abs(np.diff(g, axis=1))
    mag[1:, :] = np.maximum(mag[1:, :], np.abs(np.diff(g, axis=0)))
    hard = mag > 60
    b, seg = px(SAFE), px(0.5)
    h, w = hard.shape

    def worst(strip):
        # densest half-inch piece of the band: a short title running off one
        # edge is diluted to nothing if the whole 11 in band is averaged
        # (that version missed it in AK-19's broken-input test)
        n = strip.shape[0] // seg
        return float(strip[:n * seg].reshape(n, seg, -1).mean(axis=(1, 2)).max())

    return {
        "top": worst(hard[:b, :].T), "bottom": worst(hard[h - b:, :].T),
        "outside": worst(hard[:, w - b:]), "spine side": worst(hard[:, :b]),
    }


EDGE_WARN = 0.01    # 1% of a half-inch piece on hard edges; plain backgrounds measure ~0


# ---------------------------------------------------------------- build

def to_cmyk(im: Image.Image) -> Image.Image:
    """RGB -> CMYK with full black generation, so black prints as black ink only
    instead of 300% C+M+Y. KDP asks for CMYK and no colour profile."""
    a = np.asarray(im.convert("RGB")).astype(np.int32)
    k = 255 - a.max(axis=2)
    d = np.maximum(255 - k, 1)[..., None]
    cmy = ((255 - a - k[..., None]) * 255 + d // 2) // d
    out = np.concatenate([cmy, k[..., None]], axis=2).astype(np.uint8)
    return Image.fromarray(out, "CMYK")


def wrap_text(draw, text, fnt, max_w_px):
    words, lines, cur = text.split(), [], ""
    for wd in words:
        t = (cur + " " + wd).strip()
        if draw.textlength(t, font=fnt) <= max_w_px:
            cur = t
        else:
            lines.append(cur)
            cur = wd
    if cur:
        lines.append(cur)
    return lines


def contrast_colour(bg):
    lum = 0.299 * bg[0] + 0.587 * bg[1] + 0.114 * bg[2]
    return (30, 40, 30) if lum > 140 else (250, 246, 236)


def build(args) -> int:
    problems, warnings = [], []
    lo, hi = KDP_PAGES
    if not (lo <= args.pages <= hi):
        problems.append(f"{args.pages} pages is outside KDP's {lo}-{hi} for this trim and paper.")
    elif not (PRODUCT_PAGES[0] <= args.pages <= PRODUCT_PAGES[1]):
        warnings.append(f"{args.pages} pages is outside our product spec "
                        f"{PRODUCT_PAGES[0]}-{PRODUCT_PAGES[1]} (print cost rises past 110).")
    if args.pages % 2:
        problems.append(f"{args.pages} is odd; a printed book always has an even page count. "
                        f"Use the page count of the final interior PDF.")

    loaded = load_front(args.front, problems, warnings) if os.path.exists(args.front) else None
    if not os.path.exists(args.front):
        problems.append(f"front cover not found: {args.front}")

    concept = {}
    if args.concept:
        with open(args.concept, encoding="utf-8") as fh:
            concept = json.load(fh)
    title = args.title or concept.get("title", "")
    blurb = args.back_text if args.back_text is not None else concept.get("description", "")
    blurb = blurb.split("\n- ")[0].strip()        # prose only; bullets are for Amazon

    from marketing_assets import medical_claims   # one list of banned wording, shared
    bad = medical_claims(" ".join([title, blurb]))
    if bad:
        problems.append(f"cover text contains health-claim wording {bad}. Not allowed (CLAUDE.md).")

    if problems or loaded is None:
        report(problems, warnings, None)
        return 1
    front, kind = loaded

    g = geometry(args.pages, args.paper)
    W, H = px(g["width"]), px(g["height"])
    canvas_rgb = None

    # background for back and spine: the colour along the front's outer border
    fa = np.asarray(front)
    rim = np.concatenate([fa[:12].reshape(-1, 3), fa[-12:].reshape(-1, 3),
                          fa[:, -12:].reshape(-1, 3)])
    bg = tuple(int(v) for v in np.median(rim, axis=0))
    ink = contrast_colour(bg)

    canvas_rgb = Image.new("RGB", (W, H), bg)
    fx = W - FRONT_BLEED_PX[0]               # front + its outside bleed is flush right
    canvas_rgb.paste(front, (fx, 0))
    d = ImageDraw.Draw(canvas_rgb)

    # the front's trim box, from the pasted image (not the float geometry), for checks
    front_trim = np.asarray(front.convert("L"))[
        (FRONT_BLEED_PX[1] - FRONT_PX[1]) // 2:(FRONT_BLEED_PX[1] - FRONT_PX[1]) // 2 + FRONT_PX[1],
        :FRONT_PX[0]]
    ed = edge_detail(front_trim)
    for side in ("top", "bottom", "outside", "spine side"):
        if ed[side] > EDGE_WARN:
            warnings.append(
                f"front: hard edges (text or outlines) within {SAFE} in of the {side} edge "
                f"(up to {ed[side]:.1%} of a half-inch piece of that band). If that is a title or a border it may be cut "
                f"or wrap onto the {'spine' if side == 'spine side' else 'trim'}. Background art "
                f"is fine. Check the guides preview.")

    placed = []   # every text box we draw, in inches, so it can be checked

    # ---- spine text
    if args.spine_text is not None:
        spine_title = args.spine_text
    else:
        spine_title = title.upper()
    if spine_title:
        if args.pages < SPINE_TEXT_MIN_PAGES:
            warnings.append(f"no spine text: KDP prints it only from {SPINE_TEXT_MIN_PAGES} pages "
                            f"(this book has {args.pages}).")
        else:
            room = px(g["spine_text_room"])
            size = room
            f = font("serif-bold", size)
            # shrink until the real ink height fits the band and the length fits the trim
            while size > 1:
                f = font("serif-bold", size)
                bb = d.textbbox((0, 0), spine_title, font=f)
                if bb[3] - bb[1] <= room and bb[2] - bb[0] <= px(TRIM_H - 2 * SAFE):
                    break
                size -= 1
            if size < pt_to_px(MIN_TEXT_PT):
                warnings.append(
                    f"no spine text: the spine is {g['spine']:.4f} in, which leaves "
                    f"{g['spine_text_room'] * 72:.1f} pt for text after {SPINE_GAP} in each side; "
                    f"KDP's minimum text size is {MIN_TEXT_PT} pt.")
            else:
                bb = d.textbbox((0, 0), spine_title, font=f)
                tw, th = bb[2] - bb[0], bb[3] - bb[1]
                strip = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
                ImageDraw.Draw(strip).text((-bb[0], -bb[1]), spine_title, font=f, fill=ink)
                strip = strip.rotate(-90, expand=True)     # reads top to bottom (US)
                cx = (g["spine_x0"] + g["spine_x1"]) / 2
                x0 = round(cx * DPI - strip.size[0] / 2)
                y0 = round(H / 2 - strip.size[1] / 2)
                canvas_rgb.paste(strip, (x0, y0), strip)
                placed.append(("spine title", x0 / DPI, y0 / DPI,
                               (x0 + strip.size[0]) / DPI, (y0 + strip.size[1]) / DPI, "spine"))

    # ---- back cover: title + blurb, clear of the barcode box
    bx0, bx1 = g["back_x0"] + SAFE + 0.5, g["back_x1"] - SAFE - 0.5
    y = g["trim_y0"] + SAFE + 1.0
    if title:
        ft = font("serif-bold", pt_to_px(30))
        for line in wrap_text(d, title, ft, px(bx1 - bx0)):
            bb = d.textbbox((0, 0), line, font=ft)
            x = px((bx0 + bx1) / 2) - (bb[2] - bb[0]) // 2
            d.text((x - bb[0], px(y) - bb[1]), line, font=ft, fill=ink)
            placed.append(("back title", x / DPI, y, (x + bb[2] - bb[0]) / DPI,
                           y + (bb[3] - bb[1]) / DPI, "back"))
            y += (bb[3] - bb[1]) / DPI + 0.15
        y += 0.35
    if blurb:
        fb = font("serif", pt_to_px(13))
        lh = pt_to_px(13) * 1.45 / DPI
        limit = g["barcode"][1] - 0.4
        for para in [p for p in blurb.split("\n") if p.strip()]:
            for line in wrap_text(d, para, fb, px(bx1 - bx0)):
                if y + lh > limit:
                    warnings.append("back text was cut short: it would run into the barcode area.")
                    break
                bb = d.textbbox((0, 0), line, font=fb)
                d.text((px(bx0) - bb[0], px(y)), line, font=fb, fill=ink)
                placed.append(("back text", bx0, y, bx0 + (bb[2] - bb[0]) / DPI, y + lh, "back"))
                y += lh
            else:
                y += lh * 0.6
                continue
            break

    # barcode area: solid white, empty; KDP prints the barcode here
    bc = g["barcode"]
    d.rectangle([px(bc[0]), px(bc[1]), px(bc[2]), px(bc[3])], fill=(255, 255, 255))

    problems += check_boxes(placed, g)
    if problems:
        report(problems, warnings, None)
        return 1

    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    cmyk = to_cmyk(canvas_rgb)
    # page size = exact KDP inches; pixel count is rounded, so DPI is ~300.0 per axis
    cmyk.save(args.out, "PDF", dpi=(W / g["width"], H / g["height"]), quality=95)
    prev = args.preview or os.path.splitext(args.out)[0] + "-guides.png"
    guides(canvas_rgb, g).save(prev)

    ok, msgs = check_pdf(args.out, args.pages, args.paper)
    problems += [m for m in msgs if m.startswith("FAIL")]
    report(problems, warnings, (args.out, prev, g, msgs))
    return 0 if ok and not problems else 1


def check_boxes(placed, g) -> list[str]:
    out = []
    bc = g["barcode"]
    for name, x0, y0, x1, y1, where in placed:
        if where == "spine":
            lo, hi = g["spine_x0"] + SPINE_GAP, g["spine_x1"] - SPINE_GAP
            if x0 < lo - 1 / DPI or x1 > hi + 1 / DPI:
                out.append(f"{name} is in the spine fold zone ({x0:.3f}-{x1:.3f} in; "
                           f"allowed {lo:.3f}-{hi:.3f}).")
        else:
            lo, hi = g["back_x0"] + SAFE, g["back_x1"] - SAFE
            if x0 < lo or x1 > hi:
                out.append(f"{name} is within {SAFE} in of the back cover's trim or spine.")
            if not (x1 <= bc[0] or x0 >= bc[2] or y1 <= bc[1] or y0 >= bc[3]):
                out.append(f"{name} overlaps the barcode area.")
        if y0 < g["trim_y0"] + SAFE or y1 > g["trim_y1"] - SAFE:
            out.append(f"{name} is within {SAFE} in of the top or bottom trim.")
    return out


def guides(im: Image.Image, g: dict) -> Image.Image:
    """Preview with the lines KDP's template shows: trim, folds, safe zones, barcode."""
    v = im.copy()
    d = ImageDraw.Draw(v)
    W, H = v.size

    def vline(x, col, w=3):
        d.line([(px(x), 0), (px(x), H)], fill=col, width=w)

    red, blue, green, mag = (220, 30, 30), (30, 90, 220), (20, 150, 60), (200, 0, 200)
    d.rectangle([px(BLEED), px(g["trim_y0"]), px(g["front_x1"]), px(g["trim_y1"])], outline=red, width=4)
    vline(g["spine_x0"], blue)
    vline(g["spine_x1"], blue)
    for a, b in (("back_x0", "back_x1"), ("front_x0", "front_x1")):
        d.rectangle([px(g[a] + SAFE), px(g["trim_y0"] + SAFE), px(g[b] - SAFE),
                     px(g["trim_y1"] - SAFE)], outline=green, width=3)
    for x in (g["spine_x0"] + SPINE_GAP, g["spine_x1"] - SPINE_GAP):
        vline(x, mag, 1)
    bc = g["barcode"]
    d.rectangle([px(bc[0]), px(bc[1]), px(bc[2]), px(bc[3])], outline=mag, width=4)
    return v


# ---------------------------------------------------------------- check

def check_pdf(path: str, pages: int, paper: str = "white") -> tuple[bool, list[str]]:
    try:
        from pypdf import PdfReader
    except ImportError:
        return False, ["FAIL pypdf is not installed: pip install pypdf"]
    g = geometry(pages, paper)
    msgs = []
    r = PdfReader(path)
    if len(r.pages) != 1:
        msgs.append(f"FAIL {len(r.pages)} pages in the PDF; a KDP cover is one page "
                    f"(back, spine and front as one image).")
    p = r.pages[0]
    w_in, h_in = float(p.mediabox.width) / 72, float(p.mediabox.height) / 72
    if abs(w_in - g["width"]) > SIZE_TOL_IN or abs(h_in - g["height"]) > SIZE_TOL_IN:
        # say which page count this PDF WAS made for, the usual cause
        made_for = round((w_in - 2 * BLEED - 2 * TRIM_W) / PAPER[paper])
        msgs.append(f"FAIL size {w_in:.4f} x {h_in:.4f} in; {pages} pages on {paper} paper needs "
                    f"{g['width']:.4f} x {g['height']:.4f} in. This PDF fits about {made_for} pages: "
                    f"the spine changes with page count, so rebuild with the final page count.")
    else:
        msgs.append(f"ok   size {w_in:.4f} x {h_in:.4f} in (spine {g['spine']:.4f} in)")
    imgs = list(p.images)
    if not imgs:
        msgs.append("FAIL no image on the page")
    for im in imgs:
        iw, ih = im.image.size
        dpi = min(iw / w_in, ih / h_in)
        mode = im.image.mode
        msgs.append(("ok  " if dpi >= DPI - 0.5 else "FAIL") + f" image {iw}x{ih} = {dpi:.1f} DPI")
        msgs.append(("ok  " if mode == "CMYK" else "WARN") + f" colour {mode}"
                    + ("" if mode == "CMYK" else " (KDP asks for CMYK)"))
        front = im.image.convert("RGB")       # AK-8 fix: the front half must be coloured
        front = front.crop((front.width - round(front.width * TRIM_W / w_in), 0, front.width, front.height))
        cf = colourfulness(front)
        msgs.append(("ok  " if cf >= MIN_COLOURFULNESS else "FAIL") + f" front colourfulness {cf:.1f}"
                    + ("" if cf >= MIN_COLOURFULNESS else
                       f" (needs {MIN_COLOURFULNESS:g}+): an uncoloured cover disappears in search"))
    mb = os.path.getsize(path) / 1e6
    msgs.append(("ok  " if mb <= 40 else "WARN" if mb <= 650 else "FAIL") +
                f" file {mb:.1f} MB (KDP: 40 MB recommended, 650 MB limit)")
    return not any(m.startswith("FAIL") for m in msgs), msgs


def report(problems, warnings, done):
    for p in problems:
        print(f"  REFUSED: {p}")
    for w in warnings:
        print(f"  WARNING: {w}")
    if done:
        out, prev, g, msgs = done
        print("\n".join(spec_lines(g["pages"], g["paper"])))
        print("  check of the written PDF:")
        for m in msgs:
            print("    " + m)
        print(f"  wrap PDF   -> {out}\n  guides     -> {prev}  (red trim, blue folds, green safe, "
              f"magenta barcode + spine text band)")


def main() -> int:
    ap = argparse.ArgumentParser(description="KDP paperback wrap cover: spec, build, check")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("spec")
    s.add_argument("--pages", type=int, required=True)
    s.add_argument("--paper", choices=PAPER, default="white")
    b = sub.add_parser("build")
    b.add_argument("front")
    b.add_argument("--pages", type=int, required=True)
    b.add_argument("--paper", choices=PAPER, default="white")
    b.add_argument("--concept", help="concept JSON: title and description")
    b.add_argument("--title")
    b.add_argument("--back-text")
    b.add_argument("--spine-text", help="defaults to the title in capitals; '' for none")
    b.add_argument("--out", required=True)
    b.add_argument("--preview")
    c = sub.add_parser("check")
    c.add_argument("pdf")
    c.add_argument("--pages", type=int, required=True)
    c.add_argument("--paper", choices=PAPER, default="white")
    a = ap.parse_args()

    if a.cmd == "spec":
        print("\n".join(spec_lines(a.pages, a.paper)))
        return 0
    if a.cmd == "check":
        ok, msgs = check_pdf(a.pdf, a.pages, a.paper)
        print("\n".join("  " + m for m in msgs))
        return 0 if ok else 1
    return build(a)


if __name__ == "__main__":
    sys.exit(main())
