#!/usr/bin/env python3
"""
Freshness (AK-82): is what the dashboard shows still current?

Nothing here is self-reported. Each agent's state is worked out from two facts the agent does not control:
when it last ran, and how long it is allowed to go without running.

  how often it should run   data/supervisor/registry.json  (max_gap_h per scheduled task: the Supervisor's
                            dead-man switch), joined to agents through each task's evidence, and through
                            the Truth Auditor's traced triggers (data/truth/report.json "wiring")
  when it last ran          the agent's own last_run (never the file's change time: a daily snapshot
                            rewrites every state file, which made old runs look new)

States (the Healthchecks.io model: period + grace, worked out by the monitor):

  ontime    ran within its allowed gap
  late      past the gap, up to twice the gap
  stopped   more than twice the gap
  failed    its last run failed
  never     scheduled, no run recorded
  ondemand  runs only when there is work, or by hand: no clock applies
  unknown   nothing says how often it should run

    python tools/freshness.py            # every agent and every source, as text
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
STATES = ("failed", "stopped", "never", "late", "unknown", "ontime", "ondemand")   # worst first
WORDS = {"ontime": "on time", "late": "late", "stopped": "stopped", "failed": "last run failed",
         "never": "never ran", "ondemand": "runs when needed", "unknown": "no schedule known"}
BAD = ("failed", "stopped", "never")
TASK_RE = re.compile(r"task '([^']+)'")


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_ts(s) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _json(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def every(gap_h: float) -> str:
    """The allowed gap in plain words."""
    if gap_h <= 3:
        return "many times a day"
    if gap_h <= 15:
        return "twice a day"
    if gap_h <= 50:
        return "every day"
    if gap_h <= 200:
        return "every week"
    return f"every {gap_h / 24:.0f} days"


def schedules(root: Path) -> dict:
    """{"agents": {agent_id: {"task", "gap_h", "via"}}, "ondemand": {agent_id: why}, "note": why-not | None}.

    via = "direct" (the task runs this agent every time) or "inside" (the task runs it only when there is work)."""
    reg = _json(root / "data" / "supervisor" / "registry.json")
    out = {"agents": {}, "ondemand": {}, "paused": {}, "note": None}
    if not isinstance(reg, dict) or not isinstance(reg.get("tasks"), dict):
        out["note"] = "the Supervisor's list of scheduled tasks can't be read"
        return out
    gaps = {}
    for name, spec in reg["tasks"].items():
        if not isinstance(spec, dict):
            continue
        gap = spec.get("max_gap_h")
        gaps[name] = gap if isinstance(gap, (int, float)) and gap > 0 else None
        if gaps[name] is None:
            continue
        ids = [ev.get("state") for ev in spec.get("evidence") or [] if isinstance(ev, dict) and ev.get("state")]
        ids += [a for a in spec.get("agents") or [] if isinstance(a, str)]
        if spec.get("may_be_off"):                       # switched off on purpose: paused, never "stopped"
            out["paused"].update({a: str(spec["may_be_off"]) for a in ids})
            continue
        for aid in ids:
            cur = out["agents"].get(aid)
            if not cur or gaps[name] < cur["gap_h"]:
                out["agents"][aid] = {"task": name, "gap_h": float(gaps[name]), "via": "direct"}
    if isinstance(reg.get("on_demand"), dict):
        out["ondemand"] = {k: str(v) for k, v in reg["on_demand"].items()}
    out["paused"] = {a: w for a, w in out["paused"].items() if a not in out["agents"]}      # another task still runs it
    rep = _json(root / "data" / "truth" / "report.json")
    wiring = rep.get("wiring") if isinstance(rep, dict) else None
    for aid, how in (wiring.items() if isinstance(wiring, dict) else []):
        m = TASK_RE.search(str(how))
        if not m or aid in out["agents"] or aid in out["ondemand"]:
            continue
        task = m.group(1)
        if "->" in str(how):
            out["ondemand"][aid] = f"run by '{task}' only when there is work for it"
        elif gaps.get(task):
            out["agents"][aid] = {"task": task, "gap_h": float(gaps[task]), "via": "direct"}
    return out


def agent_state(last_at: dt.datetime | None, last_result: str | None, sched: dict, aid: str, now: dt.datetime) -> dict:
    """{"state", "label", "tip", "gap_h"} for one agent."""
    spec = sched["agents"].get(aid)
    age_h = (now - last_at).total_seconds() / 3600 if last_at else None
    failed = str(last_result or "").upper() == "FAILED"
    if aid in (sched.get("paused") or {}):
        return {"state": "ondemand", "label": "paused", "tip": sched["paused"][aid][:200], "gap_h": None}
    if spec:
        gap = spec["gap_h"]
        due = f"It should run {every(gap)} (task '{spec['task']}', allowed gap {gap:g} h)."
        if failed:
            st, tip = "failed", f"Its last run failed. {due}"
        elif age_h is None:
            st, tip = "never", f"No run is recorded. {due}"
        elif age_h <= gap:
            st, tip = "ontime", due
        elif age_h <= 2 * gap:
            st, tip = "late", f"It has not run for {age_h:.0f} h. {due}"
        else:
            st, tip = "stopped", f"It has not run for {age_h:.0f} h, more than twice its allowed gap. {due}"
        return {"state": st, "label": WORDS[st], "tip": tip, "gap_h": gap}
    if failed:
        return {"state": "failed", "label": WORDS["failed"], "tip": "Its last run failed.", "gap_h": None}
    if aid in sched["ondemand"]:
        return {"state": "ondemand", "label": WORDS["ondemand"], "tip": sched["ondemand"][aid][:200], "gap_h": None}
    tip = sched.get("note") or "No scheduled task is known to run it, so nothing can say whether it is late."
    return {"state": "unknown", "label": WORDS["unknown"], "tip": tip, "gap_h": None}


# ------------------------------------------------------------------ sources behind each page
# (page, label, how to read its time, hours it may be old, what it feeds)
SOURCES = [
    ("today", "Problem check", ("json", "data/supervisor/findings.json", "at"), 1, "Anything broken?"),
    ("today", "Truth check", ("json", "data/truth/report.json", "generated_at"), 1, "the dashboard's own truth score"),
    ("today", "Chief of Staff note", ("newest", "data/ceo/notes/*.md"), 26, "the note at the top"),
    ("needs", "Card auto-close", ("mtime", "data/truth/needs_checks.json"), 1, "cards that close themselves"),
    ("needs", "Your answers", ("state", "g0_desk_lead"), 26, "answers handed to the agents"),
    ("agents", "Problem check", ("json", "data/supervisor/findings.json", "at"), 1, "what is wrong right now"),
    ("agents", "Trigger trace", ("json", "data/truth/report.json", "generated_at"), 1, "what runs each agent"),
    ("workflow", "Agent status files", ("state", "g0_verifier"), 26, "each stage's status"),
    ("books", "Book factory", ("state", "g0_book_factory"), 26, "book stages and pages"),
    ("books", "Email reader", ("state", "g8_email_agent"), 2, "KDP's 'your book is live' emails"),
    ("business", "Sales numbers", ("state", "g7_scorekeeper"), 26, "sales and scores"),
    ("business", "KDP report", ("newest", "data/kdp_reports/imported/*"), 24 * 9, "royalties, from your weekly report"),
    ("niches", "Backlog", ("state", "g1_backlog"), 26, "the ranked concepts"),
    ("niches", "Trends", ("state", "g1_trend_watcher"), 26, "trend signals"),
    ("marketing", "Content list", ("json", "data/g6/content_index.json", "generated_at"), 14, "everything made and where it went"),
    ("marketing", "Post results", ("state", "g6_performance_reader"), 26, "what was posted, failed or missed"),
    ("marketing", "Post queue", ("state", "g6_coordinator"), 14, "what goes out next"),
    ("cost", "Spend ledger", ("state", "g0_spend_tracker"), 26, "subscriptions and renewals"),
    ("cost", "AI use", ("mtime", "data/ai_usage_summary.json"), 26, "AI jobs and limits"),
]


def source_time(root: Path, how: tuple, states: dict) -> tuple[dt.datetime | None, str | None]:
    """(time, why-not). Never raises."""
    kind = how[0]
    try:
        if kind == "state":
            d = states.get(how[1])
            if not isinstance(d, dict):
                return None, "no status file"
            t = parse_ts(d.get("last_run"))
            return (t, None) if t else (None, "no run recorded")
        if kind == "json":
            d = _json(root / how[1])
            if not isinstance(d, dict):
                return None, "file missing or unreadable"
            t = parse_ts(d.get(how[2]))
            return (t, None) if t else (None, "no time in the file")
        if kind == "mtime":
            p = root / how[1]
            return dt.datetime.fromtimestamp(p.stat().st_mtime, dt.timezone.utc), None
        if kind == "newest":
            d, pat = (root / how[1]).parent, Path(how[1]).name
            files = [p for p in d.glob(pat) if p.is_file()] if d.is_dir() else []
            if not files:
                return None, "nothing there yet"
            return dt.datetime.fromtimestamp(max(p.stat().st_mtime for p in files), dt.timezone.utc), None
    except OSError:
        return None, "file missing or unreadable"
    return None, "unknown source"


def sources(root: Path, states: dict, now: dt.datetime, page: str | None = None) -> list[dict]:
    """Each source behind a page: {"page", "label", "feeds", "at", "state": ontime|late|stopped|unknown, "max_h", "why"}."""
    out, paused = [], schedules(root)["paused"]
    for pg, label, how, max_h, feeds in SOURCES:
        if page and pg != page:
            continue
        t, why = source_time(root, how, states)
        if t is None:
            st = "unknown"
        else:
            age = (now - t).total_seconds() / 3600
            st = "ontime" if age <= max_h else "late" if age <= 2 * max_h else "stopped"
        if how[0] == "state" and how[1] in paused:
            st, why = "ondemand", "paused: " + paused[how[1]]
        out.append({"page": pg, "label": label, "feeds": feeds, "at": t, "state": st, "max_h": max_h, "why": why})
    return out


def main() -> int:
    root, now = REPO, utcnow()
    sched = schedules(root)
    states = {}
    for p in sorted((root / "data" / "state").glob("*.json")):
        d = _json(p)
        if isinstance(d, dict):
            states[p.stem] = d
    for aid, d in states.items():
        f = agent_state(parse_ts(d.get("last_run")), d.get("last_result"), sched, aid, now)
        print(f"{aid:26} {f['label']:18} {f['tip'][:110]}")
    print()
    for s in sources(root, states, now):
        age = f"{(now - s['at']).total_seconds() / 3600:.1f} h" if s["at"] else (s["why"] or "?")
        print(f"{s['page']:10} {s['label']:20} {WORDS.get(s['state'], s['state']):18} {age} (allowed {s['max_h']} h)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
