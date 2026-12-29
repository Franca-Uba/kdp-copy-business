#!/usr/bin/env python3
"""
Flat colour for black line art: "flatting", done the deterministic way.

WHY: the coloured-line-art cover prompt sometimes comes back as plain line art (AK-8 fix,
Love Letters at Hearthside Post: all three FLUX options uncoloured). An uncoloured cover is
near-invisible in Amazon's search grid. Regenerating costs quota and can fail again; colouring
the art we already have keeps the picture the buyer was promised and costs nothing.

HOW (the established comic-colouring method, as in GIMP's "fill by line art detection" and
LazyBrush): find the ink, close tiny gaps in it, label every enclosed area between the lines,
give each area one flat colour, then lay the original lines back over the colours (multiply),
so outlines and their soft edges stay exactly as drawn. Areas that are already coloured
(saturated pixels, e.g. yellow windows) keep their own colour.

Two ways to choose colours:
- seeds: a list of (x, y, colour) points, as fractions of the image size; the area under each
  point gets that colour. Used for a cover a person has looked at (reproducible recipe).
- auto: no seeds. A palette is spread by position and size (sky / ground / big areas / small
  accents). Plainer, but never leaves a cover with no colour.

Also: colourfulness() — Hasler & Suesstrunk (2003) "Measuring colourfulness in natural
images". Below ~15 an image reads as grey; covers in this project measure <10 uncoloured,
>35 coloured (at 160 px search-grid size).
"""
from __future__ import annotations

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage

INK_LUM = 120          # darker than this is line work
SAT_KEEP = 40          # max-min channel spread above this is already-coloured: keep it
GAP_CLOSE = 3          # px: lines closer than this count as touching (closes hairline gaps)
MIN_REGION = 60        # px: smaller specks take their neighbour's colour (the ink)
GRID_PX = 160          # Amazon search-grid thumbnail width
MIN_COLOURFULNESS = 20.0   # below this at grid size a cover reads as uncoloured (ours: <10 vs >35)

WINTER_VALENTINE = {   # warm Valentine/winter palette (cream snow, brick, red hearts, gold windows)
    "sky": (244, 214, 204),
    "ground": (253, 248, 238),
    "big": [(198, 96, 74), (236, 200, 146), (176, 120, 86), (214, 150, 118), (150, 168, 140)],
    "small": [(212, 56, 72), (232, 176, 60), (110, 146, 104), (196, 82, 96), (120, 150, 186)],
}

COSY = {               # the series' own cosy palette (sage, honey, terracotta, cream), for any season
    "sky": (238, 226, 204),
    "ground": (250, 244, 232),
    "big": [(196, 120, 86), (232, 196, 140), (150, 172, 138), (214, 160, 130), (176, 132, 96)],
    "small": [(204, 70, 72), (230, 180, 70), (104, 140, 100), (186, 96, 110), (120, 150, 180)],
}


def colourfulness(im: Image.Image, width: int = GRID_PX) -> float:
    """Hasler-Suesstrunk colourfulness M at search-grid size. Grey/line art ~0-10."""
    im = im.convert("RGB")
    w, h = im.size
    if width and w > width:
        im = im.resize((width, max(1, round(width * h / w))), Image.LANCZOS)
    a = np.asarray(im).astype(np.float32)
    rg = a[..., 0] - a[..., 1]
    yb = 0.5 * (a[..., 0] + a[..., 1]) - a[..., 2]
    return float(np.hypot(rg.std(), yb.std()) + 0.3 * np.hypot(rg.mean(), yb.mean()))


def regions(a: np.ndarray, top: int = 0, cuts=None):
    """Label the areas between the lines. Returns (labels, n, ink, coloured) for rows >= top.
    cuts: [(x1, y1, x2, y2), ...] as fractions: invisible extra walls that close a gap the
    artist left open (e.g. a roof line that stops short of the edge), never drawn."""
    lum = a[..., :3].astype(np.float32) @ np.array([0.299, 0.587, 0.114], np.float32)
    spread = a.max(axis=2).astype(np.int16) - a.min(axis=2).astype(np.int16)
    ink = lum < INK_LUM
    coloured = (spread > SAT_KEEP) & ~ink
    walls = ndimage.binary_dilation(ink, iterations=GAP_CLOSE) if GAP_CLOSE else ink
    if cuts:
        h, w = ink.shape
        wall_im = Image.new("1", (w, h), 0)
        d = ImageDraw.Draw(wall_im)
        for x1, y1, x2, y2 in cuts:
            d.line([(x1 * w, y1 * h), (x2 * w, y2 * h)], fill=1, width=max(3, 2 * GAP_CLOSE + 1))
        walls = walls | np.asarray(wall_im, bool)
    free = ~walls & ~coloured
    free[:top] = False
    labels, n = ndimage.label(free)
    return labels, n, ink, coloured


def _grow(labels: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """Give the pixels under `mask` (dilated line edges) the label of their nearest area."""
    idx = ndimage.distance_transform_edt(labels == 0, return_distances=False, return_indices=True)
    grown = labels[tuple(idx)]
    return np.where(mask, grown, labels)


def auto_seeds(labels: np.ndarray, n: int, palette: dict) -> dict[int, tuple]:
    """Colour per area from position and size only (no picture understanding)."""
    h, w = labels.shape
    sizes = ndimage.sum_labels(np.ones_like(labels), labels, index=np.arange(1, n + 1))
    coms = ndimage.center_of_mass(np.ones_like(labels), labels, index=np.arange(1, n + 1))
    top_touch = set(np.unique(labels[labels.nonzero()[0].min() if labels.any() else 0]).tolist())
    bottom_touch = set(np.unique(labels[-1]).tolist())
    out, bi, si = {}, 0, 0
    order = np.argsort(-sizes)
    for k in order:
        lab = int(k) + 1
        size, (cy, cx) = sizes[k], coms[k]
        if size < MIN_REGION:
            continue
        if lab in top_touch and size > 0.02 * h * w:
            out[lab] = palette["sky"]
        elif lab in bottom_touch and size > 0.02 * h * w:
            out[lab] = palette["ground"]
        elif size > 0.002 * h * w:
            out[lab] = palette["big"][bi % len(palette["big"])]
            bi += 1
        else:
            out[lab] = palette["small"][si % len(palette["small"])]
            si += 1
    return out


def flat_colour(im: Image.Image, seeds=None, palette: dict | None = None, top: int = 0,
                band_tint: tuple | None = None, default: tuple | None = None, cuts=None) -> Image.Image:
    """Colour line art. seeds: [(xf, yf, (r,g,b)), ...] as fractions of the image; areas without a
    seed get `default` (None = leave as drawn). With no seeds, auto colours from `palette`.
    Rows above `top` (the title band) are never filled; `band_tint` tints only their paper-white
    pixels, so title letters keep their exact colours."""
    src = np.asarray(im.convert("RGB"))
    h, w = src.shape[:2]
    labels, n, ink, coloured = regions(src, top, cuts)
    if seeds:
        exact, snapped = {}, {}
        for xf, yf, col in seeds:
            x, y = min(w - 1, int(xf * w)), min(h - 1, int(yf * h))
            lab, target = int(labels[y, x]), exact
            if not lab:   # the point sits on a line: take the nearest area within a few pixels
                r, target = 4 * GAP_CLOSE + 4, snapped
                win = labels[max(0, y - r):y + r + 1, max(0, x - r):x + r + 1]
                ys, xs = np.nonzero(win)
                if len(ys):
                    k = np.argmin((ys - min(y, r)) ** 2 + (xs - min(x, r)) ** 2)
                    lab = int(win[ys[k], xs[k]])
            if lab:
                target[lab] = tuple(col)
        fill = {**snapped, **exact}   # a point that lands inside an area beats one snapped to it
        if default is not None:
            for lab in range(1, n + 1):
                fill.setdefault(lab, tuple(default))
    else:
        fill = auto_seeds(labels, n, palette or WINTER_VALENTINE)

    lut = np.full((n + 1, 3), 255, np.float32)
    has = np.zeros(n + 1, bool)
    for lab, col in fill.items():
        lut[lab], has[lab] = col, True
    # the dilated gap between an area and its ink line takes the area's colour
    edge = (labels == 0) & ~coloured
    edge[:top] = False
    grown = _grow(labels, edge)
    colour = lut[grown]
    paint = has[grown] & ~coloured
    paint[:top] = False

    out = src.astype(np.float32)
    # multiply: line work stays dark, anti-aliased edges stay smooth, white paper takes the colour
    lum = (src.astype(np.float32) @ np.array([0.299, 0.587, 0.114], np.float32))[..., None] / 255.0
    out[paint] = (colour * lum)[paint]
    if band_tint is not None and top:
        band = out[:top]
        paper = np.clip((src[:top].min(axis=2).astype(np.float32) - 200) / 55.0, 0, 1)[..., None]
        out[:top] = band + (np.array(band_tint, np.float32) - band) * paper
    return Image.fromarray(np.clip(out + 0.5, 0, 255).astype(np.uint8))


def is_uncoloured(im: Image.Image, threshold: float = MIN_COLOURFULNESS) -> bool:
    return colourfulness(im) < threshold
