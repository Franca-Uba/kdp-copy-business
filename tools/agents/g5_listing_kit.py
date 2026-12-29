"""
G5 Listing Kit (AK-95): a ready-to-upload Amazon listing kit for one book.

A live book with zero reviews needs the on-Amazon basics that lift a new listing: A+ Content,
an Author Central page, a keyword and category check against what was really published, and a
neutral review request in the back matter. No bot touches KDP or Amazon, so this agent stops at
a folder of finished files plus `00-STEPS.md`; the owner uploads by hand.

For `out/<slug>/` it writes `out/<slug>/listing-kit/`:
  a-plus/*.jpg          A+ module images at the exact pixel sizes KDP documents (see
                        docs/research/g5_listing_kit.md), made from the book's own final art,
                        cover palette and coloured previews; RGB JPG under 2 MB each.
  a-plus.md             the text for every module, in the order of the A+ editor, plus alt text.
  author-central.md     a 100-word and a 30-word brand bio and which image to upload.
  author-photo.png      the brand profile picture (brand kit option A).
  keyword-audit.md      the concept's keywords/categories against the handoff title, subtitle,
                        description and categories: duplicate words, banned or risky words,
                        unused slots, and a suggested replacement for every box. No Canopy calls.
  review-request-page.png  a print-ready 2550x3300 back-matter page with neutral wording.
  00-STEPS.md           the exact clicks, in order, for a non-technical reader.
  00-preview.png        every image on one sheet, to look at before uploading.
  kit.json              what was made (sizes, bytes, checks), for the dashboard and tests.

Every customer-facing sentence goes through the project's existing guards (marketing_assets
medical_claims via g2_common.banned_wording, g6_copy_common.UNVERIFIABLE for "hand-drawn"); a
claim anywhere in the book's own text refuses the whole kit rather than writing around it.

Triggered by the go-live step (g6_golive.store_live, a retried "listing_kit" step) the day a book
has a live.json, inside the "KDP Marketing coordinator" task. Also by hand:

    python tools/agents/g5_listing_kit.py build cottagecore-kitchen
    python tools/agents/g5_listing_kit.py all          # every live or handoff-ready book without a kit
    python tools/agents/g5_listing_kit.py status
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parent
REPO = TOOLS.parent
for p in (str(HERE), str(TOOLS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from PIL import Image, ImageDraw, ImageFilter  # noqa: E402

AGENT_ID = "g5_listing_kit"
TICKET = "AK-95"
KIT_DIR = "listing-kit"

# --- Amazon sizes (KDP help GCKLH8V7ULLD5EXY "A+ Content Examples", read 2026-11-15) ----------
# KDP does not resize uploads ("We won't re-size images", G8EP5W6H9CY7T8GS), so we save the
# recommended size exactly and refuse anything under the stated minimum.
SPEC = {
    "overlay": {"module": "Standard Image & Text Overlay", "size": (1940, 600), "min": (970, 300)},
    "three": {"module": "Standard Three Images and Text", "size": (600, 600), "min": (300, 300)},
    "left": {"module": "Standard Single Left Image", "size": (600, 600), "min": (600, 180)},
}
MAX_BYTES = 2_000_000          # A+ Guidelines G4WB7VPPEAREHAAD: "under 2 MB" (examples page says 3 MB)
PRINT_PAGE = (2550, 3300)      # 8.5 x 11 in at 300 dpi, same as compose_interior
MIN_ART_PX = 600               # a page shown 560 px tall must not be upscaled


class KitError(Exception):
    """The kit can't be made honestly; the reason is shown on the dashboard."""


# ------------------------------------------------------------------ guards ----
def _guards():
    import g2_common as G2           # banned_wording = medical (marketing_assets) + health + sales + brands
    import g6_copy_common as CC      # UNVERIFIABLE: hand-drawn, best-seller, award, guarantee
    return G2, CC


# A+ Guidelines (G4WB7VPPEAREHAAD): pricing/promo, time-sensitive words, links, contact details,
# guarantees, environmental claims. Only what g2_common doesn't already catch.
APLUS_EXTRA = [r"\bnew\b", r"\blatest\b", r"\bon sale\b", r"\baffordable\b", r"\bcheap\b", r"\bbonus\b",
               r"\bbuy now\b", r"\badd to cart\b", r"\bget yours\b", r"\bshop with us\b", r"https?://",
               r"\bwww\.", r"\S+@\S+\.\w+", r"\.com\b", r"\beco-?friendly\b", r"\bguarantee\w*\b",
               r"\brefund\w*\b", r"\bfree shipping\b", r"\bchristmas\b", r"\bholiday\w*\b"]
# The review request: neutral only. Never ask for a positive review, never offer anything.
REVIEW_BANNED = [r"\bstars?\b", r"\b5\b", r"\bfive\b", r"\bpositive\b", r"\bgood review\b", r"\bgift\b",
                 r"\breward\w*\b", r"\bin exchange\b", r"\bgiveaway\b", r"\bprize\b", r"\bfree\b",
                 r"\bbonus\b", r"\bdiscount\w*\b", r"\bcoupon\b", r"\bif you (loved|liked|enjoyed)\b"]
KEYWORD_EXTRA = [r"\bnew\b", r"\bon sale\b", r"\bavailable now\b", r"\bkindle\w*\b", r"\bkdp\b", r"\"",
                 r"<[^>]+>"]


def copy_problems(text: str, extra: list[str] = ()) -> list[str]:
    """Every banned or unprovable phrase in `text` (empty list = clean). Raises if a guard is missing."""
    G2, CC = _guards()
    hits = list(G2.banned_wording(text))
    hits += CC.pattern_hits(CC.UNVERIFIABLE, text)
    hits += [m.group(0) for p in extra for m in re.finditer(p, text, re.I)]
    seen, out = set(), []
    for h in hits:
        if h.lower() not in seen:
            seen.add(h.lower())
            out.append(h)
    return out


def guard(label: str, text: str, extra: list[str] = ()) -> str:
    bad = copy_problems(text, extra)
    if bad:
        raise KitError(f"refused: {label} contains {', '.join(repr(b) for b in bad)}")
    return text


# ------------------------------------------------------------------- files ----
def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def atomic_write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def read_metadata(path: Path) -> dict:
    """build_handoff's metadata.yaml is not strict YAML (python reprs, '**'); read only what we need:
    top-level `key: value` scalars and `key:` + `  - item` lists."""
    out, cur = {}, None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    for ln in lines:
        m = re.match(r"^([A-Za-z_][\w]*):\s*(.*)$", ln)
        if m:
            key, val = m.group(1), m.group(2).strip()
            if val:
                out[key], cur = val, None
            else:
                out[key], cur = [], key
        elif cur and re.match(r"^\s+-\s+", ln):
            out[cur].append(re.sub(r"^\s+-\s+", "", ln).strip())
    return out


# ------------------------------------------------------------------- words ----
SMALL = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]


def num(n: int) -> str:
    """A+ Guidelines: spell out numbers under 10."""
    return SMALL[n] if 0 <= n < 10 else str(n)


MINOR = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "of", "on", "or", "the", "to", "with", "per"}


def header_case(s: str) -> str:
    """A+ Guidelines: capitalize each major word in a header."""
    words = s.split()
    return " ".join(w if (i and w.lower() in MINOR) else w[:1].upper() + w[1:] for i, w in enumerate(words))


def word_count(s: str) -> int:
    return len(re.findall(r"[A-Za-z0-9&'’-]+", s))


# ------------------------------------------------------------------- book -----
class Book:
    def has_research(self) -> bool:
        """AK-134: g2_keyword_research.py has written out/<slug>/keyword-research.json for this book."""
        return (self.dir / "keyword-research.json").exists()

    def __init__(self, root: Path, slug: str):
        if not slug or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
            raise KitError(f"unknown book '{slug}': not a book slug")
        self.root, self.slug = root, slug
        self.dir = root / "out" / slug
        if not self.dir.is_dir():
            raise KitError(f"unknown book '{slug}': out/{slug} does not exist")
        cpath = self.dir / "concept.json"
        c = read_json(cpath)
        if not isinstance(c, dict) or not c.get("title"):
            raise KitError(f"concept.json is missing, unreadable or has no title ({cpath.relative_to(root)})")
        self.concept = c
        self.handoff = self.dir / "handoff"
        self.meta = read_metadata(self.handoff / "metadata.yaml")
        self.live = read_json(self.dir / "live.json") if (self.dir / "live.json").exists() else None
        art = self.dir / "final-art"
        if not art.is_dir():
            raise KitError(f"no final art: out/{slug}/final-art is missing")
        self.art = sorted(p for p in art.iterdir() if p.suffix.lower() in (".png", ".jpg", ".jpeg"))
        if len(self.art) < PAGES_NEEDED:
            raise KitError(f"only {len(self.art)} final-art pages; the A+ images use {PAGES_NEEDED} different pages")
        cov = c.get("cover_file") or "cover/cover-final-option-C.png"
        self.cover = self.dir / cov
        if not self.cover.is_file():
            covers = sorted((self.dir / "cover").glob("cover-final*.png")) if (self.dir / "cover").is_dir() else []
            if not covers:
                raise KitError(f"no cover: {cov} is missing and out/{slug}/cover has no cover-final*.png")
            self.cover = covers[0]

    # facts, all from the concept / handoff (never invented)
    @property
    def title(self) -> str:
        return str(self.meta.get("title") or self.concept["title"])

    @property
    def subtitle(self) -> str:
        return str(self.meta.get("subtitle") or self.concept.get("subtitle") or "")

    def plan_for(self, path: Path) -> dict:
        m = re.match(r"^\d+-(\d+)-", path.name)
        n = int(m.group(1)) if m else None
        for row in self.concept.get("page_plan") or []:
            if isinstance(row, dict) and row.get("n") == n:
                return row
        return {}

    @property
    def single_sided(self) -> bool:
        txt = json.dumps([self.concept.get("angle"), self.concept.get("style")]).lower()
        return "single_sided" in txt or "single-sided" in txt


# ------------------------------------------------------------------ images ----
def _brand():
    import brand_kit as B
    return B


def load_page(path: Path) -> Image.Image:
    try:
        im = Image.open(path)
        im.load()
    except (OSError, ValueError) as e:
        raise KitError(f"art page {path.name} can't be read: {e}")
    if min(im.size) < MIN_ART_PX:
        raise KitError(f"art page {path.name} is {im.size[0]}x{im.size[1]} px, too small to show at Amazon's "
                       f"A+ sizes without blurring (needs at least {MIN_ART_PX} px on the short side)")
    return im


def coloured(path: Path, w: int, h: int, seed: int) -> Image.Image:
    import marketing_assets as M
    d = M.Design(str(path), 0)
    return M.coloured_rgb(d, w, h, seed)


def line_art(path: Path, w: int, h: int) -> Image.Image:
    import marketing_assets as M
    a = M.load_art(str(path))
    return a.resize(M.contain_size(*a.size, w, h), Image.LANCZOS).convert("RGB")


def paper_card(art: Image.Image, h: int, pad_frac: float = 0.045) -> Image.Image:
    """A sheet of 8.5x11 paper with the art centred, like the printed page."""
    w = round(h * 8.5 / 11)
    card = Image.new("RGB", (w, h), (255, 255, 255))
    pad = round(h * pad_frac)
    a = art.copy()
    a.thumbnail((w - 2 * pad, h - 2 * pad), Image.LANCZOS)
    card.paste(a, ((w - a.width) // 2, (h - a.height) // 2))
    ImageDraw.Draw(card).rectangle([0, 0, w - 1, h - 1], outline=(214, 208, 190), width=2)
    return card


def paste_shadow(dst: Image.Image, card: Image.Image, xy, angle: float = 0.0, blur: int = 10):
    c = card.convert("RGBA")
    if angle:
        c = c.rotate(angle, resample=Image.BICUBIC, expand=True)
    sh = Image.new("RGBA", c.size, (0, 0, 0, 0))
    sh.putalpha(c.split()[3].point(lambda v: 70 if v else 0))
    sh = sh.filter(ImageFilter.GaussianBlur(blur))
    x, y = xy
    dst.paste(sh, (x + 8, y + 10), sh)
    dst.paste(c, (x, y), c)


def palette_from_cover(cover: Path) -> list[tuple[int, int, int]]:
    """Three soft background tints from the cover, so each book's A+ matches its own cover."""
    B = _brand()
    try:
        im = Image.open(cover).convert("RGB").resize((60, 78))
        q = im.quantize(colors=8, method=Image.Quantize.MEDIANCUT)
        pal = q.getpalette()[:24]
        cols = [tuple(pal[i:i + 3]) for i in range(0, 24, 3)]
        counts = sorted(((c, cols[i]) for c, i in q.getcolors()), reverse=True)
        picked = [col for _n, col in counts if 60 < sum(col) / 3 < 235 and max(col) - min(col) > 30][:3]
    except (OSError, ValueError):
        picked = []
    base = [B.SAGE, B.LAVENDER, B.ORANGE]
    picked = (picked + base)[:3]
    return [tuple(round(c + (255 - c) * 0.72) for c in col) for col in picked]   # pale tint


def img_overlay(book: Book, pages: list[Path]) -> Image.Image:
    """1940x600 background for the text-overlay banner. No text on it (the module adds the
    text box, 70% opaque, over the left side), so the left 40% stays quiet."""
    B = _brand()
    W, H = SPEC["overlay"]["size"]
    im = Image.new("RGBA", (W, H), B.CREAM + (255,))
    d = ImageDraw.Draw(im)
    B.scallops(d, W, H - 56, 28, B.SAGE)
    d.rectangle([0, H - 56, W, H], fill=B.SAGE)
    cover = Image.open(book.cover).convert("RGB")
    ch = 520
    cover_card = cover.resize((round(ch * cover.width / cover.height), ch), Image.LANCZOS)
    # right to left so the cover sits on top; every card stays inside the 1940 px width
    paste_shadow(im, paper_card(line_art(pages[2], 360, 470), 470), (1500, 50), angle=-3)
    for x, p, a, s in ((1250, pages[1], 3, 23), (1000, pages[0], -3, 11)):
        paste_shadow(im, paper_card(coloured(p, 380, 500, s), 500), (x, 36), angle=a)
    # the real cover file, only scaled: never rotated, redrawn or re-lettered (AK-95 review)
    box = (690, 30, 690 + cover_card.width, 30 + ch)
    paste_shadow(im, cover_card, box[:2])
    book.banner_cover_box = box
    return im.convert("RGB")


def img_page(book: Book, page: Path, tint) -> Image.Image:
    """600x600: one real interior page, as large as the square allows (560 px tall)."""
    W, H = SPEC["three"]["size"]
    im = Image.new("RGBA", (W, H), tuple(tint) + (255,))
    card = paper_card(line_art(page, 420, 540), 560, pad_frac=0.03)
    paste_shadow(im, card, ((W - card.width) // 2 - 4, 14), blur=8)
    return im.convert("RGB")


def img_before_after(book: Book, page: Path, tint) -> Image.Image:
    """600x600: the same page, line art on the left half and a coloured preview on the right."""
    B = _brand()
    W, H = SPEC["left"]["size"]
    im = Image.new("RGBA", (W, H), tuple(tint) + (255,))
    h = 560
    w = round(h * 8.5 / 11)
    plain = paper_card(line_art(page, w, h), h, pad_frac=0.03)
    col = paper_card(coloured(page, w, h, 5), h, pad_frac=0.03)
    half = w // 2
    merged = plain.copy()
    merged.paste(col.crop((half, 0, w, h)), (half, 0))
    d = ImageDraw.Draw(merged)
    d.line([(half, 0), (half, h)], fill=B.SAGE_DARK, width=5)
    paste_shadow(im, merged, ((W - w) // 2 - 4, 14), blur=8)
    cr, pos = B.draw_crayon(ImageDraw.Draw(im), W // 2 + 150, H - 60, 190, 34, 18, B.ORANGE, B.TERRACOTTA, 4)
    im.paste(cr, pos, cr)
    return im.convert("RGB")


def img_single_sided(book: Book, page: Path, tint) -> Image.Image:
    """600x600: a page with its corner turned up to show the blank back."""
    B = _brand()
    W, H = SPEC["left"]["size"]
    im = Image.new("RGBA", (W, H), tuple(tint) + (255,))
    h = 560
    card = paper_card(coloured(page, round(h * 8.5 / 11), h, 9), h, pad_frac=0.03).convert("RGBA")
    w = card.width
    f = 150                                          # folded corner, bottom right
    mask = Image.new("L", card.size, 255)
    ImageDraw.Draw(mask).polygon([(w - f, h), (w, h - f), (w, h)], fill=0)
    card.putalpha(mask)
    back = Image.new("RGBA", card.size, (0, 0, 0, 0))
    bd = ImageDraw.Draw(back)
    bd.polygon([(w - f, h), (w, h - f), (w - f, h - f)], fill=(250, 248, 240, 255), outline=(190, 184, 166, 255))
    card.alpha_composite(back)
    paste_shadow(im, card, ((W - w) // 2 - 4, 14), blur=8)
    return im.convert("RGB")


def save_jpg(im: Image.Image, path: Path, spec_key: str) -> dict:
    want = SPEC[spec_key]["size"]
    if im.size != want:
        raise KitError(f"{path.name} came out {im.size}, Amazon needs {want}")
    path.parent.mkdir(parents=True, exist_ok=True)
    for q in (92, 86, 80):
        im.convert("RGB").save(path, "JPEG", quality=q, dpi=(300, 300), optimize=True)
        if path.stat().st_size < MAX_BYTES:
            break
    size = path.stat().st_size
    if size >= MAX_BYTES:
        raise KitError(f"{path.name} is {size} bytes, over Amazon's 2 MB limit")
    return {"file": path.name, "w": want[0], "h": want[1], "bytes": size, "module": SPEC[spec_key]["module"]}


def review_page(book: Book, text: dict) -> Image.Image:
    """2550x3300 greyscale. The page itself now lives in tools/review_request.py (AK-134)."""
    import review_request as RR
    try:
        return RR.render(text)
    except RR.ReviewPageError as e:
        raise KitError(str(e))


def _wrap(d, text, f, max_w) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if d.textlength(t, font=f) <= max_w:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def preview_sheet(files: list[tuple[str, Path]], out: Path) -> None:
    W = 2000
    rows, y = [], 20
    B = _brand()
    f = B.font("sans", 26)
    ims = []
    for label, p in files:
        im = Image.open(p).convert("RGB")
        s = min((W - 40) / im.width, 620 / im.height, 1.0)
        im = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS)
        ims.append((label, im))
    # pack: wide images on their own row, squares four to a row
    x, row_h = 20, 0
    for label, im in ims:
        if x + im.width > W - 20:
            y += row_h + 60
            x, row_h = 20, 0
        rows.append((label, im, x, y))
        x += im.width + 30
        row_h = max(row_h, im.height)
    sheet = Image.new("RGB", (W, y + row_h + 80), (245, 242, 232))
    d = ImageDraw.Draw(sheet)
    for label, im, x0, y0 in rows:
        sheet.paste(im, (x0, y0 + 36))
        d.text((x0, y0 + 4), label, font=f, fill=(40, 40, 40))
    sheet.save(out)


# -------------------------------------------------------------------- copy ----
PAGES_NEEDED = 8   # banner 3 + look-inside 3 + before/after 1 + single-sided 1, never the same page twice
SCORE_H = 1100     # every page is measured at this height so line widths compare across pages


def page_score(path: Path) -> dict:
    """Measured evidence for 'Bold & Easy' (AK-95 review): thick lines, one subject that fills the
    frame, few tiny areas. All numbers come from the pixels; nothing is judged by eye.
      line_px   mean stroke width at SCORE_H (ink area / half the ink edge length)
      filled    share of a 6x8 grid over the drawing area that has ink in it (empty space scores low)
      subject   share of all ink in the largest connected drawing (floating bits score low)
      tiny      share of enclosed areas smaller than 0.15% of the page (fiddly detail scores high)"""
    import numpy as np
    from scipy import ndimage
    im = load_page(path).convert("L")
    w = round(im.width * SCORE_H / im.height)
    a = np.asarray(im.resize((w, SCORE_H), Image.LANCZOS)) < 128
    lab0, n0 = ndimage.label(a)
    # drop a drawn border frame: thin ink that spans almost the whole page in both directions
    for i, sl in enumerate(ndimage.find_objects(lab0) if n0 else [], 1):
        spans = (sl[0].stop - sl[0].start) > .9 * a.shape[0] and (sl[1].stop - sl[1].start) > .9 * a.shape[1]
        if spans and (lab0 == i).sum() < 0.02 * a.size:
            a = a & ~(lab0 == i)
    ink = int(a.sum())
    if ink == 0:
        return {"page": path.name, "score": 0.0, "line_px": 0.0, "filled": 0.0, "subject": 0.0, "tiny": 1.0}
    edge = int((a & ~ndimage.binary_erosion(a)).sum())
    line_px = 2.0 * ink / max(edge, 1)
    ys, xs = np.nonzero(a)
    gh, gw = a.shape
    m = round(0.06 * gh)                              # ignore the outer margin
    cells = a[m:gh - m, m:gw - m]
    rows, cols = 8, 6
    ch, cw = cells.shape[0] // rows, cells.shape[1] // cols
    filled = float(np.mean([[cells[r * ch:(r + 1) * ch, c * cw:(c + 1) * cw].mean() > 0.004
                             for c in range(cols)] for r in range(rows)]))
    lab, n = ndimage.label(ndimage.binary_dilation(a, iterations=6))   # strokes of one object touch
    sizes = np.bincount(lab[a].ravel(), minlength=n + 1)[1:] if n else np.array([ink])
    subject = float(sizes.max() / ink)
    white, nw = ndimage.label(~a)
    areas = np.bincount(white.ravel())[1:] if nw else np.array([])
    enclosed = areas[(areas > 20) & (areas < 0.35 * a.size)]
    tiny = float((enclosed < 0.0015 * a.size).mean()) if enclosed.size else 1.0
    return {"page": path.name, "line_px": round(line_px, 2), "filled": round(filled, 3),
            "subject": round(subject, 3), "tiny": round(tiny, 3)}


def score_pages(book: Book) -> list[dict]:
    rows = [page_score(p) for p in book.art]
    top_line = max((r["line_px"] for r in rows), default=1) or 1
    for r in rows:
        r["score"] = round(0.35 * r["line_px"] / top_line + 0.25 * r["filled"] + 0.2 * r["subject"]
                           + 0.2 * (1 - r["tiny"]), 3)
    order = sorted(rows, key=lambda r: -r["score"])
    for i, r in enumerate(order, 1):
        r["rank"] = i
    return rows


def why(r: dict, total: int) -> str:
    return (f"score {r['score']:.2f}, rank {r['rank']} of {total}: lines {r['line_px']:.1f} px thick, "
            f"drawing fills {r['filled']:.0%} of the page, {r['subject']:.0%} of the ink in one subject, "
            f"{r['tiny']:.0%} tiny areas")


def pick_pages(book: Book) -> dict:
    """Eight different pages chosen by measured score (page_score); the look-inside trio comes from
    different sections where the top pages allow it."""
    scores = score_pages(book)
    by_name = {r["page"]: r for r in scores}
    ranked = [p for p in sorted(book.art, key=lambda p: -by_name[p.name]["score"])]
    if len(ranked) < PAGES_NEEDED:
        raise KitError(f"only {len(ranked)} usable pages; the A+ images use {PAGES_NEEDED} different pages")
    three, used_sections = [], set()
    for p in ranked:                                  # best page per section first
        s = book.plan_for(p).get("section") or "?"
        if s not in used_sections and len(three) < 3:
            three.append(p)
            used_sections.add(s)
    for p in ranked:
        if len(three) >= 3:
            break
        if p not in three:
            three.append(p)
    rest = [p for p in ranked if p not in three]
    picks = {"three": three, "before_after": rest[0], "single": rest[1], "banner": rest[2:5]}
    chosen = [p for v in picks.values() for p in (v if isinstance(v, list) else [v])]
    assert len(set(chosen)) == len(chosen) == PAGES_NEEDED
    picks["_scores"] = scores
    return picks


def aplus_text(book: Book, picks: dict) -> list[dict]:
    c = book.concept
    n = int(c.get("design_count") or len(book.art))
    sections = [str(s) for s in (c.get("sections") or [])]
    sub_first = book.subtitle.split(" - ")[0].strip() if book.subtitle else ""
    style = c.get("style") if isinstance(c.get("style"), dict) else {}
    thread = str(c.get("thread") or "").strip()
    mods = []
    head1 = header_case(f"{book.title}: {sub_first}" if sub_first else book.title)
    body1 = f"{num(n).capitalize() if n < 10 else n} designs"
    body1 += (f" in {num(len(sections))} chapters: {', '.join(sections[:-1])}, and {sections[-1]}."
              if len(sections) > 1 else ".")
    if thread:
        body1 += f" {thread}"
    mods.append({"n": 1, "key": "overlay", "module": SPEC["overlay"]["module"], "images": ["01-banner-1940x600.jpg"],
                 "headline": head1, "body": body1,
                 "alt": [f"The {book.title} cover with colored examples and an uncolored page from the book"],
                 "note": "Text overlay: choose the light overlay, text box on the left. The image has no text "
                         "on purpose (KDP: 'Don't add text to your background image')."})
    imgs, alts, heads, bodies = [], [], [], []
    for i, p in enumerate(picks["three"], 1):
        row = book.plan_for(p)
        imgs.append(f"02-page-{i}-600x600.jpg")
        subj = str(row.get("subject") or "A page from the book").rstrip(".")
        heads.append(header_case(str(row.get("section") or f"Page {num(i)}")))
        bodies.append(subj + ".")
        alts.append(f"Uncolored page from the book: {subj.lower()}")
    mods.append({"n": 2, "key": "three", "module": SPEC["three"]["module"], "images": imgs,
                 "headline": "A Look Inside", "body": None, "sub": list(zip(heads, bodies)), "alt": alts,
                 "note": "Real pages from the book, shown exactly as printed (black and white)."})
    lw = str(style.get("line_weight") or "bold outlines").split(",")[0]
    det = str(style.get("detail") or "").split(":")[0]
    body3 = f"Every design uses {lw.lower()}"
    body3 += f" with {det.lower()} detail" if det else ""
    body3 += (". The right half of this picture shows one way to color it; the page in the book is "
              "black and white, ready for your own colors.")
    mods.append({"n": 3, "key": "left", "module": SPEC["left"]["module"], "images": ["03-before-after-600x600.jpg"],
                 "headline": "Bold Lines, Big Shapes", "body": body3,
                 "alt": ["One page from the book, half uncolored and half colored as an example"]})
    if book.single_sided:
        mods.append({"n": 4, "key": "left", "module": SPEC["left"]["module"],
                     "images": ["04-single-sided-600x600.jpg"], "headline": "One Design per Sheet",
                     "body": "Every design is printed on its own page with a blank back, so markers and gel "
                             "pens won't spoil the next picture, and any page can be cut out and framed.",
                     "alt": ["A colored page with its corner turned up to show the blank back"]})
    rows = [("Designs", f"{n}" if n >= 10 else num(n)),
            ("Pages", str(book.meta.get("page_count") or c.get("page_count") or "")),
            ("Page size", str(c.get("trim") or book.meta.get("trim") or "")),
            ("Printing", "Black ink on white paper" + (", one design per sheet, blank back"
                                                      if book.single_sided else "")),
            ("Chapters", ", ".join(sections)),
            ("Line style", str(style.get("line_weight") or "").split(",")[0].capitalize()),
            ("Detail", str(style.get("detail") or "").split(":")[0].capitalize()),
            ("Made for", ", ".join(str(a).capitalize() for a in (c.get("audience") or [])))]
    if c.get("front_matter_pages"):
        rows.append(("Also inside", "A title page and a color test page"))
    rows = [(k, v) for k, v in rows if v and v.strip()]
    mods.append({"n": len(mods) + 1, "key": "specs", "module": "Standard Technical Specifications",
                 "images": [], "headline": "Inside the Book", "rows": rows, "alt": []})
    return mods


def attach_reasons(book: Book, mods: list[dict], picks: dict) -> None:
    """Say in a-plus.md why each page was chosen (its measured score), module by module."""
    by_name = {r["page"]: r for r in picks["_scores"]}
    total = len(picks["_scores"])
    pages = {1: picks["banner"], 2: picks["three"], 3: [picks["before_after"]], 4: [picks["single"]]}
    for m in mods:
        if m.get("images") and m["n"] in pages:
            m["why"] = [f"`{p.name}`, {why(by_name[p.name], total)}" for p in pages[m["n"]]]


def file_sha256(path: Path) -> str:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_aplus(mods: list[dict]) -> None:
    for m in mods:
        parts = [m.get("headline") or "", m.get("body") or ""]
        parts += [a for pair in m.get("sub", []) for a in pair] + list(m.get("alt", []))
        parts += [f"{k} {v}" for k, v in m.get("rows", [])]
        guard(f"A+ module {m['n']} ({m['module']})", "\n".join(parts), APLUS_EXTRA)


def aplus_md(book: Book, mods: list[dict]) -> str:
    L = [f"# A+ Content for {book.title}", "",
         "Paste each block into the module of the same number, in this order. Images are in the "
         "`a-plus/` folder; each one is already the exact size KDP wants (KDP does not resize).", "",
         "Content name: " + f"`{book.title} A+ ({time.strftime('%Y-%m')})`" + "   Language: **English**", ""]
    for m in mods:
        L += [f"## Module {m['n']}: {m['module']}", ""]
        if m.get("note"):
            L += [f"_{m['note']}_", ""]
        for i, img in enumerate(m.get("images", [])):
            alt = m["alt"][i] if i < len(m.get("alt", [])) else ""
            L += [f"- Image {i + 1}: `a-plus/{img}`", f"  - Image keywords / alt text: `{alt}`"]
        for w in m.get("why", []):
            L.append(f"- Page used: {w}")
        if m.get("images"):
            L.append("")
        L += [f"**Headline:** {m['headline']}", ""]
        if m.get("body"):
            L += ["**Body text:**", "", m["body"], ""]
        for i, (h, b) in enumerate(m.get("sub", []), 1):
            L += [f"**Image {i} headline:** {h}  ", f"**Image {i} text:** {b}", ""]
        if m.get("rows"):
            L += ["| Row heading | Row text |", "|---|---|"] + [f"| {k} | {v} |" for k, v in m["rows"]] + [""]
    L += ["## Checked before writing", "",
          "- No medical or health claims, no 'hand-drawn' (the art is AI-generated), no prices, promotions, "
          "reviews, links, contact details, competitors or time words ('new', 'now') (KDP A+ Guidelines).",
          "- Numbers under 10 are spelled out; headers use title case (KDP A+ Guidelines).", ""]
    return "\n".join(L)


def bios(root: Path, book: Book) -> dict:
    titles = []
    for d in sorted((root / "out").iterdir()) if (root / "out").is_dir() else []:
        lv = read_json(d / "live.json")
        if isinstance(lv, dict) and lv.get("title"):
            titles.append(str(lv["title"]))
    if not titles:
        titles = [book.title]
    first = titles[0]
    books_line = (f"Our first book is {first}." if len(titles) == 1
                  else f"Our books include {', '.join(titles[:-1])} and {titles[-1]}.")
    long = ("Kettle & Crayon makes cozy coloring books for grown-ups who like bold, easy lines. "
            "Each book is built around one place and one simple idea, so the pages feel like a small "
            "world you can settle into: a kettle on the range, jam jars cooling on the counter, bread "
            "rising by the window. The designs use thick outlines and large open shapes, so a page can "
            "be finished in one sitting, and they suit beginners and seniors as well as longtime "
            "colorers. Put the kettle on, pick a page and color at your own pace. " + books_line)
    short = ("Kettle & Crayon makes cozy coloring books for grown-ups, with bold, easy lines and large "
             "open shapes. Each book is one small world to settle into. " + books_line)
    for label, t in (("100-word bio", long), ("30-word bio", short)):
        guard(label, t, APLUS_EXTRA)
    return {"long": long, "short": short, "long_words": word_count(long), "short_words": word_count(short)}


def review_text(book: Book) -> dict:
    import review_request as RR
    try:
        return RR.text(book.title)
    except RR.ReviewPageError as e:
        raise KitError(str(e))


# ------------------------------------------------------------ keyword audit ----
STOP = {"a", "an", "and", "the", "of", "for", "with", "to", "in", "on", "by", "at", "or", "&"}
GENERIC = {"book", "books"}   # KDP: "Information common to most items in the category ('book')"


def norm(w: str) -> str:
    w = w.lower().strip("-'’")
    w = {"colouring": "coloring", "colour": "color", "cosy": "cozy", "grown": "grown"}.get(w, w)
    if len(w) > 3 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def tokens(s: str) -> list[str]:
    return [t for t in re.findall(r"[A-Za-z0-9'’-]+", s or "")]


CANDIDATE_NOTE = "candidate, not checked against search data"
FILLER = STOP | {"a", "into", "onto", "from", "by", "beside", "under", "over", "outside", "inside", "every", "each",
                 "little", "some", "few", "its", "your", "you", "is", "are", "be", "being", "on", "at", "up", "down",
                 "one", "same", "single", "simple", "large", "whole", "open", "this", "these", "their", "so",
                 "can", "keeps", "company", "find", "spend", "year", "drawn", "lined", "cooling", "bubbling",
                 "hanging", "packed", "heaped", "crowding", "arranged", "stacked", "labelled", "spread", "tied",
                 "being", "iced", "picture", "scene", "scenes", "page", "pages", "design", "designs", "inside"}


VERBISH = {"through", "suited", "proving", "rising", "drying", "simmering", "shelling", "sorting", "falling",
           "keeps", "follow", "follows", "turned", "finish", "bubbling", "cooling", "hanging", "crowding",
           "foraging", "being", "thick", "bold", "low", "uniform", "outlines", "detail", "shapes", "lines",
           "spoil", "next", "calendar", "order", "won't", "markers", "gel", "pens", "framed", "own", "chapters", "outline"}


def phrase_pool(book: Book, exclude: set[str]) -> list[dict]:
    """Noun phrases that are literally in this book's own text: runs of 1-3 content words between
    filler words, e.g. 'cast iron range', 'strawberry jam'. Scene list first, then description, thread
    and world. Words the Keyword step already ruled 'not true of this book' are left out.
    Returns [{"phrase", "count", "context"}] most frequent first; context = the words around it."""
    c = book.concept
    not_true = set()
    rep = c.get("keyword_report") if isinstance(c.get("keyword_report"), dict) else {}
    for r in rep.get("rejected", []):
        m = re.search(r"not true of this book: \[(.*)\]", str(r.get("why", "")))
        if m:
            not_true |= {norm(w) for w in re.findall(r"'([^']+)'", m.group(1))}
    texts = [str(r.get("subject", "")) for r in c.get("page_plan") or [] if isinstance(r, dict)]
    texts += [str(c.get("description") or ""), str(c.get("thread") or ""), str(c.get("world") or "")]
    found: dict[str, dict] = {}
    for t in texts:
        for chunk in re.split(r"[.,;:!?()\n]+", t):
            ws = [w.lower() for w in tokens(chunk)]
            ctx = {norm(w) for w in ws}
            run: list[str] = []
            for w in ws + ["and"]:                    # "and" flushes the last run
                bad = (norm(w) in FILLER | VERBISH or w.isdigit() or len(w) < 3
                       or (w.endswith("ed") and len(w) > 4))      # scrubbed, knitted, tied: not search nouns
                if not bad and norm(w) not in exclude | not_true:
                    run.append(w)
                    continue
                if len(run) > 1:                          # whole noun phrases only, never a lone word
                    ph = " ".join(run[-3:])
                    e = found.setdefault(ph, {"phrase": ph, "count": 0, "context": set(), "order": len(found)})
                    e["count"] += 1
                    e["context"] |= ctx
                run = []
    pool = sorted(found.values(), key=lambda e: (-e["count"] - (len(e["phrase"].split()) > 1), e["order"]))
    return [e for e in pool if not copy_problems(e["phrase"], KEYWORD_EXTRA)]


def add_candidates(book: Book, boxes: list[dict], exclude: set[str]) -> None:
    """2-3 fuller versions of each box: its kept words plus one noun phrase from the book's own text,
    under 50 characters, no phrase reused across boxes. Phrases from scenes that mention the box's
    words come first. Never presented as researched (CANDIDATE_NOTE)."""
    pool = phrase_pool(book, exclude)
    used: set[str] = set()
    for b in boxes:
        kept = b["suggested"]
        kept_n = {norm(w) for w in tokens(kept)} - STOP
        free = [e for e in pool if e["phrase"] not in used]
        related = [e for e in free if kept_n & e["context"]]
        cands = []
        for e in related + [e for e in free if e not in related]:
            if len(cands) == 3:
                break
            extra = [w for w in e["phrase"].split() if norm(w) not in kept_n]
            text = (kept + " " + " ".join(extra)).strip()
            if not extra or len(text) > 50 or text in cands:
                continue
            cands.append(text)
            used.add(e["phrase"])
        b["candidates"] = cands
        b["candidate_note"] = CANDIDATE_NOTE


def keyword_audit(book: Book) -> dict:
    c = book.concept
    kw = [str(k) for k in (book.meta.get("keywords") or c.get("keywords") or []) if str(k).strip()]
    cats = [str(x) for x in (book.meta.get("categories") or c.get("categories") or [])]
    cat3 = str(book.meta.get("category_3") or c.get("category_3") or "")
    if cat3 and cat3 not in cats:
        cats.append(cat3)
    title_words = {norm(t) for t in tokens(book.title + " " + book.subtitle)} - STOP
    cat_words = set()
    for cpath in cats:
        segs = [s.strip() for s in cpath.split(">")]
        for s in segs[3:] or segs[-1:]:             # past "Books > Crafts, Hobbies & Home > Crafts & Hobbies"
            cat_words |= {norm(t) for t in tokens(s)} - STOP
    issues, boxes, seen_words = [], [], {}
    for i, k in enumerate(kw, 1):
        words = tokens(k)
        dup_title = [w for w in words if norm(w) in title_words]
        dup_cat = [w for w in words if norm(w) in cat_words and norm(w) not in title_words]
        generic = [w for w in words if norm(w) in GENERIC and norm(w) not in title_words]
        repeat = [w for w in words if norm(w) in seen_words and norm(w) not in STOP | title_words | cat_words | GENERIC]
        bad = copy_problems(k, KEYWORD_EXTRA)
        keep = [w for w in words if norm(w) not in title_words | cat_words | GENERIC and w not in repeat]
        for w in words:
            seen_words.setdefault(norm(w), i)
        suggested = " ".join(keep)
        if keep and all(norm(w) in STOP for w in keep):
            suggested = ""
        b = {"box": i, "now": k, "chars": len(k), "dup_title": dup_title, "dup_category": dup_cat,
             "generic": generic, "repeated_from_earlier_box": repeat, "banned_or_risky": bad,
             "suggested": suggested, "chars_freed": len(k) - len(suggested)}
        if len(k) > 50:
            issues.append(f"Box {i} is {len(k)} characters; the box holds 50.")
        if bad:
            issues.append(f"Box {i} has banned or risky words: {', '.join(bad)}.")
        if dup_title:
            issues.append(f"Box {i} repeats title/subtitle words: {', '.join(dup_title)}.")
        if dup_cat:
            issues.append(f"Box {i} repeats category words: {', '.join(dup_cat)}.")
        if generic:
            issues.append(f"Box {i} uses the generic word {', '.join(generic)}.")
        if repeat:
            issues.append(f"Box {i} repeats words from an earlier box: {', '.join(repeat)}.")
        boxes.append(b)
    add_candidates(book, boxes, title_words | cat_words | GENERIC)
    unused = max(0, 7 - len(kw))
    if unused:
        issues.append(f"{unused} of 7 keyword boxes are empty.")
    empty_after = [b["box"] for b in boxes if not b["suggested"]]
    # description in the handoff vs the concept, and the copy rules for it
    desc_file = book.handoff / "description.txt"
    desc = desc_file.read_text(encoding="utf-8").strip() if desc_file.exists() else ""
    concept_desc = str(c.get("description") or "").strip()
    desc_notes = []
    if not desc:
        desc_notes.append("No description.txt in the handoff package, so the published description can't be checked.")
    else:
        if concept_desc and re.sub(r"\s+", " ", desc) != re.sub(r"\s+", " ", concept_desc):
            desc_notes.append("The handoff description differs from the concept's; the handoff one is what was published.")
        bad = copy_problems(desc, [r"\breview\w*\b", r"https?://", r"\bwww\."])
        if bad:
            desc_notes.append(f"Description has banned or risky words: {', '.join(bad)}.")
    title_len = len(book.title) + (len(book.subtitle) + 2 if book.subtitle else 0)
    title_notes = []
    if title_len > 200:
        title_notes.append(f"Title + subtitle is {title_len} characters; KDP's limit is 200.")
    if len(book.title) > 60:
        title_notes.append("Title is over 60 characters; KDP says shoppers skim past long titles.")
    tbad = copy_problems(book.title + " " + book.subtitle, [r"\bnew\b"])
    if tbad:
        title_notes.append(f"Title/subtitle has banned or risky words: {', '.join(tbad)}.")
    checklist = (book.handoff / "00-CHECKLIST.md")
    ck = checklist.read_bytes().decode("utf-8", "ignore") if checklist.exists() else ""
    cat_notes = []
    if len(cats) < 3:
        cat_notes.append(f"Only {len(cats)} categories planned; KDP allows 3.")
    if ck:
        missing = [x for x in cats if not re.search(re.escape(x) + r"\s*(`|\||$)", ck, re.M)]  # whole entry, not a prefix
        for x in missing:
            cat_notes.append(f"'{x.split('>')[-1].strip()}' ({x}) is planned but not in the upload checklist, "
                             "so it was probably never set. Add it in Edit book details (KDP allows 3).")
    return {"keywords": boxes, "unused_slots": unused, "boxes_empty_after_fix": empty_after, "issues": issues,
            "categories": cats, "category_notes": cat_notes, "description_notes": desc_notes,
            "title_chars": title_len, "title_notes": title_notes,
            "issue_count": len(issues) + len(cat_notes) + len(desc_notes) + len(title_notes)}


def audit_md(book: Book, a: dict) -> str:
    L = [f"# Keyword and category check: {book.title}", "",
         "Compares the 7 keyword boxes and categories from the plan with the title, subtitle and "
         "description actually in the handoff package. Rules: KDP help G201298500 (keywords) and "
         "G200652170 (categories); details in docs/research/g5_listing_kit.md. No paid lookups were used.", "",
         f"**{a['issue_count']} things to fix or check.**", ""]
    L += ["## Keyword boxes", "",
          "| Box | Now | Problem | Change it to | Chars freed (of 50) | Fuller options (candidate, not checked against search data) |",
          "|---|---|---|---|---|---|"]
    for b in a["keywords"]:
        probs = []
        if b["dup_title"]:
            probs.append("in title: " + ", ".join(b["dup_title"]))
        if b["dup_category"]:
            probs.append("in category: " + ", ".join(b["dup_category"]))
        if b["generic"]:
            probs.append("generic: " + ", ".join(b["generic"]))
        if b["repeated_from_earlier_box"]:
            probs.append("already used: " + ", ".join(b["repeated_from_earlier_box"]))
        if b["banned_or_risky"]:
            probs.append("banned: " + ", ".join(b["banned_or_risky"]))
        if b["chars"] > 50:
            probs.append(f"{b['chars']} chars (max 50)")
        cands = "<br>".join(f"`{c}`" for c in b.get("candidates", [])) or "(none found in the book's text)"
        L.append(f"| {b['box']} | {b['now']} | {'; '.join(probs) or 'fine'} | "
                 f"{b['suggested'] or '(leave empty for now)'} | {b['chars_freed']} | {cands} |")
    for i in range(len(a["keywords"]) + 1, 8):
        L.append(f"| {i} | (empty) | unused slot | (leave empty for now) | 50 | |")
    L += ["", "Words already in your title, subtitle or categories count for search anyway, so repeating "
          "them in a box wastes space. 'Change it to' keeps only the new words.", "",
          "**Fuller options** use the freed space. Every word in them is already in this book's own scene list, "
          "description or plan, so nothing untrue is added, but they are **candidates, not checked against "
          "search data**: no one has measured whether shoppers type them. Safe choice today: 'Change it to'. "
          "Better choice once the Keyword Scout has checked them: a fuller option."]
    if a["boxes_empty_after_fix"] or a["unused_slots"]:
        L += ["", "Boxes left empty after the fix can take new phrases later, once the Keyword Scout has "
              "checked them."]
    for head, key in (("Categories", "category_notes"), ("Description", "description_notes"),
                      ("Title and subtitle", "title_notes")):
        L += ["", f"## {head}", ""]
        L += [f"- {x}" for x in a[key]] or ["- Nothing to fix."]
    L += ["", "Categories planned:", ""] + [f"- {x}" for x in a["categories"]]
    return "\n".join(L) + "\n"


def steps_md(book: Book, mods: list[dict], a: dict, bio: dict) -> str:
    asin = (book.live or {}).get("asin") or "(your book's ASIN, shown on your Bookshelf)"
    kw_changes = [b for b in a["keywords"] if b["suggested"] != b["now"]]
    L = [f"# Upload the listing kit: {book.title}", "",
         "Everything here is ready. Nothing is uploaded for you: you do these steps in KDP yourself. "
         "Allow about 30 minutes. You can do the three parts on different days.", "",
         f"Book ASIN: **{asin}**", "",
         "Before you start, open `00-preview.png` in this folder to see every picture.", "",
         "## Part 1: A+ Content (the pictures under 'From the Publisher')", "",
         "1. Go to **kdp.amazon.com** and sign in.",
         "2. Click **Marketing** in the top menu.",
         "3. Scroll down to **A+ Content**. Pick **Amazon.com** in the marketplace box, then click "
         "**Manage A+ Content**.",
         "4. Click **Start creating A+ content**.",
         f"5. Content name: type `{book.title} A+`. Language: **English**."]
    n = 6
    for m in mods:
        L.append(f"{n}. Click **Add module** and choose **{m['module']}**.")
        n += 1
        if m["images"]:
            L.append(f"{n}. In that module, click **Click to add image** and upload "
                     + ", then ".join(f"`a-plus/{i}`" for i in m["images"])
                     + ". Paste the alt text for each picture from `a-plus.md`.")
            n += 1
        L.append(f"{n}. Copy the text for module {m['n']} from `a-plus.md` into the boxes.")
        n += 1
    L += [f"{n}. Check the modules are in the same order as `a-plus.md` (use the arrows to move them).",
          f"{n + 1}. Click **Next: Apply ASINs**. Search for **{asin}**, click **Apply ASINs**.",
          f"{n + 2}. Click **Next: Review and Submit**. Look at the mobile preview, then click **Submit for approval**.",
          "", "Amazon checks it and it appears on the book page within 8 business days. If they ask for a "
          "change, they email you; tell the dashboard what they said.", "",
          "## Part 2: Author Central (your author page)", "",
          "1. In KDP, click **Marketing**. Scroll to **Author Central**, pick **Amazon.com**, click **Manage author page**.",
          "2. Click **Join for free** and sign in with your KDP account. If Amazon sends a code, type it in yourself.",
          f"3. Search for your book by its ASIN **{asin}**, click it, then click **Yes, join as \"Kettle & Crayon\"**.",
          "4. Open **Profile** (or **Author page**). Under **Biography**, click Add or Edit and paste the "
          f"**100-word bio** from `author-central.md` ({bio['long_words']} words). Save.",
          "5. Under **Author photo**, upload `author-photo.png` from this folder. Save.",
          "6. Under **Books**, check that the book is listed. If not, use **Add a book** and search the ASIN.",
          "", "The 30-word bio in `author-central.md` is for anywhere that asks for a short one.", "",
          "## Part 3: Keywords and categories (fixes from `keyword-audit.md`)", ""]
    if kw_changes or a["category_notes"]:
        L += ["1. In KDP, click **Bookshelf**. Next to the paperback, click the **...** button and choose "
              "**Edit book details**.",
              "2. Scroll to **Keywords**. Change the boxes like this (blank = clear the box):", ""]
        for b in a["keywords"]:
            if b["suggested"] != b["now"]:
                L.append(f"   - Box {b['box']}: `{b['now']}` → `{b['suggested'] or '(empty)'}`")
        if book.has_research():
            L += ["", "   Real search check (AK-134): `keyword-research.md` in this folder says what Amazon's own search box "
                  "completes for this book's searches, which words shoppers add, and which of them your title already "
                  "has. Read its first table before you change the boxes: if it says no box has search evidence, the "
                  "changes above are still right (they only drop repeated words), but they are not proven to help.", ""]
        else:
            L += ["", "   `keyword-audit.md` also shows fuller options for each box. They are made only from words "
                  "already in the book, but nobody has checked whether shoppers search for them yet, so the "
                  "short version above is the safe one for now.", ""]
        step = 3
        if a["category_notes"]:
            L.append(f"{step}. Under **Categories**, click **Edit categories** and check all three are set:")
            L += [f"   - {c.split('>')[-1].strip()} ({c})" for c in a["categories"]]
            step += 1
        L += [f"{step}. Click **Save and Continue** at the bottom, then **Save and Continue** on the Content page.",
              f"{step + 1}. On the Pricing page, don't change anything. Click **Publish Your Paperback Book**. "
              "This only re-publishes the details; the book stays on sale while it updates (up to 72 hours)."]
    else:
        L.append("Nothing to change.")
    L += ["", "## Part 4: the review page (not now)", "",
          "`review-request-page.png` is a thank-you page for the back of the book. It asks, neutrally, for a "
          "review of any kind. It is **not** added to this book: adding a page changes the page count and "
          "the spine, so the cover would have to be rebuilt and re-uploaded. It is for future books. "
          "Nothing to do here.", "",
          "## When you're done", "",
          "Press **✓ Done** on the dashboard card \"Upload the listing kit\". If Amazon rejected anything, "
          "write what they said in the card instead.", ""]
    return "\n".join(L)


# ------------------------------------------------------------------- build ----
def build(root, slug: str, now: str | None = None) -> dict:
    """Make the kit for one book. Returns {"result": "OK"|"FAILED", "reason", ...}; never half a kit."""
    root = Path(root)
    now = now or now_iso()
    try:
        book = Book(root, slug)
        # refuse on the book's own text first: everything below quotes it
        G2, CC = _guards()
        own = " ".join(str(book.concept.get(k) or "") for k in ("title", "subtitle", "thread", "world", "description"))
        own += " " + json.dumps(book.concept.get("style") or {}) + " " + book.title + " " + book.subtitle
        own += " " + " ".join(str(r.get("subject", "")) for r in book.concept.get("page_plan") or [] if isinstance(r, dict))
        guard("the book's concept text", own)
        picks = pick_pages(book)
        mods = aplus_text(book, picks)
        attach_reasons(book, mods, picks)
        check_aplus(mods)
        bio = bios(root, book)
        rtext = review_text(book)
        audit = keyword_audit(book)
        kit = book.dir / KIT_DIR
        tmp = book.dir / (KIT_DIR + ".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        (tmp / "a-plus").mkdir(parents=True)
        tints = palette_from_cover(book.cover)
        images = [save_jpg(img_overlay(book, picks["banner"]), tmp / "a-plus" / "01-banner-1940x600.jpg", "overlay")]
        for i, p in enumerate(picks["three"], 1):
            images.append(save_jpg(img_page(book, p, tints[(i - 1) % 3]), tmp / "a-plus" / f"02-page-{i}-600x600.jpg",
                                   "three"))
        images.append(save_jpg(img_before_after(book, picks["before_after"], tints[0]),
                               tmp / "a-plus" / "03-before-after-600x600.jpg", "left"))
        if book.single_sided:
            images.append(save_jpg(img_single_sided(book, picks["single"], tints[2]),
                                   tmp / "a-plus" / "04-single-sided-600x600.jpg", "left"))
        for im in images:
            mins = next(v["min"] for v in SPEC.values() if v["module"] == im["module"])
            if im["w"] < mins[0] or im["h"] < mins[1]:
                raise KitError(f"{im['file']} is under Amazon's minimum {mins}")
        (tmp / "a-plus.md").write_text(aplus_md(book, mods), encoding="utf-8")
        photo_src = REPO / "examples" / "brand" / "profile-option-A.png"
        if photo_src.exists():
            shutil.copyfile(photo_src, tmp / "author-photo.png")
        else:
            _brand().option_a(1080).save(tmp / "author-photo.png")
        (tmp / "author-central.md").write_text("\n".join([
            "# Author Central: Kettle & Crayon", "",
            f"## Biography, about 100 words ({bio['long_words']} words, {len(bio['long'])} characters)", "",
            bio["long"], "",
            f"## Short bio, about 30 words ({bio['short_words']} words)", "", bio["short"], "",
            "## Author photo", "",
            "Upload `author-photo.png` (1080 x 1080, the Kettle & Crayon kettle-and-crayon mark, the same "
            "picture as the social profiles, so the brand looks the same everywhere).", "",
            "Plain text only: Author Central bios don't keep bold, italics or links, and need at least 100 "
            "characters (see docs/research/g5_listing_kit.md).", ""]), encoding="utf-8")
        (tmp / "keyword-audit.md").write_text(audit_md(book, audit), encoding="utf-8")
        if book.has_research():                      # AK-134: survives a kit rebuild (the folder is replaced whole)
            import g2_keyword_research as KR
            try:
                (tmp / "keyword-research.md").write_text(
                    KR.kit_md(read_json(book.dir / "keyword-research.json")), encoding="utf-8")
            except (KeyError, TypeError, ValueError, OSError) as e:
                raise KitError(f"keyword-research.json is unreadable ({type(e).__name__}); re-run g2_keyword_research")
        rp = review_page(book, rtext)
        rp.save(tmp / "review-request-page.png", dpi=(300, 300))
        (tmp / "review-request-page.md").write_text("\n".join([
            "# Back-matter review request page", "",
            "`review-request-page.png`: 2550 x 3300 px, 300 dpi, greyscale, text inside 0.75 in margins.", "",
            "**Where it goes:** the very last page of the interior, on its own sheet after the final design.", "",
            "**Not added to this book.** Adding a page changes the page count and the spine width, so the "
            "cover wrap would have to be rebuilt and both files re-uploaded: not worth the risk on a live "
            "book. Adding it to future books needs `compose_interior.py` to take a back page and the factory "
            "to count it before the cover is made; that is a lead decision, so for now it stays a file.", "",
            "**Wording rules followed:** a neutral request in the back matter only; never asks for a positive "
            "review or stars; offers nothing in exchange (KDP help G202101910; Amazon Community Guidelines).", "",
            "Text on the page:", "", f"> {rtext['heading']}", ">"] + [f"> {b}" for b in rtext["body"]]
            + [">", f"> {rtext['sign']}", ""]), encoding="utf-8")
        (tmp / "00-STEPS.md").write_text(steps_md(book, mods, audit, bio), encoding="utf-8")
        prev = [(f"{i['file']} ({i['w']}x{i['h']})", tmp / "a-plus" / i["file"]) for i in images]
        prev += [("author-photo.png", tmp / "author-photo.png"), ("review-request-page.png (2550x3300)",
                                                                   tmp / "review-request-page.png")]
        preview_sheet(prev, tmp / "00-preview.png")
        manifest = {"schema": "g5.listing_kit/v1", "slug": slug, "title": book.title, "made_at": now,
                    "asin": (book.live or {}).get("asin"), "images": images,
                    "modules": [{"n": m["n"], "module": m["module"], "images": m["images"]} for m in mods],
                    "pages_used": {k: ([p.name for p in v] if isinstance(v, list) else v.name)
                                   for k, v in picks.items() if not k.startswith("_")},
                    "page_scores": sorted(picks["_scores"], key=lambda r: r["rank"]),
                    "score_formula": "0.35*line_px/max_line_px + 0.25*filled + 0.2*subject + 0.2*(1-tiny)",
                    "cover": {"file": str(book.cover.relative_to(book.dir)).replace("\\", "/"),
                              "sha256": file_sha256(book.cover), "banner_box": list(book.banner_cover_box)},
                    "bio_words": {"long": bio["long_words"], "short": bio["short_words"]},
                    "keyword_audit": {k: audit[k] for k in ("issue_count", "unused_slots", "issues",
                                                             "category_notes", "description_notes", "title_notes")},
                    "review_page": {"file": "review-request-page.png", "size": list(PRINT_PAGE),
                                    "added_to_interior": False}}
        atomic_write_json(tmp / "kit.json", manifest)
        if kit.exists():
            shutil.rmtree(kit)
        os.replace(tmp, kit)
        return {"result": "OK", "slug": slug, "title": book.title, "kit": str(kit.relative_to(root)),
                "images": len(images), "keyword_issues": audit["issue_count"], "asin": manifest["asin"],
                "reason": f"kit ready: {len(images)} A+ images, {len(mods)} modules, "
                          f"{audit['issue_count']} keyword/category points"}
    except KitError as e:
        return {"result": "FAILED", "slug": slug, "reason": str(e)}
    finally:
        tmpdir = root / "out" / slug / (KIT_DIR + ".tmp") if slug and re.fullmatch(r"[a-z0-9-]+", slug or "") else None
        if tmpdir is not None and tmpdir.exists():
            shutil.rmtree(tmpdir, ignore_errors=True)


# ------------------------------------------------------------ state + needs ----
def need_for(root: Path, slug: str, rec: dict) -> dict:
    kit = f"out/{slug}/{KIT_DIR}"
    return {"id": f"{AGENT_ID}-upload-{slug}",
            "what": f"Upload the listing kit for {rec.get('title') or slug}",
            "where": "kdp.amazon.com → Marketing (A+ Content, Author Central) and Bookshelf → Edit book details",
            "why": "A new book with no reviews sells better with A+ pictures, an author page and keywords that "
                   "don't waste space. Everything is made. Uploading stays with you: no bot may touch KDP (hard rule), "
                   "so this is one of the few things that has to be you.",
            "when": "this week",
            "effort": "30 min",
            "blocks": [AGENT_ID],
            "ticket": TICKET,
            "kind": "approval",
            "task": "listing-kit",
            "file": f"{kit}/00-STEPS.md",
            "steps": [f"Open {kit}/00-preview.png to see every picture.",
                      f"Follow Part 1 of {kit}/00-STEPS.md: A+ Content (Marketing → A+ Content → Manage A+ Content).",
                      "Follow Part 2: Author Central (Marketing → Author Central → Manage author page).",
                      "Follow Part 3: keyword changes (Bookshelf → ... → Edit book details).",
                      "Press ✓ Done here. If Amazon rejects the A+ Content, write what they said instead."],
            "check": {"manual": True},
            "raised_at": rec.get("made_at")}


def write_status(root, results: list[dict] | None = None, now: str | None = None) -> dict:
    root = Path(root)
    now = now or now_iso()
    spath = root / "data" / "state" / f"{AGENT_ID}.json"
    prev = read_json(spath, {}) if spath.exists() else {}
    books = dict(prev.get("books") or {}) if isinstance(prev, dict) else {}
    for r in results or []:
        old = books.get(r["slug"], {})
        if r["result"] == "OK":
            books[r["slug"]] = {"result": "OK", "title": r.get("title"), "kit": r.get("kit"), "made_at": now,
                                "images": r.get("images"), "keyword_issues": r.get("keyword_issues"),
                                "asin": r.get("asin")}
        else:
            books[r["slug"]] = {**{k: v for k, v in old.items() if k in ("kit", "made_at", "title")},
                                "result": "FAILED", "reason": r["reason"], "failed_at": now}
    items = [need_for(root, s, b) for s, b in sorted(books.items())
             if b.get("result") == "OK" and b.get("kit") and (root / b["kit"] / "00-STEPS.md").exists()]
    answers = None
    try:
        import owner_answers as fa
        items, acted = fa.settle(root, AGENT_ID, items)
        fa.record(root, acted)
        answers = fa.summary(root, AGENT_ID)
    except Exception as e:  # noqa: BLE001 - answers are a nicety; the needs file must still be written
        answers = {"error": f"{type(e).__name__}: {e}"}
    open_ids = {i["id"] for i in items}
    for s, b in books.items():
        if b.get("result") == "OK":
            b["uploaded"] = f"{AGENT_ID}-upload-{s}" not in open_ids
    atomic_write_json(root / "data" / "needs" / f"{AGENT_ID}.json", items)
    failed = {s: b for s, b in books.items() if b.get("result") == "FAILED"}
    ok = {s: b for s, b in books.items() if b.get("result") == "OK"}
    last = (results or [{}])[-1] if results else {}
    if results:
        last_result = "FAILED" if any(r["result"] == "FAILED" for r in results) else "OK"
    else:
        last_result = prev.get("last_result") if isinstance(prev, dict) else None
    if failed:
        reason = "; ".join(f"{s}: {b['reason']}" for s, b in failed.items())[:300]
    elif ok:
        waiting = [b.get("title") or s for s, b in ok.items() if not b.get("uploaded")]
        reason = (f"Listing kit ready for {', '.join(waiting)}; waiting for the owner to upload it" if waiting
                  else f"Listing kits uploaded for {len(ok)} book(s)")
    else:
        reason = "No live or handoff-ready book has a kit yet"
    state = {"agent_id": AGENT_ID, "name": "Listing Kit", "group": "G5", "kind": "code",
             "status": "LIVE", "reason": reason, "ticket": TICKET,
             "last_run": now if results else (prev.get("last_run") if isinstance(prev, dict) else None),
             "last_result": last_result,
             "inputs": ["out/<book>/concept.json", "out/<book>/final-art", "out/<book>/cover",
                        "out/<book>/handoff", "out/<book>/live.json"],
             "outputs": [{"label": f"Listing kit: {b.get('title') or s}", "path": f"{b['kit']}/00-STEPS.md",
                          "kind": "markdown"} for s, b in sorted(ok.items())]
             + [{"label": f"A+ preview: {b.get('title') or s}", "path": f"{b['kit']}/00-preview.png",
                 "kind": "image"} for s, b in sorted(ok.items())],
             "metrics": {"books_with_kit": len(ok), "kits_failed": len(failed),
                         "a_plus_images": sum(int(b.get("images") or 0) for b in ok.values()),
                         "keyword_points": sum(int(b.get("keyword_issues") or 0) for b in ok.values()),
                         "waiting_upload": sum(1 for b in ok.values() if not b.get("uploaded"))},
             "quality": {"checked_by": "self", "score": None,
                         "note": "sizes, file size and copy rules checked on every build; images looked at by hand "
                                 "for the first book (AK-95)"},
             "honesty": "live", "books": books, "answers": answers}
    if last:
        state["last_book"] = last.get("slug")
    atomic_write_json(spath, state)
    return state


def candidates(root: Path) -> list[str]:
    out = []
    for d in sorted((root / "out").iterdir()) if (root / "out").is_dir() else []:
        if (d / "live.json").exists() or (d / "handoff" / "00-CHECKLIST.md").exists():
            if (d / "concept.json").exists():
                out.append(d.name)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["build", "all", "status"])
    ap.add_argument("slug", nargs="?")
    ap.add_argument("--root", default=str(REPO))
    ap.add_argument("--force", action="store_true", help="all: rebuild kits that already exist")
    a = ap.parse_args(argv)
    root = Path(a.root)
    results = []
    if a.cmd == "build":
        if not a.slug:
            print("usage: build <book-slug>")
            return 2
        results.append(build(root, a.slug))
    elif a.cmd == "all":
        for s in candidates(root):
            if a.force or not (root / "out" / s / KIT_DIR / "kit.json").exists():
                results.append(build(root, s))
    st = write_status(root, results)
    for r in results:
        print(f"{r['slug']}: {r['result']} - {r['reason']}")
    print("state:", st["reason"])
    return 0 if all(r["result"] == "OK" for r in results) else 3


if __name__ == "__main__":
    sys.exit(main())
