#!/usr/bin/env python3
"""AI agent runtime (AK-59): run one agent job on a real AI model, headless, on the owner's Claude plan.

Each job is a fresh `claude -p` process (headless Claude Code), so the model starts with no memory
of the writer agents or of earlier jobs. It gets:
  - a role brief (docs/agents/<agent_id>.md) as its whole system prompt;
  - the job text on stdin;
  - a private temporary folder holding copies of only the files it may look at, and the Read tool
    and nothing else (`--tools Read --restricted` confines Read to that folder; no shell, no web,
    no MCP servers, no writes, no settings or hooks, no session saved to disk).
It must answer with JSON matching the job's schema (`--json-schema`). The runtime validates it
again here. Bad output is retried once; after that the job returns status "unavailable" with the
reason. It never invents a verdict.

Usage is shared with the owner's other Claude work, so every attempt is logged to
data/ai_usage.jsonl and a daily cap (data/ai_config.json) stops new jobs once reached.
`total_cost_usd` in the CLI result is the list-price equivalent of the tokens used. On her plan
nothing is billed per call; it is the honest yardstick for "how much of the plan did this use".

ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN are removed from the child's environment, so a key in
.env can never turn these runs into an API bill.

  python tools/agents/ai_runtime.py usage [--root R]      # today's usage and the cap
  python tools/agents/ai_runtime.py check [--root R]      # is the claude CLI reachable?
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from zoneinfo import ZoneInfo

AGENTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(AGENTS_DIR))
TZ = ZoneInfo("America/Toronto")
TICKET = "AK-59"

DEFAULTS = {
    "enabled": False,             # on only when data/ai_config.json says so (test roots stay rules-only)
    "model": "sonnet",            # alias for the latest Sonnet; per-agent override in "models"
    "models": {},                 # {"g6_content_reviewer": "sonnet"}
    "daily_cap_runs": 60,         # model calls per local day, all agents together
    "daily_cap_usd": 3.00,        # list-price equivalent per local day, all agents together
    # AK-114: the usage governor governs. While it has a FRESH reading of the plan's 5-hour and weekly use,
    # the fixed count above is only a fallback: the day may use up to these safety ceilings instead, and the
    # governor's P1/P2/P3 lines (on the real account-wide %) decide. With no fresh reading the fixed cap applies.
    "governed_cap_runs": 150,
    "governed_cap_usd": 8.00,
    # AK-114: no single agent may take more than this share of the day's runs, so the editor can't starve the
    # writer (17-18 Nov: the reviewer used all 40 runs by 04:00 and every writer job was "capped").
    "max_agent_share": 0.6,
    # AK-180: posting-critical (P1) jobs may go this share past the day's run cap, so P2/P3 work can never
    # use up what the reviewer and due-soon rewrites need (7 Dec: the day's 40 runs were gone by morning).
    "p1_reserve_share": 0.25,
    "timeout_s": 240,             # one attempt, wall clock
    "max_turns": 6,               # Read calls + the answer
    "max_jobs_per_run": 10,       # new model calls per agent run (~80 s each; the 07:30 task stops at 30 min)
    # Memory guard (AK-70). "Available" = Windows' Available (free + zero + standby lists, what Task
    # Manager shows); measured: one job peaks at 244-368 MB working set / ~430 MB committed and lowers
    # Available by 350-400 MB (docs/research/ai_night_window.md). 1500/450 MB blocked almost every run here.
    "min_free_mb": 750,           # start a job only if this much memory is Available (job dip ~400 + margin)
    "kill_below_mb": 200,         # kill OUR job if Available falls below this while it runs
    "min_commit_mb": 1500,        # ...and only if this much commit headroom is left (limit - charge)
    "kill_commit_mb": 500,        # kill OUR job if commit headroom falls below this (out-of-memory crashes)
    "min_gap_s": 10,              # pause after each job before the next may start
    "ram_wait_s": 120,            # if memory is short, wait up to this long for it before giving up
    "lock_wait_s": 900,           # wait this long for another job to finish (one claude at a time)
    "usage_limit_pause_min": 60,  # plan refused a call and gave no reset time: no new call for this long
}
STRIP_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
             "CLAUDE_CODE_USE_VERTEX", "CLAUDECODE")

# What each agent really is (AK-59): the dashboard labels "AI" only where `ai` is true.
AI_TRUTH = {
    "g6_content_reviewer": (True, "language model (Claude, headless) judges each post; rules are guardrails"),
    "g3_cover_generator": (True, "image model (FLUX) draws the covers; the choices around it are rules"),
    "g4_art_generator": (True, "image model (FLUX) draws the pages; the checks are rules"),
    "g0_devils_advocate": (False, "code (rules): templated objections, no AI model"),
    "g1_trend_watcher": (False, "code (rules): trend maths, no AI model"),
    "g2_concept_writer": (False, "code (rules): checks the brief; the brief is drafted by AI in g2_concept_ai (AK-99)"),
    "g2_concept_ai": (True, "language model (Claude Sonnet, headless) drafts the page plan; G2 and Devil's Advocate rules check it"),
    "g1_seed_writer": (True, "language model (Claude Sonnet, headless) writes backlog seeds from research; code checks them"),
    "g2_differentiator": (False, "code (rules): no AI model"),
    "g2_title_subtitle": (False, "code (rules): templates, no AI model"),
    "g6_creative_director": (False, "code (rules): templates, no AI model"),
    "g6_content_writer": (False, "code (rules): templates, no AI model"),
    "g7_threshold_tuner": (False, "code (rules): statistics, no AI model"),
    "g0_desk_lead": (False, "code (rules): no AI model"),
}


def truth(agent_id: str) -> dict:
    """{"ai": bool, "ai_what": str} for an agent's state file."""
    ai, what = AI_TRUTH.get(agent_id, (False, "code (rules): no AI model"))
    return {"ai": ai, "ai_what": what}


# ---------------------------------------------------------------- basics ----
def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def usage_path(root: str) -> str:
    return os.path.join(root, "data", "ai_usage.jsonl")


def config(root: str) -> tuple[dict, list[str]]:
    cfg, notes = json.loads(json.dumps(DEFAULTS)), []
    path = os.path.join(root, "data", "ai_config.json")
    if not os.path.exists(path):
        return cfg, notes
    raw = _read(path)
    if not isinstance(raw, dict):
        return cfg, ["ai_config.json is unreadable; defaults used"]
    for k, v in raw.items():
        if k not in DEFAULTS:
            continue
        d = DEFAULTS[k]
        ok = (isinstance(v, bool) if isinstance(d, bool) else isinstance(v, dict) if isinstance(d, dict)
              else isinstance(v, str) and v.strip() if isinstance(d, str)
              else isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0)
        if ok:
            cfg[k] = v
        else:
            notes.append(f"ai_config {k}={v!r} ignored")
    return cfg, notes


# ------------------------------------------------------------ validation ----
def validate(obj, schema: dict, path: str = "$") -> list[str]:
    """The JSON-schema subset our job schemas use. Returns problems ([] = valid)."""
    errs: list[str] = []
    t = schema.get("type")
    types = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int,
             "number": (int, float), "null": type(None)}
    if t:
        allowed = t if isinstance(t, list) else [t]
        if not any(isinstance(obj, types[x]) and not (x in ("integer", "number") and isinstance(obj, bool))
                   for x in allowed):
            return [f"{path}: expected {t}, got {type(obj).__name__}"]
    if "enum" in schema and obj not in schema["enum"]:
        errs.append(f"{path}: {obj!r} not one of {schema['enum']}")
    if isinstance(obj, str):
        if "maxLength" in schema and len(obj) > schema["maxLength"]:
            errs.append(f"{path}: longer than {schema['maxLength']}")
        if "minLength" in schema and len(obj) < schema["minLength"]:
            errs.append(f"{path}: shorter than {schema['minLength']}")
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        if "minimum" in schema and obj < schema["minimum"]:
            errs.append(f"{path}: below {schema['minimum']}")
        if "maximum" in schema and obj > schema["maximum"]:
            errs.append(f"{path}: above {schema['maximum']}")
    if isinstance(obj, dict):
        props = schema.get("properties", {})
        for k in schema.get("required", []):
            if k not in obj:
                errs.append(f"{path}: missing {k!r}")
        if schema.get("additionalProperties") is False:
            errs += [f"{path}: unexpected {k!r}" for k in obj if k not in props]
        for k, v in obj.items():
            if k in props:
                errs += validate(v, props[k], f"{path}.{k}")
    if isinstance(obj, list):
        if "maxItems" in schema and len(obj) > schema["maxItems"]:
            errs.append(f"{path}: more than {schema['maxItems']} items")
        if "minItems" in schema and len(obj) < schema["minItems"]:
            errs.append(f"{path}: fewer than {schema['minItems']} items")
        if isinstance(schema.get("items"), dict):
            for i, v in enumerate(obj):
                errs += validate(v, schema["items"], f"{path}[{i}]")
    return errs


# ----------------------------------------------------------------- usage ----
def read_usage(root: str) -> tuple[list[dict], int]:
    rows, bad = [], 0
    path = usage_path(root)
    if not os.path.exists(path):
        return rows, bad
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
                if not isinstance(r, dict):
                    raise ValueError
                rows.append(r)
            except ValueError:
                bad += 1
    return rows, bad


def log_usage(root: str, row: dict) -> None:
    os.makedirs(os.path.dirname(usage_path(root)), exist_ok=True)
    with open(usage_path(root), "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def local_day(t: dt.datetime) -> str:
    return t.astimezone(TZ).date().isoformat()


def governed(root: str, now: dt.datetime | None = None) -> tuple[bool, str]:
    """AK-114: does the usage governor have a fresh reading right now (so it, not the fixed count, governs)?"""
    try:
        import usage_governor as UG
        v = UG.view(root, now)
        ok = all(w["used_pct"] is not None and (not w["stale"] or w["label"] == "reset since last reading")
                 for w in (v["five_hour"], v["seven_day"]))
        if ok:
            return True, "usage governor has a fresh reading"
        # AK-200: name the NEWEST reading and why the last read failed (11 Dec: "last 12 days ago" named the
        # idle 5-hour window while the weekly one was minutes old, and hid the real cause, an expired sign-in)
        ws = [w for w in (v["five_hour"], v["seven_day"]) if w.get("age_min") is not None]
        newest = min(ws, key=lambda w: w["age_min"])["age_text"] if ws else None
        try:
            last = (UG._read(UG.reading_path(root), {}) or {}).get("last_read") or {}
        except Exception:  # noqa: BLE001
            last = {}
        cause = f"; last read: {last.get('why')}" if last and not last.get("ok") and last.get("why") else ""
        return False, "no fresh usage reading" + (f" (newest {newest})" if newest else "") + cause
    except Exception as e:  # noqa: BLE001
        return False, f"usage governor unreadable ({type(e).__name__})"


def _others_asked(root: str, agent_id: str, now: dt.datetime, hours: int = 48) -> bool:
    since = _iso(now - dt.timedelta(hours=hours))
    rows, _ = read_usage(root)
    return any(r.get("agent_id") not in (agent_id, None) and str(r.get("at") or "") >= since for r in rows)


# AK-180: a call that failed before the model did any work (expired sign-in, no network) used no tokens and
# costs nothing, so it does not count toward the daily cap. 7 Dec: 32 of 42 counted runs were "OAuth session
# expired" with 0 tokens, and the outage used up the whole day's allowance.
NO_SPEND = re.compile(r"(?i)(failed to authenticate|oauth|not logged in|/login|invalid api key|unauthori[sz]ed|"
                      r"40[13]|ECONNREFUSED|ENOTFOUND|ETIMEDOUT|ECONNRESET|EAI_AGAIN|getaddrinfo|fetch failed|"
                      r"network error|connection (?:error|refused|reset))")


def no_spend_failure(r: dict) -> bool:
    """A model call that failed before using any tokens (sign-in or connection error)."""
    return (bool(r.get("called")) and r.get("status") not in ("ok", "timeout")
            and not int(r.get("input_tokens") or 0) and not int(r.get("output_tokens") or 0)
            and not float(r.get("cost_usd") or 0) and bool(NO_SPEND.search(str(r.get("why") or ""))))


def counts_toward_cap(r: dict) -> bool:
    return bool(r.get("called")) and not no_spend_failure(r)


def caps(root: str, cfg: dict, now: dt.datetime | None = None) -> dict:
    """The day's limits in force now: {runs, cost_usd, per_agent, governed, why}."""
    gov, why = governed(root, now)
    runs = cfg["governed_cap_runs"] if gov else cfg["daily_cap_runs"]
    usd = cfg["governed_cap_usd"] if gov else cfg["daily_cap_usd"]
    share = min(1.0, max(0.1, float(cfg.get("max_agent_share") or 1.0)))
    reserve = max(0.0, float(cfg.get("p1_reserve_share") or 0))
    return {"runs": runs, "cost_usd": usd, "per_agent": max(1, int(runs * share)), "governed": gov, "why": why,
            "p1_runs": runs + int(-(-runs * reserve // 1)), "p1_cost_usd": round(usd * (1 + reserve), 4)}


def summary(root: str, now: dt.datetime | None = None, days: int = 7) -> dict:
    """The Cost page's numbers: today's model calls and list-price usage vs the cap, per agent,
    plus the last `days` days. Only attempts that reached the model count toward the cap."""
    now = now or _now()
    cfg, notes = config(root)
    rows, bad = read_usage(root)
    today = local_day(now)
    first = (now.astimezone(TZ).date() - dt.timedelta(days=days - 1)).isoformat()
    by_day: dict[str, dict] = {}
    by_agent: dict[str, dict] = {}
    last_skip = None
    for r in rows:
        d = str(r.get("day") or "")
        if d < first or d > today:
            continue
        called = counts_toward_cap(r)
        nospend = no_spend_failure(r)
        cost = float(r.get("cost_usd") or 0) if called else 0.0
        st = r.get("status")
        skip = st == "low_memory" and not called       # never started: a skip, not a failure (AK-70)
        plan = st == "usage_limit"                     # the plan's limit: a known quiet class (AK-80)
        held = st == "deferred"                        # held back for headroom (AK-86): quiet, retried later
        day = by_day.setdefault(d, {"day": d, "runs": 0, "cost_usd": 0.0, "input_tokens": 0,
                                    "output_tokens": 0, "failed": 0, "capped": 0, "skipped_low_memory": 0,
                                    "skipped_usage_limit": 0})
        day["failed_no_spend"] = day.get("failed_no_spend", 0) + nospend
        day["runs"] += called
        day["cost_usd"] += cost
        day["input_tokens"] += int(r.get("input_tokens") or 0)
        day["output_tokens"] += int(r.get("output_tokens") or 0)
        day["failed"] += st not in ("ok", "capped", "off") and not skip and not plan and not held
        day["deferred"] = day.get("deferred", 0) + held
        day["skipped_usage_limit"] += plan
        day["capped"] += st == "capped"
        day["skipped_low_memory"] += skip
        if d == today:
            a = by_agent.setdefault(r.get("agent_id") or "?", {"runs": 0, "cost_usd": 0.0, "ok": 0,
                                                              "failed": 0, "capped": 0, "skipped_low_memory": 0,
                                    "skipped_usage_limit": 0})
            a["runs"] += called
            a["failed_no_spend"] = a.get("failed_no_spend", 0) + nospend
            a["cost_usd"] += cost
            a["ok"] += r.get("status") == "ok"
            a["failed"] += st not in ("ok", "capped", "off") and not skip and not plan and not held
            a["deferred"] = a.get("deferred", 0) + held
            a["skipped_usage_limit"] = a.get("skipped_usage_limit", 0) + plan
            a["capped"] += st == "capped"
            a["skipped_low_memory"] += skip
            if skip:
                last_skip = {"at": r.get("at"), "agent_id": r.get("agent_id"), "why": r.get("why")}
    t = by_day.get(today, {"runs": 0, "cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0,
                           "failed": 0, "capped": 0, "skipped_low_memory": 0,
                                    "skipped_usage_limit": 0})
    night = _read(os.path.join(root, "data", "state", "ai_night_window.json"), {})
    night = night if isinstance(night, dict) else {}
    for v in list(by_day.values()) + list(by_agent.values()):
        v["cost_usd"] = round(v["cost_usd"], 4)
    return {
        "schema": "ai.usage_summary/v1", "updated": _iso(now), "ticket": TICKET, "tz": "America/Toronto",
        "billing": "Claude plan via headless Claude Code; cost_usd is the list-price equivalent, not a bill",
        "today": {"day": today, "runs": t["runs"], "cost_usd": round(t["cost_usd"], 4),
                  "input_tokens": t["input_tokens"], "output_tokens": t["output_tokens"],
                  "failed": t["failed"], "capped": t["capped"], "skipped_low_memory": t["skipped_low_memory"],
                  "skipped_usage_limit": t.get("skipped_usage_limit", 0), "deferred": t.get("deferred", 0),
                  "failed_no_spend": t.get("failed_no_spend", 0)},
        "usage_limit": usage_limit_until(root, now),   # AK-80: the plan's limit, while it is in force
        # AK-70: why AI jobs are skipped and when they will be tried again
        "memory": {"metric": "Windows Available memory (free + standby) and commit headroom",
                   "start_needs_mb": cfg["min_free_mb"], "start_needs_commit_mb": cfg["min_commit_mb"],
                   "kill_below_mb": cfg["kill_below_mb"], "kill_commit_mb": cfg["kill_commit_mb"],
                   "job_uses_mb": "~250-370 MB in RAM, ~430 MB committed (measured 2026-11-12)",
                   "last_skip": last_skip},
        "night_window": {k: night.get(k) for k in ("window", "next_window", "last_run", "last_result",
                                                     "reason", "coverage")} if night else None,
        "cap": (lambda c: {"runs": c["runs"], "cost_usd": c["cost_usd"], "enabled": cfg["enabled"],
                           "reached": t["runs"] >= c["runs"] or t["cost_usd"] >= c["cost_usd"],
                           "runs_left": max(0, int(c["runs"] - t["runs"])), "per_agent": c["per_agent"],
                           "p1_runs": c["p1_runs"], "p1_cost_usd": c["p1_cost_usd"],
                           "reached_p1": t["runs"] >= c["p1_runs"] or t["cost_usd"] >= c["p1_cost_usd"],
                           "governed": c["governed"], "why": c["why"],
                           "fixed_fallback": {"runs": cfg["daily_cap_runs"], "cost_usd": cfg["daily_cap_usd"]}})(
            caps(root, cfg, now)),
        "by_agent_today": by_agent,
        "days": sorted(by_day.values(), key=lambda x: x["day"]),
        "errors": ([f"ai_usage.jsonl: {bad} unreadable line(s) ignored"] if bad else []) + notes,
    }


def write_summary(root: str, now: dt.datetime | None = None) -> dict:
    s = summary(root, now)
    _write(os.path.join(root, "data", "ai_usage_summary.json"), s)
    return s


# ------------------------------------------------------------------ lock ----
def _lock_path(root: str) -> str:
    # AI_LOCK_PATH: a job run against a scratch root (the AK-60 pilot) still shares the live lock (AK-70)
    return os.environ.get("AI_LOCK_PATH") or os.path.join(root, "data", "ai_runtime.lock")


def acquire(root: str, wait_s: float, stale_s: float) -> bool:
    """One claude process at a time (the machine has 7.8 GB). A lock older than stale_s is broken."""
    path = _lock_path(root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    end = time.monotonic() + wait_s
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {time.time()}".encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                age = time.time() - os.path.getmtime(path)
            except OSError:
                continue
            if age > stale_s:
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue
            if time.monotonic() >= end:
                return False
            time.sleep(2)


def release(root: str) -> None:
    try:
        os.remove(_lock_path(root))
    except OSError:
        pass


# ----------------------------------------------------------- plan limit ----
# AK-80. the owner's Claude plan (Pro) has usage limits shared with her own sessions. When the plan refuses
# a call, claude -p says so in prose (in `result`, sometimes with subtype "success" and exit 0, or on
# stderr with exit 1; wording varies by version: "Claude AI usage limit reached|<epoch>", "You've hit
# your session limit · resets 3:50pm (Asia/Tokyo)", "out of extra usage", "API Error: Rate limit
# reached", 429). Matched only against the CLI's own output, never our messages (daily cap, low memory).
USAGE_LIMIT = re.compile(r"(?i)(usage limit|rate[ _-]?limit|limit (?:reached|exceeded|hit)|hit your (?:\w+ )?limit|"
                         r"out of (?:extra )?usage|too many requests|\b429\b|\bresets? (?:at |in )?\d)")
_EPOCH = re.compile(r"\|\s*(\d{10})\b")
_RESETS = re.compile(r"(?i)\bresets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*(?:\(([A-Za-z_]+/[A-Za-z_]+)\))?")


def is_usage_limit(text) -> bool:
    return bool(USAGE_LIMIT.search(str(text or "")))


def parse_reset(text: str, now: dt.datetime) -> dt.datetime | None:
    """The reset time the plan's message gives, as an aware datetime after `now`, or None."""
    text = str(text or "")
    m = _EPOCH.search(text)
    if m:
        t = dt.datetime.fromtimestamp(int(m.group(1)), dt.timezone.utc)
        return t if now < t <= now + dt.timedelta(days=8) else None
    m = _RESETS.search(text)
    if not m:
        return None
    h, mi, ap, tzname = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower(), m.group(4)
    if ap:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if ap == "pm" else 0)
    if h > 23 or mi > 59:
        return None
    try:
        tz = ZoneInfo(tzname) if tzname else TZ
    except Exception:
        tz = TZ
    loc = now.astimezone(tz)
    t = loc.replace(hour=h, minute=mi, second=0, microsecond=0)
    if t <= loc:
        t += dt.timedelta(days=1)
    return t


def _limit_path(root: str) -> str:
    # next to the lock, so a job on a scratch root sharing the live lock (AK-60 pilot) trips the live breaker
    return os.path.join(os.path.dirname(_lock_path(root)), "ai_usage_limit.json")


def usage_limit_until(root: str, now: dt.datetime | None = None) -> dict | None:
    """The plan's limit is in force: {"at", "until", "resets_at", "why", "agent_id"}; None when it is not
    (or the record is unreadable: a broken file never blocks the AI for good)."""
    now = now or _now()
    rec = _read(_limit_path(root))
    if not isinstance(rec, dict):
        return None
    try:
        until = dt.datetime.fromisoformat(str(rec.get("until")).replace("Z", "+00:00"))
    except ValueError:
        return None
    if until.tzinfo is None or now >= until or until > now + dt.timedelta(days=8):
        return None
    return rec


def _trip(root: str, cfg: dict, agent_id: str, why: str, now: dt.datetime) -> dict:
    reset = parse_reset(why, now)
    until = reset or now + dt.timedelta(minutes=float(cfg["usage_limit_pause_min"]))
    rec = {"at": _iso(now), "until": _iso(until), "resets_at": _iso(reset) if reset else None,
           "why": why[:300], "agent_id": agent_id, "ticket": "AK-80"}
    try:
        _write(_limit_path(root), rec)
    except OSError:
        pass
    return rec


# ------------------------------------------------------------------- CLI ----
MIN_EXE_BYTES = 1_000_000     # AK-185: the real claude.exe is ~380 MB; a half-finished npm update leaves a 500-byte text stub


def runnable(path: str) -> tuple[bool, str]:
    """AK-185: does this file look like a program Windows can start? A 500-byte text placeholder
    ("claude native binary not installed ... postinstall did not run") passed os.path.exists and failed
    every AI job for 10 hours on 8 Dec. Cheap checks only: size, and the 'MZ' header of a Windows program."""
    try:
        size = os.path.getsize(path)
        if path.lower().endswith(".exe"):
            with open(path, "rb") as f:
                if f.read(2) != b"MZ":
                    return False, f"not a program ({size} bytes, no Windows program header)"
        if size < MIN_EXE_BYTES:
            return False, f"too small to be the real program ({size} bytes)"
    except OSError as e:
        return False, f"can't be read ({type(e).__name__})"
    return True, ""


def claude_candidates() -> list[str]:
    """Every claude.exe that looks runnable, best first (not the npm .cmd shim: JSON arguments do not
    survive cmd.exe quoting). AI_CLAUDE_BIN, when set, is the only candidate.
    Order: the npm package's bin/claude.exe, the npm platform package's claude.exe (the real program an
    unfinished update leaves unused: AK-185), then the native installer's ~/.local/bin/claude.exe."""
    env = os.environ.get("AI_CLAUDE_BIN")
    if env:
        return [env] if os.path.exists(env) else []
    cands = []
    for c in [shutil.which("claude"), os.path.join(os.environ.get("APPDATA") or "", "npm", "claude.cmd")
              if os.environ.get("APPDATA") else None]:
        if not c or not os.path.exists(c):
            continue
        if c.lower().endswith((".cmd", ".bat")):
            pkg = os.path.join(os.path.dirname(c), "node_modules", "@anthropic-ai", "claude-code")
            cands += [os.path.join(pkg, "bin", "claude.exe"),
                      os.path.join(pkg, "node_modules", "@anthropic-ai", "claude-code-win32-x64", "claude.exe"),
                      os.path.join(os.path.dirname(c), "node_modules", "@anthropic-ai", "claude-code-win32-x64",
                                   "claude.exe")]
        else:
            cands.append(c)
    cands.append(os.path.expanduser("~/.local/bin/claude.exe"))
    out, seen = [], set()
    for c in cands:
        k = os.path.normcase(os.path.abspath(c))
        if k in seen or not os.path.isfile(c):
            continue
        seen.add(k)
        if runnable(c)[0]:
            out.append(c)
    return out


def find_claude() -> str | None:
    """The best runnable claude.exe, or None."""
    c = claude_candidates()
    return c[0] if c else None


def build_cmd(exe: str, brief: str, schema: dict, model: str, max_turns: int, has_files: bool) -> list[str]:
    # stream-json (AK-86): the stream carries the plan's rate_limit_event (account-wide 5-hour and weekly use),
    # which usage_governor records; the last line is the same result envelope "json" gives.
    return [exe, "-p", "--output-format", "stream-json", "--verbose",
            "--tools", "Read" if has_files else "",
            "--restricted", "--strict-mcp-config", "--setting-sources", "",
            "--disable-slash-commands", "--no-session-persistence", "--permission-prompts", "none",
            "--model", model, "--max-turns", str(max_turns),
            "--system-prompt", brief, "--json-schema", json.dumps(schema)]


# --------------------------------------------------------------- memory ----
# Windows-only, via ctypes (no psutil, no extra processes): free RAM, our child's process tree and
# its working set. Elsewhere these return None and the guards are skipped.
def free_mb() -> int | None:
    """Available physical memory in MB (free + zero + standby), or None off Windows."""
    m = mem_status()
    return None if m is None else m["avail_mb"]


def mem_status() -> dict | None:
    """{"avail_mb": Available physical MB, "commit_mb": commit headroom MB}, or None off Windows.
    Raises OSError if the Windows call fails (the caller treats that as "can't tell": no job)."""
    if os.name != "nt":
        return None
    import ctypes

    class MS(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    m = MS()
    m.dwLength = ctypes.sizeof(MS)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
        raise OSError("GlobalMemoryStatusEx failed")
    # ullAvailPageFile is the commit headroom: commit limit (RAM + page file) minus commit charge
    return {"avail_mb": int(m.ullAvailPhys // 2**20), "commit_mb": int(m.ullAvailPageFile // 2**20)}


def read_mem(probe=None) -> tuple[dict | None, str]:
    """-> ({"avail_mb", "commit_mb"|None} or None when there is no probe on this OS, problem).
    probe may return a dict, a bare int (Available MB) or None, or raise."""
    probe = probe or mem_status
    try:
        m = probe()
    except Exception as e:                       # a broken probe never lets a job start blind
        return None, f"memory check failed ({type(e).__name__}); no job started"
    if m is None:
        return None, ""
    if isinstance(m, bool) or not isinstance(m, (int, float, dict)):
        return None, f"memory check returned {type(m).__name__}; no job started"
    if not isinstance(m, dict):
        m = {"avail_mb": m, "commit_mb": None}
    a, c = m.get("avail_mb"), m.get("commit_mb")
    if not isinstance(a, (int, float)) or isinstance(a, bool) or a < 0 or (
            c is not None and (not isinstance(c, (int, float)) or isinstance(c, bool) or c < 0)):
        return None, "memory check returned nonsense; no job started"
    return {"avail_mb": int(a), "commit_mb": None if c is None else int(c)}, ""


# AK-92: once a run finds memory short, its other jobs don't each wait ram_wait_s and log their own skip
# (a reviewer run of 10 posts waited 20 min and logged 10 "failed" checks for one low-memory moment).
# Per process, per root and agent; the next run (wake / hourly catch-up) probes afresh.
MEM_SKIP_S = 600
_mem_skips: dict[tuple[str, str], tuple[float, str]] = {}


def recent_mem_skip(root: str, agent_id: str) -> str:
    """-> why, if this process found memory short for this agent within MEM_SKIP_S, else ""."""
    hit = _mem_skips.get((os.path.abspath(root), agent_id))
    if hit and time.monotonic() - hit[0] < MEM_SKIP_S:
        return hit[1]
    return ""


def note_mem_skip(root: str, agent_id: str, why: str = "") -> None:
    """Record (why) or clear (why="") this run's low-memory skip."""
    key = (os.path.abspath(root), agent_id)
    if why:
        _mem_skips[key] = (time.monotonic(), why)
    else:
        _mem_skips.pop(key, None)


def mem_ok(cfg: dict, probe=None) -> tuple[bool, str, dict | None]:
    """May a job start now? -> (ok, why-not, reading). No probe on this OS -> ok."""
    m, prob = read_mem(probe)
    if prob:
        return False, prob, None
    if m is None:
        return True, "", None
    if m["avail_mb"] < cfg["min_free_mb"]:
        return False, (f"low memory: {m['avail_mb']} MB available, a job needs {cfg['min_free_mb']} MB "
                       f"(it uses ~400 MB)"), m
    if m["commit_mb"] is not None and m["commit_mb"] < cfg["min_commit_mb"]:
        return False, (f"low memory: commit headroom {m['commit_mb']} MB, a job needs "
                       f"{cfg['min_commit_mb']} MB"), m
    return True, "", m


def _proc_table() -> dict[int, int]:
    """pid -> parent pid, from one Toolhelp snapshot."""
    import ctypes
    from ctypes import wintypes

    class PE(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_char * 260)]
    k = ctypes.windll.kernel32
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snap = k.CreateToolhelp32Snapshot(0x2, 0)
    out = {}
    if not snap or snap == wintypes.HANDLE(-1).value:
        return out
    try:
        e = PE()
        e.dwSize = ctypes.sizeof(PE)
        ok = k.Process32First(wintypes.HANDLE(snap), ctypes.byref(e))
        while ok:
            out[e.th32ProcessID] = e.th32ParentProcessID
            ok = k.Process32Next(wintypes.HANDLE(snap), ctypes.byref(e))
    finally:
        k.CloseHandle(wintypes.HANDLE(snap))
    return out


def _tree(root_pid: int, known: set) -> set:
    """Our job's process tree: root + every live descendant (+ ones seen before that are still live)."""
    tab = _proc_table()
    tree = {root_pid} | known
    grew = True
    while grew:
        grew = False
        for pid, ppid in tab.items():
            if ppid in tree and pid not in tree and pid != ppid:
                tree.add(pid)
                grew = True
    return {p for p in tree if p in tab}


def _ws_mb(pid: int) -> float:
    import ctypes
    from ctypes import wintypes

    class PMC(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
    k = ctypes.windll.kernel32
    k.OpenProcess.restype = wintypes.HANDLE
    h = k.OpenProcess(0x1000 | 0x0010, False, pid)
    if not h:
        return 0.0
    try:
        c = PMC()
        c.cb = ctypes.sizeof(PMC)
        if not ctypes.windll.psapi.GetProcessMemoryInfo(wintypes.HANDLE(h), ctypes.byref(c), c.cb):
            return 0.0
        return c.WorkingSetSize / 2**20
    finally:
        k.CloseHandle(wintypes.HANDLE(h))


def _terminate(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes
    k = ctypes.windll.kernel32
    k.OpenProcess.restype = wintypes.HANDLE
    h = k.OpenProcess(0x0001, False, pid)
    if not h:
        return False
    try:
        return bool(k.TerminateProcess(wintypes.HANDLE(h), 1))
    finally:
        k.CloseHandle(wintypes.HANDLE(h))


class _Watch:
    """Samples our job's tree every 0.5 s: peak RAM of the tree, lowest free RAM; kills the job if
    free RAM falls below kill_below_mb. After the job, kills any of OUR descendants left behind."""

    def __init__(self, proc, kill_below_mb, kill_commit_mb=0, probe=None):
        import threading
        self.proc, self.kill_below, self.kill_commit = proc, kill_below_mb, kill_commit_mb
        self.probe = probe or mem_status
        self.pids = set()
        self.peak_mb = 0.0
        m, _ = read_mem(self.probe)
        self.free_min = m["avail_mb"] if m else None
        self.commit_min = m["commit_mb"] if m else None
        self.low_memory = False
        self.why = ""
        self.killed = 0
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)
        if os.name == "nt":
            self._t.start()

    def _run(self):
        while not self._stop.is_set() and self.proc.poll() is None:
            try:
                self.pids = _tree(self.proc.pid, self.pids)
                self.peak_mb = max(self.peak_mb, sum(_ws_mb(p) for p in self.pids))
                if self.check():
                    _kill_tree(self.proc)       # our own job's tree only
                    return
            except Exception:              # the watch must never break the job
                pass
            self._stop.wait(0.5)
        if not self._stop.is_set():          # the job ended: kill what it left behind (it may hold our pipe)
            self.killed += self._reap()

    def check(self) -> bool:
        """One sample. -> True if the job must be killed (memory ran out under it). A failed probe
        is not a reason to kill: the job is already running and the next sample may work."""
        m, _ = read_mem(self.probe)
        if not m:
            return False
        f, c = m["avail_mb"], m["commit_mb"]
        self.free_min = f if self.free_min is None else min(self.free_min, f)
        if c is not None:
            self.commit_min = c if self.commit_min is None else min(self.commit_min, c)
        if self.kill_below and f < self.kill_below:
            self.why = f"available memory fell to {f} MB (kill line {self.kill_below} MB); job killed"
        elif self.kill_commit and c is not None and c < self.kill_commit:
            self.why = f"commit headroom fell to {c} MB (kill line {self.kill_commit} MB); job killed"
        self.low_memory = bool(self.why)
        return self.low_memory

    def _reap(self) -> int:
        n = 0
        try:
            self.pids = _tree(self.proc.pid, self.pids)
            live = _proc_table()
            for pid in self.pids - {self.proc.pid}:
                if pid in live and _terminate(pid):
                    n += 1
            self.pids = set()
        except Exception:
            pass
        return n

    def finish(self) -> int:
        """-> number of leftover processes of ours that were killed."""
        self._stop.set()
        if os.name != "nt":
            return 0
        if self._t.is_alive():
            self._t.join(2)
        return self.killed + self._reap()


def _kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.kill()


def subprocess_runner(cmd: list[str], stdin: str, cwd: str, env: dict, timeout_s: float,
                      kill_below_mb: float = 0, kill_commit_mb: float = 0) -> dict:
    """-> {"rc", "stdout", "stderr", "timed_out", "missing", "peak_mb", "free_mb_min", "low_memory",
    "leftovers_killed"}"""
    try:
        p = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (FileNotFoundError, PermissionError, OSError) as e:
        return {"rc": None, "stdout": "", "stderr": str(e), "timed_out": False, "missing": True}
    w = _Watch(p, kill_below_mb, kill_commit_mb)
    try:
        out, err = p.communicate(stdin, timeout=timeout_s)
        res = {"rc": p.returncode, "stdout": out, "stderr": err, "timed_out": False, "missing": False}
    except subprocess.TimeoutExpired:
        _kill_tree(p)
        try:
            out, err = p.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out, err = "", ""
        res = {"rc": None, "stdout": out or "", "stderr": err or "", "timed_out": True, "missing": False}
    killed = w.finish()
    return res | {"peak_mb": round(w.peak_mb), "free_mb_min": w.free_min, "commit_mb_min": w.commit_min,
                  "low_memory": w.low_memory, "low_memory_why": w.why, "leftovers_killed": killed}


def _parse_result(stdout: str) -> tuple[dict | None, str]:
    """The CLI's JSON envelope -> (envelope, problem)."""
    s = (stdout or "").strip()
    if not s:
        return None, "empty output"
    try:
        env = json.loads(s)
    except ValueError:
        # stream-json: the envelope is the last line of type "result". Newer CLIs (seen 15 Nov 2026, AK-99) print
        # more events AFTER it (a "system"/"task_summary" line), so the last JSON line is not always the result.
        env, last = None, None
        for line in reversed(s.splitlines()):
            try:
                j = json.loads(line)
            except ValueError:
                continue
            last = j if last is None else last
            if isinstance(j, dict) and j.get("type") == "result":
                env = j
                break
        if env is None:
            if last is None:
                return None, "output is not JSON"
            env = last
    if not isinstance(env, dict) or env.get("type") != "result":
        return None, "output is not a claude result"
    return env, ""


def _no_events(stdout: str) -> str:
    """The CLI's own plain-text lines from a stream-json stdout (AK-86). JSON lines are dropped: the
    rate_limit_event always says "rate_limit", and assistant messages may quote anything (an email
    about a "usage limit"), so neither may trip the usage-limit breaker. A refusal shows in the result
    envelope (checked separately), in stderr, or as plain text."""
    return "\n".join(x for x in stdout.splitlines() if not x.lstrip().startswith("{"))


def _answer(env: dict) -> tuple[object, str]:
    if env.get("structured_output") is not None:
        return env["structured_output"], ""
    res = env.get("result")
    if isinstance(res, str):
        s = res.strip()
        if s.startswith("```"):
            s = s.strip("`")
            s = s[s.find("{"):] if "{" in s else s
        try:
            return json.loads(s), ""
        except ValueError:
            a, b = s.find("{"), s.rfind("}")
            if a >= 0 and b > a:
                try:
                    return json.loads(s[a:b + 1]), ""
                except ValueError:
                    pass
    return None, "answer is not JSON"


def run_job(root: str, agent_id: str, job_id: str, brief_path: str, task: str, schema: dict,
            files: dict[str, str] | None = None, check=None, now: dt.datetime | None = None,
            runner=subprocess_runner, exe: str | None = None, mem=None, priority: int | None = None,
            fix=None, max_turns: int | None = None) -> dict:
    """Run one job. files: {name in the job folder: source path}. check(answer) -> [problems]
    adds job-specific validation on top of the schema. fix(answer) -> answer (AK-196) corrects what code can
    correct (a hashtag too many, a title too long) BEFORE check, so a mechanical slip never costs a second
    model call: on 10 Dec 16 writer answers were thrown away and retried for "5 hashtags" alone.

    priority: 1 posting-critical, 2 daily work, 3 can wait (default by agent, usage_governor.PRIORITY).

    Returns {"status": ok|unavailable|capped|off|deferred|usage_limit|refused_model, "ok": bool, "answer": dict|None, "why": str,
             "attempts": n, "model": str, "cost_usd": float, "duration_ms": int}."""
    now = now or _now()
    mem = mem or mem_status
    cfg, _ = config(root)
    model = (cfg.get("models") or {}).get(agent_id) or cfg["model"]
    base = {"agent_id": agent_id, "job_id": job_id, "model": model, "day": local_day(now), "ticket": TICKET}

    def done(status, why, answer=None, attempts=0, cost=0.0, ms=0):
        return {"status": status, "ok": status == "ok", "answer": answer, "why": why, "attempts": attempts,
                "model": model, "cost_usd": round(cost, 6), "duration_ms": ms}

    # the owner's ceiling (14 Nov 2026): no job runs on a model above Opus 5.5, never Fable. A hard stop, checked before
    # anything else, whatever the config says. If the rule itself can't be loaded, nothing runs (fail closed).
    try:
        import g0_ceo_policy
        allowed, refuse_why = g0_ceo_policy.model_allowed(model)
    except Exception as e:  # noqa: BLE001
        allowed, refuse_why = False, f"the model rule could not be loaded ({type(e).__name__})"
    if not allowed:
        log_usage(root, base | {"at": _iso(now), "status": "refused_model", "called": False, "why": refuse_why[:300]})
        return done("refused_model", f"not started: {refuse_why}")

    if not cfg["enabled"]:
        return done("off", "AI is switched off (data/ai_config.json enabled=false or missing)")
    lim = usage_limit_until(root, now)
    if lim:                                         # the plan refused a call: no more calls until it resets
        when = (dt.datetime.fromisoformat(lim["until"].replace("Z", "+00:00")).astimezone(TZ)
                .strftime("%a %H:%M"))
        why = (f"Claude plan usage limit reached at {lim['at']} "
               f"({'resets' if lim.get('resets_at') else 'paused until'} {when}); not started")
        log_usage(root, base | {"at": _iso(now), "status": "usage_limit", "called": False, "why": why,
                                "until": lim["until"]})
        out = done("usage_limit", why)
        out["resets_at"] = lim.get("resets_at")
        return out
    # AK-86: pace against the plan's 5-hour and weekly use (whole account), keeping headroom for the owner and
    # posting-critical work. A deferred job is simply not started; the caller's no-verdict path takes over.
    try:
        import usage_governor as UG
        gate = UG.decide(root, agent_id, priority, now)
    except Exception as e:  # noqa: BLE001  never let the governor stop the business: fail open, say so
        UG, gate = None, {"allow": True, "why": f"usage governor failed ({type(e).__name__}); job allowed"}
    if not gate["allow"]:
        log_usage(root, base | {"at": _iso(now), "status": "deferred", "called": False, "why": gate["why"][:300],
                                "priority": gate.get("priority"), "next_window": gate.get("next_window")})
        try:
            UG.write_state(root, now)
        except Exception:  # noqa: BLE001
            pass
        out = done("deferred", gate["why"])
        out["next_window"] = gate.get("next_window")
        return out
    s = summary(root, now)
    cap = s["cap"]
    mine = (s["by_agent_today"].get(agent_id) or {}).get("runs", 0)
    # the share only bites while another agent also wants AI (asked today or in the last 48 h: the editor runs
    # before the writer each morning, so "today" alone would let it take the whole day again)
    others = any(a != agent_id for a in s["by_agent_today"]) or _others_asked(root, agent_id, now)
    p1 = gate.get("priority") == 1 or priority == 1     # AK-180: posting-critical work has a reserve past the cap
    over = cap["reached_p1"] if p1 else cap["reached"]
    if over or (others and mine >= cap["per_agent"]):
        kind = "governed ceiling" if cap["governed"] else "fixed cap, " + cap["why"]
        if over and p1:
            why = (f"daily AI cap reached, and its posting-critical reserve too ({s['today']['runs']}/{cap['p1_runs']} "
                   f"runs, ${s['today']['cost_usd']:.2f}/${cap['p1_cost_usd']:.2f} list-price; {kind})")
        elif over:
            why = (f"daily AI cap reached ({s['today']['runs']}/{cap['runs']} runs, "
                   f"${s['today']['cost_usd']:.2f}/${cap['cost_usd']:.2f} list-price; {kind})")
        else:
            why = (f"{agent_id} used its share of today's AI runs ({mine}/{cap['per_agent']}; {kind}); "
                   "the rest is kept for the other agents")
        log_usage(root, base | {"at": _iso(now), "status": "capped", "called": False, "why": why})
        return done("capped", why)
    try:
        with open(brief_path, encoding="utf-8") as f:
            brief = f.read()
    except OSError as e:
        log_usage(root, base | {"at": _iso(now), "status": "unavailable", "called": False,
                                "why": f"role brief missing: {e}"})
        return done("unavailable", f"role brief missing: {os.path.basename(brief_path)}")
    alternates = []                  # AK-185: one start-failure retry with the resolver's next candidate
    if not exe:
        cands = claude_candidates()
        exe, alternates = (cands[0], cands[1:]) if cands else (None, [])
    if not exe:
        log_usage(root, base | {"at": _iso(now), "status": "unavailable", "called": False,
                                "why": "claude CLI not found"})
        return done("unavailable", "claude CLI not found (set AI_CLAUDE_BIN or install Claude Code)")
    for name, src in (files or {}).items():
        if not os.path.isfile(src):
            log_usage(root, base | {"at": _iso(now), "status": "unavailable", "called": False,
                                    "why": f"input file missing: {name}"})
            return done("unavailable", f"input file missing: {name}")

    ok, why, m = mem_ok(cfg, mem)
    prior = recent_mem_skip(root, agent_id)
    if prior and not ok:                            # still short in this run: no 2-min wait, no new skip row
        return done("unavailable", f"{why or prior}; not retried in this run (the next catch-up tries again)")
    if ok:
        note_mem_skip(root, agent_id)               # memory came back: forget the earlier skip
    waited = 0.0
    while not ok and m is not None and waited < cfg["ram_wait_s"]:
        time.sleep(15)                              # someone else is using the RAM: give it a moment
        waited += 15
        ok, why, m = mem_ok(cfg, mem)
    if not ok:
        if m is not None:                           # real shortage (not a broken probe): remember it for this run
            note_mem_skip(root, agent_id, why)
        log_usage(root, base | {"at": _iso(now), "status": "low_memory", "called": False, "why": why,
                                "free_mb_before": (m or {}).get("avail_mb"),
                                "commit_mb_before": (m or {}).get("commit_mb")})
        return done("unavailable", why)
    env = {k: v for k, v in os.environ.items() if k not in STRIP_ENV}
    # AK-200: a batched job reads one file per item, so it may ask for more turns (never fewer than the default)
    turns = max(int(cfg["max_turns"]), int(max_turns or 0))
    cmd = build_cmd(exe, brief, schema, model, turns, bool(files))
    if not acquire(root, cfg["lock_wait_s"], cfg["timeout_s"] + 120):
        log_usage(root, base | {"at": _iso(now), "status": "unavailable", "called": False,
                                "why": "another AI job held the lock too long"})
        return done("unavailable", "another AI job is still running; try the next run")
    total_cost, total_ms, why, attempts = 0.0, 0, "", 0
    called_any = False
    try:
        attempt, start_retry = 0, False
        while attempt < 2:
            if not start_retry:
                attempt += 1
            start_retry = False
            attempts = attempt
            job_dir = tempfile.mkdtemp(prefix="ai_job_")
            try:
                for name, src in (files or {}).items():
                    shutil.copyfile(src, os.path.join(job_dir, name))
                prompt = task if attempt == 1 else (
                    task + f"\n\nYour previous answer was rejected: {why}. Answer again with JSON that "
                           "matches the schema exactly.")
                t0 = time.monotonic()
                free_before = (read_mem(mem)[0] or {}).get("avail_mb")
                called_any = True
                if runner is subprocess_runner:
                    r = runner(cmd, prompt, job_dir, env, cfg["timeout_s"], cfg["kill_below_mb"],
                               cfg["kill_commit_mb"])
                else:
                    r = runner(cmd, prompt, job_dir, env, cfg["timeout_s"])
                ms = int((time.monotonic() - t0) * 1000)
            finally:
                shutil.rmtree(job_dir, ignore_errors=True)
            total_ms += ms
            row = base | {"at": _iso(_now()), "attempt": attempt, "duration_ms": ms, "called": True,
                          "run_id": uuid.uuid4().hex[:12], "free_mb_before": free_before,
                          "peak_mb": r.get("peak_mb"), "free_mb_min": r.get("free_mb_min"),
                          "commit_mb_min": r.get("commit_mb_min"),
                          "leftovers_killed": r.get("leftovers_killed")}
            if r.get("low_memory"):
                note_mem_skip(root, agent_id, "memory ran short during an AI job")
                log_usage(root, row | {"status": "low_memory",
                                       "why": r.get("low_memory_why") or
                                       f"available memory fell below {cfg['kill_below_mb']} MB; job killed"})
                return done("unavailable", "job killed: " + (r.get("low_memory_why") or f"available memory fell below {cfg['kill_below_mb']} MB"),
                            attempts=attempt, ms=total_ms)
            if r.get("missing"):
                # AK-185: keep what Windows said and which file it was (8 Dec: 90 failures, cause unknown)
                err = " ".join(str(r.get("stderr") or "").split())[:300]
                log_usage(root, row | {"status": "unavailable", "called": False, "why": "claude CLI failed to start",
                                       "stderr": err, "exe": exe, "start_failed": True})
                if alternates:              # one retry with the other copy; not counted as an answer attempt
                    exe = alternates.pop(0)
                    cmd = build_cmd(exe, brief, schema, model, turns, bool(files))
                    alternates = []
                    start_retry = True
                    continue
                return done("unavailable", f"claude CLI failed to start: {err[:120]}",
                            attempts=attempt, ms=total_ms)
            if r.get("timed_out"):
                log_usage(root, row | {"status": "timeout", "why": f"no answer within {cfg['timeout_s']} s"})
                return done("unavailable", f"AI timed out after {cfg['timeout_s']} s", attempts=attempt,
                            cost=total_cost, ms=total_ms)
            if UG is not None and r.get("stdout"):
                UG.record_stream(root, r["stdout"], now=now)   # the plan's own usage figures, account-wide (AK-86)
            envlp, prob = _parse_result(r.get("stdout", ""))
            u = (envlp or {}).get("usage") or {}
            cost = float((envlp or {}).get("total_cost_usd") or 0)
            total_cost += cost
            row |= {"cost_usd": round(cost, 6), "input_tokens": int(u.get("input_tokens") or 0)
                    + int(u.get("cache_creation_input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0),
                    "output_tokens": int(u.get("output_tokens") or 0), "num_turns": (envlp or {}).get("num_turns")}
            if not prob and (envlp.get("is_error") or envlp.get("subtype") != "success"):
                prob = f"claude reported {envlp.get('subtype')}: {str(envlp.get('result') or '')[:120]}"
            if not prob and r.get("rc") not in (0, None):
                prob = f"claude exited {r.get('rc')}"
            if prob:                                # the CLI itself failed: was it the plan's limit?
                res_txt = (envlp or {}).get("result")
                cli = " ".join(x for x in (res_txt if isinstance(res_txt, str) else "",
                                           "" if envlp else _no_events(r.get("stdout") or ""),
                                           r.get("stderr") or "") if x)
                cli = " ".join(cli.split())
                if is_usage_limit(cli):
                    lim = _trip(root, cfg, agent_id, cli, now)
                    why = f"Claude plan usage limit reached: {cli[:160]}"
                    log_usage(root, row | {"status": "usage_limit", "called": False, "reached_cli": True,
                                           "why": why, "until": lim["until"], "resets_at": lim["resets_at"]})
                    out = done("usage_limit", why, attempts=attempt, cost=total_cost, ms=total_ms)
                    out["resets_at"] = lim["resets_at"]
                    return out                      # never retried: the next call would be refused too
            answer = None
            if not prob:
                answer, prob = _answer(envlp)
            if not prob:
                errs = validate(answer, schema)
                if not errs and fix:
                    try:
                        answer = fix(answer)
                    except Exception as e:  # noqa: BLE001  a broken fixer never loses the answer: check decides
                        errs = []
                        row["fix_error"] = f"{type(e).__name__}"
                if not errs and check:
                    errs = list(check(answer) or [])
                prob = "; ".join(errs[:4])
            if not prob:
                log_usage(root, row | {"status": "ok"})
                return done("ok", "", answer, attempt, total_cost, total_ms)
            if not envlp:
                prob += f" (rc={r.get('rc')}, stderr: {(r.get('stderr') or '').strip()[:120]})"
            why = prob
            log_usage(root, row | {"status": "invalid", "why": prob[:300]})
        return done("unavailable", f"AI answer invalid twice: {why[:200]}", attempts=attempts,
                    cost=total_cost, ms=total_ms)
    finally:
        if called_any and cfg["min_gap_s"]:
            time.sleep(cfg["min_gap_s"])          # let the machine settle before the next job
        release(root)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["usage", "check"])
    ap.add_argument("--root", default=REPO)
    a = ap.parse_args(argv)
    if a.cmd == "check":
        exe = find_claude()
        print(exe or "claude CLI not found")
        return 0 if exe else 1
    print(json.dumps(write_summary(a.root), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
