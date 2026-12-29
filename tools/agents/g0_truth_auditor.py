"""G0 Truth Auditor (AK-50): cross-checks every claim the dashboard shows against reality.

Code only, no AI, stdlib only. Runs every 15 minutes from Windows Task Scheduler
("KDP Truth Auditor"), so it works whether or not Claude is open.

    python tools/agents/g0_truth_auditor.py                 # audit the folder this file lives in
    python tools/agents/g0_truth_auditor.py --root C:\\path  # audit another checkout
    python tools/agents/g0_truth_auditor.py --print          # also print a short summary

Writes (atomically):
    data/truth/report.json            every finding (schema in docs/research/g0_truth_auditor.md)
    data/state/g0_truth_auditor.json  its agent state, with the trust score
    data/needs/g0_truth_auditor.json  only the contradictions the owner alone can fix

Rules it never breaks:
  * read-only everywhere except its own three files;
  * only looks at Task Scheduler tasks named KDP*; never PRV-* (the owner's private system);
  * never probes port 8765 (the private dashboard);
  * reads .env key NAMES only, never prints or stores a value (the Jira token is used only
    for an Authorization header on a read-only GET);
  * a check that cannot run is "unknown", never "pass". Unknown lowers the trust score.
"""
from __future__ import annotations

import argparse
import ast
import base64
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import owner_answers as fa  # noqa: E402  AK-52: one meaning of 'answered' for agents and auditor
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    import worklog  # noqa: E402  AK-82: the Work & fixes log
except Exception:  # the auditor must still run without it; the check then reports UNKNOWN
    worklog = None

AGENT_ID = "g0_truth_auditor"
TICKET = "AK-50"
SCHEMA = "g0.truth_report/v1"
HERE = Path(__file__).resolve().parents[2]
UTC = dt.timezone.utc
PRIVATE_PORT = 8765
DASH_MARKER = "kdp-dashboard-ak14"
DASH_PAGES = ["today", "needs", "workflow", "agents", "books"]
PAGE_LIMIT_S = 10.0     # a page slower than this is a finding; the browser feels broken
PAGE_SLOW_S = 4.0
STATUSES = ["LIVE", "PARTLY BUILT", "WAITING", "BEING BUILT", "NOT BUILT YET"]
REQUIRED_STATE_KEYS = ["agent_id", "status", "reason", "last_run"]
SEVERITY_COST = {"critical": 30, "high": 8, "medium": 3, "low": 1, "info": 0}
CHECK_CAP = 30          # one noisy check can cost at most this many points
UNKNOWN_COST = 5
OWN_PERIOD_H = 0.25
SITE_URL = "https://www.kettleandcrayon.com/"
LIVE_SITE_CHECK = True   # tests switch the network fetch off

# Every KDP task the business relies on. A missing one is a finding.
EXPECTED_TASKS = [
    "KDP Desk Lead daily", "KDP Trend Watcher", "KDP Keyword Scout", "KDP Backlog Builder",
    "KDP Book factory daily", "KDP weekly rank sampler", "KDP Truth Auditor",
    "KDP Dashboard autostart", "KDP Dashboard watchdog", "KDP G7 sales daily",
]
# Script file -> the agent whose state it refreshes (when the stem isn't the agent_id).
SCRIPT_AGENT = {"book_factory": "g0_book_factory", "sample_archive": None, "dashboard": None,
                "dashboard_keeper": None, "brand_kit": "g6_brand_kit"}
# Agents refreshed as a side effect of another scheduled agent: agent -> the agent that runs it.
RUN_BY = {"g0_verifier": "g0_desk_lead"}
# Runner scripts with no state of their own -> the agents they run on their schedule (AK-56).
RUNNER_AGENTS = {"g7_daily": ["g7_outcome_sampler", "g7_scorekeeper", "g7_threshold_tuner"]}
# AK-56 wiring rule. Showing an agent, checking it or restarting the page is not running it.
NOT_TRIGGERS = {"dashboard", "dashboard_keeper", AGENT_ID}
WIRED_STATUSES = ("LIVE", "WAITING")
# One-off tools that are correctly run by hand. Each is still reported (as info) with its reason, so
# the exemption stays visible; keep this list tiny and say why.
ON_DEMAND = {"g6_brand_kit": "a one-off: the brand kit was made once and uploaded; re-run by hand only "
                             "when the brand changes (python tools/brand_kit.py)"}
# Task result codes that are not failures.
RESULT_OK = {0: "ran OK", 0x41301: "running now", 0x41303: "has not run yet", 0x41325: "queued"}
RESULT_TEXT = {0x41306: "the last run was stopped (by a user or by its time limit)",
               0x8007010B: "its 'Start in' folder is invalid", 0x80070002: "a file it needs was not found",
               1: "the script exited with an error", 2: "the script exited with an error (2)"}
# Words in a state's text that claim the owner's accounts are not set up.
NOT_CONNECTED = re.compile(r"\b(accounts? (are |is )?not (yet )?connected|until your accounts are connected|"
                           r"no accounts|accounts? not created( yet)?)\b", re.I)
NOT_BUILT = re.compile(r"\bnot built( yet)?\b", re.I)
# Service word in a state's text -> the .env key name that proves it is set up.
SERVICE_KEYS = {"canopy": "CANOPY_KEY", "cloudflare": "CF_API_TOKEN", "buffer": "BUFFER_API_KEY",
                "jira": "JIRA_API_TOKEN"}
NEEDS_KEY = re.compile(r"\b(needs?|waits? (on|for)|waiting for|missing)\b[^.;]{0,40}?\b(canopy|cloudflare|buffer|jira)\b"
                       r"[^.;]{0,25}\b(key|token|account)\b", re.I)
STOP = {"the", "and", "for", "your", "with", "that", "this", "from", "into", "then", "once", "about",
        "owner", "claude", "kettle", "crayon", "after", "before", "when", "will", "make", "made", "only"}
# Dashboard text phrases that state a fact; if written as literals they are not read from data.
DASH_PHRASES = re.compile(r"(not built yet|not created yet|no accounts|not connected|nothing (is )?posted|"
                          r"not (yet )?installed)", re.I)
# Words in a hard-coded dashboard line -> the agent whose real state it talks about.
DASH_TOPICS = [("backlog", "g1_backlog"), ("buffer", "g6_publishers"), ("publisher", "g6_publishers"),
               ("account", "g6_publishers"), ("coordinator", "g6_coordinator"), ("posts published", "g6_coordinator"),
               ("art generator", "g4_art_generator"), ("content writer", "g6_content_writer")]


# --------------------------------------------------------------------------- helpers

def utcnow() -> dt.datetime:
    return dt.datetime.now(UTC)


def iso(t: dt.datetime | None) -> str | None:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


def parse_time(v) -> dt.datetime | None:
    if not isinstance(v, str) or not v.strip():
        return None
    try:
        t = dt.datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return None if t.year < 2000 else t.astimezone(UTC)


def ago(t: dt.datetime | None, now: dt.datetime) -> str:
    if not t:
        return "never"
    s = (now - t).total_seconds()
    if s < 0:
        return f"{-s / 3600:.1f} h in the FUTURE"
    if s < 5400:
        return f"{s / 60:.0f} min ago"
    if s < 172800:
        return f"{s / 3600:.0f} h ago"
    return f"{s / 86400:.0f} days ago"


def read_json(p: Path):
    """(data, error). Never raises."""
    try:
        return json.loads(p.read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, "missing"
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as ex:
        return None, f"unreadable ({type(ex).__name__})"


def write_atomic(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def env_names(root: Path) -> set[str]:
    """Key NAMES in .env whose value is non-empty. Values are read only to tell empty from set."""
    names = set()
    try:
        for line in (root / ".env").read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            if v and not v.lower().startswith(("your", "<", "xxx", "changeme", "paste")):
                names.add(k.strip().removeprefix("export ").strip())
    except OSError:
        pass
    return names


def words(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z]{4,}", (text or "").lower()):
        if w in STOP:
            continue
        for suf in ("ing", "es", "s", "ed"):
            if w.endswith(suf) and len(w) - len(suf) >= 4:
                w = w[: -len(suf)]
                break
        out.add(w)
    return out


def hours_from_iso_duration(s: str | None) -> float | None:
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", s or "")
    if not m or not any(m.groups()):
        return None
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return d * 24 + h + mi / 60 + se / 3600


# --------------------------------------------------------------------------- the audit

class Audit:
    def __init__(self, root: Path, now: dt.datetime, dash_port: int, tasks: list | None,
                 tasks_error: str | None, jira: dict | None, jira_error: str | None):
        self.root, self.now, self.dash_port = root, now, dash_port
        self.tasks, self.tasks_error = tasks, tasks_error
        self.jira, self.jira_error = jira, jira_error
        self.findings: list[dict] = []
        self.checks: list[dict] = []
        self.states: dict[str, dict] = {}
        self.wiring: dict[str, str] | None = None  # agent_id -> how it gets run; None = could not be traced
        self.env = env_names(root)

    # ---- bookkeeping
    def find(self, check, subject, claim, real, severity, owner, fix, evidence=None):
        fid = hashlib.sha1(f"{check}|{subject}|{claim}".encode()).hexdigest()[:10]
        self.findings.append({"id": f"{check}-{fid}", "check": check, "subject": subject, "claim": claim,
                              "real": real, "severity": severity, "fix_owner": owner, "fix": fix,
                              "evidence": evidence or []})

    def run_check(self, name, fn):
        before = len(self.findings)
        try:
            note = fn()
            status = "unknown" if isinstance(note, str) and note.startswith("UNKNOWN:") else None
        except Exception as ex:  # a broken check must never look like a pass
            note, status = f"UNKNOWN: the check itself crashed ({type(ex).__name__}: {ex})", "unknown"
            self.find(name, AGENT_ID, f"the {name} check ran", f"it crashed: {type(ex).__name__}",
                      "high", "lead", "Fix the Truth Auditor (tests/test_g0_truth_auditor.py).")
        n = len(self.findings) - before
        status = status or ("fail" if any(f["severity"] != "info" for f in self.findings[before:]) else "pass")
        self.checks.append({"name": name, "status": status, "findings": n,
                            "note": (note or "").removeprefix("UNKNOWN: ")})

    # ---- 1. data contract + freshness inputs
    def load_states(self):
        d = self.root / "data" / "state"
        files = sorted(d.glob("*.json")) if d.is_dir() else []
        if not files:
            return "UNKNOWN: no data/state/*.json files to check"
        for p in files:
            aid = p.stem
            data, err = read_json(p)
            if err or not isinstance(data, dict):
                self.find("contract", aid, f"{p.name} is a valid agent state", f"the file is {err or 'not a JSON object'}",
                          "high", aid, "The agent must rewrite its state file (atomically). The dashboard shows it as NOT YET CHECKED.",
                          [f"data/state/{p.name}"])
                continue
            self.states[aid] = data
            missing = [k for k in REQUIRED_STATE_KEYS if k not in data]
            if missing:
                self.find("contract", aid, "state has the contract's fields", f"missing: {', '.join(missing)}",
                          "medium", aid, "Add the missing fields (docs/AGENT-CONTRACT.md).", [f"data/state/{p.name}"])
            if data.get("status") not in STATUSES:
                self.find("contract", aid, f"status is one of {STATUSES}", f"status is {data.get('status')!r}",
                          "medium", aid, "Use a contract status.", [f"data/state/{p.name}"])
            lr = parse_time(data.get("last_run"))
            if data.get("last_run") and not lr:
                self.find("contract", aid, "last_run is a time", f"last_run is {data.get('last_run')!r}", "medium", aid,
                          "Write last_run as ISO 8601 UTC.", [f"data/state/{p.name}"])
            if lr and (lr - self.now).total_seconds() > 600:
                self.find("contract", aid, f"last run {iso(lr)}", f"that is {ago(lr, self.now)}", "medium", aid,
                          "Write last_run in UTC (it looks like local time marked as UTC, or a wrong clock).",
                          [f"data/state/{p.name}"])
        return f"{len(files)} state files read, {len(self.states)} valid"

    # ---- 2. freshness against the schedule
    def schedules(self) -> dict[str, tuple[float, str]]:
        """agent_id -> (period hours, where the period comes from)."""
        out: dict[str, tuple[float, str]] = {AGENT_ID: (OWN_PERIOD_H, "every 15 min (its own task)")}
        for t in self.tasks or []:
            period = task_period_h(t)
            if not period:
                continue
            for a in t.get("actions") or []:
                for m in re.finditer(r"([\w\-]+)\.py", f"{a.get('execute') or ''} {a.get('arguments') or ''}"):
                    stem = m.group(1)
                    aid = SCRIPT_AGENT.get(stem, stem)
                    if aid and aid in self.states:
                        out[aid] = (period, f"task '{t['name']}'")
                    for aid in RUNNER_AGENTS.get(stem, []):
                        if aid in self.states:
                            out[aid] = (period, f"task '{t['name']}'")
        for aid, runner in RUN_BY.items():
            if runner in out and aid in self.states:
                out[aid] = (out[runner][0], f"run by {runner}")
        return out

    def check_freshness(self):
        if not self.states:
            return "UNKNOWN: no readable state files"
        sched = self.schedules()
        n = 0
        for aid, (period, src) in sched.items():
            st = self.states.get(aid)
            if not st:
                continue
            n += 1
            lr = parse_time(st.get("last_run"))
            warn_h, err_h = period * 1.5 + 1, period * 3 + 2   # dbt-style warn_after / error_after
            age_h = (self.now - lr).total_seconds() / 3600 if lr else None
            if age_h is None or age_h > warn_h:
                sev = "high" if age_h is None or age_h > err_h else "medium"
                self.find("freshness", aid, f"{st.get('name') or aid}: {st.get('status')} - {st.get('reason', '')}"[:200],
                          f"not checked since {iso(lr) or 'ever'} ({ago(lr, self.now)}); it should run {src}, "
                          f"every {fmt_h(period)}", sev, "lead",
                          "Look at the task's last result and the agent's log; re-run it.", [f"data/state/{aid}.json"])
        return f"{n} scheduled agents checked against their schedule"

    # ---- AK-82: work that lives only in chat. Every merge needs a plain note; a "doing" note must not go quiet.
    def check_work_log(self):
        if worklog is None:
            return "UNKNOWN: tools/worklog.py could not be loaded"
        if not (self.root / ".git").exists() and not worklog.path_of(self.root).exists():
            return "this folder has no code history and no work log, so there is nothing to compare"
        g = worklog.gaps(self.root, self.now)
        if g["git_note"]:
            return f"UNKNOWN: {g['git_note']}, so merges can't be compared with the work log"
        if g["unnoted"]:
            n = len(g["unnoted"])
            self.find("work_log", "g0_lead_session", "every merge has a plain note on the dashboard's Work & fixes",
                      f"{n} merge(s) have none: " + "; ".join(f"{i['ticket'] or '?'} {i['what'][:60]}" for i in g["unnoted"][:4]),
                      "medium", "lead", "Run: python tools/worklog.py add --ticket AK-NN --status done --what \"...\" --why \"...\" "
                      "(python tools/worklog.py check lists them).", ["data/worklog.jsonl"])
        for i in g["quiet"][:5]:
            self.find("work_log", i.get("ticket") or "work log", f"being worked on: {i['what'][:100]}",
                      "nothing new was written for 2 days; it may have stopped or be finished", "medium", "lead",
                      "Update the note (same --id) to done or waiting, or say what is holding it.", ["data/worklog.jsonl"])
        if g["bad"]:
            self.find("work_log", "data/worklog.jsonl", "every line of the work log is readable", f"{g['bad']} damaged line(s)",
                      "medium", "lead", "Remove or repair the damaged lines.", ["data/worklog.jsonl"])
        return f"{len(g['unnoted'])} merge(s) without a note, {len(g['quiet'])} quiet 'doing' note(s)"

    # ---- AK-72: posts about to go out whose picture or video is not on the website
    def check_post_media(self):
        p = self.root / "data" / "g6" / "media_check.json"
        if not p.exists():
            return "no media check has run yet (nothing has been due to post)"
        d, _err = read_json(p)
        if not isinstance(d, dict) or "ok" not in d:
            self.find("post_media", "g6_coordinator", "post media was checked before sending",
                      "data/g6/media_check.json is unreadable", "high", "lead",
                      "Run python tools/agents/g6_golive.py daily --dry-run and read its output.",
                      ["data/g6/media_check.json"])
            return "media check file unreadable"
        at = parse_time(d.get("checked_at"))
        if at is None or (self.now - at).total_seconds() > 36 * 3600:
            self.find("post_media", "g6_coordinator", "post media is checked on every go-live run",
                      f"last checked {iso(at) or 'never'} ({ago(at, self.now)})", "medium", "lead",
                      "Check that the marketing coordinator task ran.", ["data/g6/media_check.json"])
        miss = d.get("missing") or []
        if d.get("ok") is not True:
            first = miss[0] if miss and isinstance(miss[0], dict) else {}
            self.find("post_media", "g6_coordinator",
                      "posts due in the next 72 h can be sent",
                      (f"{len(miss)} post(s) can't: their media is not on the website after a redeploy "
                       f"({d.get('deployed') or 'no deploy'}). First: {first.get('post_id', '?')}: {first.get('why', d.get('error', '?'))}")[:400],
                      "critical", "lead",
                      "Run python tools/agents/g6_brand_site.py deploy, then g6_golive.py daily.",
                      ["data/g6/media_check.json"])
        return f"{d.get('due', 0)} post(s) due within 72 h; {len(miss)} without public media"

    # ---- AK-72: is the content actually flowing? (built is not wired, for data instead of agents)
    RUNWAY_DAYS = 3          # a live book should always have at least this many days of drafted posts ahead
    UNUSED_AFTER_H = 48      # a finished picture or video nobody has planned a post for, after this long

    def check_content_flow(self):
        """On 13 Nov 2026 next week's plan was being written and nothing turned it into posts, and
        11 new pictures and videos sat unused. the owner found out by asking. Two facts catch that:
        every live book has drafted posts for the days ahead, and every finished asset is used by
        some post (or is new)."""
        books = sorted((self.root / "out").glob("*/marketing/manifest.json")) if (self.root / "out").is_dir() else []
        live = [m for m in books if (m.parent.parent / "live.json").exists()]
        if not live:
            return "no live book yet, so no posts are expected"
        today = self.now.date()
        for m in live:
            slug = m.parent.parent.name
            man, _e1 = read_json(m)
            doc, _e2 = read_json(m.parent / "posts" / "posts.json")
            posts = [p for p in (doc.get("posts") or []) if isinstance(p, dict)] if isinstance(doc, dict) else None
            if posts is None or not isinstance(man, dict) or not isinstance(man.get("assets"), list):
                self.find("content_flow", slug, "the live book's posts and assets can be read",
                          "posts.json or manifest.json is missing or unreadable", "high", "lead",
                          "Open out/<book>/marketing and check both files.", [f"out/{slug}/marketing"])
                continue
            dates = []
            for p0 in posts:
                try:
                    dates.append(dt.date.fromisoformat(str(p0.get("date"))[:10]))
                except ValueError:
                    pass
            last = max(dates) if dates else None
            ahead = (last - today).days if last else -1
            if ahead < self.RUNWAY_DAYS:
                self.find("content_flow", slug, "a live book always has posts drafted for the days ahead",
                          (f"the last drafted post is dated {last}; that is {max(ahead, 0)} day(s) ahead, fewer than "
                           f"{self.RUNWAY_DAYS}" if last else "no post has a date at all"),
                          "critical" if ahead < 1 else "high", "lead",
                          "Run python tools/agents/g6_golive.py perf (it plans and drafts the next week), then check "
                          "why the 'KDP Performance Reader' task did not.", [f"out/{slug}/marketing/posts/posts.json"])
            used = {p0.get("asset_variant_id") for p0 in posts}
            idle = []
            for a0 in man["assets"]:
                if not isinstance(a0, dict) or a0.get("variant_id") in used:
                    continue
                f = m.parent / str(a0.get("path", "")).replace("\\", "/")
                try:
                    age_h = (self.now.timestamp() - f.stat().st_mtime) / 3600
                except OSError:
                    continue
                if age_h >= self.UNUSED_AFTER_H:
                    idle.append(str(a0.get("path", "")).replace("\\", "/"))
            if idle:
                self.find("content_flow", slug, "every finished picture and video is used by a post",
                          f"{len(idle)} made more than {self.UNUSED_AFTER_H} h ago are in no post: "
                          + ", ".join(idle[:4]) + (" ..." if len(idle) > 4 else ""), "medium", "lead",
                          "Check the next week's drafts include them; if a format is left out on purpose, the "
                          "Creative Director's brief must say why (skipped_assets).", [f"out/{slug}/marketing/manifest.json"])
        return f"{len(live)} live book(s) checked for posts ahead and unused assets"

    # ---- AK-72: the list the dashboard shows content from must be complete and fresh
    def check_content_index(self):
        """the owner: "the dashboard should never miss any content". The dashboard reads
        data/g6/content_index.json, so that file must list every asset in every book's manifest,
        and must have been rebuilt after the newest asset or post file changed."""
        books = sorted((self.root / "out").glob("*/marketing/manifest.json")) if (self.root / "out").is_dir() else []
        if not books:
            return "no book has marketing content yet"
        p = self.root / "data" / "g6" / "content_index.json"
        idx, _e = read_json(p)
        if not isinstance(idx, dict) or not isinstance(idx.get("books"), list):
            self.find("content_index", "g6_coordinator", "the dashboard's content list exists",
                      "data/g6/content_index.json is missing or unreadable", "high", "lead",
                      "Run python tools/agents/g6_golive.py index", ["data/g6/content_index.json"])
            return "content index missing"
        listed = {b.get("slug"): {a.get("id") for a in (b.get("assets") or []) if isinstance(a, dict)}
                  for b in idx["books"] if isinstance(b, dict)}
        built = parse_time(idx.get("generated_at"))
        missing, stale = [], []
        for m in books:
            slug = m.parent.parent.name
            man, _e2 = read_json(m)
            ids = [a.get("variant_id") for a in (man.get("assets") or []) if isinstance(a, dict) and a.get("variant_id")] \
                if isinstance(man, dict) and isinstance(man.get("assets"), list) else []
            missing += [f"{slug}: {i}" for i in ids if i not in listed.get(slug, set())]
            for f in (m, m.parent / "posts" / "posts.json"):
                try:
                    changed = dt.datetime.fromtimestamp(f.stat().st_mtime, dt.timezone.utc)
                except OSError:
                    continue
                if built is None or (changed - built).total_seconds() > 4 * 3600:
                    stale.append(f"{slug}/{f.name}")
        if missing:
            self.find("content_index", "g6_coordinator", "every picture and video made is on the dashboard's content list",
                      f"{len(missing)} are not: " + ", ".join(missing[:3]) + (" ..." if len(missing) > 3 else ""),
                      "high", "lead", "Run python tools/agents/g6_golive.py index; then find which tool added "
                      "assets without a coordinator or sync run after it.", ["data/g6/content_index.json"])
        if stale:
            self.find("content_index", "g6_coordinator", "the content list is rebuilt after content changes",
                      f"built {iso(built) or 'never'}; changed since (over 4 h): " + ", ".join(stale[:3]),
                      "medium", "lead", "Check the 'KDP post outcomes' task (it rebuilds the list every 3 hours).",
                      ["data/g6/content_index.json"])
        return f"{sum(len(v) for v in listed.values())} assets listed for {len(listed)} book(s)"

    # ---- AK-72: posts a platform refused, and whether anyone has asked Buffer lately
    def check_post_outcomes(self):
        p = self.root / "data" / "g6" / "outcomes.json"
        if not p.exists():
            return "no outcome check has run yet (nothing has been handed to Buffer)"
        d, _err = read_json(p)
        if not isinstance(d, dict) or "ok" not in d:
            self.find("post_outcomes", "g6_coordinator", "post outcomes are read back from Buffer",
                      "data/g6/outcomes.json is unreadable", "high", "lead",
                      "Run python tools/agents/g6_golive.py sync and read its output.", ["data/g6/outcomes.json"])
            return "outcome file unreadable"
        at = parse_time(d.get("checked_at"))
        if at is None or (self.now - at).total_seconds() > 12 * 3600:
            self.find("post_outcomes", "g6_coordinator", "post outcomes are read back from Buffer every few hours",
                      f"last read {iso(at) or 'never'} ({ago(at, self.now)})", "medium", "lead",
                      "Check the 'KDP post outcomes' scheduled task.", ["data/g6/outcomes.json"])
        errs = d.get("errors") or []
        if d.get("ok") is not True:
            first = errs[0] if errs and isinstance(errs[0], dict) else {}
            self.find("post_outcomes", "g6_coordinator", "every post handed to Buffer went out",
                      (f"{len(errs)} did not. First: {first.get('post_id', '?')}: {first.get('why', d.get('error', '?'))}")[:400],
                      "critical", "lead", "Fix the cause, then retry the post in Buffer; the next sync clears this.",
                      ["data/g6/outcomes.json"])
        return f"{len(d.get('sent') or [])} newly confirmed sent; {len(errs)} refused"

    def check_posting_canary(self):
        """AK-180: the daily posting canary ran, and what it claims about yesterday matches the post ledger."""
        p = self.root / "data" / "state" / "g6_canary.json"
        if not p.exists():
            return "the posting canary has not run yet (KDP Posting canary, AK-180)"
        d, _err = read_json(p)
        if not isinstance(d, dict):
            self.find("posting_canary", "g6_canary", "the posting canary records each day", "its state file is unreadable",
                      "high", "lead", "Run python tools/agents/g6_canary.py run and read out/canary.log.", [str(p)])
            return "state unreadable"
        at = parse_time(d.get("last_run"))
        if at is None or (self.now - at).total_seconds() > 30 * 3600:
            self.find("posting_canary", "g6_canary", "the posting canary checks yesterday's posts every morning",
                      f"last run {iso(at) or 'never'} ({ago(at, self.now)})", "high", "lead",
                      "Check the 'KDP Posting canary' task (tools/install_canary.ps1; S4U via tools/s4u/2-FIX).",
                      [str(p)])
        y = d.get("yesterday") or {}
        if y.get("verdict") == "fail":
            self.find("posting_canary", "g6_canary", "posts went out yesterday, or the fallback fixed it",
                      ("; ".join(y.get("problems") or []) or "failed")[:400], "critical", "lead",
                      "Read data/g6/canary.jsonl and data/g6/loop_owner.json; the canary opened a Jira ticket.",
                      [str(p), "data/g6/canary.jsonl"])
        try:      # the canary's own numbers against the ledger, recounted here
            import sys as _sys
            _sys.path.insert(0, str(self.root / "tools" / "agents"))
            import g6_canary as K
            day = dt.date.fromisoformat(str(y.get("date")))
            real = K.day_outcome(str(self.root), day)
        except Exception:  # noqa: BLE001 - no date or no canary module: nothing to recount
            real = None
        if real and (real["sent"] != y.get("sent") or real["expired"] != y.get("expired")):
            self.find("posting_canary", "g6_canary", f"{y.get('date')}: {y.get('sent')} sent, {y.get('expired')} expired",
                      f"the ledger now says {real['sent']} sent, {real['expired']} expired", "medium", "lead",
                      "Re-run the canary (python tools/agents/g6_canary.py run); a later sync may have changed the day.",
                      ["data/g6/post_ledger.jsonl", str(p)])
        m = d.get("metrics") or {}
        return f"{y.get('date')}: {y.get('verdict')}; {m.get('days_ok', 0)} of {m.get('days_checked', 0)} recent days OK"

    def check_weekly_audit(self):
        """AK-206: the weekly self-audit ran within 8 days and the report it names exists."""
        p = self.root / "data" / "state" / "g0_weekly_audit.json"
        if not p.exists():
            return "the weekly self-audit has not run yet (KDP Weekly self-audit, Sundays, AK-206)"
        d, _err = read_json(p)
        if not isinstance(d, dict):
            self.find("weekly_audit", "g0_weekly_audit", "the weekly self-audit records its last run", "its state file is unreadable",
                      "medium", "lead", "Run python tools/agents/g0_weekly_audit.py run and read out/weekly_audit.log.", [str(p)])
            return "state unreadable"
        at = parse_time(d.get("last_run"))
        if at is None or (self.now - at).total_seconds() > 8 * 24 * 3600:
            self.find("weekly_audit", "g0_weekly_audit", "the business audits itself every Sunday",
                      f"last run {iso(at) or 'never'} ({ago(at, self.now)})", "medium", "lead",
                      "Check the 'KDP Weekly self-audit' task (tools/install_weekly_audit.ps1; S4U via tools/s4u/2-FIX).", [str(p)])
        if d.get("last_result") == "FAILED":
            self.find("weekly_audit", "g0_weekly_audit", "the weekly self-audit finished", str(d.get("reason") or "it crashed")[:300],
                      "medium", "lead", "Read out/weekly_audit.log.", [str(p)])
        rep = str(d.get("latest_report") or "")
        if rep and not (self.root / rep).is_file():
            self.find("weekly_audit", "g0_weekly_audit", f"the latest report is at {rep}", "that file is missing",
                      "medium", "lead", "Re-run python tools/agents/g0_weekly_audit.py run.", [str(p)])
        return f"last run {ago(at, self.now)}: {d.get('headline') or d.get('last_result')}; report {rep or 'none'}"

    # ---- 3. the state text against other facts
    def check_claims(self):
        if not self.states:
            return "UNKNOWN: no readable state files"
        pub = self.states.get("g6_publishers") or {}
        ready = (pub.get("metrics") or {}).get("platforms_ready")
        for aid, st in self.states.items():
            text = f"{st.get('reason') or ''}"
            status = st.get("status")
            ev = [f"data/state/{aid}.json"]
            if NOT_CONNECTED.search(text) and isinstance(ready, (int, float)) and ready > 0:
                self.find("claims", aid, f"{aid} says: {text}",
                          f"g6_publishers says {ready} of {(pub.get('metrics') or {}).get('platforms_total', '?')} platforms "
                          f"are ready ({pub.get('reason', '')})", "high", aid,
                          "Re-run the agent so it reads the publishers' state, or fix its reason text.",
                          ev + ["data/state/g6_publishers.json"])
            if NOT_BUILT.search(text) and status in ("LIVE", "PARTLY BUILT"):
                self.find("claims", aid, f"{aid} says: {text}", f"its own status is {status}", "medium", aid,
                          "Make the reason match the status.", ev)
            m = NEEDS_KEY.search(text)
            if m:
                key = SERVICE_KEYS[m.group(3).lower()]
                if key in self.env:
                    self.find("claims", aid, f"{aid} says: {text}", f"{key} is set in .env", "high", aid,
                              "Re-run the agent; it is reporting an old state.", ev + [".env (key name only)"])
            if status == "LIVE" and st.get("last_result") == "FAILED":
                self.find("claims", aid, f"{aid} is LIVE", "its last run FAILED", "high", aid,
                          "Show PARTLY BUILT (or fix the failure).", ev)
            if status == "LIVE" and st.get("honesty") == "simulated":
                self.find("claims", aid, f"{aid} is LIVE", "its own honesty label says the data is simulated",
                          "medium", aid, "Use WAITING or label the data honestly.", ev)
            if status == "LIVE" and not st.get("last_run"):
                self.find("claims", aid, f"{aid} is LIVE", "it has never recorded a run", "medium", aid,
                          "Record last_run on every run.", ev)
        return f"{len(self.states)} agents' text checked against publishers' state, .env key names and own status"

    # ---- 4. needs answered vs confirmed, and state text vs answered needs
    def check_needs(self):
        needs: dict[str, dict] = {}
        nd = self.root / "data" / "needs"
        for p in sorted(nd.glob("*.json")) if nd.is_dir() else []:
            if p.stem == AGENT_ID:
                continue
            data, err = read_json(p)
            if err or not isinstance(data, list):
                self.find("needs", p.stem, f"{p.name} lists what the owner must do", f"the file is {err or 'not a list'}",
                          "high", p.stem, "Rewrite the needs file; the dashboard can't show these asks.", [f"data/needs/{p.name}"])
                continue
            for n in data:
                if isinstance(n, dict) and n.get("id"):
                    needs[n["id"]] = {**n, "_agent": p.stem}
        replies: dict[str, dict] = {}
        rp = self.root / "data" / "inbox" / "replies.jsonl"
        if rp.exists():
            try:
                lines = rp.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError as ex:
                return f"UNKNOWN: replies unreadable ({type(ex).__name__})"
            for line in lines:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(r, dict) and r.get("need_id"):
                    replies[r["need_id"]] = r          # the latest answer wins
        answered = {k: r for k, r in replies.items() if r.get("done") is True}
        od = self.root / "out"
        book_words = set().union(*(words(p.name) for p in od.iterdir()
                                     if (p / "art").is_dir() or (p / "marketing").is_dir())) if od.is_dir() else set()
        unconfirmed: dict[str, list] = {}
        for nid, r in answered.items():
            n = needs.get(nid)
            if not n:
                # AK-52: the agent dropped the item after acting on it; its text must not still ask for it
                led = fa.latest_acted(self.root, nid)
                if not led or not led.get("agent"):
                    continue
                n = {"id": nid, "what": led.get("what") or "", "_agent": led["agent"], "done": True}
            agent = n["_agent"]
            chk = n.get("check")
            keys = (chk.get("env") if isinstance(chk, dict) else None) or []  # "check": "manual" is a string
            missing = [k for k in keys if k not in self.env and not fa.alt_fact(self.root, k)]
            for k in keys:
                if k not in self.env and fa.alt_fact(self.root, k):
                    self.check_live_tag(n, k)
            if missing:
                self.find("needs", nid, f"the owner answered '{n.get('what')}' as done ({r.get('at')})",
                          f".env has no {', '.join(missing)} (checked by key name only)", "high", "owner",
                          f"Paste {', '.join(missing)} into .env (the dashboard confirms by name, never shows it).",
                          [f"data/needs/{agent}.json", "data/inbox/replies.jsonl"])
            elif not (n.get("done") or str(n.get("status", "")).lower() == "done"):
                unconfirmed.setdefault(agent, []).append(nid)
            st = self.states.get(agent) or {}
            reason = st.get("reason") or ""
            # AK-133: a book's own name is the subject, not the ask. "toadstool-hollow at Publish on KDP" shares
            # "toadstool hollow" with "Look over the pages of Toadstool Hollow" but asks for nothing.
            shared = (words(reason) & words(n.get("what", ""))) - book_words
            led = fa.latest_acted(self.root, nid)
            rewrote = bool(led and st.get("answers") and str(st.get("last_run") or "") >= str(led.get("acted_at") or "~"))
            if st and len(shared) >= 2 and not rewrote:   # AK-52: text rewritten after acting on it = reporting it
                self.find("claims", agent, f"{agent} says: {reason}",
                          f"the owner answered '{n.get('what')}' as done at {r.get('at')}",
                          "high" if len(shared) >= 3 else "medium", agent,
                          "Re-run the agent so it reads data/inbox/replies.jsonl, or update its reason.",
                          [f"data/state/{agent}.json", "data/inbox/replies.jsonl"])
        # The dashboard already shows these as done (it reads the replies); the agent's own file lags.
        for agent, ids in sorted(unconfirmed.items()):
            self.find("needs", agent, f"{len(ids)} item(s) still open in {agent}'s needs file",
                      f"the owner answered them done: {', '.join(ids)}", "info", agent,
                      "The agent should mark them done when it next runs.", [f"data/needs/{agent}.json"])
        for aid, st in self.states.items():
            mine = [k for k, n in needs.items() if n["_agent"] == aid]
            if st.get("status") == "WAITING" and mine and all(k in answered for k in mine) and "owner" in \
                    (st.get("reason") or "").lower() + " your":
                self.find("claims", aid, f"{aid} is WAITING: {st.get('reason')}",
                          f"every item it asked the owner for ({len(mine)}) is answered done", "medium", aid,
                          "Re-run the agent; it may be ready to move on.", [f"data/state/{aid}.json"])
        return f"{len(needs)} needs, {len(answered)} answered done"

    def check_live_tag(self, n: dict, env_key: str):
        """The Pinterest claim tag is in site/books.json; also confirm the live page serves it (best effort)."""
        if env_key != "PINTEREST_SITE_VERIFY" or not LIVE_SITE_CHECK:
            return
        books, _ = read_json(self.root / "site" / "books.json")
        tag = (books or {}).get("pinterest_verify") if isinstance(books, dict) else None
        base = (books or {}).get("base_url") if isinstance(books, dict) else None
        base = base or SITE_URL
        try:
            with urllib.request.urlopen(urllib.request.Request(base, headers={"User-Agent": "kdp-truth-auditor"}),
                                        timeout=8) as resp:
                head = resp.read(200_000).decode("utf-8", "replace").split("</head>")[0]
        except (OSError, ValueError):
            return  # offline: books.json is the evidence; never a finding just for being offline
        if not re.search(r'name="p:domain_verify"\s+content="' + re.escape(str(tag)) + '"', head):
            self.find("needs", n["id"], f"the owner answered '{n.get('what')}' as done",
                      f"{base} does not serve the p:domain_verify tag from site/books.json", "high", "g6_brand_site",
                      "Redeploy the site: python tools/agents/g6_brand_site.py deploy",
                      ["site/books.json", base])

    def paused_tasks(self) -> set:
        """Tasks that are off and that the Supervisor's registry says may be off (a pause with its reason)."""
        try:
            reg = json.loads((self.root / "data" / "supervisor" / "registry.json").read_text(encoding="utf-8"))["tasks"]
            return {t.get("name") for t in self.tasks or [] if str(t.get("state")) == "Disabled"
                    and isinstance(reg.get(t.get("name")), dict) and reg[t["name"]].get("may_be_off")}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return set()

    # ---- 5. scheduled tasks (KDP* only)
    def check_tasks(self):
        if self.tasks is None:
            return f"UNKNOWN: could not read Task Scheduler ({self.tasks_error})"
        by_name = {t.get("name"): t for t in self.tasks if str(t.get("name", "")).startswith("KDP")}
        for name in EXPECTED_TASKS:
            if name not in by_name:
                self.find("tasks", name, f"'{name}' runs on its own", "it is not registered in Task Scheduler",
                          "high", "lead", "Run its tools\\install_*.ps1 from the main folder.")
        paused = self.paused_tasks()
        for name, t in by_name.items():
            if name in paused:
                continue                                     # switched off on purpose, with the reason recorded
            if str(t.get("state")) == "Disabled":
                self.find("tasks", name, f"'{name}' runs on schedule", "the task is disabled", "high", "lead",
                          "Enable it in Task Scheduler (or re-run its installer).")
            code = t.get("last_result")
            if isinstance(code, int) and code < 0:
                code &= 0xFFFFFFFF
            if isinstance(code, int) and code not in RESULT_OK:
                self.find("tasks", name, f"'{name}' last run OK",
                          f"last result {code} (0x{code:X}): {RESULT_TEXT.get(code, 'failed')}; ran {t.get('last_run') or '?'}",
                          "high" if code not in (0x41306,) else "medium", "lead",
                          "Read the task's log; re-run it by hand to see the error.")
            if not t.get("next_run") and str(t.get("state")) != "Disabled" and not is_logon_only(t)                     and not is_one_time_done(t):
                self.find("tasks", name, f"'{name}' has a next run", "no next run time is set", "high", "lead",
                          "Re-run its installer; the trigger is missing or expired.")
            for a in t.get("actions") or []:
                exe, args = a.get("execute") or "", a.get("arguments") or ""
                blob = f"{exe} {args} {a.get('workdir') or ''}"
                if re.search(r"\\\.claude\\worktrees\\", blob, re.I):
                    self.find("tasks", name, f"'{name}' runs the main checkout's code",
                              "it points at a Claude worktree, which is deleted after merging", "high", "lead",
                              "Re-run the installer from C:\\Users\\you\\kdp-business.")
                if "\\WindowsApps\\" in exe:
                    self.find("tasks", name, f"'{name}' starts reliably",
                              "it uses the Microsoft Store python alias, which hangs under Task Scheduler (AK-26)",
                              "medium", "lead", "Re-register it with a regular pythonw.exe and -Priority 4.")
                exe_path = exe.strip('"')
                if exe_path and (":" in exe_path or "\\" in exe_path) and not os.path.exists(exe_path):
                    self.find("tasks", name, f"'{name}' can start", f"its program is missing: {exe_path}", "critical",
                              "lead", "Re-run its installer with a Python that exists.")
                for sp in re.findall(r'"([^"]+\.(?:py|ps1|cmd|bat))"|(\S+\.(?:py|ps1|cmd|bat))\b', args):
                    sp = sp[0] or sp[1]
                    if not os.path.exists(sp):
                        self.find("tasks", name, f"'{name}' can start", f"its script is missing: {sp}", "critical",
                                  "lead", "Re-run its installer from the main folder.")
        return f"{len(by_name)} KDP tasks read (PRV-* never read)"

    # ---- 5b. wiring (AK-56): every agent that claims LIVE or WAITING is really run by something
    def check_wiring(self):
        if self.tasks is None:
            return f"UNKNOWN: could not read Task Scheduler ({self.tasks_error}), so triggers can't be traced"
        if not self.states:
            return "UNKNOWN: no readable state files"
        reach = reachable_agents(self.root, self.tasks)
        self.wiring = dict(sorted(reach.items()))  # saved in the report so the dashboard can say "what triggers me"
        paused = self.paused_tasks()      # an agent whose own job is paused is wired; it is just resting
        resting = reachable_agents(self.root, [{**t, "state": "Ready"} if t.get("name") in paused else t
                                               for t in self.tasks]) if paused else {}
        n = 0
        for aid, st in sorted(self.states.items()):
            if st.get("status") not in WIRED_STATUSES or aid == AGENT_ID:
                continue
            n += 1
            if aid in reach or aid in resting:
                continue
            if aid in ON_DEMAND:
                self.find("wiring", aid, f"{st.get('name') or aid}: {st.get('status')}", f"run by hand only: {ON_DEMAND[aid]}",
                          "info", "lead", "None while it really is a one-off.", [f"data/state/{aid}.json"])
                continue
            self.find("wiring", aid, f"{st.get('name') or aid}: {st.get('status')} - {st.get('reason', '')}"[:200],
                      "nothing in the real flow runs it: no enabled KDP task starts it, and no script such a task "
                      "runs (book factory, Desk Lead, coordinator...) calls it. The dashboard and this auditor "
                      "don't count", "high", "lead",
                      "Wire it in: a scheduled task (tools\\install_*.ps1, full pythonw path) or a call from a "
                      "triggered script. Or stop showing it as LIVE/WAITING.", [f"data/state/{aid}.json"])
        wired = sum(1 for a in self.states if a in reach)
        return f"{n} agents claim LIVE/WAITING; {wired} agents have a traced trigger"

    # ---- 6. Jira vs agent state
    def check_jira(self):
        if self.jira is None:
            return f"UNKNOWN: Jira not read ({self.jira_error})"
        n = 0
        for aid, st in self.states.items():
            tk = st.get("ticket")
            if not tk or tk not in self.jira:
                continue
            n += 1
            js, status = self.jira[tk], st.get("status")
            done = js.lower() == "done"
            if done and status in ("BEING BUILT", "NOT BUILT YET"):
                self.find("jira", aid, f"{aid} is {status}", f"{tk} is Done in Jira", "high", aid,
                          "Re-run the agent from the merged main folder; its state is old.", [f"data/state/{aid}.json"])
            elif js.lower() in ("to do", "backlog") and status == "LIVE":
                self.find("jira", aid, f"{aid} is LIVE", f"{tk} is still '{js}' in Jira", "low", "lead",
                          "Move the ticket, or check the agent really is live.", [f"data/state/{aid}.json"])
        return f"{n} agents matched to Jira tickets"

    # ---- 7. hard-coded status text in the dashboard
    def check_dashboard_code(self):
        p = self.root / "tools" / "dashboard.py"
        try:
            src = p.read_text(encoding="utf-8")
            lines = src.splitlines()
        except OSError as ex:
            return f"UNKNOWN: tools/dashboard.py unreadable ({type(ex).__name__})"
        lits = "|".join(re.escape(s) for s in STATUSES)
        status_lit = re.compile(rf'["\']({lits})["\']')
        skip = re.compile(r"^\s*(add\(|STATUSES|ICON|col\s*=|#)|\.get\(|==|!=|\bin \(|:\s*\(?\"|\{\"(LIVE|OK|PASS)")
        # roster defaults inside add(...) calls are overridden by data/state files, so skip them
        roster: set[int] = set()
        try:
            for node in ast.walk(ast.parse(src)):
                if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "add":
                    roster.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
        except SyntaxError:
            pass
        n, fixed = 0, []
        for i, line in enumerate(lines, 1):
            if i in roster:
                continue
            hit_s = status_lit.search(line)
            hit_p = DASH_PHRASES.search(line)
            if not (hit_s or hit_p):
                continue
            if hit_s and not hit_p and skip.search(line):
                continue
            if line.lstrip().startswith("#"):
                continue
            low = line.lower()
            topic = next((aid for kw, aid in DASH_TOPICS if kw in low), None)
            st = self.states.get(topic or "", {})
            said = (hit_p or hit_s).group(0).strip("\"'")
            n += 1
            if st and st.get("status") in ("LIVE", "PARTLY BUILT", "WAITING") and (
                    NOT_BUILT.search(said) or hit_s and hit_s.group(1) == "NOT BUILT YET" or
                    topic == "g6_publishers" and (st.get("metrics") or {}).get("platforms_ready")):
                self.find("dashboard_code", f"tools/dashboard.py:{i}", f"dashboard always shows '{said}' here",
                          f"{topic} is {st.get('status')}: {st.get('reason', '')}"[:200], "high", "dashboard",
                          "Read this from data/state instead of a fixed string.", [f"tools/dashboard.py:{i}"])
            else:
                fixed.append(i)
        if fixed:
            self.find("dashboard_code", "tools/dashboard.py", f"{len(fixed)} more fixed status strings",
                      "written into the code, not read from data (no contradiction found today, but they can go stale)",
                      "info", "dashboard", "Derive them from data/state or data/needs.",
                      [f"tools/dashboard.py:{i}" for i in fixed])
        return f"{n} fixed status strings found, {n - len(fixed)} contradict live state"

    # ---- 8. the dashboard itself
    def check_dashboard_live(self):
        port = self.dash_port
        if port == PRIVATE_PORT:
            return "UNKNOWN: refused to probe 8765 (the private dashboard)"
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/health", timeout=3) as r:
                body = r.read(200).decode(errors="replace")
        except Exception as ex:
            self.find("dashboard", f"port {port}", "the dashboard is running",
                      f"nothing answers on {base} ({type(ex).__name__})", "critical", "lead",
                      "The watchdog should restart it within 5 min; if not, check 'KDP Dashboard watchdog'.")
            return f"{base} down"
        if DASH_MARKER not in body:
            self.find("dashboard", f"port {port}", "port is the KDP dashboard", "something else answers there",
                      "critical", "lead", "Find what holds the port; never kill it by name.")
            return "port held by something else"
        slow = []
        for page in DASH_PAGES:
            t0 = time.monotonic()
            try:
                with urllib.request.urlopen(f"{base}/{page}", timeout=PAGE_LIMIT_S) as r:
                    code = r.status
                    r.read()
            except urllib.error.HTTPError as ex:
                code = ex.code
            except Exception as ex:
                self.find("dashboard", f"/{page}", f"/{page} opens", f"no answer in {PAGE_LIMIT_S:.0f} s ({type(ex).__name__})",
                          "high", "dashboard", "Profile the page; something in collect() is slow or hangs.")
                continue
            secs = time.monotonic() - t0
            if code != 200:
                self.find("dashboard", f"/{page}", f"/{page} opens", f"HTTP {code}", "high", "dashboard",
                          "Open the page and read the traceback in the server log.")
            elif secs > PAGE_SLOW_S:
                slow.append(f"/{page} {secs:.1f}s")
                self.find("dashboard", f"/{page}", f"/{page} opens quickly", f"took {secs:.1f} s", "low", "dashboard",
                          "Cache the slow part of collect().")
        return f"{base} up; pages checked: {', '.join(DASH_PAGES)}" + (f"; slow: {', '.join(slow)}" if slow else "")

    # ---- AK-213: the "Are we fully autonomous?" panel against the post ledger, recounted here
    def check_autonomy_panel(self):
        """Its own count on purpose (not the dashboard's code): a post counts as sent only if its latest event is
        'sent'; an expired slot counts on the slot's day unless the post still went out that day."""
        p = self.root / "data" / "g6" / "post_ledger.jsonl"
        if not p.exists():
            return "no post ledger yet"
        if self.dash_port == PRIVATE_PORT:
            return "UNKNOWN: refused to probe 8765 (the private dashboard)"
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.dash_port}/today", timeout=PAGE_LIMIT_S) as r:
                page = r.read().decode("utf-8", errors="replace")
        except Exception as ex:  # "dashboard down" is already its own finding
            return f"UNKNOWN: /today did not answer ({type(ex).__name__})"
        m = re.search(r'id="autonomy" data-verdict="(\w+)"(?: data-days="([^"]*)")?', page)
        if not m or not m.group(2):
            self.find("autonomy_panel", "dashboard", "Today says whether the business is fully autonomous",
                      "the panel is missing from /today" if not m else "the panel could not count", "high", "dashboard",
                      "Open /today; see autonomy_panel in tools/dashboard.py.", ["tools/dashboard.py"])
            return "panel missing"
        try:
            import zoneinfo
            tz = zoneinfo.ZoneInfo("America/Toronto")
        except Exception:  # noqa: BLE001 - no tz database: the laptop's clock is Toronto
            tz = None
        last, slot, missed = {}, {}, set()
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
                pid, ev = row["post_id"], str(row.get("event") or row.get("status")).lower()
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            slot[pid] = parse_time(row.get("due_at")) or slot.get(pid)
            last[pid] = (ev, parse_time(row.get("sent_at") or row.get("at")))
            when = slot[pid] or parse_time(row.get("at"))
            if ev == "expired" and when:
                missed.add((pid, when.astimezone(tz).date().isoformat()))
        sent = {(pid, at.astimezone(tz).date().isoformat()) for pid, (ev, at) in last.items() if ev == "sent" and at}
        real = {}
        for part in m.group(2).split(","):
            day = part.split(":")[0]
            real[day] = f"{day}:{sum(d == day for _, d in sent)}:{sum(d == day for _, d in missed - sent)}"
        wrong = [f"{part} (ledger {real[part.split(':')[0]]})" for part in m.group(2).split(",")
                 if part != real[part.split(":")[0]]]
        counts = [tuple(int(x) for x in v.split(":")[1:]) for v in real.values()]
        yesterday = (self.now.astimezone(tz) - dt.timedelta(days=1, hours=1)).date().isoformat()
        if len(real) != 3 or max(real) < yesterday:
            wrong.append(f"the days shown ({', '.join(real)}) are not the last 3")
        elif m.group(1) == "green" and not all(n >= 6 and x == 0 for n, x in counts):
            wrong.append("it says fully autonomous; the ledger says no")
        if wrong:
            if (self.now.timestamp() - p.stat().st_mtime) < 900 and m.group(1) != "green":
                return "the ledger changed in the last 15 min; the page may not have caught up"
            self.find("autonomy_panel", "dashboard", "the autonomy panel matches the post ledger", "; ".join(wrong)[:400],
                      "high", "dashboard", "Compare autonomy_days in tools/dashboard.py with data/g6/post_ledger.jsonl.",
                      ["data/g6/post_ledger.jsonl", "tools/dashboard.py"])
        return f"panel says {m.group(1)}; {len(wrong)} mismatch(es) with the ledger"

    # ---- 9. the auditor watches itself (dead man's switch)
    def check_self(self, previous: dict | None):
        prev_at = parse_time((previous or {}).get("generated_at"))
        if prev_at and (self.now - prev_at).total_seconds() > 3 * 3600 * OWN_PERIOD_H + 600:
            self.find("self", AGENT_ID, "the Truth Auditor runs every 15 min",
                      f"its previous report was {ago(prev_at, self.now)}", "medium", "lead",
                      "Check the 'KDP Truth Auditor' task's last result.", ["data/truth/report.json"])
        return f"previous report {ago(prev_at, self.now)}" if prev_at else "first report"


def fmt_h(h: float) -> str:
    return f"{h * 60:.0f} min" if h < 1 else f"{h:.0f} h" if h < 48 else f"{h / 24:.0f} days"


def task_period_h(t: dict) -> float | None:
    best = None
    for tr in t.get("triggers") or []:
        if tr.get("enabled") is False:
            continue
        kind = str(tr.get("kind") or "")
        p = hours_from_iso_duration(tr.get("rep"))
        if not p and "Daily" in kind:
            p = 24.0 * (tr.get("days") or 1)
        if not p and "Weekly" in kind:
            p = 168.0 * (tr.get("weeks") or 1)
        if p and (best is None or p < best):
            best = p
    return best


def is_one_time_done(t: dict) -> bool:
    """AK-133: a task with only one-time triggers that has already run cleanly has no next run by design
    (e.g. 'KDP Supervisor model probe', 15 Nov). That is finished, not broken."""
    trs = t.get("triggers") or []
    one_time = bool(trs) and all(re.search(r"(^|_)TimeTrigger$", str(tr.get("kind") or "").replace("MSFT_Task", ""))
                                 and not tr.get("rep") for tr in trs)
    code = t.get("last_result")
    return one_time and bool(t.get("last_run")) and isinstance(code, int) and (code & 0xFFFFFFFF) in RESULT_OK


def is_logon_only(t: dict) -> bool:
    kinds = [str(tr.get("kind") or "") for tr in t.get("triggers") or []]
    return bool(kinds) and all("Logon" in k or "Boot" in k for k in kinds)


# --------------------------------------------------------------------------- wiring (AK-56)

PY_REF = re.compile(r"([A-Za-z_]\w*)\.py\b")


def script_refs(path: Path) -> set[str]:
    """Stems a Python file really uses: its imports, and '<stem>.py' in string literals it runs.
    Comments and docstrings are not code, so a mention there is not a call. Unparseable -> nothing."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError, ValueError):
        return set()
    docs = {id(n.value) for n in ast.walk(tree)
            if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)}
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out.update(a.name.split(".")[0] for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.add(n.module.split(".")[0])
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs:
            out.update(PY_REF.findall(n.value))
    return out


def reachable_agents(root: Path, tasks: list | None) -> dict[str, str]:
    """agent_id -> how it gets run, traced from enabled KDP tasks whose script exists, through the
    scripts those run. The dashboard, its keeper and the auditor are never callers (NOT_TRIGGERS)."""
    scripts: dict[str, Path] = {}
    for d in (root / "tools", root / "tools" / "agents"):
        if d.is_dir():
            scripts.update({p.stem: p for p in d.glob("*.py")})
    how: dict[str, str] = {}
    queue: list[str] = []
    for t in tasks or []:
        if str(t.get("state")) == "Disabled" or not str(t.get("name", "")).startswith("KDP"):
            continue
        for a in t.get("actions") or []:
            for m in re.findall(r'"([^"]+\.py)"|(\S+\.py)\b', a.get("arguments") or ""):
                sp = m[0] or m[1]
                stem = Path(sp.replace("\\", "/")).stem
                if stem in scripts and stem not in how and os.path.exists(sp) and stem not in NOT_TRIGGERS:
                    how[stem] = f"task '{t['name']}'"
                    queue.append(stem)
    while queue:
        stem = queue.pop(0)
        for ref in sorted(script_refs(scripts[stem])):
            if ref in scripts and ref not in how and ref not in NOT_TRIGGERS:
                how[ref] = f"{how[stem]} -> {stem}"
                queue.append(ref)
    out: dict[str, str] = {}
    for s, v in how.items():
        aid = SCRIPT_AGENT.get(s, s)
        if aid:
            out[aid] = v
    return out


# --------------------------------------------------------------------------- outside readers

PS_TASKS = r"""
$ErrorActionPreference = 'Stop'
$o = @(Get-ScheduledTask -TaskName 'KDP*' -ErrorAction SilentlyContinue | Where-Object { $_.TaskName -like 'KDP*' } | ForEach-Object {
  $i = $_ | Get-ScheduledTaskInfo
  [pscustomobject]@{
    name = $_.TaskName; state = "$($_.State)"; last_result = [int64]$i.LastTaskResult
    last_run = if ($i.LastRunTime -and $i.LastRunTime.Year -gt 2000) { $i.LastRunTime.ToUniversalTime().ToString('o') } else { $null }
    next_run = if ($i.NextRunTime) { $i.NextRunTime.ToUniversalTime().ToString('o') } else { $null }
    actions = @($_.Actions | ForEach-Object { @{ execute = $_.Execute; arguments = $_.Arguments; workdir = $_.WorkingDirectory } })
    triggers = @($_.Triggers | ForEach-Object { @{ kind = $_.CimClass.CimClassName; days = $_.DaysInterval; weeks = $_.WeeksInterval; rep = $_.Repetition.Interval; enabled = $_.Enabled } })
  } })
ConvertTo-Json -Depth 5 -Compress -InputObject $o
"""


def read_tasks(mock: Path | None, root: Path | None = None):
    """(tasks, error). Only tasks named KDP*. Read-only."""
    if mock:
        data, err = read_json(mock)
        return (data, None) if isinstance(data, list) else (None, f"mock {err or 'not a list'}")
    if os.name != "nt":
        return None, "not Windows"
    if root is not None:
        # AK-77: listing every task times out on this laptop when memory is short, which left this check
        # "unknown". The Supervisor reads KDP tasks one by one and keeps a cache; use it when it is complete.
        try:
            import kdp_tasks
            cached, _ = kdp_tasks.from_cache(Path(root))
            if cached is not None:
                return cached, None
        except Exception:
            pass
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        # A PSModulePath inherited from PowerShell 7 breaks Windows PowerShell's own modules.
        env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
        exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        r = subprocess.run([str(exe) if exe.exists() else "powershell", "-NoProfile", "-NonInteractive", "-Command", PS_TASKS],
                           capture_output=True, text=True, timeout=60, creationflags=flags, env=env)
        if r.returncode != 0:
            return None, f"powershell exit {r.returncode}: {r.stderr.strip()[:160]}"
        data = json.loads(r.stdout or "[]")
        data = data if isinstance(data, list) else [data]
        return [t for t in data if str(t.get("name", "")).startswith("KDP")], None
    except Exception as ex:
        return None, f"{type(ex).__name__}: {ex}"[:200]


def read_jira(root: Path, offline: bool):
    """({ticket: status}, error). Read-only GET; the token goes only into the header."""
    if offline:
        return None, "--no-jira"
    vals = {}
    try:
        for line in (root / ".env").read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line and line.strip().startswith("JIRA_"):
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        return None, "no .env"
    email, token = vals.get("JIRA_EMAIL"), vals.get("JIRA_API_TOKEN")
    if not (email and token):
        return None, "JIRA_EMAIL / JIRA_API_TOKEN not in .env"
    site = os.environ.get("JIRA_BASE") or vals.get("JIRA_SITE") or "https://example.atlassian.net"
    if not site.startswith("http"):
        site = "https://" + site
    q = urllib.parse.urlencode({"jql": "project = AK ORDER BY key ASC", "fields": "status", "maxResults": 100})
    req = urllib.request.Request(f"{site.rstrip('/')}/rest/api/3/search/jql?{q}", headers={
        "Accept": "application/json",
        "Authorization": "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read().decode())
        out = {i["key"]: i["fields"]["status"]["name"] for i in d.get("issues", [])}
        return (out, None) if out else (None, "Jira answered with no AK tickets")
    except urllib.error.HTTPError as ex:
        return None, f"HTTP {ex.code}" + (" (wrong email or token)" if ex.code in (401, 403) else "")
    except Exception as ex:
        return None, f"unreachable ({type(ex).__name__})"


# --------------------------------------------------------------------------- scoring + writing

def score(findings: list[dict], checks: list[dict]) -> dict:
    per: dict[str, int] = {}
    for f in findings:
        per[f["check"]] = per.get(f["check"], 0) + SEVERITY_COST.get(f["severity"], 0)
    pts = 100 - sum(min(CHECK_CAP, v) if k != "dashboard" else v for k, v in per.items())
    unknown = [c["name"] for c in checks if c["status"] == "unknown"]
    pts = max(0, pts - UNKNOWN_COST * len(unknown))
    crit = any(f["severity"] == "critical" for f in findings)
    if crit or pts < 60:
        verdict, label = "untrusted", "Don't trust the dashboard right now"
    elif pts < 90:
        verdict, label = "doubtful", "Some of what the dashboard shows is out of date"
    elif unknown:
        verdict, label = "partly checked", "Looks right, but some checks could not run"
    else:
        verdict, label = "trusted", "Everything checked matches reality"
    return {"score": pts, "verdict": verdict, "label": label, "unknown_checks": unknown}


def run(root: Path, now: dt.datetime | None = None, dash_port: int = 8770, tasks_mock: Path | None = None,
        offline_jira: bool = False, write: bool = True) -> dict:
    t0 = time.monotonic()
    now = now or utcnow()
    tasks, terr = read_tasks(tasks_mock, root)
    jira, jerr = read_jira(root, offline_jira)
    a = Audit(root, now, dash_port, tasks, terr, jira, jerr)
    report_path = root / "data" / "truth" / "report.json"
    previous, _ = read_json(report_path)
    previous = previous if isinstance(previous, dict) else None
    a.run_check("contract", a.load_states)
    a.run_check("freshness", a.check_freshness)
    a.run_check("work_log", a.check_work_log)
    a.run_check("claims", a.check_claims)
    a.run_check("needs", a.check_needs)
    a.run_check("tasks", a.check_tasks)
    a.run_check("wiring", a.check_wiring)
    a.run_check("jira", a.check_jira)
    a.run_check("dashboard_code", a.check_dashboard_code)
    a.run_check("dashboard", a.check_dashboard_live)
    a.run_check("content_flow", a.check_content_flow)
    a.run_check("content_index", a.check_content_index)
    a.run_check("post_media", a.check_post_media)
    a.run_check("post_outcomes", a.check_post_outcomes)
    a.run_check("posting_canary", a.check_posting_canary)     # AK-180
    a.run_check("weekly_audit", a.check_weekly_audit)         # AK-206
    a.run_check("autonomy_panel", a.check_autonomy_panel)
    a.run_check("self", lambda: a.check_self(previous))
    # keep first_seen across runs so "how long has this been wrong" is visible
    seen = {f.get("id"): f.get("first_seen") for f in (previous or {}).get("findings", []) if isinstance(f, dict)}
    for f in a.findings:
        f["first_seen"] = seen.get(f["id"]) or iso(now)
    order = {k: i for i, k in enumerate(SEVERITY_COST)}
    a.findings.sort(key=lambda f: (order.get(f["severity"], 9), f["check"], f["subject"]))
    trust = score(a.findings, a.checks)
    counts = {k: sum(1 for f in a.findings if f["severity"] == k) for k in SEVERITY_COST}
    report = {"schema": SCHEMA, "generated_at": iso(now), "root": str(root), "duration_s": round(time.monotonic() - t0, 2),
              "next_due": iso(now + dt.timedelta(hours=OWN_PERIOD_H)), "trust": trust, "counts": counts,
              "checks": a.checks, "findings": a.findings,
              "wiring": a.wiring}  # {agent_id: "task 'KDP ...' -> script"}; null when Task Scheduler couldn't be read
    if write:
        write_outputs(root, report, now)
    return report


def write_outputs(root: Path, report: dict, now: dt.datetime) -> None:
    write_atomic(root / "data" / "truth" / "report.json", report)
    trust, counts = report["trust"], report["counts"]
    ran_all = not trust["unknown_checks"]
    write_atomic(root / "data" / "state" / f"{AGENT_ID}.json", {
        "agent_id": AGENT_ID, "name": "Truth Auditor", "group": "G0", "kind": "code", "status": "LIVE",
        "reason": f"trust {trust['score']}/100 ({trust['verdict']}): {counts['critical']} critical, {counts['high']} high, "
                  f"{counts['medium']} medium findings" + ("" if ran_all else f"; could not check: {', '.join(trust['unknown_checks'])}"),
        "ticket": TICKET, "last_run": iso(now), "last_result": "OK",
        "inputs": ["data/state/*.json", "data/needs/*.json", "data/inbox/replies.jsonl", "Task Scheduler KDP* tasks",
                   "Jira AK (read-only)", "tools/dashboard.py", f"http://127.0.0.1:<port>/health"],
        "outputs": [{"label": "Truth report", "path": "data/truth/report.json", "kind": "json"},
                    {"label": "Research and report schema", "path": "docs/research/g0_truth_auditor.md", "kind": "md"}],
        "metrics": {"trust_score": trust["score"], **{f"findings_{k}": v for k, v in counts.items()},
                    "checks_unknown": len(trust["unknown_checks"]),
                    "checks_failed": sum(1 for c in report["checks"] if c["status"] == "fail")},
        "trust": trust,
        "quality": {"checked_by": AGENT_ID, "score": None, "note": "self-check: dead man's switch on its own report age"},
        "honesty": "live",
    })
    needs = []
    for f in report["findings"]:
        if f["fix_owner"] != "owner":
            continue
        needs.append({"id": f"{AGENT_ID}-{f['id']}", "what": f["fix"], "where": ".env in the main kdp-business folder",
                      "why": f"The dashboard says: {f['claim']}. Reality: {f['real']}.", "when": "when you can",
                      "effort": "2 min", "blocks": [AGENT_ID], "ticket": TICKET, "kind": "info",
                      "same_as": f["subject"]})
    write_atomic(root / "data" / "needs" / f"{AGENT_ID}.json", needs)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G0 Truth Auditor (AK-50)")
    ap.add_argument("--root", type=Path, default=HERE)
    ap.add_argument("--dashboard-port", type=int, default=8770)
    ap.add_argument("--tasks-json", type=Path, help="read tasks from this file instead of Task Scheduler (tests)")
    ap.add_argument("--no-jira", action="store_true")
    ap.add_argument("--print", action="store_true", help="print a short summary")
    ap.add_argument("--log", type=Path, help="append one line per run to this file")
    ap.add_argument("--no-autoclose", action="store_true", help="skip AK-67 needs_checks (cards that close themselves)")
    a = ap.parse_args(argv)
    root = a.root.resolve()
    closed = ""
    if not a.no_autoclose:   # AK-67: close Needs-you cards whose real-world step is detected, before auditing
        try:
            import needs_checks
            ac = needs_checks.reconcile(root, apply=True)
            closed = f" autoclosed={len(ac['closed'])}"
        except Exception as ex:  # never let the auto-closer stop the audit; cards just stay open
            closed = f" autoclose FAILED {type(ex).__name__}"
    try:
        rep = run(root, dash_port=a.dashboard_port, tasks_mock=a.tasks_json, offline_jira=a.no_jira)
        line = (f"{rep['generated_at']} trust {rep['trust']['score']} {rep['trust']['verdict']} "
                f"{rep['counts']} unknown={rep['trust']['unknown_checks']} {rep['duration_s']}s{closed}")
    except Exception as ex:  # last resort: still leave a state that says FAILED, never a stale OK
        line = f"{iso(utcnow())} FAILED {type(ex).__name__}: {ex}"
        try:
            write_atomic(root / "data" / "state" / f"{AGENT_ID}.json", {
                "agent_id": AGENT_ID, "name": "Truth Auditor", "group": "G0", "kind": "code", "status": "PARTLY BUILT",
                "reason": f"the audit crashed: {type(ex).__name__}", "ticket": TICKET, "last_run": iso(utcnow()),
                "last_result": "FAILED", "honesty": "not yet checked"})
        except OSError:
            pass
        rep = None
    if a.log:
        try:
            a.log.parent.mkdir(parents=True, exist_ok=True)
            with open(a.log, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass
    if a.print and sys.stdout:
        print(line)
        for f in (rep or {}).get("findings", [])[:40]:
            print(f"  [{f['severity']}] {f['check']} {f['subject']}: {f['real']}"[:220])
    return 0 if rep else 1


if __name__ == "__main__":
    sys.exit(main())
