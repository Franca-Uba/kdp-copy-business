#!/usr/bin/env python3
"""Page picker (AK-102): which pages of a book make good videos, and whose turn it is.

Watching every format (15 Nov) showed the same few pages in every post, above all the weak
"wild garlic" page, though the book has 52. This scores every page for composition and hands
pages out in rotation, so the whole book gets used and no page is in more than two posts a week.

Composition score (0-1), from a 512 px copy of the line art. Each part is printed:
  fill     the drawing's bounding box as a share of the page: a clear subject that fills the
           frame reads at phone size. 0 at <=40 %, 1 at >=85 %.
  line     typical stroke width (2 x ink area / outline length), in thousandths of
           the page width: thick lines look bold and fill cleanly. 0 at <=2.5, 1 at >=7.
  float    small ink islands not attached to the main drawing (birds, sparkles, stray leaves).
           1 with none, falling as 1/(1 + n/4).
  space    share of the drawing's area (a 12 x 12 grid over the bounding box) with no ink:
           empty space reads as unfinished. 1 at <=5 % empty, 0 at >=45 %.
  regions  enclosed fillable regions (the colour has somewhere to go): min(n, 40) / 40.
  score  = 0.25 fill + 0.20 line + 0.15 float + 0.20 space + 0.20 regions
Pages below FLOOR are never picked for video (they can still be pins).

Rotation: data/g6/page_rotation.json keeps, per book, the dates each page was used. A week
takes the eligible pages least recently used first, best score breaking ties, so every eligible
page comes round before any page repeats.

Usage:
  python tools/page_picker.py <art_dir> [--top 10]        print the score table
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys

import numpy as np
from PIL import Image
from scipy import ndimage

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROTATION = os.path.join("data", "g6", "page_rotation.json")
WEIGHTS = {"fill": 0.25, "line": 0.20, "float": 0.15, "space": 0.20, "regions": 0.20}
FLOOR = 0.60
MAX_POSTS_PER_PAGE_WEEK = 2
ART_EXT = (".png", ".jpg", ".jpeg")


def _lin(x: float, lo: float, hi: float) -> float:
    return float(min(1.0, max(0.0, (x - lo) / (hi - lo))))


def measure(path: str) -> dict:
    """Raw composition numbers for one page. Raises ValueError for unreadable art."""
    try:
        im = Image.open(path).convert("L")
    except (OSError, ValueError) as e:
        raise ValueError(f"art unreadable: {os.path.basename(path)}: {e}") from e
    im.thumbnail((512, 512), Image.LANCZOS)
    a = np.asarray(im)
    h, w = a.shape
    ink = a < 128
    n_ink = int(ink.sum())
    if n_ink < 0.002 * a.size:
        return {"fill_frac": 0.0, "line_w": 0.0, "floating": 0, "empty_frac": 1.0, "regions": 0,
                "blank": True}
    lab, n = ndimage.label(ink, structure=np.ones((3, 3)))
    areas = np.bincount(lab.ravel())[1:]
    keep = np.flatnonzero(areas >= max(12, 0.0001 * a.size)) + 1
    mask = np.isin(lab, keep) if len(keep) else ink
    ys, xs = np.nonzero(mask)
    y0, y1, x0, x1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
    fill_frac = (y1 - y0) * (x1 - x0) / float(h * w)
    # stroke width: ink area over half its outline length (a line of width w and length L has
    # area w*L and outline ~2L), so it is continuous, not stuck on whole pixels
    edge = ink & ~ndimage.binary_erosion(ink)
    line_w = float(2.0 * n_ink / max(1, int(edge.sum()))) / w * 1000
    # floating islands: sizeable ink components not touching the main drawing (grown by 2 %)
    main = int(np.argmax(areas)) + 1
    grown = ndimage.binary_dilation(lab == main, iterations=max(2, w // 50))
    grown = ndimage.binary_fill_holes(grown)          # a detail drawn inside a shape is not floating
    total_ink = float(areas.sum())
    floating = 0
    for i in keep:
        if i == main:
            continue
        if areas[i - 1] < 0.03 * total_ink and not grown[lab == i].any():
            floating += 1
    # empty cells inside the drawing's box
    cells = 12
    sub = ink[y0:y1, x0:x1]
    hh, ww = sub.shape
    empty = 0
    for r in range(cells):
        for c in range(cells):
            blk = sub[r * hh // cells:(r + 1) * hh // cells, c * ww // cells:(c + 1) * ww // cells]
            if blk.size and blk.mean() < 0.004:
                empty += 1
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import marketing_assets as M  # noqa: E402  (shared region labelling)
    regions = M.count_fillable_regions(M.clamp(a))
    return {"fill_frac": round(fill_frac, 3), "line_w": round(line_w, 2), "floating": floating,
            "empty_frac": round(empty / cells ** 2, 3), "regions": int(regions), "blank": False}


def score(m: dict) -> dict:
    if m.get("blank"):
        parts = {k: 0.0 for k in WEIGHTS}
    else:
        parts = {"fill": _lin(m["fill_frac"], 0.40, 0.85),
                 "line": _lin(m["line_w"], 2.5, 7.0),
                 "float": 1.0 / (1.0 + m["floating"] / 4.0),
                 "space": 1.0 - _lin(m["empty_frac"], 0.05, 0.45),
                 "regions": min(m["regions"], 40) / 40.0}
        if m["regions"] == 0:      # nothing enclosed: a fill animation has nowhere to go
            parts["regions"] = 0.0
    total = sum(WEIGHTS[k] * v for k, v in parts.items())
    if not m.get("blank") and m["regions"] == 0:
        total = 0.0                # no enclosed region: a colour-fill video has nothing to fill
    return {"score": round(total, 3), "parts": {k: round(v, 2) for k, v in parts.items()}}


def list_art(art_dir: str) -> list[str]:
    if not art_dir or not os.path.isdir(art_dir):
        return []
    return sorted(os.path.join(art_dir, f) for f in os.listdir(art_dir) if f.lower().endswith(ART_EXT))


def score_book(art_dir: str) -> list[dict]:
    """Every page, best first. Unreadable pages are listed with an error and score 0."""
    rows = []
    for p in list_art(art_dir):
        did = os.path.splitext(os.path.basename(p))[0]
        try:
            m = measure(p)
            s = score(m)
            rows.append({"design_id": did, "path": p, **s, "raw": m,
                         "eligible": s["score"] >= FLOOR and m["regions"] > 0})
        except ValueError as e:
            rows.append({"design_id": did, "path": p, "score": 0.0, "parts": {}, "raw": {},
                         "eligible": False, "error": str(e)})
    return sorted(rows, key=lambda r: -r["score"])


def load_rotation(root: str = REPO) -> dict:
    try:
        with open(os.path.join(root, ROTATION), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def record_use(slug: str, design_id: str, day: str, root: str = REPO) -> None:
    d = load_rotation(root)
    book = d.setdefault(slug, {})
    if not isinstance(book, dict):
        book = d[slug] = {}
    book.setdefault(design_id, [])
    if day not in book[design_id]:
        book[design_id].append(day)
    path = os.path.join(root, ROTATION)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def pick(rows: list[dict], n: int, slug: str, rotation: dict | None = None) -> list[dict]:
    """The next n eligible pages in rotation: never-used first, then least recently used;
    within the same last-use date, the better score first."""
    used = (rotation or {}).get(slug) or {}
    used = used if isinstance(used, dict) else {}

    def last(did: str) -> str:
        v = used.get(did)
        return max(v) if isinstance(v, list) and v else ""

    elig = [r for r in rows if r.get("eligible")]
    return sorted(elig, key=lambda r: (last(r["design_id"]), -r["score"]))[:max(0, n)]


def table(rows: list[dict]) -> str:
    out = [f"{'score':>5} {'fill':>4} {'line':>4} {'flt':>4} {'spc':>4} {'reg':>4}  "
           f"{'box%':>4} {'w':>5} {'isl':>3} {'emp%':>4} {'n':>3}  page"]
    for r in rows:
        p, m = r.get("parts") or {}, r.get("raw") or {}
        if r.get("error"):
            out.append(f"{0:5.2f}  ERROR {r['error']}")
            continue
        out.append(f"{r['score']:5.2f} {p['fill']:4.2f} {p['line']:4.2f} {p['float']:4.2f} "
                   f"{p['space']:4.2f} {p['regions']:4.2f}  {100 * m['fill_frac']:4.0f} "
                   f"{m['line_w']:5.2f} {m['floating']:3d} {100 * m['empty_frac']:4.0f} "
                   f"{m['regions']:3d}  {r['design_id'][:44]}{'' if r['eligible'] else '  (not for video)'}")
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("art_dir")
    ap.add_argument("--top", type=int, default=0)
    a = ap.parse_args(argv)
    rows = score_book(a.art_dir)
    if not rows:
        print(f"FAILED: no page art in {a.art_dir}")
        return 2
    print(table(rows[:a.top] if a.top else rows))
    print(f"{sum(r['eligible'] for r in rows)} of {len(rows)} pages eligible for video (score >= {FLOOR})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
