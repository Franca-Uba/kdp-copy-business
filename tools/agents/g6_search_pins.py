#!/usr/bin/env python3
"""G6 Pinterest search pins (AK-72 slice S4): the headline is what people type, not our title.

Why (docs/research/ak-72-marketing-rethink.md, sections 2b and 4): Pinterest is a search
engine, and its own creative guidance says to put the takeaway in the overlay. Our six
week-1 pins all carry the book title as the headline, which nobody searches for, and show
the page on a flat colour card. These pins:

  * headline = a search phrase for this niche ("Cottagecore coloring page"), with the book
    named small underneath;
  * AK-140: the picture is the coloured page itself (marker texture on paper, see
    marketing_assets.page_pin), with NO headline band, table or pencils: the AI editor withdrew
    those pins as template slides with an airbrushed fill. The search phrase is the pin's title;
  * 1000 x 1500, stamped with brand_palette.look_stamp("pinterest_pin").

--n is the number of pins the book should have in the current look (bloom pins count too).

Honest: an illustration of our own page drawn by code (no AI, not a photo), and the phrase
"free" is used only when the book really has a free printable page on the site.

Usage:
  python tools/agents/g6_search_pins.py --manifest out/<book>/marketing/manifest.json
      --concept out/<book>/concept.json [--n 3] [--seed 21] [--free-page]

Appends `pinterest_pin` assets (template "search_table") to the manifest. Idempotent.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time

AGENTS = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.dirname(AGENTS)
sys.path.insert(0, TOOLS)
sys.path.insert(0, AGENTS)
import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

import brand_palette as BP  # noqa: E402
import marketing_assets as M  # noqa: E402
import g6_copy_common as C  # noqa: E402
import g6_creative_intel as I  # noqa: E402
import g6_hands_video as H  # noqa: E402  (art lookup)

TEMPLATE = "search_table"     # name kept (the Director's format mix keys on it); AK-140 changed the picture
MAX_WORDS = 6                      # overlay stays readable at feed width (236 px)


def headlines(profile: dict, free_page: bool) -> list[str]:
    """Search phrases for the overlay, most specific first. Every one must be true of the book."""
    aest = str(profile.get("aesthetic") or "cozy").strip()
    out = []
    if free_page:
        out.append(f"Free {aest} coloring page")
    out += [f"{aest} coloring page", "Bold and easy coloring page", f"{aest} coloring book for adults",
            "Cozy coloring page for adults"]
    seen, keep = set(), []
    for h in out:
        h = " ".join(h.split())
        h = h[0].upper() + h[1:]
        if h.lower() not in seen and len(h.split()) <= MAX_WORDS and not C.medical_claims(h):
            seen.add(h.lower())
            keep.append(h)
    return keep


def site_has_free_page(root: str, slug: str) -> bool:
    """True only when the brand site's source lists a free printable for this book and the PDF
    is there. Anything unreadable means no: a pin must never promise a free page that isn't."""
    try:
        import json
        with open(os.path.join(root, "site", "books.json"), encoding="utf-8") as f:
            books = json.load(f)["books"]
        fp = next(b for b in books if isinstance(b, dict) and b.get("slug") == slug).get("free_page")
        return bool(fp) and os.path.isfile(os.path.join(root, "site", "static", str(fp["pdf"])))
    except Exception:  # noqa: BLE001
        return False


def render(design: "M.Design", headline: str = "", title: str = "", seed: int = 0, style: str = "coloured",
           size: tuple[int, int] = (M.PIN_W, M.PIN_H)) -> Image.Image:
    """AK-140: the coloured page itself (marker texture on paper), no headline band, table or pencils.
    headline/title/style are kept for callers; the search phrase now goes in the pin's title."""
    return M.page_pin(design, seed, size)


def page_shape(path: str) -> float:
    """How far the page's drawing is from the pin's 2:3 shape (0 = same shape). A wide drawing leaves
    empty paper above and below it, which reads as a template card."""
    try:
        a = np.asarray(Image.open(path).convert("L"))
        x0, y0, x1, y1 = M.ink_box(a)
        return abs((x1 - x0) / max(1, y1 - y0) - M.PIN_W / M.PIN_H)
    except Exception:  # noqa: BLE001 - unreadable art sorts last; the render reports it
        return 9.0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--concept", required=True)
    ap.add_argument("--art-dir", default=None)
    ap.add_argument("--n", type=int, default=3)
    ap.add_argument("--seed", type=int, default=21)
    ap.add_argument("--free-page", action="store_true",
                    help="force the 'free' headline (default: only if site/books.json has a free page)")
    ap.add_argument("--root", default=C.REPO)
    a = ap.parse_args(argv)
    manifest, err = C.load_json(a.manifest, "manifest")
    if err or not isinstance(manifest, dict) or not isinstance(manifest.get("assets"), list):
        print("FAILED:", err or "manifest has no assets list")
        return 2
    concept, err = C.load_json(a.concept, "concept")
    if err or not isinstance(concept, dict):
        print("FAILED:", err or "concept is not a JSON object")
        return 2
    base = os.path.dirname(os.path.abspath(a.manifest))
    book = manifest.get("book") if isinstance(manifest.get("book"), dict) else {}
    title = str(book.get("title") or concept.get("title") or "our coloring book")
    slug = book.get("slug", "book")
    exists = [x for x in manifest["assets"] if isinstance(x, dict) and x.get("template") == TEMPLATE
              and os.path.exists(os.path.join(base, str(x.get("path", ""))))]
    manifest["assets"] = [x for x in manifest["assets"]
                          if not (isinstance(x, dict) and x.get("template") == TEMPLATE) or x in exists]
    # AK-140: --n counts every pin of the book in the current look (search and bloom pins); old flat
    # pins stay in the manifest (posts point at them) but the planner skips them, so they don't count.
    mine = [x for x in manifest["assets"] if isinstance(x, dict) and x.get("type") == "pinterest_pin"
            and BP.look_ok(x) and os.path.exists(os.path.join(base, str(x.get("path", ""))))]
    have_heads = [str(x.get("search_phrase") or "").lower() for x in mine]
    have_designs = {d for x in mine for d in (x.get("design_ids") or [])}
    pinned = {d for x in manifest["assets"] if isinstance(x, dict) and x.get("type") == "pinterest_pin"
              for d in (x.get("design_ids") or [])}
    free = a.free_page or site_has_free_page(a.root, slug)
    heads = headlines(I.niche_profile(concept), free)
    # least-used search phrase first (the phrase is the pin's title now, so it may repeat on another page)
    heads = sorted(heads, key=lambda h: have_heads.count(h.lower()))
    sel = manifest.get("selection") if isinstance(manifest.get("selection"), dict) else {}
    cands = sorted((c for c in (sel.get("candidates") or []) if isinstance(c, dict) and c.get("design_id")),
                   key=lambda c: (not c.get("selected"), -float(c.get("score", 0) or 0)))
    designs = [c["design_id"] for c in cands if c["design_id"] not in have_designs]
    art_dirs = [d for d in (a.art_dir, book.get("art_dir"),
                            os.path.join(os.path.dirname(base), "final-art")) if d]
    want = max(0, a.n - len(mine))
    if want:    # AK-140: pages never pinned first, then drawings closest to the pin's shape
        found = {did: next((p for p in (H.find_art(d, did) for d in art_dirs) if p), None) for did in designs}
        rank = {did: i for i, did in enumerate(designs)}
        designs = sorted(designs, key=lambda did: (did in pinned, found[did] is None,
                                                   round(page_shape(found[did]) * 4) if found[did] else 9,
                                                   rank[did]))
    made = 0
    for k in range(min(want, len(designs)) if heads else 0):
        did, head = designs[k], heads[k % len(heads)]
        path = next((p for p in (H.find_art(d, did) for d in art_dirs) if p), None)
        if not path:
            print("FAILED: art not found for", did)
            return 2
        idx = len(mine) + made
        style = "coloured"
        os.makedirs(os.path.join(base, "pins"), exist_ok=True)
        n = idx + 1    # AK-140: never reuse an older pin's file name (posts may still point at it)
        while os.path.exists(os.path.join(base, "pins", f"pin_page_{n:02d}_{did[:40]}.jpg")):
            n += 1
        rel = os.path.join("pins", f"pin_page_{n:02d}_{did[:40]}.jpg")
        t0 = time.time()
        try:
            im = render(M.Design(path, 0), head, title, a.seed + idx, style)
        except Exception as e:  # noqa: BLE001 - one bad page must not lose the manifest
            print(f"FAILED: could not render {did}: {type(e).__name__}: {e}")
            return 2
        im.save(os.path.join(base, rel), quality=90)
        with open(os.path.join(base, rel), "rb") as fh:
            h = hashlib.sha1(fh.read()).hexdigest()[:8]
        desc = (f"{head} from {title}: bold, easy lines and roomy spaces. "
                + ("Print the free page from our site, then see the whole book." if "free" in head.lower()
                   else "One of the pages in the book."))
        manifest["assets"].append({
            "path": rel, "type": "pinterest_pin", "platforms": ["pinterest"],
            "width": im.width, "height": im.height, "duration_s": None,
            "suggested_title": f"{head} | {title}"[:100], "suggested_description": desc[:500],
            "alt_text": (f"A finished page from the coloring book '{title}', coloured in marker on paper, "
                         "with the black outlines of the drawing.")[:500],
            "design_ids": [did], "template": TEMPLATE, "search_phrase": head, "style": style,
            **BP.look_stamp("pinterest_pin"),
            "variant_id": f"{slug}:pinterest_pin:{TEMPLATE}:{did}:{h}",
            "dedupe_group": f"{slug}:{did}", "visual_dhash": f"{M.dhash(im):016x}",
            "provenance": "illustration of the book's real page drawn by code (not a photo, no AI)",
            "render_seconds": round(time.time() - t0, 2),
        })
        made += 1
        print(f"search pin: {rel}  \"{head}\"  (coloured page, {BP.FILL_LOOK})")
    C.atomic_write_json(a.manifest, manifest)
    print(f"search pins: {len(mine)} in the current look kept, {made} made")
    return 0


if __name__ == "__main__":
    sys.exit(main())
