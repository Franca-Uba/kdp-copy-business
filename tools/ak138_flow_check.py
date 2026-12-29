#!/usr/bin/env python3
"""AK-138 proof: do posts flow for the next 7 days? Run on a COPY of main's data, never on main itself.

Runs the real marketing day on the copy, with fake Buffer/YouTube (--mock), in the order the scheduled
tasks run it: "KDP Performance Reader" (re-plan + next week's drafts) then "KDP Marketing coordinator"
(AI writer / template fallback, reviewer, gates). Then asks the coordinator's own gate about every post
dated tomorrow .. +7 days and prints, per book and platform, how many would be scheduled, by format, and
every hold with its reason. A hold is "fixable wording" when the current rules could rewrite it
(hashtags, repeated hook or text, an editor's wording note, "fresh approval"); those must be 0.

  python tools/ak138_flow_check.py --root <copy of main> [--no-perf] [--days 7] [--json out.json]

Exit 0 when no post in the window is held for fixable wording and no retired format is planned.
To keep AI spend at zero, set "enabled": false in the copy's data/ai_config.json (the template writer
then does every rewrite, which is the "AI limited" path).
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
AGENTS = os.path.join(HERE, "agents")
for _p in (AGENTS, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

RETIRED = ("kenburns", "timelapse", "closeup", "hands")      # AK-102 / AK-131: no longer made or planned
FIXABLE = ("hashtag", "same hook", "text 0.", "text overlaps", "ai editor:", "fresh approval", "rewritten",
           "near-duplicate", "repeats an earlier")
NOT_WORDS = ("same asset", "flat fill", "v1:", "v5:", "band", "missing", "blocked: calls", "wrong fact",
             "not made for", "health", "therapeutic")
VETO = "in the veto window"          # released by itself when the window ends, before the post's time


def fmt(p: dict) -> str:
    parts = str(p.get("asset_variant_id") or "").split(":")
    return parts[1] if len(parts) > 1 else (p.get("asset_type") or "?")


def fixable(why: str) -> bool:
    """Held ONLY on its words, which the current rules can rewrite (a post also held on its picture or
    video is counted under that, not here)."""
    w = str(why or "").lower()
    return any(k in w for k in FIXABLE) and not any(k in w for k in NOT_WORDS)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--no-perf", action="store_true")
    ap.add_argument("--now")
    ap.add_argument("--json")
    a = ap.parse_args(argv)
    if os.path.abspath(a.root) == os.path.abspath(REPO) or not os.path.isdir(os.path.join(a.root, "data")):
        print("--root must be a COPY of main's data (it is written to, with fake posts)")
        return 2
    import g6_coordinator as C
    import g6_golive as G
    import g6_publishers as P
    now = (dt.datetime.fromisoformat(a.now.replace("Z", "+00:00")) if a.now else dt.datetime.now(dt.timezone.utc))
    P.CHANNELS_FILE = os.path.join(a.root, "data", "g6", "buffer_channels.json")
    pubs = P.Publishers({}, mock=True)
    perf = None
    if not a.no_perf:
        try:
            rp = G.replan_formats(a.root, now)
        except Exception as e:  # noqa: BLE001
            rp = {"error": f"{type(e).__name__}: {e}"}
        perf = G.perf_daily(a.root, pubs, now)
        perf["replan_note"] = rp.get("note") if isinstance(rp, dict) else None
    seen = {}
    real_run = C.run

    def spy(root, manifests, docs, now_, publishers, dry_run=False, gate=None, pre_send=None):
        seen["gate"] = gate
        return real_run(root, manifests, docs, now_, publishers, dry_run=dry_run, gate=gate, pre_send=pre_send)

    C.run = spy
    try:
        rep, summ = G.daily(a.root, pubs, now, dry_run=False, site=False)
    finally:
        C.run = real_run
    gate = seen.get("gate")
    ledger, _ = C.read_ledger(os.path.join(a.root, "data", "g6", "post_ledger.jsonl"))
    today = now.astimezone(C.TZ).date()
    days = [(today + dt.timedelta(days=i)).isoformat() for i in range(1, a.days + 1)]
    out = {"window": [days[0], days[-1]], "books": {}, "fixable_held": 0, "retired_planned": 0}
    for b in G.find_books(a.root):
        doc = G._read(b["posts"], {}) or {}
        posts = [p for p in (doc.get("posts") or []) if isinstance(p, dict) and p.get("status") != "withdrawn"]
        bk = out["books"][b["slug"]] = {"scheduled": collections.defaultdict(collections.Counter), "held": [],
                                        "by_day": collections.Counter(), "video_by_day": collections.Counter()}
        for p in posts:
            if str(p.get("date")) not in days:
                continue
            f = fmt(p)
            st = (ledger.get(p["post_id"]) or {}).get("status")
            why = None if st in C.FINAL else gate({"book_slug": b["slug"], "post_id": p["post_id"]}) if gate else "no gate"
            if any(r in f for r in RETIRED):     # a retired format that would GO OUT counts; a held one never sends
                out["retired_planned" if why is None or str(why).startswith(VETO) else "retired_held"] = \
                    out.get("retired_planned" if why is None or str(why).startswith(VETO) else "retired_held", 0) + 1
            if why is None or str(why).startswith(VETO):
                bk["scheduled"][p.get("platform")][f] += 1
                bk["by_day"][p["date"]] += 1
                if fmt(p).startswith("video_"):          # AK-139: the proof is about video posts
                    bk["video_by_day"][p["date"]] += 1
                bk["after_veto"] = bk.get("after_veto", 0) + (why is not None)
            else:
                bk["held"].append({"post_id": p["post_id"], "format": f, "why": why, "fixable": fixable(why)})
                out["fixable_held"] += fixable(why)
    print(f"Window {days[0]} .. {days[-1]} (Toronto), from {now.isoformat(timespec='minutes')}")
    if perf:
        for x in perf.get("briefs") or []:
            print(f"  next week: {x.get('book')} from {x.get('start')}: "
                  + ("drafted " + str((x.get('drafts') or {}).get('added')) + " post(s)" if x.get("ok") else str(x.get("why") or x.get("drafts"))))
    for slug, bk in out["books"].items():
        n = sum(sum(c.values()) for c in bk["scheduled"].values())
        print(f"\n{slug}: {n} post(s) would be scheduled ({bk.get('after_veto', 0)} once their veto window ends), "
              f"{len(bk['held'])} held")
        for plat, c in sorted(bk["scheduled"].items()):
            print(f"  {plat:15s} {sum(c.values()):3d}  " + ", ".join(f"{k} {v}" for k, v in sorted(c.items())))
        print("  per day: " + ", ".join(f"{d[5:]} {bk['by_day'].get(d, 0)}" for d in days))
        print("  video per day: " + ", ".join(f"{d[5:]} {bk['video_by_day'].get(d, 0)}" for d in days))
        for h in bk["held"]:
            print(f"  HELD{' (FIXABLE WORDING)' if h['fixable'] else ''} {h['post_id']} [{h['format']}]: {h['why'][:160]}")
    print(f"\nheld for fixable wording: {out['fixable_held']}; retired formats that would go out: "
          f"{out['retired_planned']}; retired formats still in the plan but held (never sent): {out.get('retired_held', 0)}")
    print("writer:", ((G._read(os.path.join(a.root, "data", "state", "g6_content_writer.json"), {}) or {}).get("reason") or "")[-300:])
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump({**out, "books": {k: {**v, "scheduled": {p: dict(c) for p, c in v["scheduled"].items()},
                                            "by_day": dict(v["by_day"]), "video_by_day": dict(v["video_by_day"])} for k, v in out["books"].items()},
                       "perf": perf}, fh, indent=1, ensure_ascii=False, default=str)
    return 0 if not out["fixable_held"] and not out["retired_planned"] else 1


if __name__ == "__main__":
    sys.exit(main())
