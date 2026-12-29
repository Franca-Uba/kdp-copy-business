"""Task Scheduler reader for KDP* tasks only (AK-77). Shared by the Supervisor, Chief of Staff and Truth Auditor.

Why this exists: listing every task on this laptop (PowerShell Get-ScheduledTask, or `schtasks /Query` with no
name) takes more than 60 s when memory is short, so the checks that depended on it reported "unknown"
(measured 2026-11-13). Asking for ONE task by name is fast: its settings (XML) in about 2 s, its last
result in 6-10 s. So this module never lists; it asks by name, a few tasks per call, and keeps a cache.

Rules it never breaks: read-only; only names that start with "KDP" (never PRV-*, never anything else);
a task it could not read is reported as an error, never as "fine". Stdlib only.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import subprocess
import time
from pathlib import Path

PREFIX = "KDP"
CACHE_REL = Path("data") / "supervisor" / "tasks_cache.json"
NEVER_RAN = 267011          # 0x41303
RUNNING = 267009            # 0x41301
BLOCKED = -2147216604       # 0x80041324: a task condition (battery, idle, network) stopped the start
RESULT_TEXT = {0: "ran OK", RUNNING: "running now", NEVER_RAN: "has never run", 267014: "was stopped (by a user or its time limit)",
               BLOCKED: "Windows refused to start it because of a task condition (for example: on battery)",
               -2147216602: "is switched off", -2147216609: "was already running", 1: "the script exited with an error",
               2: "the script exited with an error (2)", -2147024894: "a file it needs was not found",
               1073807364: "was cut off by Windows before it finished (shutdown, sign-out or sleep)",
               -2147020576: "was refused by Windows when it tried to start (code 0x800710E0: often the account was signed out or a condition was not met)"}


def ok_name(name) -> bool:
    return isinstance(name, str) and name.startswith(PREFIX) and not re.search(r'["\r\n%&|<>^]', name)


def _run(args: list[str], timeout: float) -> tuple[str | None, str | None]:
    if os.name != "nt":
        return None, "not Windows"
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, errors="replace",
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return None, f"no answer in {int(timeout)} s"
    except Exception as ex:
        return None, type(ex).__name__
    if r.returncode != 0:
        return None, (r.stderr or r.stdout or "").strip()[:120] or f"exit {r.returncode}"
    return r.stdout, None


def _tag(xml: str, tag: str) -> str | None:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", xml, re.S)
    return m.group(1).strip() if m else None


def parse_xml(xml: str) -> dict:
    """The settings that decide whether a task really starts. Missing tags get Windows' defaults."""
    def flag(tag, default):
        v = _tag(xml, tag)
        return default if v is None else v.lower() == "true"
    settings = re.search(r"<Settings>(.*?)</Settings>", xml, re.S)
    s = settings.group(1) if settings else ""
    enabled = re.search(r"<Enabled>(.*?)</Enabled>", s)
    triggers = []
    tb = re.search(r"<Triggers>(.*?)</Triggers>", xml, re.S)
    for kind, body in re.findall(r"<(CalendarTrigger|TimeTrigger|LogonTrigger|BootTrigger)>(.*?)</\1>", tb.group(1) if tb else "", re.S):
        triggers.append({"kind": kind, "start": _tag(body, "StartBoundary"), "interval": _tag(body, "Interval"),
                         "enabled": (_tag(body, "Enabled") or "true").lower() == "true"})
    return {
        "no_start_on_battery": flag("DisallowStartIfOnBatteries", True),      # Windows default: True
        "stop_on_battery": flag("StopIfGoingOnBatteries", True),
        "start_when_available": flag("StartWhenAvailable", False),            # Windows default: False
        "wake_to_run": flag("WakeToRun", False),
        "enabled": True if not enabled else enabled.group(1).strip().lower() == "true",
        "command": _tag(xml, "Command"), "arguments": _tag(xml, "Arguments"), "workdir": _tag(xml, "WorkingDirectory"),
        "registered": _tag(xml, "Date"), "triggers": triggers,
        # How the task signs in. Windows' default for a user's task is InteractiveToken ("only when signed in"):
        # such a task does not run after a night restart until the owner signs in (14 Nov 2026). S4U = "whether
        # signed in or not", no stored password. Priority: Windows' default is 7 (below normal); ours is 4.
        "logon_type": _tag(xml, "LogonType") or "InteractiveToken",
        "priority": int(_tag(s, "Priority")) if (_tag(s, "Priority") or "").isdigit() else 7,
    }


def _when(text: str) -> str | None:
    """schtasks prints local time in the user's format; turn it into ISO local time, or None for 'never'."""
    text = (text or "").strip()
    for fmt in ("%Y-%m-%d %I:%M:%S %p", "%m/%d/%Y %I:%M:%S %p", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %I:%M:%S %p"):
        try:
            t = dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
        return None if t.year < 2001 else t.astimezone().astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


def parse_verbose(out: str) -> dict | None:
    rows = [r for r in csv.DictReader(io.StringIO(out)) if (r.get("TaskName") or "").lstrip("\\").startswith(PREFIX)]
    if not rows:
        return None
    r = rows[0]
    try:
        result = int(str(r.get("Last Result", "")).strip())
    except ValueError:
        result = None
    if result is not None and result > 0x7FFFFFFF:
        result -= 1 << 32
    return {"state": (r.get("Status") or "").strip() or None, "last_result": result, "last_run": _when(r.get("Last Run Time")),
            "next_run": _when(r.get("Next Run Time")),
            "scheduled_state": (r.get("Scheduled Task State") or "").strip() or None}


def read_one(name: str, *, settings: bool = True, result: bool = True, timeout: float = 30, run=_run) -> dict:
    """One task by name. Returns {"name", ..., "error": str|None}. Never raises."""
    if not ok_name(name):
        return {"name": str(name), "error": "refused: not a KDP task"}
    task: dict = {"name": name, "error": None}
    errs = []
    if settings:
        xml, err = run(["schtasks", "/Query", "/TN", name, "/XML"], timeout)
        if err:
            errs.append(f"settings: {err}")
        else:
            task.update(parse_xml(xml))
    if result:
        out, err = run(["schtasks", "/Query", "/TN", name, "/FO", "CSV", "/V"], timeout)
        if err:
            errs.append(f"last result: {err}")
        else:
            v = parse_verbose(out)
            if v is None:
                errs.append("last result: unreadable answer")
            else:
                task.update(v)
    missing = any("cannot find" in e.lower() or "does not exist" in e.lower() for e in errs)
    task["exists"] = False if missing else (True if len(errs) < int(settings) + int(result) else None)
    task["error"] = "; ".join(errs) or None
    return task


def list_states(*, timeout: float = 30, run=_run) -> tuple[dict | None, str | None]:
    """AK-114: every KDP* task Windows knows, registered with the Supervisor or not, and its state
    ("Ready", "Running", "Disabled"...). One quick `schtasks /Query` for all of them. -> ({name: state}, error)."""
    out, err = run(["schtasks", "/Query", "/FO", "CSV", "/NH"], timeout)
    if err:
        return None, err
    states = {}
    for row in csv.reader(io.StringIO(out or "")):
        if len(row) < 3:
            continue
        name = row[0].strip().lstrip("\\")
        if "\\" in name or not ok_name(name):          # only top-level KDP* tasks; never PRV-* or anything else
            continue
        states[name] = row[2].strip()
    return states, None


def load_cache(root: Path) -> dict:
    try:
        d = json.loads((Path(root) / CACHE_REL).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and isinstance(d.get("tasks"), dict) else {"tasks": {}}
    except (OSError, ValueError):
        return {"tasks": {}}


def save_cache(root: Path, cache: dict) -> None:
    p = Path(root) / CACHE_REL
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(cache, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def refresh(root: Path, names: list[str], *, budget: int = 3, must: list[str] | None = None, now: dt.datetime | None = None,
            run=_run, seconds: float | None = None, timeout: float = 20, clock=time.monotonic) -> dict:
    """Re-read the tasks in `must`, then the `budget` stalest of `names`. Updates and returns the cache.
    `seconds` is a hard budget for the whole call: when it is used up, the remaining tasks wait for the next
    call (the stalest are read first, so none is starved). cache["skipped"] says how many were left."""
    now = now or dt.datetime.now(dt.timezone.utc)
    cache = load_cache(root)
    tasks = cache["tasks"]
    names = [n for n in names if ok_name(n)]
    for gone in [k for k in tasks if k not in names]:
        tasks.pop(gone)
    order = sorted((n for n in names if n not in (must or [])), key=lambda n: (tasks.get(n) or {}).get("read_at") or "")
    todo = [m for m in (must or []) if ok_name(m)] + order[:max(0, budget)]
    start, done = clock(), 0
    for n in todo:
        if seconds is not None and clock() - start > seconds:
            break
        done += 1
        t = read_one(n, run=run, timeout=timeout)
        t["read_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        old = tasks.get(n) or {}
        if t.get("error") and t.get("exists") is not False:          # keep the last good answer, but say it is old
            keep = {k: v for k, v in old.items() if k not in ("error", "read_at")}
            t = {**keep, **{k: v for k, v in t.items() if v is not None}}
            t["stale_since"] = old.get("stale_since") or old.get("read_at")
        tasks[n] = t
    cache["updated"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    cache["skipped"] = len(todo) - done
    return cache


def from_cache(root: Path, max_age_min: float = 180, now: dt.datetime | None = None):
    """(tasks, error) in the shape the Truth Auditor and Chief of Staff already use, from the Supervisor's cache.
    Only entries read cleanly within max_age_min are returned; with none, it is an error (never 'no tasks')."""
    now = now or dt.datetime.now(dt.timezone.utc)
    out = []
    cached = load_cache(root)["tasks"]
    for name, t in cached.items():
        try:
            age = (now - dt.datetime.strptime(t.get("read_at", ""), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)).total_seconds() / 60
        except ValueError:
            continue
        if not ok_name(name) or age > max_age_min or t.get("error") or t.get("exists") is False or "last_result" not in t:
            continue
        out.append({"name": name, "state": "Disabled" if t.get("enabled") is False else (t.get("state") or "Ready"),
                    "last_result": t.get("last_result"), "last_run": t.get("last_run"), "next_run": t.get("next_run"),
                    "actions": [{"execute": t.get("command"), "arguments": t.get("arguments"), "workdir": t.get("workdir")}],
                    "triggers": [{"kind": x.get("kind"), "enabled": x.get("enabled"), "rep": x.get("interval")} for x in t.get("triggers") or []]})
    known = [n for n, t in cached.items() if t.get("exists") is not False]
    if out and len(out) == len(known):                 # all or nothing: a partial list would hide a failing task
        return out, None
    return None, (f"the Supervisor's task cache is incomplete or older than {int(max_age_min)} min "
                  f"({len(out)} of {len(known)} tasks fresh; is 'KDP Supervisor' running?)")
