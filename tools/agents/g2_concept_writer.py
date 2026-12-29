#!/usr/bin/env python3
"""G2 Concept Writer (AK-29): turns a Gate 1 PASS into a book concept.

Kind: AI. The creative brief (world, thread, audience, style, and the flat plan
of 50-55 page lines) is drafted by the AI stage g2_concept_ai.py (AK-99) into
data/plans/<id>.json, which backlog_bridge turns into `brief.json`. This
code is the half that makes it trustworthy: it refuses a weak or broken brief
and assembles the concept JSON that the other G2 agents and build_handoff.py
read. Research and reasoning: docs/research/g2_concept_writer.md.

    python tools/agents/g2_concept_writer.py --gate1 gate1.json --brief brief.json --out concept.json

Exit 0 = concept written, 2 = refused (reason printed and recorded in state).
"""
from __future__ import annotations

import argparse
import datetime as dt
import itertools
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import g2_common as C  # noqa: E402

META = {"agent_id": "g2_concept_writer", "name": "Concept Writer", "kind": "AI", "ai": False, "ai_what": "code (rules): checks the brief; since AK-99 the brief is drafted by AI (g2_concept_ai, Claude Sonnet)",
        "ticket": "AK-29"}

NEAR_DUP = 0.6          # page lines sharing this much vocabulary are the same picture
MIN_SECTION_SHARE = 0.15
FRONT_MATTER_DEFAULT = 2  # title / "this book belongs to" page and its blank back
STYLE_KEYS = ("line_weight", "detail", "layout")


def check_gate1(g: dict) -> None:
    if g.get("verdict") != "PASS":
        raise C.Refusal(f"Gate 1 verdict is {g.get('verdict')!r}, not PASS. "
                        "A concept is only written for a niche that passed.")
    if not g.get("keyword"):
        raise C.Refusal("Gate 1 result has no keyword")
    ev = g.get("evidence") or {}
    need = ["best_rank", "median_rank", "titles_at_viable_rank", "entrenched_incumbents"]
    missing = [k for k in need if ev.get(k) is None]
    if missing:
        raise C.Refusal("Gate 1 evidence is missing " + ", ".join(missing))


def check_brief(b: dict) -> list[dict]:
    """Return the flat plan as [{n, section, subject}] or refuse."""
    for k in ("theme", "world", "thread", "audience", "style", "sections"):
        if not b.get(k):
            raise C.Refusal(f"brief is missing {k!r}")
    if not isinstance(b["audience"], list) or not all(isinstance(a, str) for a in b["audience"]):
        raise C.Refusal("brief.audience must be a list of strings")
    style = b["style"]
    if not isinstance(style, dict) or any(not style.get(k) for k in STYLE_KEYS):
        raise C.Refusal("brief.style needs " + ", ".join(STYLE_KEYS))
    if not isinstance(b["sections"], list):
        raise C.Refusal("brief.sections must be a list")

    plan, n = [], 0
    for s in b["sections"]:
        if not isinstance(s, dict) or not s.get("name") or not isinstance(s.get("pages"), list):
            raise C.Refusal("each section needs a name and a list of pages")
        for p in s["pages"]:
            if not isinstance(p, str) or len(C.content_tokens(p)) < 3:
                raise C.Refusal(f"page line too thin to brief an illustrator: {p!r} "
                                "(say the subject, the setting and one detail)")
            n += 1
            plan.append({"n": n, "section": s["name"], "subject": p.strip()})

    if not C.DESIGNS_MIN <= n <= C.DESIGNS_MAX:
        raise C.Refusal(f"{n} designs; the product spec is {C.DESIGNS_MIN}-{C.DESIGNS_MAX}")

    seen = {}
    for p in plan:
        key = p["subject"].lower()
        if key in seen:
            raise C.Refusal(f"page {p['n']} repeats page {seen[key]}: {p['subject']!r}")
        seen[key] = p["n"]
    toks = [C.content_tokens(p["subject"]) for p in plan]
    for (i, a), (j, b2) in itertools.combinations(enumerate(toks), 2):
        if C.jaccard(a, b2) >= NEAR_DUP:
            raise C.Refusal(f"pages {i + 1} and {j + 1} are near-duplicates "
                            f"({plan[i]['subject']!r} / {plan[j]['subject']!r})")

    for s in b["sections"]:
        share = len(s["pages"]) / n
        if share < MIN_SECTION_SHARE:
            raise C.Refusal(f"section {s['name']!r} has {len(s['pages'])} of {n} pages "
                            f"({share:.0%}); each needs at least {MIN_SECTION_SHARE:.0%}, "
                            "or merge it into another section")

    text = " ".join([b["theme"], b["world"], b["thread"], " ".join(b["audience"]),
                     " ".join(str(v) for v in style.values()),
                     " ".join(p["subject"] for p in plan),
                     " ".join(s["name"] for s in b["sections"])])
    bad = C.banned_wording(text, sales=True, brands=True)
    if bad:
        raise C.Refusal(f"brief contains banned wording {bad} (health claims, sales "
                        "claims or brands we don't own)")
    return plan


def page_count_for(designs: int, front: int) -> int:
    pages = designs * 2 + front        # single-sided: every design has a blank back
    if pages % 2:
        pages += 1
    if pages > C.FLAT_BAND_MAX_PAGES:
        raise C.Refusal(f"{designs} designs single-sided + {front} front pages = {pages} "
                        f"pages, past the {C.FLAT_BAND_MAX_PAGES}-page flat print price. "
                        "Drop a design or a front page.")
    return pages


def niche_evidence(g: dict) -> str:
    ev = g["evidence"]
    ranked = ev.get("asins_checked") or len(g.get("snapshots") or []) or "?"
    lines = [f"Keyword `{g['keyword']}`, assessed {g.get('assessed', 'by Gate 1')}, "
             f"{ranked} competitors checked.", "",
             f"- Best competitor rank: **{ev['best_rank']:,}** in Books",
             f"- Median competitor rank: **{ev['median_rank']:,}**",
             f"- Titles at viable rank (<=250,000): **{ev['titles_at_viable_rank']}**",
             f"- Titles at hit rank (<=100,000): **{ev.get('titles_at_hit_rank', '?')}**",
             f"- Entrenched incumbents (>=1,000 ratings): **{ev['entrenched_incumbents']}**"]
    if ev.get("median_price"):
        lines.append(f"- Median price: **${ev['median_price']:.2f}**")
    if g.get("reconstructed"):
        lines += ["", f"_Source: {g['reconstructed']}_"]
    return "\n".join(lines)


def build_concept(g: dict, b: dict, plan: list[dict], today: str) -> dict:
    front = int(b.get("front_matter_pages", FRONT_MATTER_DEFAULT))
    if front < 0 or front > 6:
        raise C.Refusal(f"front_matter_pages={front} is not sensible (0-6)")
    designs = len(plan)
    pages = page_count_for(designs, front)
    cid = b.get("concept_id") or f"AK-C-{C.slug(b['theme'])}"
    # only checkable claims become angles; an invented label is a theme note, never a refusal (AK-99 fix)
    import g2_differentiator as D
    angles, notes = D.normalise_angles(b.get("angle"))
    theme_notes = sorted({*(b.get("theme_notes") or [] if isinstance(b.get("theme_notes"), list) else []),
                          *(str(n["label"]) for n in notes if not n["why"].startswith("same claim"))})
    why = (f"Gate 1 PASS for `{g['keyword']}`: best competitor rank "
           f"{g['evidence']['best_rank']:,}, {g['evidence']['entrenched_incumbents']} "
           "entrenched incumbents.")
    if b.get("why_slot"):
        why += " " + b["why_slot"].strip()
    return {
        "concept_id": cid,
        "generated": today,
        "niche_keyword": g["keyword"],
        "theme": b["theme"],
        "world": b["world"],
        "thread": b["thread"],
        "audience": b["audience"],
        "style": b["style"],
        "angle": angles,
        "theme_notes": theme_notes,
        "design_count": designs,
        **({"series_id": b["series_id"], "series": b.get("series")} if b.get("series_id") else {}),  # AK-201
        "front_matter_pages": front,
        "page_plan": plan,
        "sections": [s["name"] for s in b["sections"]],
        "page_count": pages,
        "trim": C.TRIM,
        "list_price": C.LIST_PRICE,
        "author": C.AUTHOR_DEFAULT,
        "reading_age": "Leave blank",
        "expanded_distribution": "No",
        "expanded_why": "raises the minimum list price and adds no reach for a first title",
        "why_slot": why,
        "niche_evidence": niche_evidence(g),
        "pipeline": {"g2_concept_writer": today},
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--gate1", required=True, help="niche_gate.py --json output (PASS)")
    ap.add_argument("--brief", required=True, help="creative brief written by the AI step")
    ap.add_argument("--out", required=True)
    ap.add_argument("--today", default=dt.date.today().isoformat())
    a = ap.parse_args(argv)

    g = C.load_json(a.gate1, "Gate 1 result")
    check_gate1(g)
    b = C.load_json(a.brief, "creative brief")
    plan = check_brief(b)
    concept = build_concept(g, b, plan, a.today)
    C.write_json_atomic(a.out, concept)

    C.write_state(META, result="OK",
                  reason=f"concept {concept['concept_id']}: {concept['design_count']} designs, "
                         f"{concept['page_count']} pages",
                  inputs=[str(a.gate1), str(a.brief)],
                  outputs=[{"label": f"Concept: {concept['theme']}", "path": str(a.out),
                            "kind": "json"}],
                  metrics={"concepts_written": 1, "designs": concept["design_count"],
                           "pages": concept["page_count"],
                           "sections": len(concept["sections"])},
                  honesty=C.honesty_of(g))
    C.write_needs(META["agent_id"], [])
    print(f"concept {concept['concept_id']} -> {a.out}  "
          f"({concept['design_count']} designs, {concept['page_count']} pages)")
    return 0


if __name__ == "__main__":
    sys.exit(C.run_cli(META, main))
