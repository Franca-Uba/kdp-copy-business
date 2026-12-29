#!/usr/bin/env python3
"""G2 Differentiator (AK-30): is this concept clearly different?

Compares a concept with the competitors Gate 1 found and with our own
catalogue (data/g2/catalogue.jsonl). It guards against the
near-identical-AI-batch pattern that Amazon removes catalogues for, and
tells the concept where its open angles are. Reasoning:
docs/research/g2_differentiator.md.

    python tools/agents/g2_differentiator.py --concept c.json --gate1 g1.json --out c.json [--register]

Verdicts: PASS (exit 0) · SHARPEN (exit 3: too few open angles, fixable in
the brief) · BLOCK (exit 4: too close to a competitor or to our own book).
The verdict is written into the concept; later G2 agents refuse anything
but PASS. Exit 2 = refused input.
"""
from __future__ import annotations

import argparse
import datetime as dt
import itertools
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import g2_common as C  # noqa: E402

META = {"agent_id": "g2_differentiator", "name": "Differentiator", "kind": "AI", "ai": False, "ai_what": "code (rules): no AI model",
        "ticket": "AK-30"}

TITLE_CLASH = 0.5      # Jaccard of content words, our title+subtitle vs theirs
THEME_CLASH = 0.5      # our theme/world words vs one of our own earlier books
PAGE_SAME = 0.6        # two page lines this similar are the same picture
PAGE_OVERLAP_MAX = 0.25  # share of our pages already drawn in one earlier book
CROWDED = 0.25         # an angle claimed by more than this share of competitors is crowded
MIN_OPEN_ANGLES = 2

# Angle axes a colouring book can claim. `claims` detects the claim in a
# competitor title; `backed` checks our concept really delivers it.
AXES = {
    "bold_easy": {
        "claims": r"\bbold\b|\beasy\b|\bsimple\b|large print|\bbig\b",
        "backed": lambda c: bool(re.search(r"thick|bold|large|open shapes",
                                           json.dumps(c.get("style", {})), re.I)),
        "label": "bold, easy lines"},
    "seniors": {
        "claims": r"\bseniors?\b|\belderly\b",
        "backed": lambda c: any("senior" in a.lower() for a in c.get("audience", [])),
        "label": "made for seniors"},
    "design_count_50plus": {
        "claims": None,   # numeric, see claims_axis()
        "backed": lambda c: c.get("design_count", 0) >= 50,
        "label": "50+ designs"},
    "single_sided": {
        "claims": r"single[- ]sided|one[- ]sided",
        "backed": lambda c: c.get("page_count", 0) >= 2 * c.get("design_count", 999),
        "label": "single-sided pages"},
    "seasonal_structure": {
        "claims": r"\bseasons?\b|\bseasonal\b|\byear\b",
        "backed": lambda c: sum(bool(re.search(r"spring|summer|autumn|fall|winter",
                                               s, re.I)) for s in c.get("sections", [])) >= 2,
        "label": "organised by season"},
    "narrative_thread": {
        "claims": r"\bstory\b|\bjourney\b|\bhidden\b|\bseek\b|\bfind\b|treasure|\bhunt\b",
        "backed": lambda c: len(C.words(c.get("thread", ""))) >= 10,
        "label": "a thread through the book (e.g. something hidden on every page)"},
    "kids_crossover": {
        "claims": r"\bkids\b|\bchildren\b|\bteens?\b",
        "backed": lambda c: any(re.search(r"kid|child|teen", a, re.I)
                                for a in c.get("audience", [])),
        "label": "for kids as well as adults"},
    "intricate": {
        "claims": r"intricate|detailed|advanced|complex",
        "backed": lambda c: bool(re.search(r"intricate|fine|high detail",
                                           json.dumps(c.get("style", {})), re.I)),
        "label": "intricate, detailed designs"},
}


CONFLICTS = {"bold_easy": ("intricate",), "intricate": ("bold_easy",)}

# Labels that mean exactly the same claim as a known axis (AK-99 fix). Anything else is NOT an angle: it is kept
# as a "theme note" that no copy agent treats as a claim. A seasonal moment ("adult_valentine") is the niche
# itself, not a point of difference: every competitor in a Valentine search claims it.
ALIASES = {
    "bold": "bold_easy", "easy": "bold_easy", "bold_and_easy": "bold_easy", "bold_lines": "bold_easy",
    "large_print": "bold_easy", "simple": "bold_easy", "beginner": "bold_easy", "beginners": "bold_easy",
    "senior": "seniors", "for_seniors": "seniors", "senior_friendly": "seniors", "seniors_friendly": "seniors",
    "50_designs": "design_count_50plus", "50plus": "design_count_50plus", "design_count": "design_count_50plus",
    "fifty_plus_designs": "design_count_50plus",
    "single_sided_pages": "single_sided", "one_sided": "single_sided", "single_side": "single_sided",
    "seasonal": "seasonal_structure", "seasons": "seasonal_structure", "four_seasons": "seasonal_structure",
    "story": "narrative_thread", "thread": "narrative_thread", "hidden_character": "narrative_thread",
    "hidden_object": "narrative_thread", "seek_and_find": "narrative_thread",
    "kids": "kids_crossover", "family": "kids_crossover", "all_ages": "kids_crossover",
    "detailed": "intricate", "advanced": "intricate",
}


def normalise_angles(raw) -> tuple[list[str], list[dict]]:
    """Any `angle` value -> (known axes, in order, no repeats; [{"label", "why"}] for what was not an axis).
    Never raises: an AI-invented label must not kill a book (17 Nov 2026, 'adult_valentine')."""
    if raw is None:
        return [], []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return [], [{"label": str(raw)[:60], "why": f"angle was a {type(raw).__name__}, not a list; ignored"}]
    out, notes = [], []
    for a in raw:
        if not isinstance(a, str) or not a.strip():
            notes.append({"label": str(a)[:60], "why": "not a text label; ignored"})
            continue
        key = re.sub(r"[^a-z0-9]+", "_", a.strip().lower()).strip("_")
        ax = key if key in AXES else ALIASES.get(key)
        if ax:
            if ax not in out:
                out.append(ax)
            if ax != key:
                notes.append({"label": a, "why": f"same claim as known angle {ax!r}; mapped"})
        else:
            notes.append({"label": a, "why": "not a checkable angle; kept as a theme note, never claimed in copy"})
    return out, notes


def claims_axis(axis: str, title: str) -> bool:
    if axis == "design_count_50plus":
        return any(int(n) >= 50 for n in re.findall(r"\b(\d{2,3})\b", title))
    return bool(re.search(AXES[axis]["claims"], title, re.I))


def competitor_titles(g: dict) -> list[str]:
    snaps = g.get("snapshots")
    if not isinstance(snaps, list) or not snaps:
        raise C.Refusal("Gate 1 result has no competitor snapshots to compare against")
    titles = [s.get("title", "") for s in snaps if isinstance(s, dict) and s.get("title")]
    if len(titles) < 3:
        raise C.Refusal(f"only {len(titles)} competitor titles; need at least 3 to judge")
    return titles


def load_catalogue(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            raise C.Refusal(f"catalogue {path} line {i} is not valid JSON; "
                            "fix it before comparing (a silent skip could hide a clash)") from None
        if not isinstance(r, dict) or not r.get("concept_id"):
            raise C.Refusal(f"catalogue {path} line {i} has no concept_id")
        rows.append(r)
    return rows


def title_text(c: dict) -> str:
    return " ".join(x for x in (c.get("title"), c.get("subtitle")) if x)


def title_clash(title: str, others: list[str]) -> tuple[float, str]:
    """Nearest title by content-word Jaccard (generic colouring words removed)."""
    mine = C.content_tokens(title) - C.GENERIC
    best = (0.0, "")
    for o in others:
        j = C.jaccard(mine, C.content_tokens(o) - C.GENERIC)
        if j > best[0]:
            best = (j, o)
    return best


def page_overlap(ours: list[str], theirs: list[str]) -> float:
    if not ours or not theirs:
        return 0.0
    a = [C.content_tokens(p) for p in ours]
    b = [C.content_tokens(p) for p in theirs]
    same = sum(1 for x in a if any(C.jaccard(x, y) >= PAGE_SAME for y in b))
    return same / len(a)


def assess(c: dict, comp: list[str], catalogue: list[dict]) -> dict:
    for k in ("concept_id", "theme", "world", "page_plan", "design_count"):
        if not c.get(k):
            raise C.Refusal(f"concept is missing {k!r} (run g2_concept_writer first)")
    reasons, verdict = [], "PASS"
    own = [r for r in catalogue if r["concept_id"] != c["concept_id"]]
    pages = [p["subject"] for p in c["page_plan"]]
    theme = " ".join([c["theme"], c["world"]])

    # 1. competitors: our theme words and (if written) title vs theirs
    near_comp = title_clash(theme + " " + title_text(c), comp)
    if near_comp[0] >= TITLE_CLASH:
        verdict = "BLOCK"
        reasons.append(f"too close to competitor {near_comp[1]!r} "
                       f"(word overlap {near_comp[0]:.2f} >= {TITLE_CLASH})")

    # 2. our own catalogue: theme, title and page plan
    near_own = {"concept_id": None, "theme_overlap": 0.0, "page_overlap": 0.0}
    for r in own:
        th = C.jaccard(C.content_tokens(theme) - C.GENERIC,
                       C.content_tokens(" ".join([r.get("theme", ""), r.get("world", "")])) - C.GENERIC)
        po = page_overlap(pages, r.get("page_subjects", []))
        if max(th, po) > max(near_own["theme_overlap"], near_own["page_overlap"]):
            near_own = {"concept_id": r["concept_id"], "theme_overlap": round(th, 2),
                        "page_overlap": round(po, 2)}
        if th >= THEME_CLASH:
            verdict = "BLOCK"
            reasons.append(f"theme repeats our own {r['concept_id']} (overlap {th:.2f})")
        if po > PAGE_OVERLAP_MAX:
            verdict = "BLOCK"
            reasons.append(f"{po:.0%} of pages are already drawn in our {r['concept_id']} "
                           f"(max {PAGE_OVERLAP_MAX:.0%}): the near-identical batch pattern")
        if title_text(c) and r.get("title"):
            tj, _ = title_clash(title_text(c), [title_text(r)])
            if tj >= TITLE_CLASH:
                verdict = "BLOCK"
                reasons.append(f"title too close to our own {r['concept_id']} ({tj:.2f})")

    # 3. angles: what we claim that few competitors claim
    share = {ax: (sum(claims_axis(ax, t) for t in comp) / len(comp)) if comp else 0.0 for ax in AXES}
    claimed, angle_notes = normalise_angles(c.get("angle"))
    dropped = [n for n in angle_notes if not n["why"].startswith("same claim")]
    if dropped:
        reasons.append("not angles (kept as theme notes): " + ", ".join(str(n["label"]) for n in dropped))
    unbacked = [a for a in claimed if not AXES[a]["backed"](c)]
    if unbacked:
        raise C.Refusal(f"concept claims angle(s) {unbacked} it does not deliver "
                        "(misleading the buyer is a KDP content-guideline breach)")
    open_ = [a for a in claimed if share[a] <= CROWDED]
    crowded = [a for a in claimed if share[a] > CROWDED]
    if verdict == "PASS" and len(open_) < MIN_OPEN_ANGLES:
        verdict = "SHARPEN"
        reasons.append(f"only {len(open_)} open angle(s); need {MIN_OPEN_ANGLES}")
    blocked = {b for a in claimed for b in CONFLICTS.get(a, ())}
    suggestions = [f"{a}: {AXES[a]['label']} ({share[a]:.0%} of competitors claim it)"
                   for a in sorted(AXES, key=lambda x: share[x])
                   if a not in claimed and a not in blocked and share[a] <= CROWDED]
    if verdict == "PASS":
        reasons.append(f"open angles: {', '.join(AXES[a]['label'] for a in open_)}")

    return {
        "verdict": verdict,
        "competitors_compared": len(comp),
        "competitor_titles": comp,
        "nearest_competitor": {"title": near_comp[1], "overlap": round(near_comp[0], 2)},
        "own_catalogue_compared": len(own),
        "nearest_own": near_own,
        "angle_share": {a: round(s, 2) for a, s in share.items()},
        "angle_open": open_,
        "angle_crowded": crowded,
        "angle_claimed": claimed,
        "angle_notes": angle_notes,
        "suggestions": suggestions,
        "reasons": reasons,
    }


def register(path: Path, c: dict) -> None:
    rows = [r for r in load_catalogue(path) if r["concept_id"] != c["concept_id"]]
    rows.append({"concept_id": c["concept_id"], "theme": c["theme"], "world": c["world"],
                 "title": c.get("title"), "subtitle": c.get("subtitle"),
                 "page_subjects": [p["subject"] for p in c["page_plan"]],
                 "registered": c.get("generated")})
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                   encoding="utf-8")
    tmp.replace(path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--concept", required=True)
    ap.add_argument("--gate1", required=True)
    ap.add_argument("--catalogue", default=str(C.data_root() / "g2" / "catalogue.jsonl"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--register", action="store_true",
                    help="on PASS, add this concept to our catalogue")
    a = ap.parse_args(argv)

    c = C.load_json(a.concept, "concept")
    g = C.load_json(a.gate1, "Gate 1 result")
    comp = competitor_titles(g)
    cat = load_catalogue(Path(a.catalogue))
    d = assess(c, comp, cat)
    d["checked"] = dt.date.today().isoformat()
    # later agents read only checkable claims; the rest stays visible as theme notes (AK-99 fix)
    c["angle"] = d["angle_claimed"]
    if d["angle_notes"]:
        c["theme_notes"] = sorted({*(c.get("theme_notes") or []), *(str(n["label"]) for n in d["angle_notes"]
                                                                     if not n["why"].startswith("same claim"))})
    c["differentiation"] = d
    c.setdefault("pipeline", {})["g2_differentiator"] = d["checked"]
    C.write_json_atomic(a.out, c)
    if a.register and d["verdict"] == "PASS":
        register(Path(a.catalogue), c)

    C.write_state(META, result="OK" if d["verdict"] == "PASS" else "FAILED",
                  reason=f"{c['concept_id']}: {d['verdict']} - {d['reasons'][0]}"[:200],
                  inputs=[str(a.concept), str(a.gate1), str(a.catalogue)],
                  outputs=[{"label": f"Differentiation: {c['theme']}", "path": str(a.out),
                            "kind": "json"}],
                  metrics={"competitors_compared": d["competitors_compared"],
                           "own_titles_compared": d["own_catalogue_compared"],
                           "open_angles": len(d["angle_open"]),
                           "nearest_competitor_overlap": d["nearest_competitor"]["overlap"]},
                  honesty=C.honesty_of(g))
    C.write_needs(META["agent_id"], [])
    print(f"{d['verdict']}: " + "; ".join(d["reasons"]))
    for s in d["suggestions"][:3]:
        print(f"  open angle you could add -> {s}")
    return {"PASS": 0, "SHARPEN": 3, "BLOCK": 4}[d["verdict"]]


if __name__ == "__main__":
    sys.exit(C.run_cli(META, main))
