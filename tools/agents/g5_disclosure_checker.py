#!/usr/bin/env python3
"""
G5 Disclosure Checker (AK-35): checks a handoff package before the owner publishes it.

1. KDP's AI-content questions are answered truthfully.
   KDP Content Guidelines (G200672390, read 2026-11-07, no revision date shown):
     "AI-generated: ... text, images, or translations created by an AI-based tool ...
      even if you applied substantial edits afterwards." AI-generated images
      "include cover and interior images and artwork". AI-assisted (you created it,
      AI edited, refined or brainstormed) need not be disclosed. The guidelines
      "apply to book content, including title, cover art, and product description."
   So in this pipeline:
     Images = Yes (cover and interior art are generated).
     Text   = Yes, UNLESS the owner wrote the title, subtitle, description and
              back-cover text herself (AI only edited). The back cover prints the
              description (cover_wrap.py), so the description is book content.
     Who wrote the text is a fact only the owner knows. The concept must say it in
     `provenance.text` ("ai" | "owner" | "owner-ai-edited"). Without that, the
     checker refuses to pass an answer of "No".
2. No medical claims in any copy (CLAUDE.md hard rule). This reuses
   marketing_assets.BANNED and adds the stress and calming claims the AK-36
   writer found missing.
3. KDP metadata rules (G201097560 Metadata Guidelines, G201298500 Keywords, read
   2026-11-07). Title and keywords may not reference trademarks, other authors or
   their books, sales rank ("bestselling"), promotions ("free"), Amazon programs
   ("Kindle Unlimited") or HTML. The description may not carry URLs, emails,
   phones, reviews or quotes, review requests, price or availability, or
   time-sensitive offers. Title + subtitle < 200 characters. Description <= 4000.
   7 keywords, each <= 50 characters.

The trademark list is a SCREEN, not legal clearance. It catches the brands and
authors most often misused in colouring-book metadata. Anything it can't know
(a new character, a living artist's name) is still the owner's to spot. The report
says so.

    python tools/agents/g5_disclosure_checker.py examples/handoff_c001 --concept examples/concept_cottagecore.json
Exit 0 PASS, 1 FAIL, 2 NEEDS OWNER (a fact only she can supply).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
STATE = ROOT / "data" / "state" / "g5_disclosure_checker.json"
NEEDS = ROOT / "data" / "needs" / "g5_disclosure_checker.json"
AGENT_ID = "g5_disclosure_checker"
GUIDELINES_READ = "2026-11-07"

try:  # reuse the project's medical-claim list (AK-15) so the two never drift apart
    from marketing_assets import BANNED as _BASE_MEDICAL
except Exception:  # pragma: no cover - heavy deps missing; keep the same list
    _BASE_MEDICAL = [r"\bcure[sd]?\b", r"\bheal(s|ing|ed)?\b", r"\btreat(s|ment|ing)?\b",
                     r"\btherap(y|ies|eutic|ist)\b", r"\banxiety\b", r"\bdepress(ion|ed)?\b",
                     r"\bptsd\b", r"\badhd\b", r"\bmental[- ]health\b", r"\bclinically\b",
                     r"\bmedical\b", r"\bdiagnos", r"\binsomnia\b", r"\bstress[- ]relie(f|ving)\b",
                     r"\bpanic\b", r"\btrauma\b", r"\bdoctor", r"\bproven\b"]
MEDICAL = list(_BASE_MEDICAL) + [
    r"\bde-?stress", r"\bstress[- ]free\b", r"\banti[- ]?stress\b", r"\brelieves?\b",
    r"\breduc(e|es|ing)\s+(stress|anxiety|pain|blood)", r"\bblood pressure\b", r"\bdementia\b",
    r"\balzheimer", r"\bautis(m|tic)\b", r"\bsleep (better|aid)\b", r"\bdetox\b",
    r"\bscientifically\b", r"\bmindfulness therapy\b", r"\bwellness benefits\b"]

try:  # AK-201: union with the brand rules file's health list, so the listing check is never weaker than the posts'
    import brand_rules as _BR
    MEDICAL = sorted(set(MEDICAL) | set(_BR.patterns("health_banned")))
except Exception:  # noqa: BLE001
    pass

# Brands, franchises and authors most often misused in colouring-book metadata.
TRADEMARKS = [
    "disney", "pixar", "marvel", "star wars", "pokemon", "pokémon", "barbie", "harry potter",
    "hogwarts", "bluey", "hello kitty", "sanrio", "minecraft", "roblox", "fortnite", "lego",
    "paw patrol", "peppa pig", "encanto", "nintendo", "super mario", "squishmallow",
    "stanley cup", "taylor swift", "stranger things", "studio ghibli", "ghibli", "my little pony",
    "care bears", "crayola", "prismacolor", "copic", "sharpie", "ohuhu", "posca", "faber-castell",
    "staedtler", "pantone",
    # other authors / their books (KDP: no unauthorised reference to other authors or titles)
    "johanna basford", "kerby rosanes", "millie marotta", "coco wyo", "jade summer",
    "thaneeya mcardle",
]
# Words that are often innocent ("a frozen pond", the public-domain novel The Secret Garden)
# but are also famous marks or rival titles: reported as warnings for a human look.
TRADEMARKS_AMBIGUOUS = ["frozen", "sonic", "mario", "secret garden", "enchanted forest", "dover",
                        "etsy", "pinterest", "tiktok", "instagram"]
METADATA_BANNED = [  # title, subtitle, keywords
    (r"\bbest[- ]?sell(ing|er)\b", "sales rank claim"), (r"#\s?1\b", "sales rank claim"),
    (r"\bfree\b", "promotion"), (r"\bon sale\b|\bdiscount\b|\bsale\b", "promotion"),
    (r"\bkindle unlimited\b|\bkdp select\b|\bkindle\+", "Amazon program"),
    (r"\bamazon\b", "Amazon reference"), (r"<[^>]+>", "HTML tag"),
]
DESCRIPTION_BANNED = [
    (r"https?://|www\.|\b[\w-]+\.(com|net|org|co\.uk)\b", "website or URL"),
    (r"[\w.+-]+@[\w-]+\.[\w.]+", "email address"),
    # AK-239: 10+ digits on ONE line, at most 2 separators between digits. The old pattern let \s cross
    # lines, so "ages 4-8.\n\n- 52 designs" read as a phone number and stopped a book for 5 days.
    (r"(?<!\d)\+?\d(?:[ ().-]{0,2}\d){9,}(?!\d)", "phone number"),
    (r"\b(leave|write) (a|us a|me a)?\s*review\b|\breview (it|this|us)\b", "review request"),
    (r"[\"“][^\"”]{3,}[\"”]\s*[-–—]\s*\w+", "quote or testimonial"),
    (r"\b\d+\s*(stars?|★)|★{3,}", "rating or testimonial"),
    (r"\$\s?\d|\bprice\b|\bonly \d", "price"),
    (r"\b(limited time|today only|this week only|available now|order now|buy now)\b",
     "time-sensitive or promotional"),
    (r"\bbest[- ]?sell(ing|er)\b", "sales rank claim"),
]


def find(patterns, text):
    out = []
    for p in patterns:
        pat, label = (p if isinstance(p, tuple) else (p, None))
        for m in re.finditer(pat, text or "", re.I):
            out.append((m.group(0), label))
    return out


def trademarks(text: str, words=None) -> list[str]:
    t = (text or "").lower()
    return [w for w in (TRADEMARKS if words is None else words)
            if re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", t)]


def parse_ai_answers(checklist: str) -> dict:
    """Reads the 'AI-Generated Content' table rows from 00-CHECKLIST.md."""
    rows = {}
    # The section is found by its HEADING; a passing mention elsewhere must not count.
    sec = re.search(r"^#{2,4}[^\n]*AI-Generated Content[^\n]*\n(.*?)(?=^#{1,4} |\Z)", checklist,
                    re.S | re.I | re.M)
    if not sec:
        return rows
    for line in sec.group(1).splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 2 or set(cells[0]) <= {"-", " "}:
            continue
        ans = re.search(r"\*\*(Yes|No)\*\*|\b(Yes|No)\b", cells[1])
        if not ans:
            continue
        key = cells[0].lower()
        k = ("any" if "contain" in key else "text" if key.startswith("text") else
             "images" if key.startswith("image") else "translations" if key.startswith("transl") else None)
        if k:
            rows[k] = (ans.group(1) or ans.group(2)).capitalize()
    return rows


def check(handoff: Path, concept: dict | None = None, extra_copy: list[Path] = ()) -> dict:
    """Returns {"verdict": PASS|FAIL|NEEDS OWNER, "problems": [...], "needs": [...], ...}."""
    problems, needs, warnings = [], [], []
    ck_path = handoff / "00-CHECKLIST.md"
    if not ck_path.exists():
        return {"verdict": "FAIL", "problems": [f"{ck_path} is missing: not a handoff package"],
                "needs": [], "warnings": [], "checked": []}
    checklist = ck_path.read_text(encoding="utf-8", errors="replace")
    desc_p = handoff / "description.txt"
    if concept is None:
        meta = handoff / "concept.json"
        concept = json.loads(meta.read_text(encoding="utf-8")) if meta.exists() else {}
    title = str(concept.get("title") or "")
    subtitle = str(concept.get("subtitle") or "")
    desc = desc_p.read_text(encoding="utf-8", errors="replace") if desc_p.exists() else \
        str(concept.get("description") or "")
    keywords = [str(k) for k in concept.get("keywords") or []]
    if not title:
        problems.append("no title found (pass --concept with the concept JSON)")
    if not desc:
        problems.append("no description found (description.txt missing and none in the concept)")

    # ---- 1. AI disclosure ------------------------------------------------------------
    ans = parse_ai_answers(checklist)
    prov = concept.get("provenance") or {}
    for k in ("any", "text", "images", "translations"):
        if k not in ans:
            problems.append(f"AI-content answer for '{k}' is missing from the checklist")
    images_ai = str(prov.get("images", "ai")).lower() == "ai"     # pipeline default: generated art
    text_src = str(prov.get("text", "")).lower()
    trans_ai = str(prov.get("translations", "none")).lower() == "ai"
    if ans.get("images") and images_ai and ans["images"] != "Yes":
        problems.append("Images answered No, but the cover and interior art are AI-generated. "
                        "KDP: AI images include cover and interior artwork. Answer Yes.")
    if ans.get("translations") and ans["translations"] != ("Yes" if trans_ai else "No"):
        problems.append(f"Translations answered {ans['translations']}; provenance says "
                        f"{'AI translation' if trans_ai else 'no translation'}")
    if ans.get("text") == "No":
        if text_src in ("owner", "owner-ai-edited"):
            pass  # she wrote it; AI editing is AI-assisted, which KDP doesn't ask about
        elif text_src == "ai":
            problems.append("Text answered No, but the concept says the title/description were "
                            "written by AI. KDP counts them as AI-generated even after heavy edits. "
                            "Answer Yes, or have the owner rewrite them herself.")
        else:
            needs.append({
                "id": f"g5_disclosure_checker-text-{concept.get('concept_id', handoff.name)}",
                "what": "Tell us who wrote this book's title, subtitle and description",
                "where": f"Reply on AK-35 (book: {title or handoff.name})",
                "why": ("The checklist answers 'Text: No' to KDP's AI question. That is true only "
                        "if you wrote them yourself (AI may edit). If Claude drafted them, KDP "
                        "counts them as AI-generated, and the answer must be Yes. The back "
                        "cover prints the description, so it is book content."),
                "when": "before publishing this book", "effort": "1 min", "blocks": ["publish"],
                "ticket": "AK-35", "kind": "info"})
    if ans.get("text") == "Yes" and text_src in ("owner", "owner-ai-edited"):
        warnings.append("Text answered Yes though the owner wrote the text: allowed, but not required")
    any_ai = images_ai or trans_ai or text_src == "ai" or ans.get("text") == "Yes"
    if ans.get("any") and ans["any"] != ("Yes" if any_ai else "No"):
        problems.append(f"'Does your book contain AI-generated content?' answered {ans['any']}, "
                        f"but the parts above make it {'Yes' if any_ai else 'No'}")

    # ---- 2. medical claims, everywhere ---------------------------------------------
    copy = {"title": title, "subtitle": subtitle, "description": desc,
            "keywords": " | ".join(keywords), "checklist": checklist}
    for p in extra_copy:
        try:
            copy[str(p)] = Path(p).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            problems.append(f"can't read {p}: {e}")
    for where, text in copy.items():
        if where == "checklist":   # the checklist quotes rules about claims; scan only its copy fields
            continue
        hits = sorted({h for h, _ in find(MEDICAL, text)}, key=str.lower)
        if hits:
            problems.append(f"medical claim in {where}: {', '.join(hits)}")

    # ---- 3. metadata rules --------------------------------------------------------
    for where, text in (("title", title), ("subtitle", subtitle)) + tuple(
            (f"keyword {i}", k) for i, k in enumerate(keywords, 1)):
        for hit, label in find(METADATA_BANNED, text):
            problems.append(f"{where}: '{hit}' ({label}; KDP metadata guidelines)")
    for where, text in (("title", title), ("subtitle", subtitle), ("description", desc)) + tuple(
            (f"keyword {i}", k) for i, k in enumerate(keywords, 1)):
        tms = trademarks(text)
        if tms:
            problems.append(f"{where}: trademark or other author/title: {', '.join(tms)}")
        maybe = trademarks(text, TRADEMARKS_AMBIGUOUS)
        if maybe:
            warnings.append(f"{where}: check this isn't a brand or rival title: {', '.join(maybe)}")
        if re.search(r"new", text, re.I) and not where.startswith("desc"):
            warnings.append(f"{where}: 'new' is time-sensitive (KDP: avoid in keywords)")
    for hit, label in find(DESCRIPTION_BANNED, desc):
        problems.append(f"description: '{hit.strip()}' ({label}; not allowed in a KDP description)")
    if len(title) + len(subtitle) >= 200:
        problems.append(f"title + subtitle is {len(title) + len(subtitle)} characters (KDP: fewer than 200)")
    if len(desc) > 4000:
        problems.append(f"description is {len(desc)} characters (KDP limit 4000)")
    if keywords and len(keywords) != 7:
        problems.append(f"{len(keywords)} keywords (KDP has 7 boxes)")
    for i, k in enumerate(keywords, 1):
        if len(k) > 50:
            problems.append(f"keyword {i} is {len(k)} characters (KDP box limit 50)")
        if '"' in k:
            warnings.append(f"keyword {i} has quotation marks (KDP: avoid)")
    if title and any(OS_norm(title) == OS_norm(k) for k in keywords):
        warnings.append("a keyword repeats the title (KDP: avoid info already in the metadata)")

    verdict = "FAIL" if problems else ("NEEDS OWNER" if needs else "PASS")
    return {"verdict": verdict, "problems": problems, "needs": needs, "warnings": warnings,
            "ai_answers": ans, "provenance": prov or None, "checked": sorted(copy),
            "guidelines_read": GUIDELINES_READ,
            "limits": "Trademark list is a screen of common misuse, not legal clearance."}


def OS_norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().lower())


def atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def write_state(report: dict, handoff: Path, state_path=STATE, needs_path=NEEDS) -> dict:
    import datetime as dt
    v = report["verdict"]
    state = {
        "agent_id": AGENT_ID, "name": "Disclosure Checker", "group": "G5", "kind": "code",
        "status": "LIVE",
        "reason": {"PASS": "Last package passed: AI answers, medical claims, metadata.",
                   "FAIL": f"Last package FAILED: {len(report['problems'])} problem(s).",
                   "NEEDS OWNER": "Last package needs one fact from the owner (who wrote the text)."}[v],
        "ticket": "AK-35",
        "last_run": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "last_result": "OK" if v == "PASS" else "FAILED",
        "inputs": [f"{handoff.as_posix()}/00-CHECKLIST.md", "description.txt", "concept JSON"],
        "outputs": [{"label": f"Disclosure check: {handoff.name}", "path": "data/state/g5_disclosure_checker.json",
                     "kind": "json"}],
        "metrics": {"problems": len(report["problems"]), "warnings": len(report["warnings"]),
                    "needs": len(report["needs"])},
        "last_report": {"package": handoff.as_posix(), **report},
        "quality": {"checked_by": "g0_verifier", "score": None, "note": "not yet checked"},
        "honesty": "live",
    }
    atomic_write(state_path, state)
    atomic_write(needs_path, report["needs"])
    return state


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G5 Disclosure Checker (AK-35)")
    ap.add_argument("handoff", type=Path, help="handoff package folder (has 00-CHECKLIST.md)")
    ap.add_argument("--concept", type=Path, help="concept JSON (title, keywords, provenance)")
    ap.add_argument("--copy", type=Path, nargs="*", default=[], help="more copy to screen (posts, pins)")
    ap.add_argument("--state", type=Path, default=STATE)
    ap.add_argument("--needs", type=Path, default=NEEDS)
    ap.add_argument("--no-state", action="store_true", help="don't write state/needs (tests, dry runs)")
    a = ap.parse_args(argv)
    concept = None
    if a.concept:
        try:
            concept = json.loads(a.concept.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            print(f"FAIL: can't read concept {a.concept}: {e}")
            return 1
        if not isinstance(concept, dict):
            print(f"FAIL: {a.concept} is not a JSON object")
            return 1
    r = check(a.handoff, concept, a.copy)
    if not a.no_state:
        write_state(r, a.handoff, a.state, a.needs)
    print(f"{r['verdict']}: {a.handoff}")
    for p in r["problems"]:
        print(f"  PROBLEM: {p}")
    for n in r["needs"]:
        print(f"  NEEDS OWNER: {n['what']}. {n['why']}")
    for w in r["warnings"]:
        print(f"  note: {w}")
    return {"PASS": 0, "FAIL": 1, "NEEDS OWNER": 2}[r["verdict"]]


if __name__ == "__main__":
    sys.exit(main())
