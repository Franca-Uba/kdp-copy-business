#!/usr/bin/env python3
"""
G7 Scorekeeper (AK-40): which of our titles are hits, and where the kill rule stands.

The rule (AK-5, HANDOVER section 2): after 20 published titles, fewer than 3 hits
means change category or stop. A hit clears about $200/month within 90 days of
launch, i.e. about 64 copies at the $3.15 royalty, roughly Books rank <= 100,000.

How a title is judged (from the Outcome Sampler, AK-39):
  HIT       64+ net copies in some 30-day window inside its first 90 days
            (or USD royalty >= $200 in that window). Decided as soon as it happens.
  NOT HIT   90 days have passed, the KDP report covers all 90, and no window got there.
  PENDING   still inside its 90 days.
  AWAITING REPORT  90 days have passed but the KDP report doesn't cover them yet.
            Never scored NOT HIT on missing data.
Rank <= 100k inside the 90 days is shown as a SIGNAL only: rank is a weekly
snapshot and converts to copies only roughly, so it never decides a hit.

The kill rule is reported only when it is CERTAIN. Small-sample trial practice
(Bayesian futility rules) warns that early statistical stops on tiny samples kill
good arms, and this is the owner's rule, not a model. So:
  CLEARED  3 hits among the first 20: the rule can no longer trigger.
  KILL     even if every undecided and unpublished title of the 20 hit, fewer
           than 3 would: change category or stop. A decision item goes to the owner.
  OPEN     otherwise, with "needs N more hits from M titles".

    python tools/agents/g7_scorekeeper.py            # score, write state, print
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import g7_outcome_sampler as OS  # noqa: E402
import defaults as D  # noqa: E402  (AK-108)
import json  # noqa: E402

ROOT = OS.ROOT
STATE = ROOT / "data" / "state" / "g7_scorekeeper.json"
NEEDS = ROOT / "data" / "needs" / "g7_scorekeeper.json"
AGENT_ID = "g7_scorekeeper"

HIT_COPIES_30D = 64          # $200 / $3.15 royalty at $9.99, 24-110 pages (HANDOVER section 3)
HIT_ROYALTY_USD_30D = 200.0
HIT_RANK = 100_000           # signal only
WINDOW_DAYS = 90
KILL_AFTER = 20
KILL_MIN_HITS = 3
# AK-108 (the owner, 16 Nov 2026: only money depends on her). KDP has no API and no bot may log in, so the weekly
# report download was a chore only she could do. Default: when no report covers a book's 90 days, its best
# Amazon Books rank in those days decides instead (<= HIT_RANK = a hit), marked "estimated". A report she
# does drop in still wins. She can stop this by replying no on the card.
RANK_NEED = f"{AGENT_ID}-default-rank-scoring"


def window_royalty_usd(con, t: dict) -> float | None:
    if not t.get("best_30d_starts"):
        return None
    where, arg = ("asin=?", t["asin"]) if t.get("asin") else ("ident=?", t.get("ident"))
    s = dt.date.fromisoformat(t["best_30d_starts"])
    e = s + dt.timedelta(days=29)
    v = con.execute(f"SELECT SUM(royalty) FROM kdp_sales WHERE {where} AND currency='USD' "
                    "AND sale_date BETWEEN ? AND ?", (arg, s.isoformat(), e.isoformat())).fetchone()[0]
    return round(v, 2) if v is not None else None


def rank_signal(con, t: dict) -> int | None:
    if not t.get("asin") or not t.get("launched_on"):
        return None
    l0 = t["launched_on"]
    end = (dt.date.fromisoformat(l0) + dt.timedelta(days=WINDOW_DAYS)).isoformat()
    try:
        r = con.execute("SELECT MIN(books_rank) FROM snapshots WHERE asin=? AND books_rank IS NOT NULL "
                        "AND substr(observed_at,1,10) BETWEEN ? AND ?", (t["asin"], l0, end)).fetchone()
    except Exception:
        return None
    return r[0] if r else None


def judge(t: dict, report_covers_to: str | None, today: dt.date, royalty_usd: float | None,
          rank: int | None = None, rank_mode: bool = False) -> tuple[str, str]:
    if not t.get("launched_on"):
        return "NO DATA", "no launch date (not in the slot ledger, no sales yet)"
    best = t.get("best_30d_in_first_90") or 0
    if best >= HIT_COPIES_30D:
        return "HIT", f"{best} copies in 30 days from {t['best_30d_starts']}"
    if royalty_usd is not None and royalty_usd >= HIT_ROYALTY_USD_30D:
        return "HIT", f"${royalty_usd:.2f} royalty in 30 days from {t['best_30d_starts']}"
    l0 = dt.date.fromisoformat(t["launched_on"])
    day90 = l0 + dt.timedelta(days=WINDOW_DAYS - 1)
    if today <= day90:
        why = f"day {(today - l0).days + 1} of {WINDOW_DAYS}; best 30 days so far {best} copies"
        if rank_mode and not report_covers_to:
            # AK-132: no KDP report has been imported, so say what the estimate will be judged on, today.
            why += (f"; no KDP report, so estimated from Amazon rank: best so far {rank:,} "
                    f"({'on track for a hit' if rank <= HIT_RANK else f'a hit needs {HIT_RANK:,} or better'})"
                    if isinstance(rank, int) and rank > 0 else
                    "; no KDP report and no Amazon rank yet (a book has no rank until its first sale)")
        return "PENDING", why
    if not report_covers_to or report_covers_to < day90.isoformat():
        if rank_mode and isinstance(rank, int) and rank > 0:      # AK-108 default: rank decides, marked estimated
            if rank <= HIT_RANK:
                return "HIT", f"estimated from rank: best Books rank {rank:,} in the first {WINDOW_DAYS} days (no KDP report)"
            return "NOT HIT", (f"estimated from rank: best Books rank {rank:,} in the first {WINDOW_DAYS} days, "
                               f"needed {HIT_RANK:,} or better (no KDP report)")
        return "AWAITING REPORT", (f"90 days ended {day90}; KDP report covers to "
                                   f"{report_covers_to or 'nothing yet'}"
                                   + ("; no rank snapshots either" if rank_mode else ""))
    return "NOT HIT", f"best 30 days in the first 90: {best} copies (needed {HIT_COPIES_30D})"


def kill_rule(verdicts: list[str], published: int) -> dict:
    """verdicts: one per published title, in launch order. Only the first 20 count."""
    first = verdicts[:KILL_AFTER]
    hits = first.count("HIT")
    undecided = sum(v not in ("HIT", "NOT HIT") for v in first)
    unpublished = max(0, KILL_AFTER - len(first))
    best_case = hits + undecided + unpublished
    if hits >= KILL_MIN_HITS:
        state = "CLEARED"
        text = f"{hits} hits in the first {len(first)} titles: the kill rule can no longer trigger."
    elif best_case < KILL_MIN_HITS:
        state = "KILL"
        text = (f"Only {hits} hit(s) and at most {best_case} possible among the first "
                f"{KILL_AFTER}: change category or stop (AK-5).")
    else:
        need = KILL_MIN_HITS - hits
        state = "OPEN"
        text = (f"{hits} hit(s) so far; needs {need} more from the remaining "
                f"{undecided + unpublished} of the first {KILL_AFTER} titles.")
    return {"state": state, "text": text, "hits": hits, "decided": len(first) - undecided,
            "undecided": undecided, "unpublished": unpublished, "published": published,
            "best_case_hits": best_case}


def score(con, today: dt.date | None = None, rank_mode: bool = False) -> dict:
    today = today or OS.now_utc().date()
    outs = OS.title_outcomes(con, today)
    cov = con.execute("SELECT MAX(last_day) FROM kdp_imports WHERE status IN ('OK','EMPTY')").fetchone()[0]
    rows = []
    for t in outs:
        roy = window_royalty_usd(con, t)
        rk = rank_signal(con, t)
        verdict, why = judge(t, cov, today, roy, rk, rank_mode)
        rows.append({"title": t["title"], "asin": t["asin"], "launched_on": t["launched_on"],
                     "verdict": verdict, "why": why, "best_30d_copies": t["best_30d_in_first_90"],
                     "best_30d_royalty_usd": roy, "best_rank_in_90d": rank_signal(con, t),
                     "rank_signal_hit": (lambda r: r is not None and r <= HIT_RANK)(rank_signal(con, t))})
    launched = [r for r in rows if r["launched_on"]]
    launched.sort(key=lambda r: r["launched_on"])
    published = max(len(launched), len(OS.ledger_launches()))
    rule = kill_rule([r["verdict"] for r in launched], published)
    return {"titles": rows, "kill_rule": rule, "report_covers_to": cov}


def root_of(needs_path: Path) -> Path:
    return Path(needs_path).resolve().parents[2]       # <root>/data/needs/<agent>.json


def rank_card(root: Path, prev: list, now: dt.datetime) -> dict:
    return D.card(AGENT_ID, RANK_NEED,
                  f"judge each book from its Amazon sales rank whenever no KDP report covers its first {WINDOW_DAYS} "
                  f"days (best rank {HIT_RANK:,} or better = a hit, marked 'estimated'), so the weekly KDP report "
                  "download becomes optional", action="switch_on_rank_scoring", now=now, prev=prev,
                  why="KDP has no API and no bot may log in, so the report could only come from you. Amazon's sales "
                      "rank is already sampled every week. A report you do drop in still wins over the estimate.",
                  ticket="AK-40", blocks=[AGENT_ID, "g7_outcome_sampler"], task="kdp-report")


def write_state(con, state_path=STATE, needs_path=NEEDS, today=None, last_result="OK", now=None) -> dict:
    root = root_of(needs_path)
    now = now or OS.now_utc()
    try:
        prev = json.loads(Path(needs_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        prev = []
    prev = prev if isinstance(prev, list) else []
    rank_mode = D.in_force(root, RANK_NEED)
    s = score(con, today, rank_mode)
    rule = s["kill_rule"]
    counts = {v: sum(r["verdict"] == v for r in s["titles"])
              for v in ("HIT", "NOT HIT", "PENDING", "AWAITING REPORT", "NO DATA")}
    if not s["titles"]:
        status, reason, honesty = "WAITING", "Ready. No title published yet; nothing to score.", \
            "not yet checked"
    else:
        status, reason = "LIVE", rule["text"]
        honesty = "delayed" if counts["AWAITING REPORT"] else "live"
    estimated = sum("estimated from rank" in (r.get("why") or "") for r in s["titles"])
    state = {
        "agent_id": AGENT_ID, "name": "Scorekeeper", "group": "G7", "kind": "code",
        "status": status, "reason": reason, "ticket": "AK-40",
        "last_run": OS.iso_now(), "last_result": last_result,
        "inputs": ["data/state/g7_outcome_sampler.json (via data/archive.db)", "data/slot_ledger.jsonl"],
        "outputs": [{"label": "Hits and kill rule", "path": "data/state/g7_scorekeeper.json", "kind": "json"}],
        "metrics": {"hits": counts["HIT"], "not_hits": counts["NOT HIT"], "pending": counts["PENDING"],
                    "awaiting_report": counts["AWAITING REPORT"], "published": rule["published"],
                    "kill_rule_target_hits": KILL_MIN_HITS, "kill_rule_after_titles": KILL_AFTER,
                    "best_case_hits": rule["best_case_hits"], "estimated_from_rank": estimated},
        "rank_scoring": {"default": RANK_NEED, "in_force": rank_mode, "vetoed": D.vetoed(root, RANK_NEED)},
        "kill_rule": rule, "titles": s["titles"], "report_covers_to": s["report_covers_to"],
        "definition": {"hit": f">= {HIT_COPIES_30D} net copies (or >= ${HIT_ROYALTY_USD_30D:.0f} USD "
                              f"royalty) in a 30-day window within {WINDOW_DAYS} days of launch",
                       "rank_signal": f"Books rank <= {HIT_RANK:,} inside the window (shown, not decisive)"},
        "quality": {"checked_by": "g0_verifier", "score": None, "note": "not yet checked"},
        "honesty": honesty,
    }
    OS.atomic_write(state_path, state)
    needs = []
    if rule["state"] == "KILL":
        needs.append({"id": "g7_scorekeeper-kill-rule", "what": "Kill rule reached: decide to change "
                      "category or stop", "where": "Dashboard, then reply on AK-40",
                      "why": rule["text"], "when": "now: publish nothing new in this category until decided",
                      "effort": "15 min", "blocks": ["g5_slot_ledger"], "ticket": "AK-40",
                      "kind": "decision"})
    if (rule["published"] or s["titles"]) and not D.closed(root, RANK_NEED):
        needs.append(rank_card(root, prev, now))
    needs, _rows, d_acted = D.run(root, AGENT_ID, needs, lambda it: (True, "rank scoring switched on"), now)
    try:
        import owner_answers as fa
        fa.record(root, d_acted)
        needs, acted = fa.settle(root, AGENT_ID, needs)
        fa.record(root, acted)
    except Exception:                                          # answers loop broken: keep every card
        pass
    if _rows and any(r["outcome"] == "fired" for r in _rows) and not rank_mode:
        return write_state(con, state_path, needs_path, today, last_result, now)   # rescore with the new rule
    OS.atomic_write(needs_path, needs)
    return state


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G7 Scorekeeper (AK-40)")
    ap.add_argument("--db", type=Path, default=OS.DEFAULT_DB)
    ap.add_argument("--state", type=Path, default=STATE)
    ap.add_argument("--needs", type=Path, default=NEEDS)
    a = ap.parse_args(argv)
    con = OS.connect(a.db)
    try:
        st = write_state(con, a.state, a.needs)
    finally:
        con.close()
    print(f"{st['status']}: {st['reason']}")
    for t in st["titles"]:
        sig = f", rank signal {t['best_rank_in_90d']:,}" if t["best_rank_in_90d"] else ""
        print(f"  {t['verdict']:<15} {t['title'] or t['asin']}: {t['why']}{sig}")
    return 3 if st["kill_rule"]["state"] == "KILL" else 0


if __name__ == "__main__":
    sys.exit(main())
