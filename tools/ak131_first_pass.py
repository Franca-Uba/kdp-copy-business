#!/usr/bin/env python3
"""AK-131 measure: what share of FIRST drafts would pass the text-side checks, on the real data.

Plans and drafts the next week for every live book exactly as the daily run does (Creative Director
then Content Writer, with the real ledger, every book's drafts and the Trend Scout off), WITHOUT
writing anything, then runs the text-side checks each draft meets later:
  * the Writer's own rules (check_post / check_distinct),
  * Creative Intel's novelty block (same hook / same asset / text >= 0.8 alike on the platform),
  * the reviewer's near-duplicate (>= 0.8) and hashtag-cap checks, and the feels-human word gate.
Video checks (first frame, ending, flat fill) are left out on purpose: they belong to AK-130/AK-102.

Run it with any tools/agents folder, so the code before and after a change can be compared on the
same data:
  python tools/ak131_first_pass.py --root C:/Users/you/kdp-business --agents <tools/agents> [--start 2026-11-30]
Read-only: nothing under --root is written.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import sys


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--agents", required=True)
    ap.add_argument("--start", default=None)
    a = ap.parse_args(argv)
    sys.path.insert(0, a.agents)
    sys.path.insert(0, os.path.dirname(a.agents))
    import g6_content_reviewer as R
    import g6_content_writer as W
    import g6_creative_director as D
    import g6_creative_intel as I
    import g6_feels_human as FH

    now = dt.datetime.now(dt.timezone.utc)
    start = dt.date.fromisoformat(a.start) if a.start else (now.date() + dt.timedelta(days=8))
    rules = D.mix_rules(a.root, now)
    recent = D.recent_hooks(a.root, now) if "now" in D.recent_hooks.__code__.co_varnames else D.recent_hooks(a.root)
    posted = D.posted_assets(a.root)
    if hasattr(W, "feed_history"):
        history = W.feed_history(a.root, now)
    else:                              # the code before AK-131 scored drafts against this
        history = I.ledger_history(a.root, now)
        for f in glob.glob(os.path.join(a.root, "out", "*", "marketing", "posts", "posts.json")):
            doc = json.load(open(f, encoding="utf-8"))
            history += [p for p in doc.get("posts", []) if isinstance(p, dict)]
    cfg, _ = R.config(os.devnull)
    tot = {"drafts": 0, "pass": 0, "writer_blocked": 0, "intel_dup": 0, "near_dup": 0, "hashtags": 0}
    reasons: dict = {}
    for man_path in sorted(glob.glob(os.path.join(a.root, "out", "*", "marketing", "manifest.json"))):
        book = os.path.dirname(os.path.dirname(man_path))
        cpath = os.path.join(book, "concept.json")
        if not os.path.isfile(cpath):
            continue
        man = json.load(open(man_path, encoding="utf-8"))
        concept = json.load(open(cpath, encoding="utf-8"))
        brief = D.build_brief(man, concept, start, {}, 7, None, recent, posted, rules, base=os.path.dirname(man_path))
        assets = {x.get("variant_id"): x for x in man.get("assets", [])}
        spelling = (man.get("book") or {}).get("spelling", "us")
        hist = list(history)
        posts, counters = [], {}
        for s in brief["slots"]:
            i = counters.get(s["platform"], 0)
            counters[s["platform"]] = i + 1
            if hasattr(W, "distinct_draft"):
                p, extra = W.distinct_draft(s, assets[s["asset_variant_id"]], concept, spelling, i, hist)
            else:
                p, extra = W.write_post(s, assets[s["asset_variant_id"]], concept, spelling, i), []
            p["checks"] = {"problems": W.check_post(p)[0] + extra}
            posts.append(p)
            hist.append(p)
        for pid, probs in W.check_distinct([p for p in posts if p["hook"]]).items():
            next(p for p in posts if p["post_id"] == pid)["checks"]["problems"] += probs
        seen = list(history)
        for p in posts:
            tot["drafts"] += 1
            why = []
            if p["checks"]["problems"]:
                tot["writer_blocked"] += 1
                why.append("writer: " + p["checks"]["problems"][0][:60])
            same = [h for h in seen if h.get("platform") == p["platform"]]
            _, notes, dup = I.novelty(p, same)
            if dup:
                tot["intel_dup"] += 1
                why.append("intel: " + notes[0][:40])
            flat = dict(p, title=p["copy"].get("title"), text=p["copy"]["text"], hashtags=p["copy"].get("hashtags"))
            j = R.judge(flat, None, [dict(h, text=str((h.get("copy") or {}).get("text") or h.get("text") or ""),
                                          status=None) for h in same], {"seen": {}}, cfg)
            if any(r.startswith("near-duplicate") for r in j["reasons"]):
                tot["near_dup"] += 1
                why.append("reviewer: near-duplicate")
            fh = [c for c in FH.word_checks(f"{flat['title'] or ''}\n{flat['text']}", flat["hashtags"]) if not c["ok"]]
            if fh:
                tot["hashtags"] += 1
                why.append("feels-human: " + fh[0]["why"])
            if not why:
                tot["pass"] += 1
            for w in why:
                k = w.split(":")[0] + ": " + w.split(":", 1)[1].strip()[:45]
                reasons[k] = reasons.get(k, 0) + 1
            seen.append(p)
    tot["pass_pct"] = round(100 * tot["pass"] / tot["drafts"]) if tot["drafts"] else None
    print(json.dumps({"start": start.isoformat(), "totals": tot,
                      "top_reasons": sorted(reasons.items(), key=lambda x: -x[1])[:8]}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
