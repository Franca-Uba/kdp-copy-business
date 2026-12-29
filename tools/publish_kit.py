#!/usr/bin/env python3
"""Publish kit (AK-113): one folder per book with exactly what the owner uploads to KDP, numbered in screen order.

    python tools/publish_kit.py out/<book>            build out/<book>/publish-kit/
    python tools/publish_kit.py out/<book> --check    exit 1 if the kit is missing or out of date

Why: on 16 Nov the owner published Toadstool Hollow from a handoff folder whose files are named for the
factory (interior.pdf, cover-wrap-110p.pdf, metadata.yaml, evidence/...), with the field values spread
through a long checklist. She had to work out which file was which, screen by screen.

The kit is built FROM the handoff package (00-CHECKLIST.md + its PDFs), never from a second source, so the
kit and the checklist cannot disagree. Every file is numbered in the order KDP's three screens ask for it,
and 0-STEPS.md walks those screens naming each file. It refuses, rather than building half a kit, when any
value is missing. No bot touches KDP: this only prepares files.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import sys

KIT = "publish-kit"
MAX_KEYWORDS, MAX_CATEGORIES = 7, 3


class KitError(ValueError):
    pass


def _section(md: str, heading: str) -> str:
    m = re.search(rf"^#+ {re.escape(heading)}.*?$(.*?)(?=^#+ |\Z)", md, re.M | re.S)
    return m.group(1) if m else ""


def _row(md: str, field: str) -> str | None:
    m = re.search(rf"^\|\s*{re.escape(field)}\s*\|\s*(.+?)\s*\|\s*$", md, re.M)
    if not m:
        return None
    v = m.group(1).strip()
    code = re.fullmatch(r"`(.*)`", v)
    return code.group(1) if code else v


def read_handoff(book_dir: str) -> dict:
    """Everything the kit needs, from the handoff package; KitError names what is missing."""
    h = os.path.join(book_dir, "handoff")
    ck_path = os.path.join(h, "00-CHECKLIST.md")
    try:
        with open(ck_path, encoding="utf-8") as f:
            ck = f.read()
    except OSError:
        raise KitError(f"no handoff checklist at {ck_path}")
    title, subtitle = _row(ck, "Book Title"), _row(ck, "Subtitle")
    keywords = re.findall(r"^\d+\.\s+`([^`]+)`", _section(ck, "Keywords"), re.M)
    categories = re.findall(r"^-\s+`([^`]+)`", _section(ck, "Categories"), re.M)
    ai = [ln for ln in _section(ck, "AI-Generated Content").splitlines() if ln.startswith("|") and "---" not in ln]
    try:
        with open(os.path.join(h, "description.txt"), encoding="utf-8") as f:
            description = f.read().strip()
    except OSError:
        description = ""
    interior = os.path.join(h, "interior.pdf")
    covers = sorted(glob.glob(os.path.join(h, "cover-wrap*.pdf")), key=os.path.getmtime)
    problems = []
    if not title:
        problems.append("the checklist has no Book Title")
    if not description:
        problems.append("description.txt is missing or empty")
    if not 1 <= len(keywords) <= MAX_KEYWORDS:
        problems.append(f"{len(keywords)} keywords in the checklist (KDP takes 1-{MAX_KEYWORDS})")
    if not 1 <= len(categories) <= MAX_CATEGORIES:
        problems.append(f"{len(categories)} categories in the checklist (KDP takes 1-{MAX_CATEGORIES})")
    if len(ai) < 2:
        problems.append("the checklist has no AI-Generated Content answers")
    if not os.path.isfile(interior) or os.path.getsize(interior) == 0:
        problems.append("handoff/interior.pdf is missing or empty")
    if not covers or os.path.getsize(covers[-1]) == 0:
        problems.append("no handoff/cover-wrap*.pdf")
    if problems:
        raise KitError("; ".join(problems))
    rows = []
    for ln in ai[1:]:                                 # first row is the table header
        cells = [c.strip().replace("**", "") for c in ln.strip("|").split("|")]
        if len(cells) >= 2:
            rows.append(f"{cells[0]}\n    -> {cells[1]}")
    return {"title": title, "subtitle": subtitle or "", "keywords": keywords, "categories": categories,
            "ai": rows, "description": description, "interior": interior, "cover": covers[-1],
            "checklist": ck_path, "page_count": (re.search(r"\*\*(\d+) pages\*\*", ck) or [None, "?"])[1]}


# (file name, KDP screen, field, how)
FILES = [
    ("1-description.txt", "Details", "Description", "open it, select all, copy, paste into the Description box"),
    ("2-ai-disclosure.txt", "Details", "AI-Generated Content", "answer each question exactly as written"),
    ("3-keywords.txt", "Details", "Keywords (7 boxes)", "one line per box, top line in the first box"),
    ("4-categories.txt", "Details", "Categories", "click Choose categories and tick each one listed"),
    ("5-interior.pdf", "Content", "Manuscript", "Upload paperback manuscript -> pick this file"),
    ("6-cover.pdf", "Content", "Book Cover", "Upload a cover you already have -> pick this file"),
]


def steps_md(d: dict, book_dir: str) -> str:
    slug = os.path.basename(os.path.normpath(book_dir))
    kit = f"out/{slug}/{KIT}"
    L = [f"# Publish {d['title']} on KDP: step by step", "",
         f"Every file you need is in `{kit}/`, numbered in the order KDP asks for it.",
         "Go down this page once, top to bottom. Each step says which file goes where.", "",
         "Open kdp.amazon.com -> Bookshelf -> **+ Create** -> **Paperback**.", "",
         "## Screen 1 of 3: Paperback Details", "",
         "1. Language: **English**.",
         f"2. Book Title: `{d['title']}`"]
    if d["subtitle"]:
        L.append(f"3. Subtitle: `{d['subtitle']}`")
    L += ["4. Author: first name **Kettle**, middle **&**, last **Crayon**.",
          "5. Description: open **1-description.txt**, copy all, paste.",
          "6. Publishing rights: **I own the copyright**.",
          "7. AI-generated content: open **2-ai-disclosure.txt** and answer exactly as it says.",
          "8. Keywords: open **3-keywords.txt**; one line per box, in order.",
          "9. Categories: open **4-categories.txt**; tick exactly those.",
          "10. Low-content: **No**. Large print: **No**. Sexually explicit: **No**.",
          "11. Click **Save and Continue**.", "",
          "## Screen 2 of 3: Paperback Content", "",
          "12. ISBN: **Get a free KDP ISBN**.",
          "13. Print options: black & white on **white** paper, trim **8.5 x 11 in**, **No bleed**, **Matte** cover.",
          "14. Manuscript: **Upload paperback manuscript** -> **5-interior.pdf**.",
          "15. Book Cover: **Upload a cover you already have** -> **6-cover.pdf**.",
          "16. **Launch Previewer**, page through, then **Approve**.",
          "17. Click **Save and Continue**.", "",
          "## Screen 3 of 3: Rights & Pricing", "",
          "18. Use the prices in the full checklist (`0-full-checklist.md`, Screen 3).",
          "19. Click **Publish Your Paperback Book**. Do not create a Kindle eBook (coloring books only work on paper).", "",
          "## Replacing the interior of a book that is already live", "",
          "Bookshelf -> find the book -> the **...** button next to the paperback -> **Edit paperback content** ->",
          "Manuscript: **Upload paperback manuscript** -> **5-interior.pdf** -> **Launch Previewer** -> **Approve** ->",
          "**Save and Continue** -> **Publish Your Paperback Book**. The book stays on sale with the old",
          "interior while KDP reviews the new one (up to 72 hours).", "",
          f"_{d['page_count']} pages. Built from `out/{slug}/handoff/00-CHECKLIST.md`; every field and price is in "
          "`0-full-checklist.md` if you need more than this page._"]
    return "\n".join(L) + "\n"


def _sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sources(d: dict) -> dict:
    return {k: {"path": d[k], "sha256": _sha(d[k])} for k in ("checklist", "interior", "cover")} | \
           {"description_sha256": hashlib.sha256(d["description"].encode()).hexdigest()}


def build(book_dir: str) -> str:
    """(Re)build out/<book>/publish-kit/ and return its path. Raises KitError, leaving any old kit untouched."""
    d = read_handoff(book_dir)
    kit = os.path.join(book_dir, KIT)
    tmp = kit + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    texts = {"1-description.txt": d["description"] + "\n",
             "2-ai-disclosure.txt": "KDP asks: Does your book contain AI-generated content?\n\n" + "\n\n".join(d["ai"]) + "\n",
             "3-keywords.txt": "\n".join(d["keywords"]) + "\n",
             "4-categories.txt": "\n".join(d["categories"]) + "\n",
             "0-STEPS.md": steps_md(d, book_dir)}
    for name, body in texts.items():
        with open(os.path.join(tmp, name), "w", encoding="utf-8") as f:
            f.write(body)
    shutil.copyfile(d["interior"], os.path.join(tmp, "5-interior.pdf"))
    shutil.copyfile(d["cover"], os.path.join(tmp, "6-cover.pdf"))
    shutil.copyfile(d["checklist"], os.path.join(tmp, "0-full-checklist.md"))
    with open(os.path.join(tmp, "kit.json"), "w", encoding="utf-8") as f:
        json.dump({"title": d["title"], "files": [x[0] for x in FILES], "built_from": sources(d)}, f, indent=2)
    shutil.rmtree(kit, ignore_errors=True)
    os.replace(tmp, kit)
    return kit


def check(book_dir: str) -> list[str]:
    """What is wrong with the kit now ([] = complete and matches the handoff)."""
    kit = os.path.join(book_dir, KIT)
    try:
        with open(os.path.join(kit, "kit.json"), encoding="utf-8") as f:
            man = json.load(f)
    except (OSError, ValueError):
        return ["no publish kit (kit.json missing or unreadable)"]
    out = [f"{n} missing" for n in [x[0] for x in FILES] + ["0-STEPS.md"]
           if not os.path.isfile(os.path.join(kit, n)) or os.path.getsize(os.path.join(kit, n)) == 0]
    try:
        if man.get("built_from") != sources(read_handoff(book_dir)):
            out.append("the handoff changed since the kit was built")
    except KitError as e:
        out.append(f"handoff incomplete: {e}")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("book_dir")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args(argv)
    if a.check:
        bad = check(a.book_dir)
        print("OK: publish kit complete" if not bad else "FAIL: " + "; ".join(bad))
        return 1 if bad else 0
    try:
        print(f"OK: publish kit -> {build(a.book_dir)}")
        return 0
    except KitError as e:
        print(f"REFUSED: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
