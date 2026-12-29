#!/usr/bin/env python3
"""
G7 Threshold Tuner (AK-40): proposes Gate 1 and Gate 2 threshold changes from our
own outcomes. It ONLY recommends. the owner approves. It never edits a gate.

WAITING until 10 or more of our titles have a decided outcome (HIT / NOT HIT from
the Scorekeeper). HANDOVER section 10 and niche_gate.py both say: revise the
thresholds after 10 or more titles, not before.

What the code does (deterministic, so it can be checked):
  1. `record` stores each published title's gate numbers at publish time
     (Gate 1 from niche_gate --json, Gate 2 from cover_gate --json, picked variant).
     The numbers are copied into data/g7_gate_records.jsonl because out/ is
     git-ignored and gets cleaned.
  2. For each gate threshold, it tries every cut-off our titles actually showed and
     counts hits kept and misses screened out, in COUNTS, never percentages.
  3. A tightening proposal must keep every hit, screen out at least 2 misses, and
     survive leave-one-out (drop any single title and the cut-off still screens out
     a miss without losing a hit). Fragility checks are standard practice for
     small-sample decision rules; one title must not be able to flip a gate.

What it can't do, and says so: every title we publish already PASSED the gates, so
our outcomes can only show whether a gate should be TIGHTER. Whether a gate is too
strict can't be learned from titles we never published. That needs a different
experiment (tracking rejected niches' competitors in the archive), which is
proposed, not built.

The "AI" part: the proposals are evidence for a Claude session (or the owner) to judge
against context the numbers don't have, such as seasonality and category drift. The
pack is written to data/state/g7_threshold_tuner.json. No model API is called (paid).

    python tools/agents/g7_threshold_tuner.py record --title "..." --niche out/niche.json --cover out/cover.json [--variant name]
    python tools/agents/g7_threshold_tuner.py            # analyse, write state + needs
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import g7_outcome_sampler as OS  # noqa: E402
import g7_scorekeeper as SK  # noqa: E402

ROOT = OS.ROOT
STATE = ROOT / "data" / "state" / "g7_threshold_tuner.json"
NEEDS = ROOT / "data" / "needs" / "g7_threshold_tuner.json"
RECORDS = ROOT / "data" / "g7_gate_records.jsonl"
AGENT_ID = "g7_threshold_tuner"
MIN_OUTCOMES = 10
MIN_SCREENED = 2


def gate_thresholds() -> list[dict]:
    """Current thresholds, read from the gates themselves so they never drift."""
    import niche_gate as NG
    import cover_gate as CG
    return [
        {"gate": "Gate 1", "metric": "titles_at_viable_rank", "const": "MIN_SELLING",
         "value": NG.MIN_SELLING, "pass_if": ">="},
        {"gate": "Gate 1", "metric": "entrenched_incumbents", "const": "MAX_MOATS",
         "value": NG.MAX_MOATS, "pass_if": "<="},
        {"gate": "Gate 1", "metric": "median_price", "const": "MIN_PRICE",
         "value": NG.MIN_PRICE, "pass_if": ">="},
        {"gate": "Gate 1", "metric": "titles_at_hit_rank", "const": "(at least 1)",
         "value": 1, "pass_if": ">="},
        {"gate": "Gate 1", "metric": "listings_returned", "const": "MIN_LISTINGS",
         "value": NG.MIN_LISTINGS, "pass_if": ">="},
        {"gate": "Gate 1", "metric": "median_rank", "const": "MAX_MEDIAN_RANK",
         "value": NG.MAX_MEDIAN_RANK, "pass_if": "<="},
        {"gate": "Gate 1", "metric": "best_rank", "const": "(none yet)",
         "value": None, "pass_if": "<="},
        {"gate": "Gate 2", "metric": "contrast", "const": "MIN_CONTRAST",
         "value": CG.MIN_CONTRAST, "pass_if": ">="},
        {"gate": "Gate 2", "metric": "busyness", "const": "MAX_BUSYNESS",
         "value": CG.MAX_BUSYNESS, "pass_if": "<="},
        # detail_survival is excluded: meaningless at full size (HANDOVER section 8, item 4).
    ]


# --------------------------------------------------------------- records
def load_records(path: Path = RECORDS) -> tuple[dict[str, dict], list[str]]:
    out, errors = {}, []
    if not path.exists():
        return out, errors
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
            out[OS.norm(d["title"])] = d     # a later record for a title replaces the earlier one
        except (ValueError, KeyError, TypeError):
            errors.append(f"line {n}: not a valid record")
    return out, errors


def record(title: str, niche: Path | None, cover: Path | None, variant: str | None,
           path: Path = RECORDS) -> dict:
    if not title.strip():
        raise ValueError("title is required")
    metrics: dict = {}
    if niche:
        d = json.loads(Path(niche).read_text(encoding="utf-8"))
        if d.get("verdict") != "PASS":
            raise ValueError(f"{niche}: verdict is {d.get('verdict')!r}, not PASS; only published "
                             "(gate-passing) titles are recorded")
        ev = d.get("evidence") or {}
        for k in ("titles_at_viable_rank", "entrenched_incumbents", "median_price", "titles_at_hit_rank",
                  "listings_returned", "median_rank", "best_rank"):
            if isinstance(ev.get(k), (int, float)):
                metrics[k] = ev[k]
    if cover:
        d = json.loads(Path(cover).read_text(encoding="utf-8"))
        vs = d.get("variants") or []
        pick = [v for v in vs if variant is None or variant in str(v.get("name") or v.get("file") or "")]
        if len(pick) != 1:
            raise ValueError(f"{cover}: {len(pick)} variants match {variant!r}; pass --variant "
                             "with the picked cover's name")
        for k in ("contrast", "busyness"):
            if isinstance(pick[0].get(k), (int, float)):
                metrics[k] = pick[0][k]
    if not metrics:
        raise ValueError("no gate numbers found; pass --niche and/or --cover JSON from the gates")
    rec = {"title": title.strip(), "recorded_at": OS.iso_now(), "metrics": metrics,
           "sources": {"niche": str(niche) if niche else None, "cover": str(cover) if cover else None}}
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    return rec


# --------------------------------------------------------------- analysis
def passes(x: float, cut: float, pass_if: str) -> bool:
    return x >= cut if pass_if == ">=" else x <= cut


def best_tightening(points: list[tuple[float, bool]], pass_if: str) -> dict | None:
    """points: (metric value, is_hit). The tightest cut that keeps every hit and screens
    out the most misses. None if no cut screens out MIN_SCREENED misses."""
    hits = [x for x, h in points if h]
    if not hits:
        return None
    cut = min(hits) if pass_if == ">=" else max(hits)   # the strictest cut keeping all hits
    screened = [x for x, h in points if not h and not passes(x, cut, pass_if)]
    if len(screened) < MIN_SCREENED:
        return None
    return {"cut": cut, "screens_out_misses": len(screened), "keeps_hits": len(hits),
            "misses_left": sum(1 for x, h in points if not h) - len(screened)}


def robust(points: list[tuple[float, bool]], pass_if: str) -> bool:
    """Leave-one-out: dropping any single title must still leave a cut that screens
    out a miss and keeps every hit."""
    for i in range(len(points)):
        rest = points[:i] + points[i + 1:]
        hits = [x for x, h in rest if h]
        if not hits:
            return False
        cut = min(hits) if pass_if == ">=" else max(hits)
        if not any(not h and not passes(x, cut, pass_if) for x, h in rest):
            return False
    return True


def analyse(scored: list[dict], records: dict[str, dict]) -> dict:
    decided = [t for t in scored if t["verdict"] in ("HIT", "NOT HIT")]
    joined = [(t, records.get(OS.norm(t["title"] or ""))) for t in decided]
    with_gates = [(t, r) for t, r in joined if r]
    out = {"decided": len(decided), "with_gate_records": len(with_gates),
           "missing_gate_records": [t["title"] for t, r in joined if not r],
           "hits": sum(t["verdict"] == "HIT" for t in decided), "proposals": [], "per_metric": []}
    for th in gate_thresholds():
        pts = [(r["metrics"][th["metric"]], t["verdict"] == "HIT") for t, r in with_gates
               if isinstance(r["metrics"].get(th["metric"]), (int, float))]
        row = {**th, "n": len(pts), "hits": sum(h for _, h in pts),
               "values_hits": sorted(x for x, h in pts if h),
               "values_misses": sorted(x for x, h in pts if not h)}
        if len(pts) >= MIN_OUTCOMES:
            bt = best_tightening(pts, th["pass_if"])
            if bt and th["value"] is not None and not passes(bt["cut"], th["value"], th["pass_if"]):
                bt = None  # the "cut" would be looser than today: that can't be learned here
            if bt and th["value"] is not None and bt["cut"] == th["value"]:
                bt = None
            if bt:
                ok = robust(pts, th["pass_if"])
                row["tightening"] = {**bt, "leave_one_out": ok}
                if ok:
                    out["proposals"].append({
                        "gate": th["gate"], "threshold": th["const"], "metric": th["metric"],
                        "now": th["value"], "proposed": bt["cut"], "pass_if": th["pass_if"],
                        "evidence": (f"Of {len(pts)} decided titles, a cut at {bt['cut']} keeps all "
                                     f"{bt['keeps_hits']} hits and would have screened out "
                                     f"{bt['screens_out_misses']} misses. It holds when any single "
                                     "title is left out."),
                        "status": "PROPOSED: needs the owner's yes"})
        out["per_metric"].append(row)
    return out


# --------------------------------------------------------------- state
def write_state(con, state_path=STATE, needs_path=NEEDS, records_path=RECORDS, today=None) -> dict:
    scored = SK.score(con, today)["titles"]
    records, rec_errors = load_records(records_path)
    a = analyse(scored, records)
    n = a["decided"]
    if n < MIN_OUTCOMES:
        status = "WAITING"
        reason = (f"Needs {MIN_OUTCOMES} decided outcomes (hit or not, 90 days after launch); "
                  f"has {n}.")
        honesty = "not yet checked"
    elif a["with_gate_records"] < MIN_OUTCOMES:
        status = "WAITING"
        reason = (f"{n} outcomes, but only {a['with_gate_records']} have their gate numbers recorded. "
                  "Run `record` for each published title.")
        honesty = "not yet checked"
    else:
        status = "LIVE"
        reason = (f"{len(a['proposals'])} proposal(s) from {n} outcomes." if a["proposals"] else
                  f"No change proposed: {n} outcomes don't separate hits from misses on any threshold.")
        honesty = "live"
    if rec_errors:
        reason += f" {len(rec_errors)} damaged gate record line(s) skipped."
    state = {
        "agent_id": AGENT_ID, "name": "Threshold Tuner", "group": "G7", "kind": "AI", "ai": False, "ai_what": "code (rules): statistics, no AI model",
        "status": status, "reason": reason, "ticket": "AK-40",
        "last_run": OS.iso_now(), "last_result": "OK",
        "inputs": ["data/state/g7_scorekeeper.json (via data/archive.db)", "data/g7_gate_records.jsonl"],
        "outputs": [{"label": "Threshold proposals", "path": "data/state/g7_threshold_tuner.json",
                     "kind": "json"}],
        "metrics": {"decided_outcomes": n, "needed": MIN_OUTCOMES,
                    "gate_records": len(records), "proposals": len(a["proposals"])},
        "analysis": a,
        "limits": ["Only tightening can be learned: every published title already passed the gates.",
                   "Counts, not percentages: 10-20 titles is too few for rates.",
                   "Recommends only. Gate constants change only after the owner says yes."],
        "quality": {"checked_by": "g0_verifier", "score": None, "note": "not yet checked"},
        "honesty": honesty,
    }
    OS.atomic_write(state_path, state)
    needs = [{"id": f"g7_threshold_tuner-{p['threshold'].lower()}",
              "what": f"Approve or reject: {p['gate']} {p['threshold']} {p['now']} -> {p['proposed']}",
              "where": "Dashboard, then reply on AK-40", "why": p["evidence"],
              "when": "before the next niche assessment", "effort": "2 min",
              "blocks": [], "ticket": "AK-40", "kind": "approval"} for p in a["proposals"]]
    OS.atomic_write(needs_path, needs)
    return state


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G7 Threshold Tuner (AK-40)")
    ap.add_argument("--db", type=Path, default=OS.DEFAULT_DB)
    ap.add_argument("--state", type=Path, default=STATE)
    ap.add_argument("--needs", type=Path, default=NEEDS)
    ap.add_argument("--records", type=Path, default=RECORDS)
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("record", help="store a published title's gate numbers")
    r.add_argument("--title", required=True)
    r.add_argument("--niche", type=Path)
    r.add_argument("--cover", type=Path)
    r.add_argument("--variant")
    a = ap.parse_args(argv)
    if a.cmd == "record":
        try:
            rec = record(a.title, a.niche, a.cover, a.variant, a.records)
        except (ValueError, OSError) as e:
            print(f"not recorded: {e}")
            return 2
        print(f"recorded {rec['title']}: {rec['metrics']}")
        return 0
    con = OS.connect(a.db)
    try:
        st = write_state(con, a.state, a.needs, a.records)
    finally:
        con.close()
    print(f"{st['status']}: {st['reason']}")
    for p in st["analysis"]["proposals"]:
        print(f"  {p['gate']} {p['threshold']}: {p['now']} -> {p['proposed']}. {p['evidence']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
