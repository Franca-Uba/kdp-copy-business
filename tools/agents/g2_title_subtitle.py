#!/usr/bin/env python3
"""G2 Title & Subtitle (AK-31): KDP-compliant title, subtitle and description.

Kind: AI. A Claude session writes title, subtitle and (optionally) the
description into the brief. This code refuses anything that breaks KDP's
metadata rules or ours, and fills every remaining text field build_handoff.py
needs, so nothing is left for the owner to decide. Rules and their dates:
docs/research/g2_kdp_rules.md. Reasoning: docs/research/g2_title_subtitle.md.

    python tools/agents/g2_title_subtitle.py --concept c.json --brief brief.json --out c.json [--register]

Exit 0 = written, 2 = refused (every problem listed, not just the first).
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
import g2_differentiator as D  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import series as SR  # noqa: E402  AK-201 series pattern

META = {"agent_id": "g2_title_subtitle", "name": "Title & Subtitle", "kind": "AI", "ai": False, "ai_what": "code (rules): templates, no AI model",
        "ticket": "AK-31"}

TITLE_SUB_MAX = 199        # KDP: together "fewer than 200 characters" (V, G201097560)
TITLE_SKIM = 60            # KDP: customers skim titles over 60 chars (advice)
DESC_MAX = 4000            # form limit (P); KDP's page gives no number
DESC_MIN = 300             # ours: shorter than this doesn't sell the book
TEXT_AI_NOTE = ("no text in the interior; the listing description is metadata, "
                "not book content")

DESC_FORBIDDEN = [
    (r"https?://|www\.|\.com\b", "website/URL"),
    (r"[\w.+-]+@[\w-]+\.\w+", "email address"),
    # AK-239: 10+ digits on ONE line, at most 2 separators between digits. The old pattern let \s cross
    # lines, so "ages 4-8.\n\n- 52 designs" read as a phone number and stopped a book for 5 days.
    (r"(?<!\d)\+?\d(?:[ ().-]{0,2}\d){9,}(?!\d)", "phone number"),
    (r"\breviews?\b|\b\d stars?\b|★|\btestimonial", "reviews or testimonials"),
    (r"\bleave a review\b|\brate (this|us)\b", "review request"),
    (r"\$\s?\d|\bprice\b|\bin stock\b|\bavailable (now|on)\b|\bships?\b", "price or availability"),
    (r"\b20\d\d\b|\bthis (week|month|year)\b|\bnew release\b|\blimited\b", "time-sensitive info"),
    (r"\bkeywords?\s*:|\btags?\s*:|#\w+", "keyword or tag list"),
    (r"<[^>]+>", "HTML (description.txt is pasted as plain text)"),
]


def check_title(title: str, subtitle: str, c: dict) -> list[str]:
    p = []
    for name, v in (("title", title), ("subtitle", subtitle)):
        if not v or not v.strip():
            p.append(f"{name} is empty")
        elif not re.search(r"[A-Za-z]", v):
            p.append(f"{name} is punctuation only")
        elif v.strip().lower() in {"unknown", "n/a", "na", "blank", "none", "null",
                                   "not applicable"}:
            p.append(f"{name} is a placeholder KDP rejects")
    both = f"{title}: {subtitle}"
    if len(title) + len(subtitle) > TITLE_SUB_MAX:
        p.append(f"title + subtitle = {len(title) + len(subtitle)} characters; KDP needs "
                 f"fewer than 200")
    bad = C.banned_wording(both)
    if bad:
        p.append(f"title/subtitle contain banned wording {bad}")
    if re.search(r"<[^>]+>", both):
        p.append("HTML in title/subtitle")
    counts = Counter(C.stem(w) for w in C.words(both))
    stuffed = sorted(w for w in C.GENERIC - {"for"} if counts[w] > 1)
    if stuffed:
        p.append(f"generic word(s) repeated {stuffed}: KDP bans repeating generic "
                 "keywords in the title (keyword stuffing)")
    repeats = sorted(w for w, n in counts.items()
                     if n > 2 and w not in C.STOP and w not in C.GENERIC)
    if repeats:
        p.append(f"word(s) used 3+ times {repeats}: reads as keyword stuffing")
    uk = C.uk_spellings(both)
    if uk:
        p.append(f"UK spelling {uk} in Amazon.com metadata; use US spelling")
    for n in re.findall(r"\b(\d{2,3})\b", both):
        if int(n) != c["design_count"]:
            p.append(f"title/subtitle say {n}, but the book has {c['design_count']} designs")
    if re.search(r"single[- ]sided", both, re.I) and c["page_count"] < 2 * c["design_count"]:
        p.append("subtitle claims single-sided but the page count says otherwise")
    if re.search(r"\bseniors?\b", both, re.I) and not any(
            "senior" in a.lower() for a in c.get("audience", [])):
        p.append("subtitle names seniors, who are not in the concept's audience")
    if re.search(r"\bkids?\b|\bchildren\b", both, re.I) and not any(
            re.search(r"kid|child", a, re.I) for a in c.get("audience", [])):
        p.append("subtitle names kids, who are not in the concept's audience")
    return p


def build_description(c: dict) -> str:
    """Fallback when the brief has no description: facts only, no claims."""
    secs = c["sections"]
    picks, seen = [], set()
    for p in c["page_plan"]:
        if p["section"] not in seen:
            seen.add(p["section"])
            picks.append(p["subject"][0].lower() + p["subject"][1:])
    per = c["design_count"] // max(1, len(secs))
    inside = ", ".join(picks[:-1]) + (f" and {picks[-1]}" if len(picks) > 1 else picks[0])
    return (f"{c['world']}\n\n"
            f"{c['thread']}\n\n"
            f"Inside you'll find {inside}.\n\n"
            f"- {c['design_count']} original designs in {len(secs)} sections of about {per}\n"
            f"- {c['style']['line_weight'][0].upper()}{c['style']['line_weight'][1:]}; "
            f"{c['style']['detail']}\n"
            f"- Every design printed single-sided, so markers and gel pens won't spoil "
            f"the next picture\n"
            f"- Large 8.5 x 11 inch pages")


def check_description(d: str, c: dict) -> list[str]:
    p = []
    if len(d) > DESC_MAX:
        p.append(f"description is {len(d)} characters; the KDP form allows {DESC_MAX}")
    if len(d) < DESC_MIN:
        p.append(f"description is {len(d)} characters; under {DESC_MIN} doesn't sell the book")
    bad = C.banned_wording(d)
    if bad:
        p.append(f"description contains banned wording {bad}")
    for rx, what in DESC_FORBIDDEN:
        m = re.search(rx, d, re.I)
        if m:
            p.append(f"description contains {what} ({m.group(0)!r}); KDP forbids it")
    uk = C.uk_spellings(d)
    if uk:
        p.append(f"UK spelling {uk} in the description; use US spelling")
    if str(c["design_count"]) not in re.findall(r"\b\d+\b", d):
        p.append(f"description never states the design count ({c['design_count']})")
    wrong = [n for n in re.findall(r"\b(\d{2,3})\b", d)
             if 20 <= int(n) <= 200 and int(n) != c["design_count"]]
    if wrong:
        p.append(f"description mentions {wrong}, but the book has {c['design_count']} designs")
    if not re.search(r"single[- ]sided", d, re.I):
        p.append("description doesn't say single-sided, our main format advantage")
    return p


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--concept", required=True)
    ap.add_argument("--brief", required=True, help="has title, subtitle, optional description")
    ap.add_argument("--out", required=True)
    ap.add_argument("--catalogue", default=str(C.data_root() / "g2" / "catalogue.jsonl"))
    ap.add_argument("--register", action="store_true",
                    help="record the final title in our catalogue (for future clash checks)")
    a = ap.parse_args(argv)

    c = C.load_json(a.concept, "concept")
    b = C.load_json(a.brief, "brief")
    verdict = (c.get("differentiation") or {}).get("verdict")
    if verdict != "PASS":
        raise C.Refusal(f"differentiation verdict is {verdict!r}; titles are only written "
                        "for a concept that passed g2_differentiator")
    for k in ("design_count", "page_count", "page_plan", "sections", "world", "thread", "style"):
        if not c.get(k):
            raise C.Refusal(f"concept is missing {k!r}")

    title = (b.get("title") or "").strip()
    subtitle = (b.get("subtitle") or "").strip()
    if c.get("series_id"):   # AK-201: a series book keeps the brief's hook and takes the series' subtitle tail
        subtitle = SR.conform(subtitle, c["series_id"], c["design_count"])
    problems = check_title(title, subtitle, c) + SR.check(title, subtitle, c)

    comp = c["differentiation"].get("competitor_titles") or []
    near = D.title_clash(f"{title} {subtitle}", comp)
    if near[0] >= D.TITLE_CLASH:
        problems.append(f"title too close to competitor {near[1]!r} ({near[0]:.2f})")
    own = [r for r in D.load_catalogue(Path(a.catalogue))
           if r["concept_id"] != c["concept_id"] and r.get("title")]
    near_own = D.title_clash(f"{title} {subtitle}", [D.title_text(r) for r in own])
    if near_own[0] >= D.TITLE_CLASH:
        problems.append(f"title too close to our own {near_own[1]!r} ({near_own[0]:.2f})")

    desc_source = "brief" if b.get("description") else "assembled from concept facts"
    description = (b.get("description") or build_description(c)).strip()
    problems += check_description(description, c)
    if problems:
        raise C.Refusal(f"{len(problems)} problem(s): " + " | ".join(problems))

    c.update({"title": title, "subtitle": subtitle, "description": description,
              "text_ai_note": TEXT_AI_NOTE,
              "author": c.get("author") or C.AUTHOR_DEFAULT})
    today = dt.date.today().isoformat()
    c.setdefault("pipeline", {})["g2_title_subtitle"] = today
    c["title_checks"] = {
        "title_plus_subtitle_chars": len(title) + len(subtitle),
        "title_chars": len(title), "title_over_60_skim_advice": len(title) > TITLE_SKIM,
        "description_chars": len(description), "description_source": desc_source,
        "nearest_competitor_title_overlap": round(near[0], 2),
        "rules_source": "docs/research/g2_kdp_rules.md (read 2026-11-07)",
        **({"series": c.get("series"), "series_pattern_followed": SR.followed(subtitle, c["series_id"],
                                                                              c["design_count"])}
           if c.get("series_id") else {}),
    }
    C.write_json_atomic(a.out, c)
    if a.register:
        D.register(Path(a.catalogue), c)

    C.write_state(META, result="OK",
                  reason=f"{title!r}: {len(title) + len(subtitle)}/199 chars, "
                         f"description {len(description)} chars ({desc_source})",
                  inputs=[str(a.concept), str(a.brief)],
                  outputs=[{"label": f"Title & description: {title}", "path": str(a.out),
                            "kind": "json"}],
                  metrics={"title_subtitle_chars": len(title) + len(subtitle),
                           "description_chars": len(description),
                           "problems_found": 0},
                  honesty="live")
    C.write_needs(META["agent_id"], [])
    print(f"{title} | {subtitle}\n  {len(title) + len(subtitle)}/199 chars, "
          f"description {len(description)} chars ({desc_source}) -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(C.run_cli(META, main))
