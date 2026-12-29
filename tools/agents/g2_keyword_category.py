#!/usr/bin/env python3
"""G2 Keyword & Category Picker (AK-32): the 7 KDP keyword boxes and categories.

Kind: code. Deterministic and explainable. Inputs: the titled concept and
the Gate 1 result (autocomplete phrases, competitor titles, the categories
those competitors rank in). Optional: the brief's `keyword_terms` (umbrella
words the AI step maps to page numbers, e.g. "baking": [7, 12, 27]).
Rules and dates: docs/research/g2_kdp_rules.md. Reasoning:
docs/research/g2_keyword_category.md.

    python tools/agents/g2_keyword_category.py --concept c.json --gate1 g1.json --out c.json [--brief b.json]

Keyword rules enforced (KDP G201298500, read 2026-11-07, plus ours):
  * exactly 7, each <= 50 characters, no quotes, no HTML
  * no health / sales / brand / Amazon-program wording
  * every box adds at least one word not already in the title, subtitle,
    categories or an earlier box (Amazon pools them; repeats are wasted)
  * no box is a plural/spacing/case variant of another
  * TRUTH GUARD: every topic word must describe >= 3 pages or the book's
    theme. A keyword that promises something the book doesn't have is
    misleading metadata, and KDP removes books for it.

Categories: KDP allows 3 (G200652170, re-read 2026-11-09). `categories` holds
the first two and `category_3` the third; build_handoff.py merges them into
one 3-line checklist (AK-48).
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import g2_common as C  # noqa: E402

META = {"agent_id": "g2_keyword_category", "name": "Keyword & Category Picker",
        "kind": "code", "ticket": "AK-32"}

N_KEYWORDS = 7
KW_MAX = 50
TOPIC_MIN_PAGES = 3
INTENT = {"relaxing"}                       # mood words our rules allow
SYNONYMS = {"fall": "autumn"}               # US search word -> concept word
SOURCE_WEIGHT = {"autocomplete": 3.0, "competitor": 2.0, "seed": 1.5,
                 "audience": 1.2, "term": 1.0, "feature": 0.8}

BASE = "Books > Crafts, Hobbies & Home > Crafts & Hobbies > Coloring Books for Grown-Ups"
# Leaf name -> words that make it relevant. `seen` = the name appeared on a
# ranked competitor in our Canopy archive (verified Amazon category name).
LEAVES = {
    "Flowers & Landscapes": ({"flower", "floral", "garden", "landscape", "nature",
                              "botanical", "countryside", "meadow", "lavender",
                              "daffodil", "foxglove", "primrose", "rose"}, True),
    "Cities & Architecture": ({"architecture", "building", "house", "cottage", "interior",
                               "room", "kitchen", "village", "town", "city", "street"}, True),
    "Mandalas & Patterns": ({"mandala", "pattern", "geometric", "tile"}, True),
    "Comics & Manga": ({"comic", "manga", "anime", "cartoon"}, True),
    "Animals": ({"animal", "dog", "bird", "fox", "owl", "horse", "wildlife",
                 "rabbit", "bear"}, False),
    "Fantasy": ({"fairy", "dragon", "unicorn", "magic", "mermaid", "fantasy", "wizard"}, False),
}


def kw_tokens(text: str) -> set[str]:
    # "witch's" is the word "witch" (AK-181: the possessive hid it, so "witchy"
    # and "witch" keywords were wrongly refused as untrue)
    toks = {re.sub(r"'s?$", "", t) for t in C.content_tokens(text)}
    return {SYNONYMS.get(t, t) for t in toks if t}


def _adjective_base(tok: str) -> str | None:
    """'witchy' -> 'witch', 'flowery' -> 'flower': the -y adjective of a noun."""
    if len(tok) > 4 and tok.endswith("y") and not tok.endswith(("ly", "ay", "ey", "oy", "uy")):
        return tok[:-1]
    return None


class Truth:
    """Which words is this book allowed to be found under?"""

    def __init__(self, c: dict, terms: dict):
        core_text = " ".join([c["theme"], c["world"], c.get("title", ""),
                              c.get("subtitle", ""), " ".join(c["sections"]),
                              " ".join(c["audience"]), " ".join(map(str, c["style"].values()))])
        self.core = kw_tokens(core_text)
        self.page_freq = Counter()
        for p in c["page_plan"]:
            self.page_freq.update(kw_tokens(p["subject"]))
        n = len(c["page_plan"])
        self.terms = {}
        for term, pages in (terms or {}).items():
            if not isinstance(pages, list) or not all(isinstance(x, int) for x in pages):
                raise C.Refusal(f"keyword_terms[{term!r}] must be a list of page numbers")
            valid = {x for x in pages if 1 <= x <= n}
            if len(valid) != len(pages):
                raise C.Refusal(f"keyword_terms[{term!r}] cites pages outside 1-{n}")
            if len(valid) >= TOPIC_MIN_PAGES:
                self.terms.update({t: sorted(valid) for t in kw_tokens(term)})

    def ok(self, tok: str) -> bool:
        base = _adjective_base(tok)
        if base and base not in C.STOP and base not in C.GENERIC and self._ok(base):
            return True
        return self._ok(tok)

    def _ok(self, tok: str) -> bool:
        return (tok in C.STOP or tok in C.GENERIC or tok in INTENT or tok in self.core
                or self.page_freq[tok] >= TOPIC_MIN_PAGES or tok in self.terms)

    def why_not(self, phrase: str) -> list[str]:
        return sorted(t for t in kw_tokens(phrase) if not self.ok(t))


def clean(phrase: str) -> str:
    p = re.sub(r"[\"“”‘’]", "", phrase.lower())
    p = re.sub(r"[^a-z0-9&' ]+", " ", p)
    return re.sub(r"\s+", " ", p).strip()


def candidates(c: dict, g: dict, brief: dict) -> list[tuple[str, str]]:
    out = []
    ev = g.get("evidence") or {}
    for s in [g.get("keyword", "")] + list(ev.get("autocomplete") or []):
        out.append((clean(s), "autocomplete"))
    for s in g.get("snapshots") or []:
        for seg in re.split(r"[:,(|/)\-–—]", s.get("title", "")):
            if 2 <= len(seg.split()) <= 6:
                out.append((clean(seg), "competitor"))
    for s in brief.get("keyword_seeds") or []:
        out.append((clean(s), "seed"))
    for a in c["audience"]:
        out.append((clean(f"coloring book for {a}"), "audience"))
    for t in (brief.get("keyword_terms") or {}):
        out.append((clean(f"{t} coloring book"), "term"))
    # AK-181: the concept's own named features that are drawn on >= 3 pages
    # (e.g. "cat", "owl", "toad") are true and specific; offer them last so a
    # thin autocomplete pool does not stall the book at Concept.
    named = kw_tokens(" ".join(str(c.get(k) or "") for k in ("world", "thread", "concept_summary", "theme")))
    freq = Counter()
    for p in c.get("page_plan") or []:
        freq.update(kw_tokens(p.get("subject", "")))
    feats = sorted((t for t in named if freq[t] >= TOPIC_MIN_PAGES and t not in C.STOP
                    and t not in C.GENERIC and not t.isdigit()), key=lambda t: (-freq[t], t))
    for t in feats:
        out.append((clean(f"{t} coloring book"), "feature"))
    seen, uniq = set(), []
    for p, src in out:
        if p and p not in seen:
            seen.add(p)
            uniq.append((p, src))
    return uniq


def reject_reason(p: str, truth: Truth) -> str | None:
    if len(p) > KW_MAX:
        return f"{len(p)} chars > {KW_MAX}"
    if len(p.split()) < 2:
        return "single word"
    bad = C.banned_wording(p)
    if bad:
        return f"banned wording {bad}"
    if C.uk_spellings(p):
        return "UK spelling"
    off = truth.why_not(p)
    if off:
        return f"not true of this book: {off}"
    return None


def pick_keywords(c: dict, g: dict, brief: dict, category_words: set[str]):
    truth = Truth(c, brief.get("keyword_terms"))
    covered = kw_tokens(f"{c['title']} {c['subtitle']}") | category_words
    picked, rejected = [], []
    pool = []
    for p, src in candidates(c, g, brief):
        why = reject_reason(p, truth)
        if why:
            rejected.append({"phrase": p, "source": src, "why": why})
        else:
            pool.append((p, src))
    while len(picked) < N_KEYWORDS and pool:
        best = None
        for p, src in pool:
            toks = kw_tokens(p)
            if any(toks <= kw_tokens(q["keyword"]) or kw_tokens(q["keyword"]) <= toks
                   for q in picked):
                continue                                    # variant of an earlier box
            new = toks - covered - C.GENERIC - C.STOP
            if not new:
                continue
            score = SOURCE_WEIGHT[src] * len(new)
            if best is None or score > best[0] or (score == best[0] and len(p) < len(best[1])):
                best = (score, p, src, new)
        if best is None:
            break
        _, p, src, new = best
        picked.append({"keyword": p, "source": src, "adds": sorted(new)})
        covered |= kw_tokens(p)
        pool = [x for x in pool if x[0] != p]
    if len(picked) < N_KEYWORDS:
        raise C.Refusal(f"only {len(picked)} keyword(s) add new, true words "
                        f"(need {N_KEYWORDS}). Add keyword_seeds or keyword_terms to the "
                        "brief, or re-run Gate 1 to get autocomplete phrases. "
                        f"Rejected: {[r['phrase'] + ' (' + r['why'] + ')' for r in rejected[:5]]}")
    return picked, rejected


def pick_categories(c: dict, g: dict):
    truth_pages = Counter()
    for p in c["page_plan"]:
        truth_pages.update(kw_tokens(p["subject"]))
    core = kw_tokens(" ".join([c["theme"], c["world"], c.get("title", "")]))
    comp = Counter((s.get("sub_category") or "") for s in g.get("snapshots") or [])
    scored = []
    for leaf, (terms, seen) in LEAVES.items():
        pages = sum(1 for p in c["page_plan"] if kw_tokens(p["subject"]) & terms)
        relevant = pages >= TOPIC_MIN_PAGES or bool(core & terms)
        n_comp = comp.get(f"{leaf} Coloring Books for Grown-Ups", 0)
        if relevant:
            scored.append((pages + 3 * n_comp + (5 if core & terms else 0), leaf, pages,
                           n_comp, seen))
    scored.sort(key=lambda x: (-x[0], x[1]))
    chosen = [{"path": f"{BASE} > {leaf}", "why": f"{pages} pages match; "
               f"{n_comp} Gate 1 competitor(s) rank here; name "
               f"{'seen on ranked competitors' if seen else 'reported, not yet seen in our data'}"}
              for _, leaf, pages, n_comp, seen in scored[:2]]
    chosen.append({"path": BASE, "why": "the parent shelf for every adult colouring book; "
                   f"{comp.get('Coloring Books for Grown-Ups', 0)} Gate 1 competitor(s) rank here"})
    chosen = chosen[:3]
    unmapped = sorted(k for k in comp if k and not any(k.startswith(l) for l in LEAVES)
                      and k != "Coloring Books for Grown-Ups")
    return chosen, unmapped


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--concept", required=True)
    ap.add_argument("--gate1", required=True)
    ap.add_argument("--brief", help="optional: keyword_seeds / keyword_terms from the AI step")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)

    c = C.load_json(a.concept, "concept")
    g = C.load_json(a.gate1, "Gate 1 result")
    brief = C.load_json(a.brief, "brief") if a.brief else {}
    if (c.get("differentiation") or {}).get("verdict") != "PASS":
        raise C.Refusal("concept has no differentiation PASS (run g2_differentiator)")
    for k in ("title", "subtitle", "page_plan", "theme", "world", "sections", "audience", "style"):
        if not c.get(k):
            raise C.Refusal(f"concept is missing {k!r} (run the earlier G2 agents first)")
    if not isinstance(g.get("snapshots"), list):
        raise C.Refusal("Gate 1 result has no snapshots list")

    cats, unmapped = pick_categories(c, g)
    if len(cats) < 2:
        raise C.Refusal("no relevant subcategory under Coloring Books for Grown-Ups fits this "
                        "book, so only the parent shelf is left (build_handoff needs 2). Add "
                        "the right leaf to LEAVES in g2_keyword_category.py, with evidence. "
                        f"Competitor categories seen: {unmapped}")
    cat_words = set()
    for x in cats:
        cat_words |= kw_tokens(x["path"].split(" > ")[-1])
    kws, rejected = pick_keywords(c, g, brief, cat_words)

    c["keywords"] = [k["keyword"] for k in kws]
    c["categories"] = [x["path"] for x in cats[:2]]
    c["category_3"] = (cats[2]["path"] if len(cats) > 2 else
                       "Leave empty: no third category is relevant to this book")
    c["keyword_report"] = {"picked": kws, "rejected": rejected[:40],
                           "rules_source": "docs/research/g2_kdp_rules.md (read 2026-11-07)"}
    c["category_report"] = {"chosen": cats, "unmapped_competitor_categories": unmapped,
                            "note": "KDP allows 3 categories; the third is in category_3 and "
                                    "build_handoff.py lists all three"}
    c.setdefault("pipeline", {})["g2_keyword_category"] = dt.date.today().isoformat()
    C.write_json_atomic(a.out, c)

    C.write_state(META, result="OK",
                  reason=f"{len(kws)} keywords, {len(cats)} categories for {c['concept_id']}",
                  inputs=[str(a.concept), str(a.gate1)] + ([str(a.brief)] if a.brief else []),
                  outputs=[{"label": f"Keywords & categories: {c['title']}", "path": str(a.out),
                            "kind": "json"}],
                  metrics={"keywords": len(kws), "categories": len(cats),
                           "new_words_added": sum(len(k["adds"]) for k in kws),
                           "candidates_rejected": len(rejected)},
                  honesty=C.honesty_of(g))
    # AK-108 (only money depends on the owner): no separate "check the category picker" card. She is in the
    # picker anyway while publishing (KDP stays hers); the handoff's category step says to pick the closest
    # path if one isn't shown word for word, so there is nothing to report back.
    C.write_needs(META["agent_id"], [])
    print(f"keywords -> {a.out}")
    for i, k in enumerate(kws, 1):
        print(f"  {i}. {k['keyword']:<50} [{k['source']}] +{','.join(k['adds'])}")
    for x in cats:
        print(f"  category: {x['path']}")
    return 0


if __name__ == "__main__":
    sys.exit(C.run_cli(META, main))
