#!/usr/bin/env python3
"""G6 book-facts check (AK-72): a post may only say the book IS what the book says it is.

Why: three approved week-1 pins said "Cottagecore Kitchen is a herb garden coloring book".
The writer had used a hidden Amazon search keyword as a description. the owner: "it should
never happen again". The writer is fixed; this is the second lock, in the Content Reviewer,
and it runs on every post before it is sent, including posts already approved.

The rule
  A sentence that says what the book is ("<Title> is a ... coloring book", "this is a ...
  coloring book", "<Title>: a ... coloring book") is a claim. The theme words in it must come
  from the book's own identity: its title, subtitle, niche line, theme or description.
  Each run of theme words must appear there as a phrase. Generic words (bold, easy, cozy,
  for adults, ...) are always fine.
  A backend keyword is a search string for a side theme. It is accepted as a description
  only if it passes the same rule, i.e. only when it is true of the book
  ("cottage kitchen coloring book" is; "herb garden coloring book" is not).

Not checked here: claims that don't use the word "coloring book" (the AI editor's honesty
score covers those). If the book's facts can't be read, a claim is NOT waved through: the
result is "unknown" and the reviewer sends it to the owner.

  python tools/agents/g6_book_facts.py out/<book>/concept.json "text to check"
"""
from __future__ import annotations

import json
import re
import sys

VERSION = "book-facts/1"
BOOK = r"colou?ring\s+book"
# words that describe any colouring book and so claim nothing about THIS one
GENERIC = set("""a an the and or of for with to in on this our my your new little big
bold easy simple large print cozy cosy calm quiet slow relaxing fun cute lovely pretty beautiful
adult adults grown ups grownups senior seniors beginner beginners women men teens everyone all ages
coloring colouring book books page pages single sided one-sided paperback 8.5 x 11 inch
year seasonal seasons scenes scene designs design original""".split())
CLAIM_RES = [
    re.compile(rf"\bis\s+(?:an?|the)\s+([^.!?\n:;]{{0,80}}?{BOOK})", re.I),
    re.compile(rf"[:,–—-]\s*(?:an?|the)\s+([^.!?\n:;]{{0,80}}?{BOOK})", re.I),
]
WORD = re.compile(r"[a-z0-9']+")


def facts_from_concept(concept) -> dict | None:
    """The book's identity text and its backend keywords, or None if there is nothing to go on."""
    if not isinstance(concept, dict):
        return None
    parts = [concept.get(k) for k in ("title", "subtitle", "niche_keyword", "theme", "description")]
    ident = " \n ".join(str(p) for p in parts if isinstance(p, str) and p.strip())
    if not isinstance(concept.get("title"), str) or not concept["title"].strip() or len(ident) < 20:
        return None
    kws = [k.strip().lower() for k in (concept.get("keywords") or []) if isinstance(k, str) and k.strip()]
    return {"title": concept["title"].strip(), "identity": ident, "keywords": kws}


def _stem(w: str) -> str:
    w = w.lower().strip("'")
    for suf in ("ies", "es", "s"):
        if len(w) > 4 and w.endswith(suf):
            return w[:-len(suf)] + ("y" if suf == "ies" else "")
    return w


def _runs(phrase: str) -> list[list[str]]:
    """Theme-word runs in a claim, e.g. 'cozy cottage kitchen coloring book for adults' -> [[cottage, kitchen]]."""
    runs, cur = [], []
    for w in WORD.findall(re.split(BOOK, phrase.lower())[0]):
        if w in GENERIC or w.isdigit():
            if cur:
                runs.append(cur)
            cur = []
        else:
            cur.append(_stem(w))
    if cur:
        runs.append(cur)
    return runs


def _in_identity(run: list[str], ident_words: list[str]) -> bool:
    n = len(run)
    for i in range(len(ident_words) - n + 1):
        if all(ident_words[i + j] == run[j] or (n == 1 and len(run[j]) >= 5 and ident_words[i].startswith(run[j]))
               for j in range(n)):
            return True
    return False


def claims(text: str) -> list[str]:
    """Every '... coloring book' phrase the text uses to say what a book is."""
    out = []
    for rx in CLAIM_RES:
        for m in rx.finditer(text if isinstance(text, str) else ""):
            p = " ".join(m.group(1).split())
            if p.lower() not in (x.lower() for x in out):
                out.append(p)
    return out


def check(text: str, facts: dict | None) -> dict:
    """-> {"by", "ok": True|False|None, "claims": [...], "problems": [...]}.
    ok None = there is a claim but the book's facts could not be read (never treated as fine)."""
    found = claims(text)
    if not found:
        return {"by": VERSION, "ok": True, "claims": [], "problems": []}
    if not facts or not isinstance(facts.get("identity"), str):
        return {"by": VERSION, "ok": None, "claims": found,
                "problems": ["the book's own description could not be read, so what the post says "
                             "the book is was not checked"]}
    ident = [_stem(w) for w in WORD.findall(facts["identity"].lower())]
    kws = facts.get("keywords") or []
    problems = []
    for c in found:
        bad = [" ".join(r) for r in _runs(c) if not _in_identity(r, ident)]
        if not bad:
            continue
        kw = next((k for k in kws if _runs(k) and all(" ".join(r) in " ".join(sum(_runs(c), [])) for r in _runs(k))
                   and any(" ".join(r) in bad or any(b in " ".join(r) for b in bad) for r in _runs(k))), None)
        why = (f"calls the book '{c}', but '{', '.join(bad)}' is not in its title, subtitle, niche line or description")
        if kw:
            why += f" (it is a hidden Amazon search keyword: '{kw}')"
        problems.append(why)
    return {"by": VERSION, "ok": not problems, "claims": found, "problems": problems}


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__)
        sys.exit(2)
    with open(sys.argv[1], encoding="utf-8") as fh:
        res = check(sys.argv[2], facts_from_concept(json.load(fh)))
    print(json.dumps(res, indent=1, ensure_ascii=False))
    sys.exit(0 if res["ok"] else 1)
