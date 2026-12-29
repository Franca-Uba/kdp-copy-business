"""G0 Devil's Advocate (AK-25): the strongest case AGAINST a concept, before a slot is spent.

Research and design: docs/research/g0_devils_advocate.md.

Code gathers the evidence on four angles: saturation, weak differentiation, policy risk,
and near-duplicates of our own titles. Every objection must cite evidence. It then writes
a pre-mortem brief for the AI part: a Claude session writes the case in prose (no paid API
is approved) and attaches it with --case. Each review logs a probability that the book will
NOT be a hit, in an append-only record, so `score` can grade the advocate with a Brier
score against a dumb baseline. It advises; it never blocks a slot or writes the ledger.

    python tools/agents/g0_devils_advocate.py review concept.json [--niche out/niche.json]
           [--case case.md] [--p 0.9] [--others path ...] [--dry-run]
    python tools/agents/g0_devils_advocate.py score [--outcomes data/outcomes.jsonl]

Outcomes file (written by G7 later): one JSON per line, {"concept_id": "...", "hit": true|false}.
Hit = Books rank <= 100,000 within 90 days (HANDOVER §2).
Exit codes: review 0 = no strong case, 3 = OBJECT (at least one high-severity objection);
1 = bad input; 2 = bad usage.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from g0_verifier import iso, read_json, utcnow, write_json_atomic  # noqa: E402  shared, stdlib-only helpers

ROOT = Path(__file__).resolve().parents[2]
AGENT_ID = "g0_devils_advocate"
RECORD = Path("data/devils_advocate/record.jsonl")
BRIEFS = Path("data/devils_advocate/briefs")  # tracked, not out/ (git-ignored): the state file points at it
OUTCOMES = Path("data/outcomes.jsonl")

# Kill criterion (HANDOVER §2): pass if >= 3 hits in 20 -> an average title has a 1 - 3/20 = 0.85 chance of no hit.
BASE_P_NOT_HIT = 0.85
# Fixed, written-down steps per objection. UNCALIBRATED guesses; `score` tells us if they carry information.
STEP = {"high": 0.05, "medium": 0.02, "low": 0.01}
P_MIN, P_MAX = 0.50, 0.98

HIT_RANK = 100_000
TRADEMARKS = (  # brands and characters that turn up in colouring-book keyword spam; not exhaustive
    "disney", "pixar", "marvel", "star wars", "pokemon", "pokémon", "bluey", "peppa pig", "paw patrol", "barbie",
    "hello kitty", "sanrio", "harry potter", "hogwarts", "minecraft", "fortnite", "roblox", "lego", "sonic",
    "mario", "nintendo", "frozen", "encanto", "spider-man", "spiderman", "batman", "taylor swift", "stanley cup",
    "squishmallow", "labubu", "stitch", "winnie the pooh", "dr. seuss", "snoopy", "peanuts", "care bears",
    "my little pony", "sesame street", "studio ghibli", "totoro", "kawaii hello",
)
MEDICAL_RE = re.compile(
    r"\b(therap(y|eutic)|anxiety|depression|stress relief|relieves? stress|reduces? stress|ptsd|adhd|dementia"
    r"|alzheimer|cure[sd]?|heal(s|ing)?|mental health|mindfulness therapy|clinically|doctor[- ]recommended)\b", re.I)
try:  # AK-201: OR-ed with config/brand_rules.yaml claims.health_banned, so no checker is weaker than the file
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import brand_rules as _BR
    MEDICAL_RE = _BR.compiled("health_banned", MEDICAL_RE.pattern)
except Exception:  # noqa: BLE001
    pass
STOP = set("a an and the of for to in on with by at from your you our is are be as or 50 100 book books coloring "
           "colouring adults adult kids page pages designs design easy simple bold large print edition volume vol "
           "scenes scene cosy cozy relaxing relaxation".split())
DIFF_FIELDS = ("differentiation", "differentiator", "angle", "why_different", "unique_angle", "hook")


def words(text) -> set[str]:
    if isinstance(text, list):
        text = " ".join(map(str, text))
    return {w for w in re.findall(r"[a-z]+", str(text or "").lower()) if w not in STOP and len(w) > 2}


def jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def concept_text(c: dict) -> str:
    return " ".join(str(c.get(k) or "") for k in ("title", "subtitle", "description")) + " " + \
        " ".join(map(str, c.get("keywords") or []))


def load_concept(path: Path) -> tuple[dict | None, str | None]:
    data, err = read_json(path)
    if err:
        return None, f"concept {path}: {err}"
    if not isinstance(data, dict):
        return None, f"concept {path}: not a JSON object"
    missing = [k for k in ("concept_id", "title") if not (isinstance(data.get(k), str) and data[k].strip())]
    if missing:
        return None, f"concept {path}: missing {', '.join(missing)}"
    if "keywords" in data and not isinstance(data["keywords"], list):
        return None, f"concept {path}: keywords is not a list"
    return data, None


def own_titles(root: Path, concept_id: str, extra: list[Path]) -> list[dict]:
    """Our other titles: published/drafted ledger lines and other concept files. Unreadable sources are skipped."""
    out = []
    ledger = root / "data" / "slot_ledger.jsonl"
    if ledger.exists():
        try:
            lines = ledger.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        voided = set()
        recs = []
        for ln in lines:
            try:
                d = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict):
                recs.append(d)
                if d.get("kind") == "void":
                    voided.add(d.get("ref"))
        for d in recs:
            if d.get("kind") in ("publish", "draft", "submit") and d.get("title") and d.get("id") not in voided:
                out.append({"source": "slot ledger", "id": str(d.get("id")), "title": str(d["title"]),
                            "keywords": [], "text": str(d["title"])})
    paths = list(root.glob("examples/**/concept*.json")) + list(root.glob("out/**/concept*.json"))
    for e in extra:
        paths += list(e.glob("*.json")) if e.is_dir() else [e]
    seen = set()
    for p in paths:
        rp = p.resolve()
        if rp in seen:
            continue
        seen.add(rp)
        c, err = load_concept(p)
        if err or c["concept_id"] == concept_id:
            continue
        out.append({"source": str(p.relative_to(root)) if p.is_relative_to(root) else str(p), "id": c["concept_id"],
                    "title": c["title"], "keywords": c.get("keywords") or [], "text": concept_text(c)})
    return out


def objection(angle, severity, case, evidence):
    return {"angle": angle, "severity": severity, "case": case, "evidence": evidence}


def check_saturation(niche: dict | None) -> list[dict]:
    if niche is None:
        return [objection("saturation", "high", "No Gate 1 result was supplied, so demand and competition are unproven.",
                          "no --niche file and no niche_evidence in the concept")]
    ev = niche.get("evidence") or {}
    v = niche.get("verdict")
    out = []
    if v != "PASS":
        out.append(objection("saturation", "high", f"Gate 1 did not pass (verdict {v!r}).",
                             "; ".join(map(str, niche.get("reasons") or []))[:300] or "no reasons given"))
    inc = ev.get("entrenched_incumbents")
    if isinstance(inc, int) and inc >= 1:
        # AK-97 (lead, 2026-11-16): one rule with Gate 1 (niche_gate.MAX_MOATS): 3+ entrenched = no room (high)
        out.append(objection("saturation", "high" if inc >= 3 else "medium",
                             f"{inc} competitor(s) already have 1,000+ ratings; buyers who search this see proven books first.",
                             f"entrenched_incumbents = {inc}"))
    hits = ev.get("titles_at_hit_rank")
    if isinstance(hits, int) and hits >= 6:
        out.append(objection("saturation", "medium",
                             f"{hits} competitors already sell at hit rank: the demand is real but so is the crowd, "
                             "and a new title without reviews starts at the back.", f"titles_at_hit_rank = {hits}"))
    elif isinstance(hits, int) and hits <= 1:
        out.append(objection("saturation", "medium", f"Only {hits} competitor(s) reach hit rank; the ceiling may be too low.",
                             f"titles_at_hit_rank = {hits}"))
    best = ev.get("best_rank")
    if isinstance(best, int) and best > HIT_RANK:
        out.append(objection("saturation", "high", f"Even the best competitor ranks {best:,}, outside hit rank.",
                             f"best_rank = {best}"))
    return out


def niche_from_concept(c: dict) -> dict | None:
    """Fallback: read the numbers the concept writer pasted into niche_evidence (see examples/concept_cottagecore.json)."""
    text = c.get("niche_evidence")
    if not isinstance(text, str) or not text.strip():
        return None

    def num(pattern):
        m = re.search(pattern, text, re.I)
        return int(m.group(1).replace(",", "")) if m else None

    ev = {"best_rank": num(r"best competitor rank:\s*\**([\d,]+)"),
          "titles_at_hit_rank": num(r"hit rank[^:]*:\s*\**(\d+)"),
          "entrenched_incumbents": num(r"entrenched incumbents[^:]*:\s*\**(\d+)")}
    passed = "PASS" in str(c.get("why_slot", "")) or "PASS" in text
    return {"verdict": "PASS" if passed else "UNKNOWN", "evidence": {k: v for k, v in ev.items() if v is not None},
            "reasons": ["read from the concept's niche_evidence text, not a Gate 1 JSON file"]}


def check_differentiation(c: dict) -> list[dict]:
    out = []

    def filled(v):  # G2 writes angle as a list of tags and differentiation as an object
        return (isinstance(v, str) and len(v.strip()) >= 20) or (isinstance(v, list) and len(v) > 0) or \
            (isinstance(v, dict) and len(v) > 0)

    stated = next((c[k] for k in DIFF_FIELDS if filled(c.get(k))), None)
    d = c.get("differentiation")
    if isinstance(d, dict):  # the G2 Differentiator's own verdict (AK-23 sessions)
        if d.get("verdict") not in (None, "PASS"):
            out.append(objection("differentiation", "high", "The Differentiator itself did not pass this concept.",
                                 f"differentiation.verdict = {d.get('verdict')!r}"))
        near = d.get("nearest_competitor") or {}
        ov = near.get("overlap") if isinstance(near, dict) else None
        if isinstance(ov, (int, float)) and ov >= 0.5:
            out.append(objection("differentiation", "high" if ov >= 0.7 else "medium",
                                 f"Reads like a competitor already selling: {near.get('title')!r}.",
                                 f"nearest_competitor.overlap = {ov}"))
    if not stated:
        out.append(objection("differentiation", "medium",
                             "The concept never says why a buyer would pick this over the books already ranking.",
                             f"none of {', '.join(DIFF_FIELDS)} is filled in"))
    kw = (c.get("keywords") or [""])[0] if c.get("keywords") else ""
    tw, kww = words(c.get("title")), words(kw)
    if tw and kww and tw <= kww:
        out.append(objection("differentiation", "low", "The title only repeats the search keyword; nothing in it is ours.",
                             f"title words {sorted(tw)} are all inside keyword {kw!r}"))
    return out


def check_policy(c: dict) -> list[dict]:
    out = []
    text = concept_text(c).lower()
    tms = sorted({t for t in TRADEMARKS if re.search(r"(?<![a-z])" + re.escape(t) + r"(?![a-z])", text)})
    if tms:
        out.append(objection("policy", "high", "Uses trademarked names; KDP puts trademark compliance on the publisher "
                             "and removes infringing books, which risks the account.", f"found: {', '.join(tms)}"))
    med = sorted({m.group(0).lower() for m in MEDICAL_RE.finditer(concept_text(c))})
    if med:
        out.append(objection("policy", "high", "Makes health claims; our hard rule bans them in all copy.",
                             f"found: {', '.join(med)}"))
    if not str(c.get("text_ai_note") or "").strip():
        out.append(objection("policy", "low", "No note on whether any text is AI-written; KDP asks about AI content "
                             "at publish, so the handoff can't answer it.", "text_ai_note missing"))
    return out


def check_duplicates(c: dict, ours: list[dict]) -> list[dict]:
    out = []
    mine = words(concept_text(c))
    title = words(f"{c.get('title', '')} {c.get('subtitle', '')}")
    kw0 = str((c.get("keywords") or [""])[0]).strip().lower()
    for o in ours:
        tsim = jaccard(title, words(o["title"]))
        fsim = jaccard(mine, words(o["text"]))
        same_kw = bool(kw0) and kw0 == str((o["keywords"] or [""])[0]).strip().lower()
        sim = max(tsim, fsim)
        if sim >= 0.5 or same_kw:
            sev = "high"
        elif sim >= 0.3:
            sev = "medium"
        else:
            continue
        why = f"{int(round(sim * 100))}% word overlap" + (f", same main keyword {kw0!r}" if same_kw else "")
        out.append(objection("near-duplicate", sev,
                             f"Too close to our own {o['title']!r}: we would split our own buyers, and KDP treats "
                             "repeated content across books as disappointing content.",
                             f"{why} with {o['id']} ({o['source']})"))
    return out


def forecast(objs: list[dict]) -> float:
    p = BASE_P_NOT_HIT + sum(STEP[o["severity"]] for o in objs)
    return round(min(P_MAX, max(P_MIN, p)), 3)


def verdict(objs: list[dict]) -> str:
    if any(o["severity"] == "high" for o in objs):
        return "OBJECT"
    return "CAUTION" if objs else "NO STRONG CASE"


def brief(c: dict, objs: list[dict], p: float, v: str) -> str:
    lines = [f"# Devil's Advocate: {c['title']} ({c['concept_id']})", "",
             f"**Verdict: {v}.** Code forecast: {p:.0%} chance this book is NOT a hit (base rate "
             f"{BASE_P_NOT_HIT:.0%}; the steps are uncalibrated).", "",
             "## Evidence found by code", ""]
    lines += [f"- **{o['angle']} ({o['severity']})**: {o['case']} _Evidence: {o['evidence']}_" for o in objs] or \
             ["- Nothing found on any of the four angles. That is not the same as a good concept."]
    lines += ["", "## Pre-mortem brief for the AI (Claude session at selection time)", "",
              "You are the devil's advocate. Do not write the case for this book. It is 90 days after publishing, and "
              f"this book never reached Books rank {HIT_RANK:,} (under about 64 copies). Write the strongest, most "
              "specific case for why it failed, in under 200 words, citing the evidence above and anything in the "
              "concept itself. Then give your own probability (0-1) that it will NOT be a hit.",
              "", "Attach it: `python tools/agents/g0_devils_advocate.py review <concept> --case case.md --p 0.9`", ""]
    return "\n".join(lines)


def review(root: Path, concept_path: Path, niche_path: Path | None = None, case_path: Path | None = None,
           p_ai: float | None = None, others: list[Path] | None = None, dry_run: bool = False,
           now: dt.datetime | None = None) -> dict:
    """Returns the review. Raises ValueError on input it cannot review."""
    now = now or utcnow()
    c, err = load_concept(concept_path)
    if err:
        raise ValueError(err)
    if niche_path is not None:
        niche, nerr = read_json(niche_path)
        if nerr or not isinstance(niche, dict):
            raise ValueError(f"niche {niche_path}: {nerr or 'not a JSON object'}")
    else:
        niche = niche_from_concept(c)
    case = None
    if case_path is not None:
        try:
            case = case_path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as e:
            raise ValueError(f"case {case_path}: {e}")
        if len(case) < 40:
            raise ValueError(f"case {case_path}: under 40 characters; that is not a case")
    if p_ai is not None and not (0.0 <= p_ai <= 1.0):
        raise ValueError(f"--p {p_ai} is not a probability between 0 and 1")

    objs = (check_saturation(niche) + check_differentiation(c) + check_policy(c)
            + check_duplicates(c, own_titles(root, c["concept_id"], others or [])))
    p_code = forecast(objs)
    v = verdict(objs)
    rec = {"at": iso(now), "concept_id": c["concept_id"], "title": c["title"], "verdict": v,
           "p_not_hit": p_ai if p_ai is not None else p_code, "p_code": p_code, "p_ai": p_ai,
           "objections": [{"angle": o["angle"], "severity": o["severity"]} for o in objs],
           "written_case": case is not None}
    result = {**rec, "objections_full": objs, "case": case, "brief": brief(c, objs, p_code, v)}
    if not dry_run:
        bpath = root / BRIEFS / f"{safe(c['concept_id'])}.md"
        bpath.parent.mkdir(parents=True, exist_ok=True)
        bpath.write_text(result["brief"] + (f"\n## Written case\n\n{case}\n" if case else ""), encoding="utf-8")
        rpath = root / RECORD
        rpath.parent.mkdir(parents=True, exist_ok=True)
        with rpath.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        result["brief_path"] = str(bpath.relative_to(root))
        write_state(root, now, last=result)
    return result


def safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", s)[:80] or "concept"


def read_record(root: Path) -> tuple[list[dict], int]:
    """(records, bad_line_count). A damaged line is skipped and counted, never fatal."""
    p = root / RECORD
    if not p.exists():
        return [], 0
    recs, bad = [], 0
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if not ln.strip():
            continue
        try:
            d = json.loads(ln)
            float(d["p_not_hit"])
            d["concept_id"]
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            bad += 1
            continue
        recs.append(d)
    return recs, bad


def read_outcomes(path: Path) -> tuple[dict, int]:
    if not path.exists():
        return {}, 0
    out, bad = {}, 0
    for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not ln.strip():
            continue
        try:
            d = json.loads(ln)
            if not isinstance(d.get("hit"), bool) or not isinstance(d.get("concept_id"), str):
                raise ValueError
        except (json.JSONDecodeError, ValueError, AttributeError):
            bad += 1
            continue
        out[d["concept_id"]] = d["hit"]
    return out, bad


def score(root: Path, outcomes_path: Path | None = None) -> dict:
    """Brier score of the advocate's latest forecast per concept vs. the always-base-rate baseline. Lower is better."""
    recs, bad_rec = read_record(root)
    outs, bad_out = read_outcomes(outcomes_path or root / OUTCOMES)
    latest = {}
    for r in recs:  # the record is in time order; the last review before the outcome counts
        latest[r["concept_id"]] = r
    resolved = [(latest[cid], hit) for cid, hit in outs.items() if cid in latest]
    res = {"reviews": len(recs), "concepts": len(latest), "resolved": len(resolved), "bad_record_lines": bad_rec,
           "bad_outcome_lines": bad_out, "brier": None, "baseline_brier": None, "beats_baseline": None,
           "object_calls": sum(1 for r in latest.values() if r.get("verdict") == "OBJECT"),
           "object_calls_right": None}
    if resolved:
        miss = [0.0 if hit else 1.0 for _, hit in resolved]  # we forecast P(not hit)
        res["brier"] = round(sum((float(r["p_not_hit"]) - m) ** 2 for (r, _), m in zip(resolved, miss)) / len(miss), 4)
        res["baseline_brier"] = round(sum((BASE_P_NOT_HIT - m) ** 2 for m in miss) / len(miss), 4)
        res["beats_baseline"] = res["brier"] < res["baseline_brier"]
        objected = [hit for r, hit in resolved if r.get("verdict") == "OBJECT"]
        res["object_calls_right"] = f"{sum(1 for h in objected if not h)} of {len(objected)}"
    return res


def write_state(root: Path, now: dt.datetime, last: dict | None = None, sc: dict | None = None) -> None:
    sc = sc or score(root)
    if last:
        reason = f"last: {last['title']!r} -> {last['verdict']}, {len(last['objections'])} objection(s)" + \
                 ("" if last["written_case"] else "; written case not yet attached")
    else:
        reason = f"{sc['reviews']} review(s) recorded"
    if sc["resolved"]:
        reason += f"; Brier {sc['brier']} vs baseline {sc['baseline_brier']} on {sc['resolved']} outcome(s)"
    state = {
        "agent_id": AGENT_ID, "name": "Devil's Advocate", "group": "G0", "kind": "AI", "ai": False, "ai_what": "code (rules): templated objections, no AI model", "status": "LIVE",
        "reason": reason, "ticket": "AK-25", "last_run": iso(now), "last_result": "OK",
        "inputs": ["data/slot_ledger.jsonl", "examples/", "data/outcomes.jsonl"],
        "outputs": [{"label": "Review record (forecasts)", "path": str(RECORD).replace("\\", "/"), "kind": "jsonl"}]
                   + ([{"label": f"Brief: {last['title']}", "path": last["brief_path"].replace("\\", "/"), "kind": "md"}]
                      if last and last.get("brief_path") else []),
        "metrics": {"reviews": sc["reviews"], "last_objections": len(last["objections"]) if last else 0,
                    "object_calls": sc["object_calls"], "resolved": sc["resolved"], "brier": sc["brier"],
                    "baseline_brier": sc["baseline_brier"]},
        "quality": {"checked_by": "g0_verifier", "score": None, "note": "not yet checked"},
        "honesty": "live" if sc["resolved"] else "not yet checked",
        "last_review": {k: last[k] for k in ("concept_id", "title", "verdict", "p_not_hit", "written_case")} if last else None,
    }
    # only list inputs that exist, so the verifier doesn't warn about files that come later
    state["inputs"] = [p for p in state["inputs"] if (root / p).exists()]
    if not (root / RECORD).exists():
        state["outputs"] = []
    write_json_atomic(root / "data" / "state" / f"{AGENT_ID}.json", state)
    needs_path = root / "data" / "needs" / f"{AGENT_ID}.json"
    if not needs_path.exists():
        write_json_atomic(needs_path, [])  # it never needs the owner: a Claude session writes the case


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", type=Path, default=ROOT)
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("review", help="argue against one concept")
    r.add_argument("concept", type=Path)
    r.add_argument("--niche", type=Path, help="Gate 1 JSON (niche_gate.py --json)")
    r.add_argument("--case", type=Path, help="the written case against, by a Claude session")
    r.add_argument("--p", type=float, help="the AI's own P(not hit), recorded instead of the code forecast")
    r.add_argument("--others", type=Path, nargs="*", default=[], help="more concept files/folders to compare against")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--json", action="store_true")
    s = sub.add_parser("score", help="grade the advocate against outcomes")
    s.add_argument("--outcomes", type=Path)
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    if not a.cmd:
        ap.print_help()
        return 2
    if a.cmd == "score":
        sc = score(a.root, a.outcomes)
        write_state(a.root, utcnow(), sc=sc)
        print(json.dumps(sc, indent=2))
        return 0
    try:
        res = review(a.root, a.concept, a.niche, a.case, a.p, a.others, a.dry_run)
    except ValueError as e:
        print(f"cannot review: {e}", file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps({k: v for k, v in res.items() if k != "brief"}, indent=2, ensure_ascii=False))
    else:
        print(res["brief"])
        if res.get("brief_path"):
            print(f"(saved {res['brief_path']}; recorded in {RECORD})")
    return 3 if res["verdict"] == "OBJECT" else 0


if __name__ == "__main__":
    sys.exit(main())
