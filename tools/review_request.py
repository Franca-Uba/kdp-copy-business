#!/usr/bin/env python3
"""Neutral review-request back page (AK-134): the last page of a book's interior.

    python tools/review_request.py "Book Title" out.png     write the page (2550x3300, greyscale)

Why: a new listing with no reviews converts badly, and the book itself is the only place every buyer
reads. The page asks, neutrally, for an honest review of any kind. Amazon's rules (KDP help G202101910,
Community Guidelines on review manipulation) allow a plain invitation to review, and forbid:
  * asking for a positive review, or for stars or a rating of a particular number,
  * offering anything in return (gift, discount, free copy, entry, bonus),
  * selectively asking only people who are happy,
  * links, QR codes or contact details that route around Amazon.
So the wording below never mentions stars, "positive", "good", "five", a reward, a link or an address,
and `check()` refuses any text that does. `compose_interior.py --back` places the page last.

The text is the one the AK-95 listing kit already uses for live books; g5_listing_kit now imports it from
here so the two can never drift apart.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

from PIL import Image, ImageDraw

TOOLS = Path(__file__).resolve().parent
for _p in (str(TOOLS), str(TOOLS / "agents")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

PAGE = (2550, 3300)          # 8.5 x 11 in at 300 dpi, same as compose_interior
MARGIN = 225                 # 0.75 in
HEADING = "Thank You for Coloring"

# Never ask for a positive review, never offer anything, never send people elsewhere.
BANNED = [r"\bstars?\b", r"\b[1-5]\b", r"\b(two|three|four|five)\b", r"\bpositive\b", r"\bgood review\b",
          r"\bgreat review\b", r"\bglowing\b", r"\bhonest(ly)? and positive\b", r"\bgift\b", r"\breward\w*\b",
          r"\bin exchange\b", r"\bgiveaway\b", r"\bprize\b", r"\bfree\b", r"\bbonus\b", r"\bdiscount\w*\b",
          r"\bcoupon\b", r"\bif you (loved|liked|enjoyed)\b", r"\brate\b", r"\brating\w*\b",
          r"https?://", r"\bwww\.", r"\S+@\S+\.\w+", r"\.com\b", r"\bqr\b", r"\bemail\b", r"\bsocial media\b",
          r"\bnew\b", r"\bnow\b"]


class ReviewPageError(ValueError):
    pass


# AK-201 (the owner's yes, 11 Dec): the same neutral invitation, one sentence, for the website's sample pages and the
# email reply to readers. Same rules as the page: to everyone, no condition, nothing offered, no stars, no swaps.
INVITE = ("If you have one of our books, you're welcome to share what you thought in a review where you bought it. "
          "Every honest review, whatever it says, helps other colorers decide whether a book is right for them.")


def invite() -> str:
    """The one-sentence invitation, checked against the same banned wording as the page."""
    check({"heading": "", "body": [INVITE], "sign": ""})
    return INVITE


def text(title: str) -> dict:
    """The page text for one book. Raises ReviewPageError for an empty title or any banned wording."""
    title = " ".join(str(title or "").split())
    if not title:
        raise ReviewPageError("a review page needs the book's title")
    t = {"heading": HEADING,
         "body": [f"We hope you have enjoyed your time with {title}.",
                  "If you'd like to, you can share what you thought in a review where you bought this book. "
                  "Every honest review, whatever it says, helps other colorers decide whether this book "
                  "is right for them, and it helps us make the next one."],
         "sign": "Kettle & Crayon"}
    check(t)
    return t


def check(t: dict) -> None:
    """Refuse wording Amazon's review rules or ours forbid. The book's own title is not scanned."""
    for k in ("heading", "body", "sign"):
        if k not in t:
            raise ReviewPageError(f"review page text is missing {k!r}")
    body = [str(x) for x in t["body"]]
    whole = " ".join([str(t["heading"]), *body, str(t["sign"])])
    bad = []
    title = body[0].split("with ", 1)[-1].rstrip(".") if body and " with " in body[0] else ""
    scan = whole.replace(title, " ") if title else whole      # the book's own title is not our wording
    for pat in BANNED:
        m = re.search(pat, scan, re.I)
        if m:
            bad.append(m.group(0))
    try:
        import g2_common as G2
        bad += list(G2.banned_wording(whole))      # health and sales wording
    except ImportError:
        pass
    if bad:
        raise ReviewPageError(f"review page wording is not allowed: {sorted(set(map(str, bad)))}")


def _wrap(d, s: str, f, max_w: int) -> list[str]:
    lines, cur = [], ""
    for w in s.split():
        t = (cur + " " + w).strip()
        if d.textlength(t, font=f) <= max_w:
            cur = t
        else:
            lines.append(cur)
            cur = w
    return lines + ([cur] if cur else [])


def render(t: dict) -> Image.Image:
    """2550x3300 greyscale page (the interior prints black ink); text stays inside the 0.75 in margins."""
    check(t)
    import brand_kit as B
    W, H = PAGE
    rgb = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(rgb)
    m = MARGIN
    d.rounded_rectangle([m, m, W - m, H - m], radius=60, outline=(60, 60, 60), width=10)
    B.draw_kettle(d, W // 2, 900, 1.25, 14)
    y = 1440
    d.text((W // 2, y), t["heading"], font=B.font("serif", 150), fill=(20, 20, 20), anchor="mm")
    y += 220
    fb = B.font("serif", 76)
    for para in t["body"]:
        for ln in _wrap(d, para, fb, W - 2 * m - 300):
            d.text((W // 2, y), ln, font=fb, fill=(30, 30, 30), anchor="mm")
            y += 112
        y += 70
    d.text((W // 2, H - m - 230), t["sign"], font=B.font("sans", 70), fill=(30, 30, 30), anchor="mm")
    if y > H - m - 330:
        raise ReviewPageError("review page text does not fit inside the print margins")
    return rgb.convert("L")


def main(argv=None) -> int:
    a = list(sys.argv[1:] if argv is None else argv)
    if len(a) != 2:
        print(__doc__.strip().splitlines()[0], "\nusage: review_request.py \"Book Title\" out.png")
        return 2
    try:
        render(text(a[0])).save(a[1], dpi=(300, 300))
    except ReviewPageError as e:
        print(f"REFUSING: {e}")
        return 1
    print(f"wrote {a[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
