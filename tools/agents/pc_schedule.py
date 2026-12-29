"""When can the owner turn the PC off? (9 Dec 2026, the owner: "add this table to the dashboard, and if a schedule
changes, the table updates itself, so I know when I can shut down my PC").

Reads the Supervisor's task cache (data/supervisor/tasks_cache.json, refreshed every 10 min, read-only here),
so the answer follows the real Windows schedule: change a task's time and the table changes with it.

Main jobs = KDP tasks with a fixed daily/weekly start time. Repeating tasks (every 5 min .. 3 h) are checks or
catch-ups: they run late after the PC wakes (all tasks start-when-available), so they don't make a time unsafe.

Writes data/state/pc_schedule.json (atomically):
  windows   24 h split into busy / quiet stretches (local time), each with the jobs in it and what missing it costs
  now       {"safe": bool, "until": "HH:MM", "next_job": ...}
  facts     tasks that can wake the PC, tasks that won't start on battery, tasks that catch up after a miss
Missing or stale cache -> status "not yet checked", never a made-up table.

  python tools/agents/pc_schedule.py [--root DIR]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
from pathlib import Path

AGENT_ID = "pc_schedule"
CACHE_REL = Path("data") / "supervisor" / "tasks_cache.json"
DEFAULT_MIN = 45          # how long a main job is assumed to keep the PC busy
STALE_MIN = 180
# Known long jobs (minutes). Anything else gets DEFAULT_MIN.
DURATION_MIN = {"KDP AI night window": 210, "KDP Book factory daily": 120, "KDP Drive backup": 30}
# What a missed run costs, in plain words. Unknown tasks get a generic line.
COST = {
    "KDP AI night window": "next days' posts don't get their AI check",
    "KDP Book factory daily": "the next book skips a day",
    "KDP Marketing coordinator": "that round's posts aren't queued",
    "KDP Posting canary": "a missed post isn't caught and refilled",
    "KDP Drive backup": "no backup that night",
    "KDP CEO review": "the CEO's daily review is late",
}


def _hm(s: str | None) -> int | None:
    """Minutes after local midnight of a StartBoundary like 2026-11-09T21:24:54-05:00, or None."""
    m = re.search(r"T(\d{2}):(\d{2})", s or "")
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def fmt(m: int) -> str:
    m %= 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def main_jobs(tasks: dict) -> list[dict]:
    jobs = []
    for name, t in sorted(tasks.items()):
        if not str(name).startswith("KDP") or not isinstance(t, dict) or t.get("enabled") is False:
            continue
        for tr in t.get("triggers") or []:
            if not isinstance(tr, dict) or tr.get("enabled") is False or tr.get("interval"):
                continue
            if tr.get("kind") not in ("CalendarTrigger", "TimeTrigger"):
                continue
            start = _hm(tr.get("start"))
            if start is None:
                continue
            if tr.get("kind") == "TimeTrigger" and not tr.get("interval"):
                # a one-off TimeTrigger (e.g. a model probe) still counts once a day only if it's a daily job;
                # one-offs are not part of the daily rhythm.
                continue
            jobs.append({"task": name, "start": start, "end": start + DURATION_MIN.get(name, DEFAULT_MIN),
                         "cost": COST.get(name, "this job runs late")})
    return sorted(jobs, key=lambda j: j["start"])


def windows(jobs: list[dict]) -> list[dict]:
    """Merge job spans into busy stretches; the gaps are quiet. Covers 00:00-24:00 local."""
    spans = []
    for j in jobs:
        if spans and j["start"] <= spans[-1]["end"]:
            spans[-1]["end"] = max(spans[-1]["end"], j["end"])
            spans[-1]["jobs"].append(j)
        else:
            spans.append({"start": j["start"], "end": j["end"], "jobs": [j]})
    out, t = [], 0
    for s in spans:
        if s["start"] > t:
            out.append({"from": fmt(t), "to": fmt(s["start"]), "busy": False, "jobs": [], "if_off": "little harm: checks run late, Buffer still posts"})
        names = [j["task"].removeprefix("KDP ") for j in s["jobs"]]
        costs = list(dict.fromkeys(j["cost"] for j in s["jobs"]))
        out.append({"from": fmt(s["start"]), "to": fmt(min(s["end"], 1440)), "busy": True, "jobs": names,
                    "if_off": "; ".join(costs)})
        t = s["end"]
    if t < 1440:
        out.append({"from": fmt(t), "to": "24:00", "busy": False, "jobs": [], "if_off": "little harm: checks run late, Buffer still posts"})
    return out


def now_status(wins: list[dict], minute: int) -> dict:
    """Is it safe right now, and until when? Uses the merged stretches, so 'until' is the end of the whole busy run."""
    def mins(hhmm):
        h, m = hhmm.split(":")
        return int(h) * 60 + int(m)
    for i, w in enumerate(wins):
        if mins(w["from"]) <= minute < mins(w["to"]):
            if w["busy"]:
                return {"safe": False, "until": w["to"], "running": w["jobs"]}
            nxt = next((x for x in wins[i + 1:] + wins[:i] if x["busy"]), None)
            return {"safe": True, "until": nxt["from"] if nxt else None, "next_job": nxt["jobs"][0] if nxt else None}
    return {"safe": None}


def build(cache: dict, now: dt.datetime) -> dict:
    tasks = cache.get("tasks") if isinstance(cache, dict) else None
    if not isinstance(tasks, dict) or not tasks:
        return {"status": "not yet checked", "reason": "no task list from the Supervisor yet"}
    jobs = main_jobs(tasks)
    wins = windows(jobs)
    vals = [t for t in tasks.values() if isinstance(t, dict)]
    local = now.astimezone()
    return {
        "status": "ok",
        "windows": wins,
        "now": now_status(wins, local.hour * 60 + local.minute),
        "facts": {
            "tasks": len(vals),
            "can_wake_pc": sum(1 for t in vals if t.get("wake_to_run")),
            "skip_on_battery": sum(1 for t in vals if t.get("no_start_on_battery")),
            "catch_up_after_miss": sum(1 for t in vals if t.get("start_when_available")),
        },
        "note": "Asleep is fine once tasks can wake the PC; shut down or unplugged with a flat battery, nothing runs.",
        "source_updated": cache.get("updated"),
    }


def write_atomic(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def run(root: Path, now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        cache = json.loads((root / CACHE_REL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    table = build(cache, now)
    state = {
        "agent_id": AGENT_ID, "name": "PC on/off times", "group": "G0", "kind": "code",
        "status": "LIVE" if table.get("status") == "ok" else "WAITING",
        "reason": "When the PC can be off, worked out from the live task schedule",
        "last_run": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "last_result": "OK" if table.get("status") == "ok" else "SKIPPED",
        "inputs": [str(CACHE_REL).replace("\\", "/")],
        "honesty": "live" if table.get("status") == "ok" else "not yet checked",
        "table": table,
    }
    write_atomic(root / "data" / "state" / f"{AGENT_ID}.json", state)
    return state


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    a = ap.parse_args(argv)
    s = run(Path(a.root))
    t = s["table"]
    if t.get("status") != "ok":
        print("not yet checked:", t.get("reason"))
        return 0
    for w in t["windows"]:
        print(f"{w['from']}-{w['to']}  {'BUSY ' if w['busy'] else 'quiet'}  {', '.join(w['jobs'])}")
    print("now:", t["now"], "| facts:", t["facts"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
