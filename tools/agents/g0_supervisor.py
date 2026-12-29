"""G0 Supervisor (AK-77): the "agent of agents". Did every agent run when it should, did it really do its
job, and is it about to break?

Research and design: docs/research/g0_supervisor.md. Mostly plain code, because seven of the ten incidents
of 11-13 Nov 2026 are caught by exact checks and none needs a model in the loop.

  run        (every 10 min, seconds, no AI)  dead-man's switch per task, Task Scheduler settings and result
                                             codes (read one task at a time; see kdp_tasks.py), what triggers
                                             each agent, stale locks, sleep gaps, the declarative checks in
                                             data/supervisor/checks.json. Contains problems through the Chief
                                             of Staff's rules file (never, then ask, then alone).
  preflight  (daily, and after every merge)  under the SCHEDULED Python: every library the agents import, the
                                             time-zone data, `pip check`; a full read of every task's settings;
                                             and the incident replays.
  replay                                     re-creates each past incident and proves its check fires (and stays
                                             quiet on a healthy copy). An incident closes only on that proof.
  incidents                                  the incident register with its proven / unproven status.
  probe-model MODEL                          one capped, logged, read-only AI job, to measure what a model costs here.

Writes only its own files: data/state/g0_supervisor.json, data/needs/g0_supervisor.json, data/supervisor/*,
plus rows in the shared decision log data/ceo/decisions.jsonl. Only ever touches tasks named KDP*.
A check that cannot run is "unknown", never "pass". Stdlib only.
"""
from __future__ import annotations

import argparse
import ast
import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import g0_ceo as ceo  # noqa: E402  (shared helpers, the gate-and-log pipeline, the Jira call)
import g0_ceo_policy as pol  # noqa: E402
import kdp_tasks  # noqa: E402

AGENT_ID = "g0_supervisor"
NAME = "Supervisor"
TICKET = "AK-77"
REPO = Path(__file__).resolve().parents[2]
SELF_TASKS = ("KDP Supervisor",)
S4U_FIX = r"tools\s4u\2-FIX-run-when-signed-out.cmd"   # converts KDP* tasks to S4U, skips ones already done
WANT_PRIORITY = 4
PREFLIGHT_TASK = "KDP Supervisor preflight"
RUN_BUDGET_S = 120          # Task Scheduler reads in one 10-minute run; the task itself is stopped at 9 minutes
iso, parse_time, hours_since, read_json, read_jsonl = ceo.iso, ceo.parse_time, ceo.hours_since, ceo.read_json, ceo.read_jsonl
write_atomic, append_jsonl, clean, fid, TZ = ceo.write_atomic, ceo.append_jsonl, ceo.clean, ceo.fid, ceo.TZ


def sup(root: Path) -> Path:
    return Path(root) / "data" / "supervisor"


def load_registry(root: Path) -> tuple[dict, str | None]:
    d, err = read_json(sup(root) / "registry.json")
    if err or not isinstance(d, dict) or not isinstance(d.get("tasks"), dict):
        return {"tasks": {}, "on_demand": {}, "limits": {}}, err or "registry has no tasks"
    return d, None


def finding(check: str, subject: str, status: str, what: str, severity: str = "medium", action: dict | None = None,
            evidence=None, urgent: bool = False, mode: str = "live") -> dict:
    return {"id": f"{check}-{fid(check, subject)}", "check": check, "subject": subject, "status": status, "severity": severity,
            "what": clean(what, 400), "action": action, "evidence": list(evidence or []), "urgent": urgent, "mode": mode,
            "name": check}


# ------------------------------------------------------------------ slice 1: did it run?


def evidence_time(root: Path, items: list) -> dt.datetime | None:
    """Newest proof of a run: a log file's last change, or a state file's last_run."""
    best = None
    for e in items or []:
        t = None
        if isinstance(e, dict) and e.get("file"):
            try:
                t = dt.datetime.fromtimestamp((root / e["file"]).stat().st_mtime, dt.timezone.utc)
            except OSError:
                t = None
        elif isinstance(e, dict) and e.get("state"):
            d, _ = read_json(root / "data" / "state" / f"{e['state']}.json")
            t = parse_time((d or {}).get("last_run")) if isinstance(d, dict) else None
        if t and (best is None or t > best):
            best = t
    return best


def rerun_or_ask(task: str, spec: dict, what: str, failed: bool = False) -> dict:
    """Safe tasks are re-run. Anything that posts, emails or spends is never re-run by reflex: a MISSED run
    becomes a question for the owner (she can say "run it"); a FAILED run becomes a ticket, because running it
    again would only fail again or do half its work twice."""
    if spec.get("rerun") == "safe":
        return {"type": "rerun_task", "task": task, "text": what}
    why = spec.get("why_never") or spec.get("why_ask") or "it is not classed as safe to run twice"
    if failed:
        return {"type": "open_ticket", "title": f"'{task}' {what}",
                "text": f"Not re-run automatically because {why}. Find out why it stopped, and whether the work it "
                        "started was left half done."}
    return {"type": "ask_owner", "title": f"'{task}' {what}. Run it again now?",
            "text": f"Not re-run automatically because {why}. Reply: run it / leave it."}


def paused_on_purpose(task: str, spec: dict, cache: dict) -> bool:
    """The registry says it may be off, and it is off (or its on/off state could not be read). A job marked may_be_off
    that is switched ON is still expected to run, so it is still watched."""
    if not spec.get("may_be_off"):
        return False
    live = str((cache.get("states") or {}).get(task) or "").lower()
    if live:
        return live == "disabled"
    return ((cache.get("tasks") or {}).get(task) or {}).get("enabled") is not True


def check_deadman(root: Path, reg: dict, cache: dict, mem: dict, now: dt.datetime) -> list[dict]:
    out = []
    seen = mem.setdefault("last_seen", {})
    for task, spec in reg["tasks"].items():
        gap = spec.get("max_gap_h")
        if gap is None:
            continue
        if paused_on_purpose(task, spec, cache):             # no run is due: never "missed", never re-run, never a card
            out.append(finding("deadman", task, "pass", f"'{task}' is paused on purpose, so no run is due", "info"))
            continue
        t = evidence_time(root, spec.get("evidence"))
        c = (cache.get("tasks") or {}).get(task) or {}
        if c.get("last_result") == kdp_tasks.NEVER_RAN:      # just set up: old proof on disk says nothing about this task
            nxt = parse_time(c.get("next_run"))
            if nxt and nxt > now:
                out.append(finding("deadman", task, "pass", f"'{task}' has not run yet; its first run is due "
                                   f"{nxt.astimezone(TZ):%a %H:%M}", "info"))
            else:
                out.append(finding("never-ran", task, "fail", f"'{task}' has never run and has no next run planned", "high",
                                   {"type": "open_ticket", "title": f"'{task}' has never run", "text": "Built but never triggered. Check its schedule."}))
            continue
        # Task Scheduler's own record of a clean run counts as proof too. Some tasks write their log only when they
        # act (the dashboard watchdog logged nothing for 7 h while running every 5 minutes: a false alarm, 13 Nov 2026).
        ran = parse_time(c.get("last_run")) if c.get("last_result") in (0, kdp_tasks.RUNNING) and not c.get("error") else None
        if ran and (t is None or ran > t):
            t = ran
        if t is None:
            out.append(finding("deadman", task, "unknown", f"No proof of any run of '{task}' yet", "low"))
            continue
        if seen.get(task) != iso(t):                        # the run ledger: one row each time proof of a run appears
            seen[task] = iso(t)
            mem.setdefault("_new_runs", []).append({"task": task, "ran_at": iso(t), "seen_at": iso(now),
                                                    "last_result": c.get("last_result")})
        age = (now - t).total_seconds() / 3600
        if age <= float(gap):
            out.append(finding("deadman", task, "pass", f"'{task}' ran {age:.1f} h ago", "info"))
            continue
        why = kdp_tasks.RESULT_TEXT.get(c.get("last_result")) if c.get("last_result") not in (0, None) else None
        slept = mem.get("last_gap") and parse_time(mem["last_gap"].get("to")) and (now - parse_time(mem["last_gap"]["to"])).total_seconds() < 3 * 3600
        out.append(finding("deadman", task, "fail",
                           f"No sign that '{task}' has run for {age:.0f} h (it should run at least every {gap} h)"
                           + (f"; Windows says it {why}" if why else "") + ("; the laptop was asleep or off recently" if slept else ""),
                           "high" if spec.get("critical") else "medium", rerun_or_ask(task, spec, "missed its run"), [e.get("file") or f"data/state/{e.get('state')}.json" for e in spec.get("evidence") or []]))
    return out


def later_success(root: Path, spec: dict, failed_at: str | None, now: dt.datetime) -> str | None:
    """A failed scheduled run is resolved when the agent's OWN state shows a later run that succeeded.
    Strict, so a stale or ambiguous state never hides a failure (anything unclear returns None, keeping the finding):
      - the failed run's time must be known;
      - the state's last_run must be strictly after it, and not in the future;
      - the state's last_result must be one this task declares a success (registry "ok_results", default only "OK");
      - the state must not say FAILED anywhere it reports status.
    Returns a plain sentence of evidence, or None. (Real case, 14-15 Nov 2026: the book factory's 19:15 run failed,
    a manual re-run at 00:20Z finished; without this the Supervisor would have opened a ticket for a fixed problem.)"""
    failed = parse_time(failed_at)
    if failed is None:
        return None
    ok = set(spec.get("ok_results") or ["OK"])
    for e in spec.get("evidence") or []:
        if not isinstance(e, dict) or not e.get("state"):
            continue
        d, err = read_json(root / "data" / "state" / f"{e['state']}.json")
        if err or not isinstance(d, dict):
            continue
        ran = parse_time(d.get("last_run"))
        if ran is None or ran <= failed or ran > now + dt.timedelta(minutes=5):
            continue
        if d.get("last_result") not in ok or str(d.get("status", "")).upper() == "FAILED":
            continue
        return (f"a later run at {ran.astimezone(TZ):%a %H:%M} finished ({e['state']}: {d.get('last_result')}"
                + (f", {clean(d.get('reason'), 80)}" if d.get("reason") else "") + ")")
    return None


def check_tasks(root: Path, reg: dict, cache: dict, mem: dict, now: dt.datetime) -> list[dict]:
    """Settings that silently stop a task, and what Windows said about its last run."""
    out = []
    streaks = mem.setdefault("task_failures", {})
    paused = dict(mem.get("paused") or {})
    # AK-114: a task the Chief of Staff paused is "off for a recorded reason" here too, so the Supervisor shows it as
    # paused (who, since when) and never switches it back on behind the pause.
    ceo_mem, _ = read_json(Path(root) / "data" / "ceo" / "memory.json")
    ceo_paused = (ceo_mem.get("paused") or {}) if isinstance(ceo_mem, dict) and isinstance(ceo_mem.get("paused"), dict) else {}
    for t, at in ceo_paused.items():
        paused.setdefault(t, f"{at} (by the Chief of Staff)")
    unread = 0
    signed_in_only = []                                 # tasks that stop when the owner is signed out (or after a restart)
    no_wake = []                                        # AK-192: tasks that never wake a sleeping PC, so their run is lost
    refused = mem.get("settings_refused") or {}
    for task, spec in reg["tasks"].items():
        c = (cache.get("tasks") or {}).get(task)
        if not c or (c.get("error") and c.get("exists") is not False and "no_start_on_battery" not in c and "last_result" not in c):
            unread += 1
            continue
        fix = {"type": "fix_task_settings", "task": task, "text": "adjust its settings in place (never re-register)"}
        if task in refused:                              # Windows wanted an administrator for the in-place change
            fix = {"type": "ask_owner", "title": f"'{task}' needs your OK to change how it starts",
                   "text": "It will not start on battery (or won't catch up after sleep), and Windows refused to change that "
                           "without an administrator. Tell Claude 'fix the task settings'; you'll only need to click Yes."}
        if "logon_type" in c and (str(c.get("logon_type")).upper() != "S4U" or int(c.get("priority") or 7) != WANT_PRIORITY):
            signed_in_only.append(f"{task} ({'signed-in only' if str(c.get('logon_type')).upper() != 'S4U' else 'priority ' + str(c.get('priority'))})")
        if c.get("wake_to_run") is False and c.get("exists") is not False:
            no_wake.append(task)
        if c.get("exists") is False:
            out.append(finding("task-settings", task, "fail", f"'{task}' is not registered in Task Scheduler, so it never runs",
                               "high", {"type": "open_ticket", "title": f"Scheduled task '{task}' is missing",
                                        "text": f"Register it with {spec.get('installer')} from the main folder."}))
            continue
        bad = []
        if c.get("no_start_on_battery"):
            bad.append("it will not start on battery")
        if c.get("stop_on_battery"):
            bad.append("it stops when the laptop goes onto battery")
        if c.get("start_when_available") is False:
            bad.append("a run missed while the laptop sleeps is not caught up")
        cmd = str(c.get("command") or "")
        if cmd and "\\WindowsApps\\" in cmd:
            bad.append("it uses the Microsoft Store Python, which hangs under Task Scheduler")
        elif cmd and os.name == "nt" and not Path(cmd.strip('"')).exists():
            bad.append(f"its program is missing ({cmd})")
        wd = str(c.get("workdir") or "")
        if wd and (".claude\\worktrees" in wd or ".claude/worktrees" in wd):
            bad.append("it runs from a temporary work folder, not the main folder")
        if bad and "no_start_on_battery" in c:
            out.append(finding("task-settings", task, "fail", f"'{task}': " + "; ".join(bad), "high", fix, ["Task Scheduler"]))
        elif "no_start_on_battery" in c:
            out.append(finding("task-settings", task, "pass", f"'{task}' settings are standard", "info"))
        live_state = ((cache.get("states") or {}).get(task) or "")     # AK-114: this run's quick read of every KDP* task
        if live_state.lower() == "disabled":
            c = {**c, "enabled": False}
        elif live_state and c.get("enabled") is False:
            c = {**c, "enabled": True}                                  # switched back on since the slower settings read
        if c.get("enabled") is False:
            if task in paused and not spec.get("may_be_off"):
                out.append(finding("quarantine", task, "fail", f"'{task}' is paused since {paused[task][:16]}{' by the Chief of Staff' if 'Chief of Staff' in paused[task] else ''} after repeated failures; "
                                   "it stays off until someone fixes it and switches it back on", "medium",
                                   {"type": "note", "text": "quarantined"}))
            elif spec.get("may_be_off") or task in (mem.get("left_off") or {}):
                on_purpose = bool(spec.get("may_be_off"))       # recorded in the registry: not a problem to show
                out.append(finding("task-settings", task + ":off", "pass" if on_purpose else "fail", f"'{task}' is switched off on purpose "
                                   f"({spec.get('may_be_off') or (mem.get('left_off') or {}).get(task)})", "info" if on_purpose else "medium",
                                   {"type": "note", "text": "left off on purpose"}))
            else:
                # AK-114: 'KDP Book factory daily' sat switched off for a day (17 Nov) behind a card. Nobody switched
                # it off on purpose (not quarantined, not marked may_be_off), so it is switched back on in place.
                out.append(finding("task-settings", task + ":off", "fail", f"'{task}' is switched off and nobody recorded why, "
                                   "so its runs are not happening; switching it back on", "high",
                                   {"type": "fix_task_settings", "task": task, "enable": True,
                                    "text": "switch it back on in place (never re-register: it stays S4U)"}, ["Task Scheduler"]))
            continue
        res = c.get("last_result")
        if res is None:
            continue
        if res == kdp_tasks.BLOCKED:
            out.append(finding("result-code", task, "fail", f"Windows refused to start '{task}' because of a task condition "
                               "(usually: the laptop was on battery)", "high", fix, ["Task Scheduler"]))
        elif res == kdp_tasks.NEVER_RAN:
            reg_at = parse_time(c.get("registered"))
            due = spec.get("max_gap_h")
            if due is not None and reg_at is not None and (now - reg_at).total_seconds() / 3600 > float(due) + 2:
                out.append(finding("never-ran", task, "fail", f"'{task}' was set up {int((now - reg_at).total_seconds() // 3600)} h ago "
                                   "and has never run", "high", {"type": "open_ticket", "title": f"'{task}' has never run",
                                                                 "text": "Built but never triggered. Check its schedule and settings."}))
        elif res in (0, kdp_tasks.RUNNING):
            streaks[task] = {"n": 0, "last_run": c.get("last_run"), "times": []}
        elif later_success(root, spec, c.get("last_run"), now):
            text = kdp_tasks.RESULT_TEXT.get(res, f"ended with code {res}")
            out.append(finding("result-code", task, "pass", f"'{task}' {text} at its scheduled run, but "
                               + later_success(root, spec, c.get("last_run"), now), "info", None, ["Task Scheduler"]))
        else:
            s = streaks.get(task) or {"n": 0, "last_run": None, "times": []}
            if s.get("last_run") != c.get("last_run"):
                times = [x for x in (s.get("times") or []) if (hours_since(x, now) or 99) <= float(reg["limits"].get("quarantine_window_h", 24))]
                s = {"n": len(times) + 1, "last_run": c.get("last_run"), "times": times + [iso(now)]}
            streaks[task] = s
            text = kdp_tasks.RESULT_TEXT.get(res, f"ended with code {res}")
            limit = int(reg["limits"].get("quarantine_after_failures", 3))
            if s["n"] >= limit and (spec.get("critical") or task.startswith(ceo.NO_PAUSE)):
                act = {"type": "ask_owner", "title": f"'{task}' has failed {s['n']} times in a day and needs a fix session",
                       "text": "The business can't run without it, so it was not paused."}
            elif s["n"] >= limit:
                act = {"type": "pause_agent", "agent": task, "task": task, "text": f"failed {s['n']} times in 24 h"}
            else:
                act = rerun_or_ask(task, spec, text, failed=True)
            out.append(finding("result-code", task, "fail", f"'{task}' {text}; {s['n']} failure(s) in the last day",
                               "high" if s["n"] >= 2 or spec.get("critical") else "medium", act, ["Task Scheduler"]))
    # AK-114: a KDP* task Windows has but the registry doesn't (new, or forgotten) is still watched for being off
    for task, st in sorted((cache.get("states") or {}).items()):
        if task not in reg["tasks"] and str(st).lower() == "disabled":
            out.append(finding("task-settings", task + ":off", "fail", f"'{task}' is switched off, and it is not in the "
                               "Supervisor's registry, so nobody is watching it", "high",
                               {"type": "open_ticket", "title": f"Scheduled task '{task}' is off and unsupervised",
                                "text": "Add it to data/supervisor/registry.json (or remove the task if it was retired), "
                                        "then switch it on if it should run."}, ["Task Scheduler"]))
    if unread:
        out.append(finding("task-read", "all", "unknown", f"{unread} of {len(reg['tasks'])} tasks have not been read from Task Scheduler yet "
                           "(it is read a few at a time)", "low"))
    if signed_in_only or no_wake:                        # ONE card for all of them: the fix script does them all at once
        what = []
        if signed_in_only:
            what.append(f"{len(signed_in_only)} KDP task(s) would not run after a restart until you sign in: "
                        + ", ".join(signed_in_only[:6]) + (" and more" if len(signed_in_only) > 6 else ""))
        if no_wake:      # AK-192 (Destroyer row 88, 9 Dec): none of the 26 KDP tasks could wake the PC; posts expired
            what.append(f"{len(no_wake)} KDP task(s) can't wake the PC from sleep, so their run is skipped while it sleeps: "
                        + ", ".join(no_wake[:6]) + (" and more" if len(no_wake) > 6 else ""))
        out.append(finding("task-logon", "all", "fail", "; ".join(what), "high",
                           {"type": "ask_owner", "title": f"Double-click {S4U_FIX} and click Yes",
                            "text": (f"{len(signed_in_only)} job(s) only run while you are signed in, so a night restart stops them. "
                                     if signed_in_only else "")
                                    + (f"{len(no_wake)} job(s) can't wake the PC, so a sleeping PC posts nothing and posts expire. "
                                       if no_wake else "")
                                    + "The fix makes them run whether you are signed in or not (no password is stored) and lets "
                                    "them wake the PC. It skips jobs already fixed, so it is safe to run again."}, ["Task Scheduler"]))
    elif any("logon_type" in (cache.get("tasks") or {}).get(t, {}) for t in reg["tasks"]):
        out.append(finding("task-logon", "all", "pass", "Every KDP task that was read runs whether you are signed in or not, "
                           "at priority 4, and can wake the PC", "info"))
    return out


def local_modules(root: Path) -> dict[str, Path]:
    idx = {}
    for d in (root / "tools", root / "tools" / "agents"):
        for p in d.glob("*.py") if d.is_dir() else []:
            idx[p.stem] = p
    return idx


def reachable(start: list[Path], idx: dict[str, Path]) -> set[str]:
    """Every local script a task's script can lead to: imports, and .py names mentioned in its text."""
    seen: set[str] = set()
    todo = [p for p in start if p and p.exists()]
    while todo:
        p = todo.pop()
        if p.stem in seen and p.suffix == ".py":
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        names = set(re.findall(r"([A-Za-z_]\w*)\.py\b", text))
        if p.suffix == ".py":
            seen.add(p.stem)
            try:
                for node in ast.walk(ast.parse(text)):
                    if isinstance(node, ast.Import):
                        names.update(a.name.split(".")[-1] for a in node.names)
                    elif isinstance(node, ast.ImportFrom):
                        names.add((node.module or "").split(".")[-1])
                        names.update(a.name for a in node.names)
            except SyntaxError:
                pass
        todo.extend(idx[n] for n in names if n in idx and n not in seen)
    return seen


def check_wiring(root: Path, reg: dict, cache: dict) -> list[dict]:
    """Built is not wired: every agent must be reachable from a scheduled task, or have a written reason."""
    idx = local_modules(root)
    starts, unknown = [], 0
    for task in reg["tasks"]:
        c = (cache.get("tasks") or {}).get(task) or {}
        args = str(c.get("arguments") or "")
        found = re.findall(r'([A-Za-z]:[^"*?<>|]+?\.(?:py|ps1|cmd|bat))', args) or re.findall(r'([\w\\/.-]+\.(?:py|ps1|cmd|bat))', args)
        if not found:
            unknown += 1 if reg["tasks"][task].get("max_gap_h") is not None else 0
        for f in found:
            q = Path(f)
            starts.append(q if q.is_absolute() else root / q)
    reach = reachable(starts, idx)
    out, orphans = [], []
    on_demand = reg.get("on_demand") or {}
    agents = sorted(p.stem for p in (root / "data" / "state").glob("*.json"))
    for aid in agents:
        if aid in on_demand:
            continue
        cands = [aid, re.sub(r"^g\d_", "", aid)]
        if not any(c in idx for c in cands):
            out.append(finding("wiring", aid, "unknown", f"{aid} has a status file but no script by that name; add it to the registry "
                               "with what runs it", "low"))
        elif not any(c in reach for c in cands):
            orphans.append(aid)
    if unknown and orphans:
        out.append(finding("wiring", "all", "unknown", f"{unknown} task(s) not read yet, so {len(orphans)} agent(s) can't be traced to a "
                           "trigger yet", "low"))
    else:
        for aid in orphans:
            out.append(finding("wiring", aid, "fail", f"Nothing triggers {aid}: no scheduled task leads to its script, and the registry "
                               "gives no reason for it to be run by hand", "high",
                               {"type": "open_ticket", "title": f"Nothing triggers {aid} (built but not wired)",
                                "text": "Either schedule it, call it from an agent that is scheduled, or record in "
                                        "data/supervisor/registry.json why it is run by hand."}, [f"data/state/{aid}.json"]))
        if not orphans and not unknown:
            out.append(finding("wiring", "all", "pass", f"All {len(agents)} agents trace back to a scheduled task or a written reason", "info"))
    return out


def check_pulse(mem: dict, now: dt.datetime) -> list[dict]:
    """A gap in our own 10-minute pulse means the laptop was asleep or off (or we were not running)."""
    last = parse_time(mem.get("pulse"))
    mem["pulse"] = iso(now)
    if last is None:
        return []
    gap_h = (now - last).total_seconds() / 3600
    if gap_h < 0.6:
        return []
    mem["last_gap"] = {"from": iso(last), "to": iso(now), "hours": round(gap_h, 1)}
    return [finding("pulse", iso(last), "fail", f"Nothing ran for {gap_h:.1f} h (from {last.astimezone(TZ):%a %H:%M} to "
                    f"{now.astimezone(TZ):%a %H:%M}): the laptop was asleep or off", "medium" if gap_h < 12 else "high",
                    {"type": "note", "text": "sleep gap"})]


def check_usage_limit(root: Path, reg: dict, now: dt.datetime) -> list[dict]:
    """The Claude plan's usage limit is a known class, not a fault: AI steps are skipped, code checks carry on.
    A card goes to the owner only when AI work has been blocked by it on 3 nights running with nothing getting through."""
    nights = int(reg["limits"].get("usage_limit_nights", 3))
    by_day: dict[str, list[int]] = {}
    for r in read_jsonl(root / "data" / "ai_usage.jsonl")[-600:]:
        t = parse_time(r.get("at"))
        if t is None or (now - t).total_seconds() > (nights + 1) * 86400:
            continue
        d = by_day.setdefault(f"{t.astimezone(TZ):%Y-%m-%d}", [0, 0])            # [limit hits, jobs that got through]
        d[0] += int(r.get("status") in ceo.PLAN_HELD or (r.get("status") != "ok" and ceo.is_usage_limit(r.get("why"))))
        d[1] += int(r.get("status") == "ok")
    days = [f"{(now.astimezone(TZ) - dt.timedelta(days=i)):%Y-%m-%d}" for i in range(nights)]
    blocked = [d for d in days if by_day.get(d, [0, 0])[0] > 0 and by_day.get(d, [0, 0])[1] == 0]
    today = by_day.get(days[0], [0, 0])
    if len(blocked) >= nights:
        return [finding("ai-usage-limit", "plan", "fail", f"AI steps have been skipped {nights} days running because the Claude plan's "
                        "usage limit was reached; no AI review or AI-written post got through. All code checks still run", "medium",
                        {"type": "ask_owner", "title": f"The AI steps have hit your Claude plan's usage limit {nights} days in a row",
                         "text": "The business keeps running on its code checks, but nothing is being reviewed or written by AI. "
                                 "Reply: leave it / fewer AI jobs / I'll use Claude less at night."})]
    paused = ceo.recent_usage_limit(root, now)                    # the runtime's breaker (data/ai_usage_limit.json)
    if paused:
        return [finding("ai-usage-limit", "plan", "pass", f"AI steps are paused: {paused}. Code checks are unaffected", "info")]
    if today[0]:
        return [finding("ai-usage-limit", "plan", "pass", f"Today {today[0]} AI job(s) were skipped at the Claude plan's usage limit"
                        + (f"; {today[1]} got through" if today[1] else "") + ". Code checks are unaffected", "info")]
    return []


def check_model_ceiling(root: Path) -> list[dict]:
    """the owner's rule (14 Nov 2026): the highest model for any work is Opus 5.5; never Fable."""
    try:
        import ai_runtime
        cfg, _ = ai_runtime.config(str(root))
    except Exception as ex:
        return [finding("model-ceiling", "ai_config", "unknown", f"The AI settings could not be read ({type(ex).__name__})", "medium")]
    named = {"every agent": cfg.get("model")} | {k: v for k, v in (cfg.get("models") or {}).items()}
    bad = [(who, m, pol.model_allowed(m)[1]) for who, m in named.items() if not pol.model_allowed(m)[0]]
    if not bad:
        return [finding("model-ceiling", "ai_config", "pass", "Every AI agent is set to a model at or below Opus 5.5", "info")]
    return [finding("model-ceiling", "ai_config", "fail", "data/ai_config.json breaks the owner's model rule: "
                    + "; ".join(f"{who}: {why}" for who, m, why in bad[:4]), "critical",
                    {"type": "open_ticket", "title": "AI settings name a model above the owner's ceiling (Opus 5.5)",
                     "text": "Set these back to sonnet in data/ai_config.json: " + ", ".join(f"{who} = {m}" for who, m, _ in bad)
                             + ". The Supervisor's analyst and the Chief of Staff's review refuse to start until then."})]


def check_house(root: Path, reg: dict, now: dt.datetime) -> list[dict]:
    out = []
    lock = root / "data" / "ai_runtime.lock"
    try:
        age = (now.timestamp() - lock.stat().st_mtime) / 60
        if age > float(reg["limits"].get("stale_lock_min", 30)):
            out.append(finding("stale-lock", "ai_runtime", "fail", f"The AI one-at-a-time lock is {int(age)} min old; no job runs that long, "
                               "so it is blocking every AI job", "high", {"type": "clear_stale_lock", "text": "data/ai_runtime.lock"}))
    except OSError:
        pass
    aud, _ = read_json(root / "data" / "state" / "g0_truth_auditor.json")
    age = hours_since((aud or {}).get("last_run"), now) if isinstance(aud, dict) else None
    if age is None or age > 0.75:
        out.append(finding("mutual-watch", "g0_truth_auditor", "fail", "The Truth Auditor has not reported for "
                           + ("ever" if age is None else f"{age:.1f} h") + "; the dashboard's trust score is not being checked",
                           "high", {"type": "rerun_task", "task": "KDP Truth Auditor"}))
    return out


def check_unreadable(root: Path, *, dry: bool, reset=None, max_resets: int = 40) -> list[dict]:
    """AK-130: every file under out/, site/ and assets/audio/ must open. One that doesn't (a protected ACL from
    Python 3.13's mkdtemp) is reset to inherit its folder's ACL with `icacls /reset` - this task runs S4U as the
    same token that made the files, so OWNER RIGHTS allows it without admin. What still won't open is reported."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import safe_tmp as ST
    reset = reset or ST.reset_acl
    bad = ST.unreadable(str(root))
    fixed, still = [], []
    for i, rel in enumerate(bad):
        if dry or i >= max_resets:
            still.append(rel)
            continue
        ok, msg = reset(str(root / rel))
        (fixed if ok else still).append(rel if ok else f"{rel} ({msg})")
    out = []
    if fixed:
        out.append(finding("unreadable-files", "repaired", "pass", f"Reset the permissions on {len(fixed)} unreadable file(s) "
                           "so they open again: " + ", ".join(os.path.basename(f) for f in fixed[:8]), "low", evidence=fixed[:50]))
    if still:
        out.append(finding("unreadable-files", "out-site", "fail", f"{len(still)} file(s) under out/, site/ or assets/audio "
                           "cannot be opened, so they can't be posted or deployed (needs a re-cut if a reset can't fix it): "
                           + ", ".join(os.path.basename(s) for s in still[:6]), "high", evidence=still[:50]))
    return out


# ------------------------------------------------------------------ slice 3: declarative checks


def _dotted(d, path: str):
    for part in [p for p in str(path).split(".") if p]:
        d = d.get(part) if isinstance(d, dict) else None
    return d


def _recent(rows: list[dict], field: str, hours: float, now: dt.datetime) -> list[dict]:
    return [r for r in rows if (hours_since(r.get(field), now) is not None and hours_since(r.get(field), now) <= hours)]


def _amazon_redirect(impl=None) -> tuple[bool, str]:
    """INC-08: the KDP 'your book is live' email hides its Amazon link inside a redirect."""
    if impl is None:
        import g8_email_agent
        impl = g8_email_agent.unwrap_amazon_redirect
    import base64
    asin = "B0TESTAS1N"                                    # same shape as the real mail of 12 Nov 2026, made-up book
    target = base64.urlsafe_b64encode(f"https://www.amazon.com/dp/{asin}".encode()).decode().rstrip("=")
    wrapped = f"https://sellercentral.amazon.com/nms/redirect/00000000-0000-0000-0000-000000000000?u={target}"
    got = str(impl(wrapped))
    return (asin in got and "/nms/redirect/" not in got), f"read the link as {got[:80]}"


REPLAYS = {"amazon_redirect": _amazon_redirect}


def run_one(root: Path, c: dict, now: dt.datetime, impl=None) -> tuple[str, str]:
    """(status, what) for one declarative check. Unknown kinds and unreadable inputs are 'unknown'."""
    kind, p = c.get("kind"), c.get("params") or {}
    if kind == "fresh":
        t = evidence_time(root, [p])
        if t is None:
            return "unknown", f"{p.get('file') or p.get('state')} is not there"
        age = (now - t).total_seconds() / 3600
        return ("pass" if age <= float(p["max_age_h"]) else "fail"), f"last changed {age:.1f} h ago (limit {p['max_age_h']} h)"
    if kind in ("skip_rate_below", "volume_at_least"):
        path = root / p["file"]
        if not path.exists():
            return "unknown", f"{p['file']} is not there"
        rows = _recent(read_jsonl(path), p.get("time_field", "at"), float(p.get("window_h", 24)), now)
        if kind == "volume_at_least":
            n = sum(1 for r in rows if all(r.get(k) == v for k, v in (p.get("match") or {}).items()))
            return ("pass" if n >= int(p["min"]) else "fail"), f"{n} matching row(s) in {p.get('window_h', 24)} h (need {p['min']})"
        worst, groups = None, {}
        rows = [r for r in rows if r.get("status") not in ceo.PLAN_HELD and not ceo.is_usage_limit(r.get("why"))]   # has its own check
        for r in rows:
            g = groups.setdefault(str(r.get(p.get("group", "agent_id"))), [0, 0])
            g[1] += 1
            g[0] += int(r.get(p.get("field", "status")) in p["bad"])
        for name, (bad, total) in groups.items():
            if total >= int(p.get("min_runs", 5)):
                pct = 100 * bad / total
                if worst is None or pct > worst[0]:
                    worst = (pct, name, bad, total)
        recent = float(p.get("recent_h", 0))
        if worst is not None and recent and not any(r.get(p.get("field", "status")) in p["bad"] and (hours_since(r.get(p.get("time_field", "at")), now) or 99) <= recent
                                                    and str(r.get(p.get("group", "agent_id"))) == worst[1] for r in rows):
            return "pass", f"{worst[1]} skipped {worst[2]} of {worst[3]} runs earlier, none in the last {recent:.0f} h"
        if worst is None:
            return "pass", "too few runs to judge"
        ok = worst[0] <= float(p["max_pct"])
        return ("pass" if ok else "fail"), f"{worst[1]} skipped {worst[2]} of {worst[3]} runs ({worst[0]:.0f}%; limit {p['max_pct']}%)"
    if kind == "config_within_observed":
        cfg, err = read_json(root / p["config"])
        value = _dotted(cfg, p["key"]) if isinstance(cfg, dict) else None
        value = p.get("default") if value is None else value
        obs = sorted(float(r[p["field"]]) for r in _recent(read_jsonl(root / p["observed"]), p.get("time_field", "at"),
                                                           float(p.get("window_h", 72)), now)
                     if isinstance(r.get(p["field"]), (int, float)))
        if value is None or len(obs) < int(p.get("min_samples", 8)):
            return "unknown", "not enough measurements yet"
        q = obs[min(len(obs) - 1, int(len(obs) * float(p.get("percentile", 75)) / 100))]
        return ("pass" if float(value) <= q else "fail"), (f"{p['key']} is {value}, but the machine only reached {q:.0f} or more in "
                                                           f"{100 - int(p.get('percentile', 75))}% of {len(obs)} measurements")
    if kind == "equal_between":
        vals = []
        for side in (p["a"], p["b"]):
            if side.get("json"):
                d, err = read_json(root / side["json"])
                vals.append(_dotted(d, side.get("path", "")) if not err else None)
            else:
                path = root / side["jsonl"]
                vals.append(sum(1 for r in read_jsonl(path) if all(r.get(k) == v for k, v in (side.get("match") or {}).items()))
                            if path.exists() else None)
        if None in vals:
            return "unknown", "one side could not be read"
        return ("pass" if vals[0] == vals[1] else "fail"), f"{p['a'].get('label', 'a')} says {vals[0]}, {p['b'].get('label', 'b')} says {vals[1]}"
    if kind == "absent":
        rx = pol.SECRET if p.get("pattern") == "SECRET" else re.compile(p["pattern"])
        hits = []
        for f in sorted(root.glob(p["glob"]))[:40]:
            try:
                if f.stat().st_size <= 2_000_000 and rx.search(f.read_text(encoding="utf-8", errors="replace")):
                    hits.append(f.name)
            except OSError:
                continue
        return ("pass" if not hits else "fail"), ("nothing found" if not hits else f"found in {', '.join(hits[:4])}")
    if kind == "replay_yields":
        fn = REPLAYS.get(p.get("replay"))
        if fn is None:
            return "unknown", f"no replay named {p.get('replay')}"
        try:
            ok, what = fn(impl)
        except Exception as ex:
            return "fail", f"the replay crashed ({type(ex).__name__})"
        return ("pass" if ok else "fail"), what
    return "unknown", f"check kind '{kind}' is not known"


def run_declarative(root: Path, now: dt.datetime, when: str) -> list[dict]:
    d, err = read_json(sup(root) / "checks.json")
    out = []
    for c in (d or {}).get("checks", []) if isinstance(d, dict) else []:
        if not isinstance(c, dict) or c.get("when", "run") not in (when, "both"):
            continue
        try:
            status, what = run_one(root, c, now)
        except Exception as ex:                                  # a broken check definition must not stop the rest
            status, what = "unknown", f"the check itself is broken ({type(ex).__name__})"
        mode = c.get("mode", "shadow")
        act = None
        if status == "fail" and mode == "live":
            act = {"type": "open_ticket", "title": c.get("title", c.get("id")), "text": f"{what}. Check: {c.get('id')} ({c.get('incident', 'no incident')})."}
        out.append(finding(str(c.get("id")), "check", status, f"{c.get('title', c.get('id'))}: {what}", c.get("severity", "medium"), act,
                           mode=mode))
    if err and err != "missing":
        out.append(finding("checks-file", "checks.json", "unknown", f"data/supervisor/checks.json is {err}", "high"))
    return out


# ------------------------------------------------------------------ slice 2: preflight


def third_party_imports(root: Path) -> dict[str, dict]:
    """{library: {"files": [...], "top": bool}} for everything the tools import that is neither Python's own
    nor one of our files. "top" = imported at the top of a file, so a missing one crashes the script."""
    idx = local_modules(root)
    ours = set(idx)                                            # our own files anywhere in the repo are not libraries
    for sub in ("examples", "tools", "data", "tests"):
        ours.update(p.stem for p in (root / sub).rglob("*.py")) if (root / sub).is_dir() else None
    std = set(getattr(sys, "stdlib_module_names", ()))
    found: dict[str, dict] = {}
    for p in idx.values():
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            continue
        top = {id(n) for n in tree.body}
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                mods = [(node.module or "").split(".")[0]]
            for m in mods:
                if m and m not in std and m not in ours and not m.startswith("_"):
                    e = found.setdefault(m, {"files": [], "top": False})
                    if p.name not in e["files"]:
                        e["files"].append(p.name)
                    e["top"] = e["top"] or id(node) in top
    return found


PROBE = ("import importlib, json, sys\nout = {}\n"
         "for m in json.loads(sys.argv[1]):\n"
         "    try:\n        importlib.import_module(m); out[m] = None\n"
         "    except Exception as ex:\n        out[m] = type(ex).__name__ + ': ' + str(ex)[:100]\n"
         "try:\n    from zoneinfo import ZoneInfo; ZoneInfo('America/Toronto'); out['__tz__'] = None\n"
         "except Exception as ex:\n    out['__tz__'] = type(ex).__name__ + ': ' + str(ex)[:100]\n"
         "print(json.dumps({'version': sys.version.split()[0], 'exe': sys.executable, 'imports': out}))\n")


def clean_env() -> dict:
    """The environment a scheduled task gets: no PYTHON* overrides. On 13 Nov 2026 a shell that exported
    PYTHONUSERBASE made this check report libraries as present that the scheduled Python could not load."""
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON") and k.upper() != "VIRTUAL_ENV"}


def scheduled_python(cache: dict) -> str | None:
    """The interpreter the tasks really use (not the one running this script)."""
    counts: dict[str, int] = {}
    for t in (cache.get("tasks") or {}).values():
        cmd = str(t.get("command") or "").strip('"')
        if "python" in cmd.lower():
            counts[cmd] = counts.get(cmd, 0) + 1
    return max(counts, key=counts.get) if counts else None


def check_imports(python: str, libs: dict[str, dict], run=subprocess.run) -> list[dict]:
    out = []
    try:
        r = run([python, "-c", PROBE, json.dumps(sorted(libs))], capture_output=True, text=True, timeout=240, env=clean_env(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        rep = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception as ex:
        return [finding("preflight-imports", "python", "unknown", f"Could not run the scheduled Python ({python}): {type(ex).__name__}", "high")]
    missing = {m: e for m, e in rep["imports"].items() if e and m != "__tz__"}
    for m, e in missing.items():
        info = libs.get(m, {})
        out.append(finding("preflight-imports", m, "fail", f"The scheduled Python ({rep['version']}) cannot load '{m}' ({e}); used by "
                           + ", ".join(info.get("files", [])[:4]) + ("" if info.get("top") else " (optional there: that part runs degraded)"),
                           "high" if info.get("top") else "medium",
                           {"type": "open_ticket", "title": f"Scheduled Python is missing the library '{m}'",
                            "text": f"Install it for {rep['exe']} and add it to requirements.txt. Used by: {', '.join(info.get('files', []))}."}))
    if rep["imports"].get("__tz__"):
        out.append(finding("preflight-imports", "tzdata", "fail", "The scheduled Python has no time-zone data (tzdata), so Toronto times fail",
                           "high", {"type": "open_ticket", "title": "Scheduled Python is missing tzdata", "text": f"pip install tzdata for {rep['exe']}."}))
    if not missing and not rep["imports"].get("__tz__"):
        out.append(finding("preflight-imports", "all", "pass", f"The scheduled Python ({rep['version']}) loads all {len(libs)} libraries the agents use", "info"))
    return out


def check_pip(python: str, run=subprocess.run) -> list[dict]:
    try:
        r = run([python, "-m", "pip", "check"], capture_output=True, text=True, timeout=180, env=clean_env(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as ex:
        return [finding("preflight-pip", "pip", "unknown", f"pip check could not run ({type(ex).__name__})", "low")]
    if r.returncode == 0:
        return [finding("preflight-pip", "pip", "pass", "Installed libraries agree with each other", "info")]
    return [finding("preflight-pip", "pip", "fail", "Installed libraries clash: " + clean(r.stdout or r.stderr, 220), "medium",
                    {"type": "open_ticket", "title": "pip check reports clashing or missing libraries", "text": clean(r.stdout or r.stderr, 800)})]


def cmd_preflight(root: Path, *, dry: bool, now: dt.datetime | None = None, python: str | None = None, read=None,
                  run=subprocess.run, identity: bool = True) -> dict:
    now = now or ceo.now_utc()
    reg, rerr = load_registry(root)
    names = list(reg["tasks"])
    cache = kdp_tasks.refresh(root, names, budget=len(names), now=now, seconds=900, timeout=30,
                              **({"run": read} if read else {}))                 # a full read, once a day
    if not dry:
        kdp_tasks.save_cache(root, cache)                                        # saved at once: later steps are slow
    mem, _ = read_json(sup(root) / "memory.json")
    mem = mem if isinstance(mem, dict) else {}
    findings = check_tasks(root, reg, cache, dict(mem), now) + check_wiring(root, reg, cache)
    python = python or scheduled_python(cache)
    if python:
        findings += check_imports(python, third_party_imports(root), run) + check_pip(python, run)
    else:
        findings.append(finding("preflight-imports", "python", "unknown", "No task's Python could be read, so its libraries were not checked", "high"))
    findings += run_declarative(root, now, "preflight")
    if identity:
        try:
            import g0_supervisor_posts as posts_mod
            findings += posts_mod.check_identity(root)
        except Exception as ex:
            findings.append(finding("identity", "checks", "unknown", f"The account checks crashed ({type(ex).__name__})", "high"))
    proofs = cmd_replay(root, dry=dry, now=now)
    for inc, r in proofs["incidents"].items():
        if r["status"] == "broken":
            findings.append(finding("replay", inc, "fail", f"The replay of {inc} no longer catches it: {r['why']}", "high",
                                    {"type": "open_ticket", "title": f"Incident {inc} is no longer caught by its check", "text": r["why"]}))
    report = {"at": iso(now), "python": python, "registry_error": rerr,
              "counts": {s: sum(1 for f in findings if f["status"] == s) for s in ("pass", "fail", "unknown")},
              "findings": [f for f in findings if f["status"] != "pass"], "replays": proofs["incidents"]}
    if not dry:
        write_atomic(sup(root) / "preflight.json", report)
    report["all_findings"] = findings
    return report


# ------------------------------------------------------------------ incidents and their proof


def cmd_replay(root: Path, *, dry: bool, now: dt.datetime | None = None) -> dict:
    """Re-create each incident; its check must fire there and stay quiet on the healthy copy."""
    import g0_supervisor_replays as rp
    now = now or ceo.now_utc()
    res, proofs = {}, {}
    for inc, fn in rp.REPLAYS.items():
        try:
            r = fn()
        except Exception as ex:
            r = {"caught": [], "expected": [], "false_alarms": [f"replay crashed: {type(ex).__name__}: {ex}"[:160]]}
        missed = [c for c in r["expected"] if c not in r["caught"]]
        ok = not missed and not r["false_alarms"]
        res[inc] = {"status": "proven" if ok else "broken", "expected": r["expected"], "caught": r["caught"],
                    "why": ("" if ok else (f"did not fire: {', '.join(missed)}" if missed else "") +
                            (f" false alarm on the healthy copy: {', '.join(r['false_alarms'])}" if r["false_alarms"] else "")).strip()}
        if ok:
            for c in r["expected"]:
                proofs[c] = {"incident": inc, "proven_at": iso(now)}
    out = {"at": iso(now), "incidents": res, "checks": proofs}
    if not dry:
        write_atomic(sup(root) / "proofs.json", out)
    return out


def incident_status(root: Path) -> list[dict]:
    proofs, _ = read_json(sup(root) / "proofs.json")
    proven = set(((proofs or {}).get("checks") or {})) if isinstance(proofs, dict) else set()
    checks, _ = read_json(sup(root) / "checks.json")
    shadow = {c.get("id") for c in (checks or {}).get("checks", []) if isinstance(c, dict) and c.get("mode") != "live"} if isinstance(checks, dict) else set()
    shadow |= set((load_registry(root)[0].get("limits") or {}).get("shadow_checks") or [])
    out = []
    for inc in read_jsonl(sup(root) / "incidents.jsonl"):
        detect = inc.get("detect") or []
        if not detect:
            status, why = "open", "no automatic check yet: " + str(inc.get("planned") or "to be designed")
        elif any(c not in proven for c in detect):
            status, why = "open", "check not yet proven on a replay: " + ", ".join(c for c in detect if c not in proven)
        elif any(c in shadow for c in detect):
            status, why = "open", "check proven but still running silently: " + ", ".join(c for c in detect if c in shadow)
        elif inc.get("planned"):
            status, why = "partly closed", "detection proven; still to do: " + str(inc["planned"])
        else:
            status, why = "closed", "every check is live and proven on the replay"
        out.append({**inc, "status": status, "why": why})
    return out


# ------------------------------------------------------------------ acting


def executor(root: Path, action: dict, mem: dict, *, dry: bool, offline: bool, source: str, jira=ceo.jira_create,
             sched=ceo.schtasks, reg: dict | None = None, shell=subprocess.run) -> tuple[str, str]:
    kind = action.get("type")
    if dry:
        return "dry", "dry run: nothing done"
    if kind == "clear_stale_lock":
        try:
            (root / "data" / "ai_runtime.lock").unlink()
            return "executed", "stale AI lock removed"
        except OSError as ex:
            return "queued", f"could not remove it ({type(ex).__name__})"
    if kind == "fix_task_settings":
        # Changed IN PLACE. Never re-register and never re-run an installer: an installer run without admin re-creates
        # the task as "only when signed in" and silently undoes the S4U fix (14 Nov 2026).
        task = str(action.get("task") or "")
        if not kdp_tasks.ok_name(task):
            return "logged", "refused: not a KDP task"
        if ".claude" in str(root):
            return "logged", "not done from a work folder"
        fixed = mem.setdefault("fixed", {})
        day = f"{ceo.now_utc().astimezone(TZ):%Y-%m-%d}"
        if fixed.get(task) == day:
            return "logged", "already changed today and still wrong: needs a person"
        name = task.replace("'", "''")
        if action.get("enable"):
            return _enable_task(root, task, name, mem, fixed, day, shell)
        script = (f"$ErrorActionPreference='Stop'; $t = Get-ScheduledTask -TaskName '{name}'; "
                  "if ($t.TaskName -notlike 'KDP*') { exit 5 }; "
                  "$t.Settings.DisallowStartIfOnBatteries = $false; $t.Settings.StopIfGoingOnBatteries = $false; "
                  "$t.Settings.StartWhenAvailable = $true; Set-ScheduledTask -InputObject $t | Out-Null")
        try:
            r = shell(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=120,
                      cwd=str(root), env={k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"},
                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as ex:
            return "queued", f"Task Scheduler could not be asked ({type(ex).__name__})"
        fixed[task] = day
        if r.returncode == 0:
            mem.get("settings_refused", {}).pop(task, None)
            return "executed", "battery and catch-up settings changed in place (sign-in type left as it is)"
        err = f"{r.stderr or ''} {r.stdout or ''}"
        if re.search(r"(?i)access is denied|0x80070005|administrator|elevat", err):
            mem.setdefault("settings_refused", {})[task] = day          # next run turns this into a card for the owner
            return "queued", "Windows wants an administrator for this change; the owner will be asked"
        return "queued", f"the change failed: {clean(err, 100)}"
    if kind in ("shadow_check", "promote_check"):
        p = sup(root) / "checks.json"
        d, err = read_json(p)
        if err or not isinstance(d, dict) or not isinstance(d.get("checks"), list):
            return "queued", f"checks.json is {err or 'damaged'}; nothing changed"
        if kind == "shadow_check":
            c = action.get("check_def") or {}
            if any(isinstance(x, dict) and x.get("id") == c.get("id") for x in d["checks"]):
                return "logged", "already there"
            d["checks"].append({**c, "mode": "shadow"})
            write_atomic(p, d)
            return "executed", f"check {c.get('id')} added; it runs silently until it is proven on a replay"
        for x in d["checks"]:
            if isinstance(x, dict) and x.get("id") == action.get("check"):
                x["mode"], x["promoted"] = "live", iso(ceo.now_utc())
                write_atomic(p, d)
                return "executed", f"check {x['id']} is live"
        return "logged", "no such check"
    return ceo.execute(root, action, mem, dry=dry, offline=offline, source=source, jira=jira, sched=sched)


def _enable_task(root: Path, task: str, name: str, mem: dict, fixed: dict, day: str, shell, read=None) -> tuple[str, str]:
    """AK-114: switch a KDP* task back on IN PLACE (Enable-ScheduledTask changes only that flag; the task keeps its
    S4U sign-in and priority), then read it back to prove it is on and still S4U."""
    script = (f"$ErrorActionPreference='Stop'; $t = Get-ScheduledTask -TaskName '{name}'; "
              "if ($t.TaskName -notlike 'KDP*') { exit 5 }; Enable-ScheduledTask -InputObject $t | Out-Null")
    try:
        r = shell(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=120,
                  cwd=str(root), env={k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"},
                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as ex:
        return "queued", f"Task Scheduler could not be asked ({type(ex).__name__})"
    fixed[task] = day
    if r.returncode != 0:
        err = f"{r.stderr or ''} {r.stdout or ''}"
        if re.search(r"(?i)access is denied|0x80070005|administrator|elevat", err):
            mem.setdefault("settings_refused", {})[task] = day
            return "queued", "Windows wants an administrator to switch it on; the owner will be asked"
        return "queued", f"switching it on failed: {clean(err, 100)}"
    t = kdp_tasks.read_one(task, result=False, **({"run": read} if read else {}))
    if t.get("error") or t.get("enabled") is not True:
        return "queued", f"asked Windows to switch it on, but it does not read back as on ({clean(t.get('error') or 'still off', 80)})"
    if str(t.get("logon_type")).upper() != "S4U":
        return "executed", "switched back on, but it now runs only while signed in: the S4U fix script is needed"
    return "executed", "switched back on in place; still runs whether signed in or not"


def promotions(root: Path, proven: dict, now: dt.datetime) -> list[tuple[dict, dict]]:
    """An analyst-proposed check goes live once it is proven on a replay and has run silently for 3 days."""
    d, _ = read_json(sup(root) / "checks.json")
    out = []
    for c in (d or {}).get("checks", []) if isinstance(d, dict) else []:
        if not isinstance(c, dict) or c.get("proposed_by") != "analyst" or c.get("mode") == "live":
            continue
        if c.get("id") in proven and (hours_since(str(c.get("since")) + "T00:00:00Z", now) or 0) >= 72:
            f = finding("promote", str(c.get("id")), "fail", f"Check '{c.get('title')}' is proven on its replay and ran silently for 3 days",
                        "info", {"type": "promote_check", "check": c.get("id")})
            out.append((f, f["action"]))
    return out


AUTH_FAIL = ("failed to authenticate", "oauth session expired", "not logged in", "please run /login", "invalid api key")


def ai_login_lost(root: Path, tail: int = 40) -> dict | None:
    """7 Dec: the claude login the agents use expired on 29 Nov and every AI job failed for 8 days with no card.
    -> {"since", "count"} when the latest AI calls fail on the login, else None (cleared by one good call)."""
    p = root / "data" / "ai_usage.jsonl"
    try:
        with open(p, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 400_000))
            lines = fh.read().decode("utf-8", "replace").splitlines()[-tail:]
    except OSError:
        return None
    rows = []
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("called", True) is not False:
            rows.append(r)
    bad = []
    for r in reversed(rows):                              # newest first: stop at the first call that worked
        text = json.dumps(r).lower()
        if any(k in text for k in AUTH_FAIL):
            bad.append(r)
        elif r.get("status") == "ok":
            break
    if not bad or bad[0] is not rows[-1]:          # the newest call must be the one failing on the login
        return None
    return {"since": str(bad[-1].get("at") or ""), "count": len(bad)}


def ai_login_card(root: Path) -> dict | None:
    lost = ai_login_lost(root)
    if not lost:
        return None
    return {"id": f"{AGENT_ID}-ai-login", "kind": "account",
            "what": "Sign in to Claude again: every AI job is failing because its login expired",
            "where": "Open a terminal on this laptop, type: claude   then type: /login   and sign in with your Claude account",
            "steps": ["Open PowerShell or Windows Terminal on this laptop.",
                      "Type claude and press Enter.",
                      "Type /login, press Enter, and sign in in the browser window that opens (your usual Claude account).",
                      "Type /exit. Nothing else: the agents pick the new login up on their next run, and this card goes away."],
            "why": (f"The post writer, the AI editor, the concept writer and the idea writer all stopped working "
                    f"({lost['count']} AI calls in a row failed on the login, at least since {lost['since'][:16].replace('T', ' ')} UTC). "
                    "Posts wait for the AI editor and expire. Only you can sign in; no agent may handle a login."),
            "when": "now", "effort": "2 min", "blocks": [AGENT_ID], "ticket": TICKET, "check": {"manual": True}}


START_FAIL_N = 5          # AK-185: this many AI jobs in a row that could not even start the claude program


def _usage_tail(root: Path, tail: int = 200) -> list[dict]:
    try:
        with open(root / "data" / "ai_usage.jsonl", "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 600_000))
            lines = fh.read().decode("utf-8", "replace").splitlines()[-tail:]
    except OSError:
        return []
    rows = []
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if isinstance(r, dict):
            rows.append(r)
    return rows


def ai_start_failing(root: Path, n: int = START_FAIL_N) -> dict | None:
    """AK-185: 8 Dec 14:20-00:32 UTC, a half-finished Claude update left a placeholder claude.exe and 90 AI
    jobs in a row "failed to start" with no card; 3 posts expired. -> {"since", "count", "stderr", "exe"} when
    the latest n or more jobs that reached the program all failed to start it, else None. One job that
    started (called) clears it. Rows that never tried (capped, deferred, low memory) say nothing either way."""
    bad = []
    for r in reversed(_usage_tail(root)):
        if r.get("start_failed") or r.get("why") == "claude CLI failed to start":
            bad.append(r)
        elif r.get("called") is True:
            break
    if len(bad) < n:
        return None
    newest = bad[0]
    return {"since": str(bad[-1].get("at") or ""), "count": len(bad),
            "stderr": str(newest.get("stderr") or "")[:200], "exe": str(newest.get("exe") or "")}


def ai_start_card(root: Path) -> dict | None:
    f = ai_start_failing(root)
    if not f:
        return None
    said = f"Windows said: \"{f['stderr']}\". " if f["stderr"] else ""
    return {"id": f"{AGENT_ID}-ai-start", "kind": "account",
            "what": "Reinstall Claude Code: the AI agents can't start the claude program (a Claude update probably stopped halfway)",
            "where": "PowerShell on this laptop",
            "steps": ["Open PowerShell on this laptop.",
                      "Type:  npm install -g @anthropic-ai/claude-code   and press Enter. Wait until it finishes.",
                      "Type:  claude --version   and press Enter. It should print a version number.",
                      "Nothing else: the next AI job uses it, and this card goes away by itself."],
            "why": (f"{f['count']} AI jobs in a row could not start the claude program, at least since "
                    f"{f['since'][:16].replace('T', ' ')} UTC. {said}The agents already tried the other installed copy. "
                    "Posts wait for the AI editor and the writer, and can expire. Free, about 5 minutes."),
            "when": "now", "effort": "5 min", "blocks": [AGENT_ID], "ticket": "AK-185", "check": {"manual": True}}


def build_needs(root: Path, asks: list[dict], mem: dict, reg: dict, now: dt.datetime, still_asking=None) -> list:
    prev, _ = read_json(root / "data" / "needs" / f"{AGENT_ID}.json")
    wanted = {f"{AGENT_ID}-{a['finding']['id']}" for a in asks} | set(still_asking or [])
    items = [i for i in prev if isinstance(i, dict) and i.get("id") in wanted] if isinstance(prev, list) else []
    have = {i.get("id") for i in items}
    day = f"{now.astimezone(TZ):%Y-%m-%d}"
    budget = mem.setdefault("cards", {})
    for a in asks:
        f, act = a["finding"], a["action"]
        cid = f"{AGENT_ID}-{f['id']}"
        if act.get("type") == "open_ticket":
            continue                                              # a fix ticket waiting for tomorrow's limit is not her job
        if cid in have or budget.get(day, 0) >= int(reg["limits"].get("cards_per_day", 3)):
            continue                                              # alert budget: the rest is in the findings file and the note
        budget[day] = budget.get(day, 0) + 1
        items.append({"id": cid, "kind": "decision", "what": clean(act.get("title") or f["what"], 160), "where": "reply on this card",
                      "why": clean(f["what"] + ". " + str(act.get("text") or ""), 300), "when": "now" if f.get("urgent") else "this week",
                      "effort": "2 min", "blocks": [AGENT_ID], "ticket": TICKET, "check": {"manual": True}, "raised_at": iso(now)})
    for k in [k for k in budget if k != day]:
        budget.pop(k)
    login = ai_login_card(root)                    # never budget-limited: nothing AI works until she signs in
    start = ai_start_card(root)                    # AK-185: the same for a claude program that won't start
    items = [i for i in items if i.get("id") not in (f"{AGENT_ID}-ai-login", f"{AGENT_ID}-ai-start")]         + ([login] if login else []) + ([start] if start else [])
    try:
        import owner_answers as fa
        items, acted = fa.settle(root, AGENT_ID, items)
        fa.record(root, acted)
    except Exception:
        pass
    return items


def head_commit(root: Path) -> str | None:
    try:
        git = root / ".git"
        if git.is_file():                                          # a worktree: ".git" is a pointer file
            git = Path(git.read_text(encoding="utf-8").split("gitdir:", 1)[1].strip())
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref:"):
            ref = head.split(" ", 1)[1]
            for base in (git, git.parent.parent if git.parent.name == "worktrees" else git):
                if (base / ref).exists():
                    return (base / ref).read_text(encoding="utf-8").strip()[:12]
            return None
        return head[:12]
    except (OSError, IndexError):
        return None


def cmd_run(root: Path, *, dry: bool, offline: bool, now: dt.datetime | None = None, read=None, jira=ceo.jira_create,
            sched=ceo.schtasks, shell=subprocess.run, preflight=True, fetch=None, usage_read=None) -> dict:
    now = now or ceo.now_utc()
    reg, rerr = load_registry(root)
    policy, perr = pol.load(root)
    mem, _ = read_json(sup(root) / "memory.json")
    mem = mem if isinstance(mem, dict) else {}
    findings = check_pulse(mem, now)
    names = list(reg["tasks"])
    # who is overdue right now? read those first, then a few of the stalest (Task Scheduler is slow here)
    overdue = [t for t, s in reg["tasks"].items() if s.get("max_gap_h") is not None and (lambda e: e is not None and
               (now - e).total_seconds() / 3600 > float(s["max_gap_h"]))(evidence_time(root, s.get("evidence")))]
    cache = kdp_tasks.refresh(root, names, budget=int(reg["limits"].get("tasks_read_per_run", 3)), must=overdue[:3], now=now,
                              seconds=RUN_BUDGET_S, **({"run": read} if read else {}))
    states, serr = kdp_tasks.list_states(**({"run": read} if read else {}))   # AK-114: every KDP* task's on/off, each run
    cache["states"] = states or {}
    if serr:
        findings.append(finding("task-read", "states", "unknown", f"Could not list the KDP tasks' on/off state ({serr})", "low"))
    # AK-114: the usage governor's reading, taken here (this task already runs every 10 min, S4U, priority 4).
    # It costs no Claude usage: the account usage endpoint, not a model call. Never stops the run.
    if not dry and not offline:
        try:
            if usage_read is None:
                import usage_governor as UG
                usage_read = UG.read_if_due
            got = usage_read(str(root), now)
            if got is not None and not got["ok"]:
                findings.append(finding("usage-reading", "usage_governor", "unknown",
                                        f"No fresh Claude usage reading: {got['why']}", "medium"))
        except Exception as ex:  # noqa: BLE001
            findings.append(finding("usage-reading", "usage_governor", "unknown",
                                    f"The usage reading crashed ({type(ex).__name__})", "medium"))
    if not dry and not offline:
        findings += run_side_meters(root, now)
    findings += check_deadman(root, reg, cache, mem, now) + check_tasks(root, reg, cache, mem, now)
    findings += check_wiring(root, reg, cache) + check_house(root, reg, now) + run_declarative(root, now, "run")
    findings += check_usage_limit(root, reg, now) + check_model_ceiling(root)
    try:
        findings += check_unreadable(root, dry=dry)                # AK-130
    except Exception as ex:  # noqa: BLE001
        findings.append(finding("unreadable-files", "scan", "unknown", f"The unreadable-file scan crashed ({type(ex).__name__})", "medium"))
    try:
        import g0_supervisor_posts as posts_mod
        findings += posts_mod.run_checks(root, mem, now, **({"fetch": fetch} if fetch else {}))
    except Exception as ex:                                    # this family must never take the whole run down
        findings.append(finding("posts", "checks", "unknown", f"The post checks crashed ({type(ex).__name__}: {pol.redact(ex)})"[:300], "high"))
    if rerr:
        findings.append(finding("registry", "registry.json", "fail", f"The fleet registry is {rerr}; nothing can be supervised", "critical"))
    if perr:
        findings.append(finding("policy", "policy.json", "fail", f"The rules file has a problem ({perr}); nothing is done alone", "critical"))

    # After a merge, and when the daily one is overdue: ask Task Scheduler to start the preflight task. It is
    # slow (a full task read, the library check, the replays), so it never runs inside this 10-minute run:
    # doing that made the very first real run overrun its time limit and write nothing (13 Nov 2026).
    head, pre = head_commit(root), None
    last, _ = read_json(sup(root) / "preflight.json")
    age = hours_since((last or {}).get("at"), now) if isinstance(last, dict) else None
    asked = hours_since(mem.get("preflight_asked"), now)
    pre_off = paused_on_purpose(PREFLIGHT_TASK, reg["tasks"].get(PREFLIGHT_TASK) or {}, cache)
    if preflight and not dry and not pre_off and (asked is None or asked >= 1) and (age is None or age >= 26 or (head and head != mem.get("head"))):
        ok, msg = sched(["/Run", "/TN", PREFLIGHT_TASK])
        mem["preflight_asked"], mem["head"] = iso(now), head
        if not ok:
            findings.append(finding("preflight-start", PREFLIGHT_TASK, "unknown", f"Could not start the preflight task ({msg}); "
                                    "libraries and replays are not being re-checked", "medium"))
    if not pre_off and (age is None or age >= 50):
        findings.append(finding("preflight-fresh", "preflight", "unknown" if age is None else "fail",
                                "The preflight (libraries, full settings read, incident replays) has "
                                + ("not run yet" if age is None else f"not run for {age:.0f} h"), "low" if age is None else "high"))

    if pre is None:                                            # preflight findings stay visible between preflights
        last, _ = read_json(sup(root) / "preflight.json")
        seen = {f["id"] for f in findings}
        findings += [f for f in ((last or {}).get("findings") or []) if isinstance(f, dict) and f.get("id") not in seen
                     and str(f.get("check", "")).startswith(("preflight", "replay", "identity"))] if isinstance(last, dict) else []
    quiet = set(reg["limits"].get("shadow_checks") or [])
    for f in findings:
        if f.get("check") in quiet:
            f["mode"], f["action"] = "shadow", None
    failing = {f["id"] for f in findings if f["status"] == "fail"}
    for k in [k for k in (mem.get("handled") or {}) if k.rsplit(":", 1)[0] not in failing]:
        mem["handled"].pop(k)                                  # it recovered: if it breaks again it is raised again
    proofs, _ = read_json(sup(root) / "proofs.json")
    live = [f for f in findings if f.get("mode", "live") == "live"]
    seen = mem.setdefault("fail_seen", {})
    now_failing = {f["id"]: f for f in live if f["status"] == "fail" and f["check"] != "pulse"}   # a sleep gap is not an incident
    for k in [k for k in seen if k not in now_failing]:
        seen.pop(k)
    new_failures = []
    for k, f in now_failing.items():
        if k not in seen:
            seen[k] = iso(now)
            new_failures.append({"at": iso(now), "id": k, "check": f["check"], "subject": f["subject"],
                                 "what": f["what"], "severity": f["severity"]})
    proposals_extra = promotions(root, (proofs or {}).get("checks") or {} if isinstance(proofs, dict) else {}, now)
    proposals = [(f, f["action"]) for f in live if f["status"] == "fail" and f.get("action")] + proposals_extra
    rows, asks = ceo.process(root, policy, proposals, mem, now, source="supervisor", dry=dry, offline=offline, jira=jira, sched=sched,
                             executor=lambda *a, **k: executor(*a, **k, reg=reg, shell=shell),
                             extra_facts={"proven_checks": sorted(((proofs or {}).get("checks") or {})) if isinstance(proofs, dict) else []})
    result = {"findings": findings, "decisions": rows, "asks": len(asks), "preflight": mem.get("preflight_asked") == iso(now), "dry": dry}
    if dry:
        return result
    kdp_tasks.save_cache(root, cache)
    try:  # 9 Dec: "when can the PC be off", worked out from the task list just saved (pc_schedule.py)
        import pc_schedule
        pc_schedule.run(root, now)
    except Exception:
        pass
    for r in mem.pop("_new_runs", []):
        append_jsonl(sup(root) / "runs.jsonl", r)
    for r in new_failures:
        append_jsonl(sup(root) / "failures.jsonl", r)
    asking = [f"{AGENT_ID}-{f['id']}" for f in live if f["status"] == "fail" and (f.get("action") or {}).get("type") in pol.load(root)[0].get("ask", {})]
    needs = build_needs(root, asks, mem, reg, now, still_asking=asking)
    write_atomic(root / "data" / "needs" / f"{AGENT_ID}.json", needs)
    write_atomic(sup(root) / "memory.json", mem)
    inc = incident_status(root)
    fails = [f for f in live if f["status"] == "fail"]
    unk = [f for f in live if f["status"] == "unknown"]
    write_atomic(sup(root) / "findings.json", {"at": iso(now), "fail": fails, "unknown": unk,
                                               "shadow": [f for f in findings if f.get("mode") == "shadow" and f["status"] != "pass"],
                                               "last_gap": mem.get("last_gap"), "incidents": [{k: i.get(k) for k in ("id", "title", "status", "why", "found_by")} for i in inc]})
    top = max(fails, key=lambda f: {"critical": 4, "high": 3, "medium": 2, "low": 1}.get(f["severity"], 0), default=None)
    closed = sum(1 for i in inc if i["status"] == "closed")
    state = {"agent_id": AGENT_ID, "name": NAME, "group": "G0", "kind": "code",
             "status": "PARTLY BUILT" if (rerr or perr) else "LIVE",
             "reason": (f"{len(fails)} problem(s), {len(unk)} thing(s) it could not check. Top: {top['what'][:120]}" if top
                        else f"All {len(reg['tasks'])} scheduled tasks accounted for; {len(unk)} thing(s) it could not check"),
             "ticket": TICKET, "last_run": iso(now), "last_result": "OK",
             "inputs": ["data/supervisor/registry.json", "data/supervisor/checks.json", "data/ceo/policy.json", "data/state/*.json"],
             "outputs": [{"label": "What is wrong right now", "path": "data/supervisor/findings.json", "kind": "json"},
                         {"label": "Incident register", "path": "data/supervisor/incidents.jsonl", "kind": "jsonl"},
                         {"label": "Run ledger", "path": "data/supervisor/runs.jsonl", "kind": "jsonl"},
                         {"label": "The fleet it supervises", "path": "data/supervisor/registry.json", "kind": "json"}],
             "metrics": {"tasks_supervised": len(reg["tasks"]), "problems": len(fails), "could_not_check": len(unk),
                         "acted_alone_this_run": sum(1 for r in rows if r["verdict"] == "alone" and r["done"] == "executed"),
                         "incidents_total": len(inc), "incidents_closed_with_proof": closed,
                         "incidents_found_by_owner": sum(1 for i in inc if i.get("found_by") == "owner"),
                         "incidents_found_by_system": sum(1 for i in inc if i.get("found_by") == "system"),
                         "quarantined": len(mem.get("paused") or {})},
             "quality": {"checked_by": "g0_truth_auditor", "score": None, "note": "not yet checked"}, "honesty": "live"}
    (sup(root) / "runs.jsonl").touch()
    write_atomic(root / "data" / "state" / f"{AGENT_ID}.json", state)
    result["state"] = state
    return result


# ------------------------------------------------------------------ model probe


def cmd_probe(root: Path, model: str, now: dt.datetime | None = None, run_job=None) -> dict:
    """One real job on `model` through the normal runtime (lock, memory guard, daily cap, usage log).
    Refuses any model above the owner's ceiling (Opus 5.5) before anything runs."""
    import ai_runtime as AI
    now = now or ceo.now_utc()
    allowed, why = pol.model_allowed(model)
    if not allowed:
        return {"at": iso(now), "model": model, "verdict": "refused: " + why, "status": "refused_model", "why": why,
                "cost_usd_list_price": 0.0, "seconds": 0.0, "attempts": 0, "answer": None}
    agent = "g0_supervisor"
    orig = AI.config

    def cfg(r):
        c, w = orig(r)
        c = dict(c)
        c["models"] = {**(c.get("models") or {}), agent: model}
        return c, w
    AI.config = cfg
    try:
        pack = ceo.build_pack(root, now)
        pack["supervisor"], _ = read_json(sup(root) / "findings.json")
        write_atomic(sup(root) / "probe_pack.json", pack)
        res = (run_job or AI.run_job)(
            str(root), agent, f"probe-{model}-{now.astimezone(TZ):%Y-%m-%d}", str(root / "docs" / "agents" / "g0_supervisor.md"),
            "Read evidence.json. Name the 3 biggest risks to this business running unattended tonight, each with the agent or "
            "task it concerns, and the single most likely shared cause. Say 'unknown' where the evidence does not show it.",
            {"type": "object", "required": ["risks", "shared_cause"], "additionalProperties": False,
             "properties": {"risks": {"type": "array", "maxItems": 3, "items": {"type": "string", "maxLength": 260}},
                            "shared_cause": {"type": "string", "maxLength": 300}}},
            files={"evidence.json": str(sup(root) / "probe_pack.json")})
    finally:
        AI.config = orig
    rows, _ = AI.read_usage(str(root))
    last = next((r for r in reversed(rows) if r.get("agent_id") == agent), {})
    why = str(res.get("why") or "")
    verdict = ("usable" if res.get("ok") else "usage limit reached: try again another night" if ceo.is_usage_limit(why)
               else "not available on this plan" if re.search(r"(?i)(model|access|not (?:found|available|supported|allowed)|permission)", why)
               and not re.search(r"(?i)(memory|timed out|another AI job)", why) else "could not run: " + clean(why, 80))
    rec = {"at": iso(now), "model": model, "verdict": verdict, "status": res.get("status"), "why": clean(res.get("why"), 200),
           "cost_usd_list_price": res.get("cost_usd"), "seconds": round((res.get("duration_ms") or 0) / 1000, 1),
           "attempts": res.get("attempts"), "input_tokens": last.get("input_tokens"), "output_tokens": last.get("output_tokens"),
           "peak_mb": last.get("peak_mb"), "free_mb_before": last.get("free_mb_before"), "answer": res.get("answer")}
    write_atomic(sup(root) / f"model_probe_{re.sub(r'[^a-z0-9]+', '_', model.lower())}.json", rec)
    return rec


def run_side_meters(root: Path, now: dt.datetime) -> list[dict]:
    """AK-133: two small measurements nothing else ran ("built is not wired"), riding this 10-minute S4U task so
    no new task (and no S4U re-run for the owner) is needed. Each is read-only and never stops the run.
      * Resource Meters (AK-86): every run, ~0.1-1.5 s; writes data/state/resource_meters.json.
      * Brand domain (AK-66): every 6 h; HTTP 200 on the site pages + DNS MX; writes data/state/g0_domain.json."""
    out = []
    try:
        import resource_meters
        resource_meters.write_state(str(root), now)
    except Exception as ex:  # noqa: BLE001
        out.append(finding("side-meter", "resource_meters", "unknown", f"Resource Meters crashed ({type(ex).__name__})", "low"))
    try:
        import g0_domain
        g0_domain.check_if_due(str(root), now)
    except Exception as ex:  # noqa: BLE001
        out.append(finding("side-meter", "g0_domain", "unknown", f"The brand domain check crashed ({type(ex).__name__})", "low"))
    try:
        import_kdp_inbox(root)
    except Exception as ex:  # noqa: BLE001
        out.append(finding("side-meter", "g7_outcome_sampler", "unknown",
                           f"Importing the KDP report from the inbox crashed ({type(ex).__name__})", "medium"))
    return out


def kdp_inbox_files(root: Path) -> list[Path]:
    inbox = root / "data" / "kdp_reports" / "inbox"
    if not inbox.is_dir():
        return []
    # skip Excel lock files and anything still being written (changed in the last 30 s)
    cutoff = dt.datetime.now().timestamp() - 30
    return [p for p in inbox.iterdir() if p.is_file() and not p.name.startswith(("~$", "."))
            and p.stat().st_mtime < cutoff]


def import_kdp_inbox(root: Path, run=None) -> bool:
    """AK-181: a KDP report the owner drops in data/kdp_reports/inbox is imported within 10 minutes, with no
    command to run. Runs the same G7 chain as the daily task (sampler import, scorekeeper, ...), only when a
    file is waiting. A refused file moves to data/kdp_reports/rejected with the reason (g7_outcome_sampler)."""
    if not kdp_inbox_files(root):
        return False
    if run is None:
        sys.path.insert(0, str(root / "tools"))
        import g7_daily
        run = g7_daily.run
    run(root, log=lambda *_a, **_k: None)
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G0 Supervisor")
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "preflight", "replay", "incidents", "probe-model", "analyst", "status"])
    ap.add_argument("model", nargs="?", help="for probe-model: sonnet, haiku or a model up to claude-opus-5-5")
    ap.add_argument("--root", default=str(REPO))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--offline", action="store_true", help="no Jira calls")
    ap.add_argument("--log")
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    line, code = "", 0
    try:
        if a.cmd == "run":
            r = cmd_run(root, dry=a.dry_run, offline=a.offline)
            f = [x for x in r["findings"] if x.get("mode", "live") == "live"]
            line = (f"run{' (dry)' if a.dry_run else ''}: {sum(x['status'] == 'pass' for x in f)} pass, {sum(x['status'] == 'fail' for x in f)} fail, "
                    f"{sum(x['status'] == 'unknown' for x in f)} unknown; {len(r['decisions'])} decisions, {r['asks']} for the owner"
                    + ("; preflight task started" if r.get("preflight") else ""))
            if a.dry_run:
                for x in r["findings"]:
                    if x["status"] != "pass":
                        print(f"  [{x['status']:7}{'/shadow' if x.get('mode') == 'shadow' else ''}] {x['check']:18} {x['what'][:150]}")
                for d in r["decisions"]:
                    print(f"  -> {d['verdict']:5} {d['action'].get('type'):18} {d['rule']:18} {d['what'][:80]}")
        elif a.cmd == "preflight":
            r = cmd_preflight(root, dry=a.dry_run)
            line = f"preflight{' (dry)' if a.dry_run else ''}: {r['counts']} python={r['python']}"
            for x in r["findings"]:
                print(f"  [{x['status']:7}] {x['check']:18} {x['what'][:160]}")
        elif a.cmd == "replay":
            r = cmd_replay(root, dry=a.dry_run)
            for k, v in r["incidents"].items():
                print(f"  {k}: {v['status']:7} expected {v['expected']} {v['why']}")
            line = f"replay: {sum(v['status'] == 'proven' for v in r['incidents'].values())} of {len(r['incidents'])} proven"
            code = 0 if all(v["status"] == "proven" for v in r["incidents"].values()) else 1
        elif a.cmd == "incidents":
            inc = incident_status(root)
            for i in inc:
                print(f"  {i.get('id')}  {i['status']:13} {str(i.get('title'))[:60]:60} {i['why'][:90]}")
            line = f"incidents: {sum(i['status'] == 'closed' for i in inc)} closed with proof, {sum(i['status'] != 'closed' for i in inc)} open"
        elif a.cmd == "analyst":
            import g0_supervisor_analyst as an
            r = an.cmd_analyst(root, dry=a.dry_run)
            line = (f"analyst{' (dry)' if a.dry_run else ''}: {r.get('status')} {r.get('why', '')} | queued {r.get('queued', 0)}, "
                    f"known {r.get('known', 0)}, new {r.get('new', 0)}, unknown {r.get('unknown', 0)}, checks proposed {r.get('proposed', 0)}")
        elif a.cmd == "probe-model":
            if not a.model:
                raise ValueError("probe-model needs a model name")
            r = cmd_probe(root, a.model)
            line = (f"probe-model {a.model}: {r['verdict']} | {r['status']} {r['why']} cost(list)=${r['cost_usd_list_price']} "
                    f"{r['seconds']}s peak={r['peak_mb']}MB tokens in/out={r['input_tokens']}/{r['output_tokens']}")
        else:
            s, err = read_json(root / "data" / "state" / f"{AGENT_ID}.json")
            line = f"{(s or {}).get('status', 'NOT RUN YET')}: {(s or {}).get('reason', err)}"
    except Exception as ex:
        line, code = f"{a.cmd} CRASHED: {type(ex).__name__}: {pol.redact(ex)}"[:300], 1
        if a.cmd == "run" and not a.dry_run:
            try:
                s, _ = read_json(root / "data" / "state" / f"{AGENT_ID}.json")
                s = s if isinstance(s, dict) else {"agent_id": AGENT_ID, "name": NAME, "group": "G0", "kind": "code", "ticket": TICKET,
                                                   "inputs": [], "outputs": [], "metrics": {},
                                                   "quality": {"checked_by": "g0_truth_auditor", "score": None, "note": "not yet checked"}}
                s.update(status="PARTLY BUILT", reason=line[:200], last_run=iso(ceo.now_utc()), last_result="FAILED", honesty="live")
                write_atomic(root / "data" / "state" / f"{AGENT_ID}.json", s)
            except Exception:
                pass
    print(line)
    if a.log:
        try:
            Path(a.log).parent.mkdir(parents=True, exist_ok=True)
            with open(a.log, "a", encoding="utf-8") as fh:
                fh.write(f"{iso(ceo.now_utc())} {line}\n")
        except OSError:
            pass
    return code


if __name__ == "__main__":
    sys.exit(main())
