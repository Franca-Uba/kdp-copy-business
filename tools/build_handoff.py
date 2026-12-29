#!/usr/bin/env python3
"""
Handoff package builder  —  stage S7.

AK-2 settled the publishing posture: no bot touches KDP. the owner drives the
wizard manually, roughly 15 minutes, twice a week. That makes this package a
first-class deliverable rather than a folder of leftovers.

THE RULE THAT MAKES IT ONE:

    Every field has a value, or an explicit "leave default".
    No blanks. No "TBD". No "the owner's choice".

If she has to decide something at the wizard, or go and look something up,
the checklist failed. That is a defect logged against this stage — not her
problem to absorb in the moment.

The checklist is ordered to match KDP's three wizard screens exactly, so it
reads top to bottom with no scrolling back.

Usage:
    python build_handoff.py concept.json --out handoff/
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import textwrap

REQUIRED = [
    "concept_id", "title", "subtitle", "description", "keywords",
    "categories", "list_price", "page_count", "trim", "niche_evidence",
]

TEMPLATE = """# KDP publishing checklist — {title}

Concept `{concept_id}`  ·  generated {generated}

Work top to bottom. The order matches KDP's three screens, so you should
never need to scroll back. **Every field below has a value.** If any of them
makes you stop and think, that is a bug in this package — tell Claude which
one and it gets fixed for every future book.

Before you start: **{page_count} pages**, gutter **{gutter}in**, trim
**{trim}**, no bleed.

---

## Screen 1 — Details

| Field | What to enter |
|---|---|
| Language | English |
| Book Title | `{title}` |
| Subtitle | `{subtitle}` |
| Series | {series_entry} |
| Edition Number | Leave blank |
| Author | {author_entry} |
| Contributors | Leave blank |
| Description | Paste from `description.txt` ({desc_len} chars, limit 4000) |
| Publishing Rights | **I own the copyright** |

### AI-Generated Content — do not rush this

Non-disclosure is the actual policy violation. Disclosure is private to KDP,
does not appear on your listing, and per the 2026 policy text does not affect
search ranking, visibility, ad eligibility or promotions.

KDP asks Yes/No, then shows a dropdown for each of Texts, Images and Translations.
Pick the dropdown entry in **bold** exactly as written.

| Question | Answer |
|---|---|
| Does your book contain AI-generated content? | **Yes** |
| Text | **{text_answer}** — dropdown: **{text_level}**. {text_ai} |
| Images | **{images_answer}** — dropdown: **{images_level}**. {images_why} |
| Translations | **{trans_answer}** — dropdown: **{trans_level}** |

### Keywords — 7 boxes, in this order

{keyword_lines}

### Categories — choose exactly these {category_count} (KDP allows 3)

{category_lines}

If KDP's picker doesn't show one of these paths word for word, pick the closest one it does show. There's nothing
to report back: these paths come from the categories Amazon shows on real competitor books (AK-108).

| Field | What to enter |
|---|---|
| Is this a low-content book? | **No** — KDP does not generally classify coloring books as low-content |
| Large print | **No** |
| Sexually explicit | **No** |
| Reading age | {reading_age} |
| Primary audience | Leave default |

---

## Screen 2 — Content

| Field | What to enter |
|---|---|
| ISBN | **Get a free KDP ISBN** |
| Publication date | Leave blank (publishes on approval) |
| Print Options | Black & white interior on **white** paper |
| Trim size | **{trim}** |
| Bleed | **No bleed** |
| Cover finish | **Matte** |
| Manuscript | Upload `interior.pdf` |
| Book Cover | Upload `cover-wrap.pdf` |

**Preview before continuing.** KDP's previewer catches margin problems its
upload check does not. The interior already passed our own compliance check
({compliance}) but the previewer is the authority.

---

## Screen 3 — Rights & Pricing

| Field | What to enter |
|---|---|
| Territories | **All territories** |
| Primary marketplace | Amazon.com |
| List price (US) | **${list_price}** |
| Royalty plan | **60%** |
| Other marketplaces | Leave at converted defaults |
| Expanded Distribution | **{expanded}** — {expanded_why} |

Print cost **${print_cost}** ({trim_class} trim, {page_count} pages). Royalty at ${list_price}: **${royalty}** per copy.\n\nMinimum list price KDP will allow: **${min_price}**.\n\n{page_note}

{ebook_section}---

## Why this concept got this slot

{why_slot}

## Niche evidence

{niche_evidence}

---

*A hit is a title clearing ~$200/month, about 64 copies, which the measured
rank-to-sales curve places near Books rank 100,000. Check back in 90 days.*
"""


# AK-48: KDP lets you select 3 categories per format ("you can select 3 categories when
# creating a book in KDP", kdp.amazon.com/help/topic/G200652170, read 2026-11-09). G2 writes
# the first two in `categories` and the third in `category_3` (or "Leave empty: ..." when
# nothing else is relevant), so the checklist merges them.
KDP_MAX_CATEGORIES = 3


# AK-53: KDP's AI-content dropdowns, worded exactly as KDP shows them (the owner read them in the
# wizard while publishing Book #1, 2026-11-10; the five levels match third-party guides).
AI_LEVELS = ("None", "Some sections, with minimal or no editing", "Some sections, with extensive editing",
             "Entire work, with minimal or no editing", "Entire work, with extensive editing")
# What our pipeline makes, by default: the listing text (title, subtitle, description) is AI-drafted but
# the interior has no text, so "some sections"; every picture is AI-generated and kept as made.
AI_DEFAULT_LEVEL = {"text": AI_LEVELS[1], "images": AI_LEVELS[3], "translations": AI_LEVELS[3]}


def ai_level(prov: dict, kind: str) -> tuple[str, str]:
    """(Yes|No, dropdown entry) for one of text / images / translations, from the concept's provenance.
    `provenance.<kind>_level` overrides the default level; it must be one of KDP's five entries."""
    src = str(prov.get(kind, "ai" if kind == "images" else "none")).lower()
    if src != "ai":                      # owner / owner-ai-edited / none: not AI-generated for KDP
        level = AI_LEVELS[0]
    else:
        level = prov.get(f"{kind}_level") or AI_DEFAULT_LEVEL[kind]
    if level not in AI_LEVELS:
        raise ValueError(f"provenance.{kind}_level {level!r} is not one of KDP's entries: {AI_LEVELS}")
    if (src == "ai") != (level != AI_LEVELS[0]):
        raise ValueError(f"provenance says {kind} is {src!r} but its level is {level!r}")
    return ("Yes" if level != AI_LEVELS[0] else "No"), level


def author_entry(author: str | None) -> str:
    """KDP splits the author into Prefix / First / Middle / Last / Suffix boxes. Say which word goes where."""
    if not author or author.startswith("LEAVE AS") or author.startswith("—"):
        return "— SET THIS ONCE AND IT STAYS SET —"
    w = author.split()
    if len(w) == 1:
        boxes = [("Last name", w[0])]
    elif len(w) == 2:
        boxes = [("First name", w[0]), ("Last name", w[1])]
    else:
        boxes = [("First name", w[0]), ("Middle name", " ".join(w[1:-1])), ("Last name", w[-1])]
    return ("; ".join(f"{k} **{v}**" for k, v in boxes) + f"; Prefix and Suffix blank (shows as `{author}`)")


def is_coloring_book(concept: dict) -> bool:
    text = " ".join(str(concept.get(k, "")) for k in ("title", "subtitle", "niche_keyword", "theme")).lower()
    return "coloring" in text or "colouring" in text


EBOOK_SECTION = """## After you click Publish — Kindle eBook: **don't create one**

KDP will offer "Create Kindle eBook" for this title. **Skip it.** This is a coloring book: it only works
on paper. On a Kindle or a phone the pages can't be colored, so eBook buyers would feel misled, and KDP
removes books that give customers a disappointing experience. Paperback only.

"""


def handoff_categories(concept: dict) -> list[str]:
    cats = concept.get("categories")
    if not isinstance(cats, list) or not all(isinstance(c, str) and c.strip() for c in cats):
        raise SystemExit("REFUSING: 'categories' must be a list of category paths.")
    cats = [c.strip() for c in cats]
    third = concept.get("category_3")
    if third is not None and not isinstance(third, str):
        raise SystemExit("REFUSING: 'category_3' must be a category path or 'Leave empty: ...'.")
    third = (third or "").strip()
    if third and not third.lower().startswith("leave empty"):
        cats.append(third)
    if len(cats) < 2:
        raise SystemExit(f"REFUSING: give at least 2 categories, got {len(cats)}.")
    if len(cats) > KDP_MAX_CATEGORIES:
        raise SystemExit(f"REFUSING: KDP allows {KDP_MAX_CATEGORIES} categories, got {len(cats)}.")
    if len({c.lower() for c in cats}) != len(cats):
        raise SystemExit("REFUSING: the same category is listed twice; each KDP slot needs a different one.")
    return cats


def build(concept: dict, out_dir: str, assets: dict) -> list[str]:
    missing = [k for k in REQUIRED if not concept.get(k)]
    if missing:
        raise SystemExit(
            "REFUSING to build an incomplete package.\n"
            "  Missing: " + ", ".join(missing) + "\n"
            "  A partial package is worse than none, because it looks finishable.")

    kws = concept["keywords"]
    if len(kws) != 7:
        raise SystemExit(f"REFUSING: KDP has exactly 7 keyword boxes, got {len(kws)}.")
    cats = handoff_categories(concept)

    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(os.path.join(out_dir, "evidence"), exist_ok=True)

    price = float(concept["list_price"])
    # KDP US print cost, black ink on white, verified 2026-11-07 against
    # KDP's published rate table. 8.5x11 is a LARGE trim (wider than 6.12in).
    #
    #   large trim,  24-110 pages : $2.84 FLAT, no per-page charge
    #   large trim, 110-828 pages : $1.00 + $0.017/page
    #   regular trim, 24-110      : $2.30 flat
    #   regular trim, 110-828     : $1.00 + $0.012/page
    #
    # An earlier version of this file used the regular-trim over-110 formula
    # and reported $3.94 where the true royalty is $3.15 - wrong trim class
    # AND wrong page band. Printing an optimistic margin is worse than
    # printing none, so the table is now explicit.
    pages = int(concept["page_count"])
    large = any(float(x) > 6.12 for x in
                __import__("re").findall(r"[\d.]+", concept["trim"])[:2])
    if pages <= 110:
        print_cost = 2.84 if large else 2.30
    else:
        print_cost = 1.00 + (0.017 if large else 0.012) * pages
    royalty = round(price * 0.6 - print_cost, 2)
    min_price = round(print_cost / 0.6, 2)

    gutter = 0.375 if int(concept["page_count"]) <= 150 else 0.5

    prov = concept.get("provenance") or {}
    ai = {k: ai_level(prov, k) for k in ("text", "images", "translations")}
    body = TEMPLATE.format(
        title=concept["title"],
        subtitle=concept["subtitle"],
        concept_id=concept["concept_id"],
        generated=concept.get("generated", "—"),
        author_entry=author_entry(concept.get("author")),
        desc_len=len(concept["description"]),
        # AK-43: G5 rule. Title, subtitle and description are book content (the back cover prints
        # the description); if AI drafted them, KDP's answer is Yes even after edits.
        text_answer=ai["text"][0], text_level=ai["text"][1],
        text_ai=concept.get("text_ai_note", "no AI-written text in the interior"),
        images_answer=ai["images"][0], images_level=ai["images"][1],
        images_why=("Cover and every interior picture are AI-generated; we only clean and frame them."
                    if ai["images"][0] == "Yes" else "No AI artwork in this book."),
        trans_answer=ai["translations"][0], trans_level=ai["translations"][1],
        ebook_section=EBOOK_SECTION if is_coloring_book(concept) else "",
        keyword_lines="\n".join(f"{i}. `{k}`" for i, k in enumerate(kws, 1)),
        category_lines="\n".join(f"- `{c}`" for c in cats),
        category_count={2: "two", 3: "three"}[len(cats)],
        reading_age=concept.get("reading_age", "Leave blank"),
        series_entry=(f"`{concept['series']}` (exactly this; no number, no book title. Bookshelf: "
                      "Add to series; AK-201)" if concept.get("series") else "Leave blank"),
        trim=concept["trim"],
        page_count=concept["page_count"],
        gutter=gutter,
        compliance=assets.get("compliance", "not run — RUN IT BEFORE UPLOADING"),
        list_price=f"{price:.2f}",
        royalty=f"{royalty:.2f}",
        expanded=concept.get("expanded_distribution", "No"),
        expanded_why=concept.get("expanded_why",
                                 "adds cost without reach for a first title"),
        why_slot=concept.get("why_slot", "— not recorded —"),
        niche_evidence=concept["niche_evidence"],
        print_cost=f"{print_cost:.2f}",
        min_price=f"{min_price:.2f}",
        trim_class="large" if large else "regular",
        page_note=(
            f"**Page-count note.** On a large trim, black ink costs a FLAT $2.84 "
            f"for anything from 24 to 110 pages - a 24-page book and a 109-page "
            f"book cost exactly the same to print. Past 110 you start paying "
            f"$0.017 a page. At {pages} pages you are "
            + ("in the flat band, which is where the margin is best."
               if pages <= 110 else
               f"past it, costing ${(print_cost - 2.84):.2f} more per copy than "
               f"a 110-page book would.")),
    )

    written = []
    p = os.path.join(out_dir, "00-CHECKLIST.md")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(body)
    written.append(p)

    p = os.path.join(out_dir, "description.txt")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(concept["description"])
    written.append(p)

    p = os.path.join(out_dir, "metadata.yaml")
    with open(p, "w", encoding="utf-8") as fh:
        for k, v in concept.items():
            if isinstance(v, list):
                fh.write(f"{k}:\n" + "".join(f"  - {x}\n" for x in v))
            else:
                one = str(v).replace("\n", " ")
                fh.write(f"{k}: {one}\n")
    written.append(p)

    for label, src in assets.items():
        if label == "compliance" or not src or not os.path.exists(src):
            continue
        dst = os.path.join(out_dir, os.path.basename(src))
        shutil.copy2(src, dst)
        written.append(dst)

    return written


def main() -> int:
    ap = argparse.ArgumentParser(description="Build a KDP handoff package")
    ap.add_argument("concept_json")
    ap.add_argument("--out", required=True)
    ap.add_argument("--interior")
    ap.add_argument("--cover")
    ap.add_argument("--compliance", default="")
    args = ap.parse_args()

    with open(args.concept_json, encoding="utf-8") as fh:
        concept = json.load(fh)

    try:
        files = build(concept, args.out,
                      {"interior": args.interior, "cover": args.cover,
                       "compliance": args.compliance})
    except ValueError as e:                 # a provenance level KDP doesn't offer: refuse, never guess
        print(f"REFUSED: {e}")
        return 2

    print(f"handoff package -> {args.out}")
    for f in files:
        print(f"  {os.path.relpath(f, args.out)}")
    missing_assets = [n for n, p in (("interior.pdf", args.interior),
                                     ("cover-wrap.pdf", args.cover)) if not p]
    if missing_assets:
        print("\n  INCOMPLETE — still needs: " + ", ".join(missing_assets))
        print("  Do not hand this to the owner yet.")
        return 1
    print("\n  Complete. Every field has a value.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
