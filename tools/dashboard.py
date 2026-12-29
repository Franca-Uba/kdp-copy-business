#!/usr/bin/env python3
"""
Business dashboard (G0 Lead & Oversight, AK-14).

A local page the owner opens from a desktop shortcut. Plain Python standard
library: no packages, no build step, nothing paid. Every page is rebuilt from
real state on every load:

  data/archive.db       rank archive, request log, sampler runs (AK-17)
  data/ledger.json      local mirror of the AK-8 cost ledger
  data/slot_ledger.jsonl    KDP title slots used / held (AK-18, tools/slot_ledger.py)
  data/jira_snapshot.json   ticket status when Jira can't be read live
  .env                  only WHETHER a key is set; values are never read out
  tools/, examples/, out/   which stages exist and what they have produced
  Windows Task Scheduler    our own "KDP weekly rank sampler" task only

Nothing here is a placeholder. When a source is missing or unreadable the page
says so, with a label, instead of showing a made-up number:
  LIVE      read just now
  DELAYED   a saved copy, with its age
  ESTIMATED from a ticket comment, not measured by code
  WORKED EXAMPLE   a worked example, not a real book
  REAL RUN  a saved result from a real run, with its date
  NOT YET CHECKED   nothing can measure it yet

    python tools/dashboard.py --open            # start if needed, open the browser
    python tools/dashboard.py                   # just serve, on 127.0.0.1:8770
    python tools/dashboard.py --render today    # print one page's HTML (testing)
    python tools/dashboard.py --root C:\\path\\to\\kdp-business   # read state from there

Live Jira status needs JIRA_EMAIL and JIRA_API_TOKEN in .env (a free token
from id.atlassian.com/manage/api-tokens). Without them it uses the snapshot.
"""
from __future__ import annotations

import argparse
import base64
import re
import datetime as dt
import html
import json
import os
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "tools"))
try:
    import slot_ledger  # AK-18
except Exception as _ex:  # the dashboard must still load without it
    slot_ledger = None
    _SLOT_IMPORT_ERROR = f"{type(_ex).__name__}: {_ex}"
try:
    import worklog  # AK-82: work & fixes feed
except Exception as _ex:  # the dashboard must still load without it
    worklog = None
try:
    sys.path.insert(1, str(HERE / "tools" / "agents"))
    import owner_answers as fa_mod  # AK-87: who asked, receipts, the sent -> received -> done trail
except Exception as _ex:  # the dashboard must still load without it
    fa_mod = None
try:
    import freshness as fresh_mod  # AK-82: on time / late / stopped, worked out from the schedule
except Exception as _ex:
    fresh_mod = None
HOST = "127.0.0.1"
# 8765 belongs to the owner's private dashboard. Never use or probe it.
DEFAULT_PORT = 8770
MARKER = "kdp-dashboard-ak14"
JIRA_SITE = "https://example.atlassian.net"
SAMPLER_TASK = "KDP weekly rank sampler"
CANOPY_FREE = 100
SAMPLER_CAP = 40
SLOTS_PER_WEEK = 2  # KDP: 2 new titles per format per week since 2026-09-21 (AK-1)

CODE_FILES = ("dashboard.py", "worklog.py", "freshness.py", "slot_ledger.py", "agents/resource_meters.py",
              "agents/usage_governor.py", "agents/owner_answers.py", "open_folder_helper.py", "money_view.py")


def code_stamp() -> float:
    """Newest change time of the dashboard's own code on disk (0 when unreadable)."""
    out = 0.0
    for name in CODE_FILES:
        try:
            out = max(out, (Path(__file__).resolve().parent / name).stat().st_mtime)
        except OSError:
            pass
    return out


CODE_AT_START = code_stamp()   # AK-82: what this running copy was started from


def code_is_stale() -> bool:
    """True when the code on disk is newer than the copy that is running (after a merge). The watchdog
    reads this from /health and restarts the dashboard, so new screens appear without anyone doing it."""
    return code_stamp() > CODE_AT_START + 1


STATUSES = ["LIVE", "PARTLY BUILT", "WAITING", "BEING BUILT", "NOT BUILT YET"]
UNKNOWN = "NOT YET CHECKED"  # no status file, or a broken one: nothing is claimed
# What the pages show. WAITING from a state file is split by meaning (AK-49):
DISPLAY = ["LIVE", "PARTLY BUILT", "WAITING ON YOU", "IDLE", "CHECK FAILED", "BEING BUILT", "NOT BUILT YET", UNKNOWN]
STATUS_HELP = {
    "LIVE": "Working. Its last run produced a usable result.",
    "PARTLY BUILT": "Some of it works; the reason says what is missing.",
    "WAITING ON YOU": "Stuck until you do something. Click it to open the card in Needs you.",
    "IDLE": "Normal. Nothing to do until a book is live or data exists. Nothing is wrong.",
    "CHECK FAILED": "Its last run failed. The reason says why.",
    "BEING BUILT": "A session is building it now.",
    "NOT BUILT YET": "Not built yet.",
    UNKNOWN: "No status file, or one that can't be read. Nothing is claimed.",
    "WAITING": "Waiting.",
}
PAGES = [("today", "Today"), ("needs", "Needs you"), ("workflow", "Workflow"), ("agents", "Agents"),
         ("books", "Books"), ("business", "Sales"), ("niches", "Niches"), ("marketing", "Marketing"), ("cost", "Cost")]

e = html.escape


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_ts(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    try:
        return dt.datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def ago(t: dt.datetime | None) -> str:
    if not t:
        return "never"
    s = (utcnow() - t).total_seconds()
    if s < 0:
        return "in the future (clock?)"
    if s < 90:
        return "just now"
    if s < 5400:
        return f"{int(s // 60)} min ago"
    if s < 172800:
        return f"{int(s // 3600)} h ago"
    return f"{int(s // 86400)} days ago"


def ago_html(t: dt.datetime | None) -> str:
    """AK-133: an age the browser keeps counting. The text is right when the page is built; AGO_JS recounts it from
    the exact time on load and every 30 s, so a page built from a 10-minute-old snapshot, or left open, never shows
    a frozen "just now". Only for HTML text, never inside an attribute or an SVG <title>."""
    if not t:
        return "never"
    return f'<time class="ago" datetime="{t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}" '            f'title="{html.escape(local(t))}">{html.escape(ago(t))}</time>'


# Same wording and thresholds as ago(); tests/test_ak133 keeps the two in step.
AGO_JS = ("(function(){function f(s){if(s<0)return'in the future (clock?)';if(s<90)return'just now';"
          "if(s<5400)return Math.floor(s/60)+' min ago';if(s<172800)return Math.floor(s/3600)+' h ago';"
          "return Math.floor(s/86400)+' days ago'}function u(){var n=Date.now();"
          "document.querySelectorAll('time.ago[datetime]').forEach(function(el){var t=Date.parse(el.getAttribute('datetime'));"
          "if(!isNaN(t))el.textContent=f((n-t)/1000)})}u();setInterval(u,30000)})();")


def local(t: dt.datetime | None) -> str:
    return t.astimezone().strftime("%a %d %b, %H:%M") if t else "—"


# --------------------------------------------------------------------------
# State readers. Each one returns data plus a note; none of them may raise.
# --------------------------------------------------------------------------

def read_env(root: Path) -> dict:
    """Which keys are set. Values are looked at only to tell a real key from
    the template placeholder; they are never returned or printed."""
    out = {"env_file": (root / ".env").exists(), "canopy": "missing", "jira": False,
           "jira_email": None, "buffer": False}
    vals: dict[str, str] = {}
    if out["env_file"]:
        try:
            for line in (root / ".env").read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    vals[k.strip()] = v.strip().strip('"').strip("'")
        except OSError:
            pass
    for k in ("CANOPY_KEY", "JIRA_EMAIL", "JIRA_API_TOKEN", "BUFFER_API_KEY"):
        if os.environ.get(k):
            vals.setdefault(k, os.environ[k])
    ck = vals.get("CANOPY_KEY", "")
    out["canopy"] = "missing" if "CANOPY_KEY" not in vals else (
        "placeholder" if ck in ("", "your-canopy-api-key") else "set")
    out["jira"] = bool(vals.get("JIRA_EMAIL") and vals.get("JIRA_API_TOKEN"))
    out["buffer"] = bool(vals.get("BUFFER_API_KEY"))
    out["_jira_creds"] = (vals.get("JIRA_EMAIL"), vals.get("JIRA_API_TOKEN")) if out["jira"] else None
    out["keys_set"] = {k for k, v in vals.items() if v and not v.lower().startswith(("your", "<", "changeme", "xxx"))
                       and "placeholder" not in v.lower()}  # names only; values never leave this function
    return out


def read_db(root: Path) -> dict:
    p = root / "data" / "archive.db"
    out = {"path": str(p), "ok": False, "error": None, "tables": set(), "snapshots": [],
           "runs": [], "requests": [], "n_obs": 0, "n_asins": 0}
    if not p.exists():
        out["error"] = "the archive file does not exist"
        return out
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3)
        con.row_factory = sqlite3.Row
        out["tables"] = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "snapshots" in out["tables"]:
            out["snapshots"] = [dict(r) for r in con.execute(
                "SELECT * FROM snapshots ORDER BY observed_at DESC")]
            out["n_obs"] = len(out["snapshots"])
            out["n_asins"] = len({r["asin"] for r in out["snapshots"]})
        if "runs" in out["tables"]:
            out["runs"] = [dict(r) for r in con.execute(
                "SELECT * FROM runs ORDER BY started_at DESC LIMIT 20")]
        if "canopy_requests" in out["tables"]:
            out["requests"] = [dict(r) for r in con.execute(
                "SELECT * FROM canopy_requests ORDER BY at DESC")]
        con.close()
        out["ok"] = True
        missing = {"snapshots", "runs", "canopy_requests"} - out["tables"]
        if missing:
            out["error"] = "missing tables: " + ", ".join(sorted(missing))
    except sqlite3.Error as ex:
        out["error"] = f"could not read it ({type(ex).__name__}: {ex})"
    return out


_task_cache: dict = {"at": 0.0, "data": None}
TASK_TTL_S = 300            # AK-133: schtasks /v takes 3-8 s on a busy laptop; the sampler runs once a week


def read_task_cached() -> dict:
    """read_task(), at most once per TASK_TTL_S. A failed read (not checked) is not kept, so the next build retries."""
    hit = _task_cache["data"]
    if hit is not None and time.time() - _task_cache["at"] < TASK_TTL_S:
        return hit
    data = read_task()
    if data.get("checked"):
        _task_cache.update(at=time.time(), data=data)
    return data


def read_task() -> dict:
    """Our own scheduled task, by exact name. Nothing else is queried."""
    out = {"found": False, "checked": False, "next": None, "last": None, "result": None, "state": None}
    if os.name != "nt":
        return out
    try:
        r = subprocess.run(["schtasks", "/query", "/tn", SAMPLER_TASK, "/fo", "LIST", "/v"],
                           capture_output=True, text=True, timeout=8,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return out
    out["checked"] = True
    if r.returncode != 0:
        return out
    out["found"] = True
    for line in r.stdout.splitlines():
        k, _, v = line.partition(":")
        k, v = k.strip(), v.strip()
        if k == "Next Run Time":
            out["next"] = v
        elif k == "Last Run Time":
            out["last"] = v
        elif k == "Last Result":
            out["result"] = v
        elif k == "Status":
            out["state"] = v
    return out


_jira_cache: dict = {"at": 0.0, "data": None}


def _jira_live(env: dict) -> dict:
    """Ask Jira now (up to 5 s a page). Updates the cache; raises on any failure."""
    email, token = env["_jira_creds"]
    base = os.environ.get("JIRA_BASE", JIRA_SITE)
    issues, page = {}, None
    for _ in range(10):                              # 100 a page: without the later pages, new tickets have no status
        q = urllib.parse.urlencode({"jql": "project = AK ORDER BY key ASC", "fields": "summary,status",
                                    "maxResults": 100, **({"nextPageToken": page} if page else {})})
        req = urllib.request.Request(f"{base}/rest/api/3/search/jql?{q}", headers={
            "Accept": "application/json",
            "Authorization": "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()})
        with urllib.request.urlopen(req, timeout=5) as r:
            d = json.loads(r.read().decode())
        issues.update({i["key"]: {"summary": i["fields"]["summary"], "status": i["fields"]["status"]["name"]}
                       for i in d.get("issues", [])})
        page = d.get("nextPageToken")
        if not page:
            break
    if not issues:
        raise ValueError("Jira answered but returned no AK tickets")
    data = {"issues": issues, "label": "LIVE", "note": "read from Jira just now", "at": utcnow()}
    _jira_cache.update(at=time.time(), data=data)
    return data


def read_jira(root: Path, env: dict, allow_live: bool) -> dict:
    """Live from Jira's REST API if a token is set, else the saved snapshot."""
    snap_path = root / "data" / "jira_snapshot.json"
    if not snap_path.exists():
        snap_path = HERE / "data" / "jira_snapshot.json"
    live_error = None
    if allow_live and env.get("_jira_creds"):
        if _jira_cache["data"] and time.time() - _jira_cache["at"] < 300:
            return _jira_cache["data"]
        if _jira_cache["data"]:
            # AK-82 speed: an old answer is shown while Jira is asked again in the background (never on a click)
            if not _jira_cache.get("busy"):
                _jira_cache["busy"] = True

                def again():
                    try:
                        _jira_live(env)
                    except Exception:
                        _jira_cache["at"] = time.time()          # Jira unreachable: keep the old answer, try in 5 min
                    finally:
                        _jira_cache["busy"] = False
                threading.Thread(target=again, daemon=True).start()
            return _jira_cache["data"]
        try:
            return _jira_live(env)
        except Exception as ex:  # unreachable, bad token, odd JSON: fall back, say why
            live_error = ("wrong email or token" if isinstance(ex, urllib.error.HTTPError) and ex.code in (401, 403)
                          else "no connection" if isinstance(ex, (urllib.error.URLError, OSError))
                          else type(ex).__name__)
    try:
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        at = parse_ts(snap.get("fetched_at"))
        why = (f"Jira could not be reached ({live_error}); " if live_error else
               "no Jira token in .env, so ")
        return {"issues": snap.get("issues", {}), "label": "DELAYED", "at": at,
                "note": f"{why}showing the saved copy from {local(at)}"}
    except (OSError, ValueError) as ex:
        return {"issues": {}, "label": "NOT YET CHECKED", "at": None,
                "note": f"Jira not readable and no usable snapshot ({type(ex).__name__})"
                        + (f"; live read failed: {live_error}" if live_error else "")}


def png_size(p: Path) -> tuple[int, int] | None:
    try:
        with open(p, "rb") as fh:
            head = fh.read(24)
        if head[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        return struct.unpack(">II", head[16:24])
    except OSError:
        return None


def read_files(root: Path) -> dict:
    out = {"tools": set(), "concepts": [], "covers": [], "wraps": [], "niche_results": [], "manifests": [],
           "handoffs": [], "ledger": None, "ledger_error": None}
    td = root / "tools"
    if td.is_dir():
        out["tools"] = {p.name for p in td.iterdir() if p.is_file()}
    for base, label in ((root / "examples", "WORKED EXAMPLE"), (root / "out", "REAL")):
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.json")):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(d, dict):
                continue
            rel = p.relative_to(root).as_posix()
            if "concept_id" in d and str(d.get("title") or "").strip():
                out["concepts"].append({**d, "_file": rel, "_kind": label})
            elif "verdict" in d and "keyword" in d:
                out["niche_results"].append({**d, "_file": rel, "_kind": label,
                                             "_mtime": dt.datetime.fromtimestamp(p.stat().st_mtime, dt.timezone.utc)})
            elif p.name == "manifest.json":
                out["manifests"].append({"_file": rel, "_kind": label, "n": len(d.get("assets", []))
                                         if isinstance(d.get("assets"), list) else None})
        for p in sorted(base.rglob("00-CHECKLIST.md")):
            out["handoffs"].append({"_file": p.parent.relative_to(root).as_posix(), "_kind": label})
        out["wraps"] += [p.relative_to(root).as_posix() for p in sorted(base.rglob("*wrap*.pdf"))]
        for p in sorted(base.rglob("*.png")):
            # front covers only: not contact sheets, wrap guide previews or source art
            if ("covers" in p.parts and "sheet" not in p.name and not p.name.endswith("-guides.png")
                    and "art" not in p.parts):
                out["covers"].append({"_file": p.relative_to(root).as_posix(), "_kind": label,
                                      "size": png_size(p)})
    lp = root / "data" / "ledger.json"
    if not lp.exists():
        lp = HERE / "data" / "ledger.json"
    try:
        out["ledger"] = json.loads(lp.read_text(encoding="utf-8"))
    except (OSError, ValueError) as ex:
        out["ledger_error"] = f"{type(ex).__name__}"
    return out


def read_slots(root: Path, now: dt.datetime) -> dict:
    """The slot ledger (AK-18). The weekly title slots reset Sunday 00:00 UTC."""
    if slot_ledger is None:
        days = (6 - now.weekday()) % 7 or 7
        reset = (now + dt.timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
        return {"ok": False, "errors": [f"tools/slot_ledger.py could not be loaded ({_SLOT_IMPORT_ERROR})"],
                "reset": reset, "until_reset": reset - now, "formats": {}, "history": [], "streak": [], "empty": [],
                "cause": None, "tripped": False, "n_entries": 0, "exists": False, "path": str(root / "data" / "slot_ledger.jsonl")}
    out = slot_ledger.summary(root / "data" / "slot_ledger.jsonl", now)
    # AK-181: an empty slot is not a HOLD; say what is really keeping it empty
    out["cause"] = slot_ledger.empty_slot_cause(root) if out.get("empty") else None
    return out


CAUSE_WORDS = {"waiting_on_owner": "a finished book is waiting for your KDP upload",
               "factory_failed": "a book stopped in the factory",
               "no_ready_concept": "no concept has passed Gate 1 yet",
               "unknown": "no agent report explains it"}


def empty_slots_text(sl: dict) -> str:
    """One plain line: how many slots went unused since the last book, and why (AK-181)."""
    n = len(sl.get("empty") or [])
    if not n:
        return ""
    cause = sl.get("cause") or {"causes": [{"kind": "unknown", "books": []}]}
    parts = []
    for c in cause.get("causes") or []:
        names = ", ".join(b["book_id"].replace("-", " ") + (f" ({b['stage']})" if c["kind"] == "factory_failed" else "")
                          for b in c.get("books") or [])
        parts.append(CAUSE_WORDS.get(c["kind"], c["kind"]) + (f": {names}" if names else ""))
    return f"{n} empty slot{'s' if n != 1 else ''} since the last book (not HOLDs). Why: " + "; ".join(parts) + "."


def _load_json(p: Path) -> tuple[object, str | None]:
    """Parsed JSON, or None plus a short reason. Never raises."""
    try:
        txt = p.read_text(encoding="utf-8")
    except OSError as ex:
        return None, f"can't be opened ({type(ex).__name__})"
    if not txt.strip():
        return None, "the file is empty"
    try:
        return json.loads(txt), None
    except ValueError as ex:
        return None, f"not valid JSON ({str(ex)[:80]})"


def read_agent_files(root: Path) -> dict:
    """data/state/<agent_id>.json and data/needs/<agent_id>.json (docs/AGENT-CONTRACT.md).

    Read generically, so a new agent shows up with no dashboard edit. A file that is
    missing, empty or corrupt is recorded with its reason; it never raises."""
    out: dict = {"state": {}, "state_err": {}, "needs": {}, "needs_err": {}, "mtime": {}}
    for kind in ("state", "needs"):
        d = root / "data" / kind
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.json")):
            aid = p.stem
            data, err = _load_json(p)
            try:
                out["mtime"][(kind, aid)] = dt.datetime.fromtimestamp(p.stat().st_mtime, dt.timezone.utc)
            except OSError:
                pass
            if err is None and kind == "state" and not isinstance(data, dict):
                err = "it is not a JSON object"
            if err is None and kind == "needs":
                if not isinstance(data, list):
                    err = "it is not a JSON list"
                else:
                    good = [x for x in data if isinstance(x, dict) and str(x.get("what") or "").strip()]
                    if len(good) < len(data):
                        out["needs_err"][aid] = f"{len(data) - len(good)} item(s) have no 'what' and were skipped"
                    data = good
            if err:
                out[f"{kind}_err"][aid] = err
            else:
                out[kind][aid] = data
    return out


def read_replies(root: Path) -> dict:
    """the owner's answers (data/inbox/replies.jsonl) and which were copied to Jira."""
    p = root / "data" / "inbox" / "replies.jsonl"
    out = {"all": [], "by_need": {}, "bad": 0, "error": None, "sync": {}}
    if p.exists():
        try:
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    out["bad"] += 1
                    continue
                if not isinstance(r, dict) or not r.get("need_id"):
                    out["bad"] += 1
                    continue
                r["_at"] = parse_ts(r.get("at"))
                out["all"].append(r)
                out["by_need"][str(r["need_id"])] = r  # the latest line wins
        except OSError as ex:
            out["error"] = type(ex).__name__
    sync, err = _load_json(root / "data" / "inbox" / "jira_sync.json")
    out["sync"] = sync if isinstance(sync, dict) else {}
    return out


def read_work(root: Path, jira: dict, now: dt.datetime) -> dict:
    """Work & fixes (AK-82): plain notes + merges from git + tickets in progress. Never raises."""
    empty = {"items": [], "bad": 0, "git_note": None, "unnoted": [], "error": None}
    if worklog is None:
        return dict(empty, error="tools/worklog.py could not be loaded")
    try:
        live = jira.get("label") == "LIVE"
        return dict(worklog.feed(root, jira.get("issues") if live else None, now), error=None, jira_live=live)
    except Exception as ex:  # a damaged log must never take a page down
        return dict(empty, error=f"{type(ex).__name__}: {ex}"[:160])


def mark_fresh(s: dict) -> None:
    """AK-82: give every agent a["fresh"] (on time, late, stopped...) and the page its sources. Never raises."""
    unk = {"state": "unknown", "label": "not checked yet", "tip": "Freshness could not be worked out.", "gap_h": None}
    s["sources"] = []
    try:
        sched = fresh_mod.schedules(s["root"])
        for a in s["agents"]:
            d = a.get("state") or {}
            if a.get("kind") == "you" or a.get("source") != "state":
                a["fresh"] = dict(unk, tip="It has no status file of its own, so nothing records when it last ran.")
            else:
                a["fresh"] = fresh_mod.agent_state(a.get("last_at"), d.get("last_result"), sched, a["id"], s["now"])
        s["sources"] = fresh_mod.sources(s["root"], s["af"]["state"], s["now"])
    except Exception as ex:
        for a in s["agents"]:
            a.setdefault("fresh", dict(unk, tip=f"Freshness could not be worked out ({type(ex).__name__})."))


def collect(root: Path, allow_jira: bool = True) -> dict:
    env = read_env(root)
    s = {"root": root, "now": utcnow(), "env": env, "db": read_db(root), "task": read_task_cached(),
         "files": read_files(root), "af": read_agent_files(root), "replies": read_replies(root)}
    s["jira"] = read_jira(root, env, allow_jira)
    month = s["now"].strftime("%Y-%m")
    reqs = [r for r in s["db"]["requests"] if (r.get("at") or "")[:7] == month]
    s["canopy"] = {
        "month": month,
        "sampler": sum(1 for r in reqs if r.get("purpose") == "sampler"),
        "other_logged": sum(1 for r in reqs if r.get("purpose") != "sampler"),
        "failed": sum(1 for r in reqs if not r.get("ok")),
        "unlogged": [u for u in ((s["files"]["ledger"] or {}).get("canopy_unlogged") or [])
                     if u.get("month") == month],
    }
    s["canopy"]["unlogged_n"] = sum(int(u.get("requests") or 0) for u in s["canopy"]["unlogged"])
    s["canopy"]["total"] = s["canopy"]["sampler"] + s["canopy"]["other_logged"] + s["canopy"]["unlogged_n"]
    s["slots"] = read_slots(root, s["now"])
    s["slot_reset"] = s["slots"]["reset"]
    s["agents"] = agents(s)
    s["_agent_names"] = {a["id"]: a["name"] for a in s["agents"]}
    s["slot_entries"] = []
    if slot_ledger is not None:
        try:
            s["slot_entries"] = slot_ledger.live(slot_ledger.load(root / "data" / "slot_ledger.jsonl")[0])
        except Exception:  # a damaged ledger is already flagged on Today
            pass
    s["books"] = read_books(s)
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import money_view
        s["money"] = money_view.collect(root, s["now"].astimezone(TZ).date())   # live ledger + meters, cached with the snapshot
    except Exception as ex:
        s["money"] = {"ok": False, "why": f"could not be read ({type(ex).__name__})"}
    s["pc_off"] = read_pc_schedule(root)             # AK-88: "when can I turn my PC off?", cached with the snapshot
    s["next_step"] = next_book_step(s)
    s["receipts"] = fa_mod.ledger_rows(root) if fa_mod else {}
    s["needs"] = needs(s)
    s["acted"] = acted_on(s)
    refine_statuses(s)
    s["work"] = read_work(root, s["jira"], s["now"])
    mark_fresh(s)
    try:
        s["resources"] = read_resources(s)          # AK-86 meters, measured with the snapshot, not on a click
    except Exception:
        s["resources"] = None
    return s


def uses_ai(d: dict) -> bool:
    """True only when an agent's own state says it really calls an AI model (the AI-runtime pilot's field)."""
    for k in ("uses_ai", "ai_used", "calls_ai", "ai"):
        if d.get(k) is True:
            return True
    for k in ("ai", "ai_runtime"):
        v = d.get(k)
        if isinstance(v, dict) and (v.get("used") is True or v.get("uses_ai") is True or (v.get("calls") or 0) > 0):
            return True
    return False


def refine_statuses(s: dict) -> None:
    """Turn the contract's statuses into what the owner needs to tell apart (AK-49):
    WAITING -> WAITING ON YOU (an open need blocks it) or IDLE (normal);
    a failed last run -> CHECK FAILED, unless the run still produced a usable result (e.g. 54 of 55 pages)."""
    later = re.compile(r"\b(once|after)\b.*\b(live|publish\w*|launch\w*)\b|\bafter (the )?(first )?(book|title)", re.I)
    open_needs = [n for n in s["needs"] if not n["done"] and not n.get("default")]  # "coming later" -> needs_later; defaults are notices
    for a in s["agents"]:
        all_mine = [n for n in open_needs if a["id"] in n["blocks"] or n["agent"] == a["id"]
                    or any(x["agent"] == a["id"] for x in n.get("also", []))]
        mine = [n for n in all_mine if not n.get("later") and (not later.search(n["when"]) or n["why_now"])]  # "once title #1 is live" isn't yet
        a["needs_open"] = mine
        a["needs_later"] = [n for n in all_mine if n not in mine]
        a["need_link"] = f'/needs#n-{mine[0]["id"]}' if mine else None
        d = a.get("state") or {}
        res = str(d.get("last_result") or "").upper()
        a["note"] = None
        if res == "FAILED":
            m = re.search(r"(\d+)\s*(?:of|/)\s*(\d+)", a["reason"])
            done_n, all_n = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
            if all_n and done_n * 2 >= all_n and done_n < all_n:
                a["note"] = f"{all_n - done_n} of {all_n} need another try"
                if a["status"] in ("PARTLY BUILT", "WAITING", "CHECK FAILED"):
                    a["status"] = "LIVE"
            elif a["status"] != UNKNOWN:
                a["status"] = "CHECK FAILED"
                a["reason"] = "Last run failed: " + (a["reason"] or "no reason given")
        a["kind_claimed"] = a["kind"]
        if a["kind"] == "AI" and not uses_ai(d):
            a["kind"] = "code (rules)"  # nothing calls an AI model unless its state file says so (AK-58)
        if a["status"] == "WAITING":
            a["status"] = "WAITING ON YOU" if mine else "IDLE"
            if not mine and a["needs_later"]:
                a["note"] = a["note"] or f'your part comes later: {a["needs_later"][0]["when"]}'


# --------------------------------------------------------------------------
# Agents: AK-13's groups. Status is worked out from state, not typed in.
# --------------------------------------------------------------------------

GROUPS = [
    ("G0", "Lead & Oversight", "one voice to you, numbers checked, runs watched"),
    ("G1", "Niche & Demand", "find and score niches, keep the archive growing"),
    ("G2", "Concept", "turn a passing niche into a specific book"),
    ("G3", "Cover", "the gate that decides if a concept earns a slot"),
    ("G4", "Interior", "artwork to print-ready PDF"),
    ("G5", "Publish & Handoff", "the package that makes your 15-minute KDP session work"),
    ("G6", "Marketing", "Pinterest-first content and posting"),
    ("G7", "Learn & Measure", "did the slot pay off, and what do we change"),
]


class AgentMap(dict):
    """agents by roster name, found through their agent_id, so a state file that
    renames an agent can't break a page. Unknown names give a NOT YET CHECKED stub."""
    def __init__(self, agents_: list[dict]):
        super().__init__()
        self.by_id = {a["id"]: a for a in agents_}
        self.by_name = {a["name"]: a for a in agents_}

    def __getitem__(self, name: str) -> dict:
        return (self.by_id.get(AGENT_IDS.get(name, "")) or self.by_name.get(name)
                or {"id": name, "group": "?", "name": name, "kind": "code", "status": UNKNOWN,
                    "reason": "This agent is missing from the roster.", "ticket": None, "last": None, "state": None})


def jstatus(s: dict, key: str | None) -> str | None:
    return (s["jira"]["issues"].get(key) or {}).get("status") if key else None


def agents(s: dict) -> list[dict]:
    tools = s["files"]["tools"]
    env, db, task = s["env"], s["db"], s["task"]
    key_ok = env["canopy"] == "set"

    def built(tool: str, ticket: str, reason: str) -> tuple[str, str]:
        if tool not in tools:
            if jstatus(s, ticket) == "In Progress":
                return "BEING BUILT", f"{ticket} is in progress; tools/{tool} is not in this folder yet."
            return "NOT BUILT YET", f"tools/{tool} is missing from this folder (expected from {ticket})."
        return "LIVE", reason

    out: list[dict] = []

    def add(g, name, kind, status, reason, ticket=None, last=None):
        out.append({"id": AGENT_IDS.get(name, name), "group": g, "name": name, "kind": kind, "status": status,
                    "reason": reason, "ticket": ticket, "last": last, "state": None, "source": "built-in"})

    on_demand = "Runs when Claude runs it for a book. It does not log its runs yet, so 'last run' is not recorded."

    def own(g, name, kind, ticket):
        """An agent that reports itself in data/state/<id>.json. Until that file exists, nothing is claimed."""
        add(g, name, kind, UNKNOWN, f"No status file yet (data/state/{AGENT_IDS.get(name, name)}.json). "
            "It appears here by itself once the agent runs.", ticket)

    # G0
    own("G0", "Desk Lead", "AI", "AK-26")
    own("G0", "Book Factory", "code", "AK-46")
    dash = "dashboard.py" in tools or (HERE / "tools" / "dashboard.py").exists()
    add("G0", "Run Monitor (dashboard)", "code", "LIVE" if dash else UNKNOWN,
        "This page. It reads real state on every load.", "AK-14")
    own("G0", "Verifier", "code", "AK-24")
    own("G0", "Devil's Advocate", "AI", "AK-25")

    # G1
    own("G1", "Keyword Scout", "code", "AK-27")
    st, why = built("niche_gate.py", "AK-10", "Built and validated on live data.")
    if st == "LIVE" and not key_ok:
        st, why = "WAITING", "Built and validated, but it needs your Canopy key in .env to run."
    elif st == "LIVE":
        why += " " + on_demand
    add("G1", "Niche Scorer (Gate 1)", "code", st, why, "AK-10")
    st, why = built("sample_archive.py", "AK-17", "")
    last_run = db["runs"][0] if db["runs"] else None
    if st == "LIVE":
        if not key_ok:
            st, why = "WAITING", "Built and scheduled, but it needs your Canopy key in .env."
        elif last_run and last_run["status"] in ("FAILED",):
            st, why = "CHECK FAILED", f"Its last run failed: {last_run.get('note') or 'no note'}."
        else:
            why = "Built and scheduled weekly."
        if task["checked"] and not task["found"]:
            st, why = "WAITING", "Built, but the weekly Windows task is not installed (run tools/install_weekly_sampler.ps1)."
        elif task["found"]:
            why += f" Next run: {task['next']}."
    lr = f"{last_run['status']} {local(parse_ts(last_run['started_at']))}" if last_run else None
    add("G1", "Archive Sampler", "code", st, why, "AK-17", lr)
    own("G1", "Trend Watcher", "AI", "AK-28")
    own("G1", "Backlog", "code", "AK-47")

    # G2
    for n, k, tk in (("Concept Writer", "AI", "AK-29"), ("Differentiator", "AI", "AK-30"),
                     ("Title & Subtitle", "AI", "AK-31"), ("Keyword & Category Picker", "code", "AK-32")):
        own("G2", n, k, tk)

    # G3
    own("G3", "Cover Generator", "AI", "AK-33")
    st, why = built("cover_wrap.py", "AK-19", "Turns a front cover into the print-ready wrap PDF "
                    "(back + spine + front) and checks it against KDP's size rules. " + on_demand)
    add("G3", "Wrap Cover Builder", "code", st, why, "AK-19")
    st, why = built("cover_gate.py", "AK-12", "Built and tested on real covers. It only screens out bad covers; you choose. " + on_demand)
    add("G3", "Thumbnail Tester (Gate 2)", "code", st, why, "AK-12")
    add("G3", "Cover Selector", "you", "LIVE", "This is you, by design: you pick a cover or none.", "AK-12")

    # G4
    own("G4", "Art Generator", "AI", "AK-34")
    st, why = built("compose_interior.py", "AK-11", "Built and tested end to end. " + on_demand)
    add("G4", "Page Composer + PDF", "code", st, why, "AK-11")
    st, why = built("kdp_compliance.py", "AK-9", "Built and validated against 8 test books. " + on_demand)
    add("G4", "Compliance Checker (Gate 3)", "code", st, why, "AK-9")

    # G5
    st, why = built("build_handoff.py", "AK-11", "Built. Produces the checklist you follow in KDP. " + on_demand)
    add("G5", "Handoff Builder", "code", st, why, "AK-11")
    sl = s["slots"]
    st, why = built("slot_ledger.py", "AK-18", "Built. Counts your 2-a-week KDP slots and HOLDs, and trips the wire after 2 HOLDs in a row. "
                    "It only records what you do in KDP by hand; tell Claude, or run tools/slot_ledger.py.")
    if st == "LIVE" and not sl["ok"]:
        st, why = "CHECK FAILED", "The ledger file is unreadable: " + "; ".join(sl["errors"][:2])
    elif st == "LIVE" and sl["tripped"]:
        why += f" TRIPPED NOW: {len(sl['streak'])} HOLDs in a row."
    if st == "LIVE" and sl.get("empty"):
        why += " " + empty_slots_text(sl)
    last_slot = max((x for f in sl["formats"].values() for x in f["entries"]), key=lambda x: x["_at"], default=None)
    add("G5", "Slot Ledger", "code", st, why, "AK-18",
        f"{last_slot['kind']} {local(last_slot['_at'])}" if last_slot else None)
    own("G5", "Disclosure Checker", "code", "AK-35")

    # G6
    st, why = built("marketing_assets.py", "AK-15", "Built: makes pins and short videos from a book's art. " + on_demand)
    add("G6", "Pin Designer", "code", st, why, "AK-15")
    for n, k, tk in (("Content Writer", "AI", "AK-36"), ("Coordinator", "code", "AK-37"),
                     ("Platform Publishers", "code", "AK-37"), ("Performance Reader", "code", "AK-38"),
                     ("Creative Director", "AI", "AK-36"), ("Brand Kit", "code", "AK-45"), ("Brand Site", "code", "AK-37")):
        own("G6", n, k, tk)

    # G7
    for n, k, tk in (("Outcome Sampler", "code", "AK-39"), ("Threshold Tuner", "AI", "AK-40"), ("Scorekeeper", "code", "AK-40")):
        own("G7", n, k, tk)
    return overlay_state(out, s)


# Built-in roster name -> the agent_id its state file uses (docs/AGENT-CONTRACT.md).
AGENT_IDS = {
    "Desk Lead": "g0_desk_lead", "Run Monitor (dashboard)": "g0_run_monitor", "Verifier": "g0_verifier",
    "Devil's Advocate": "g0_devils_advocate", "Keyword Scout": "g1_keyword_scout",
    "Niche Scorer (Gate 1)": "g1_niche_scorer", "Archive Sampler": "g1_archive_sampler",
    "Trend Watcher": "g1_trend_watcher", "Concept Writer": "g2_concept_writer",
    "Differentiator": "g2_differentiator", "Title & Subtitle": "g2_title_subtitle",
    "Keyword & Category Picker": "g2_keyword_category", "Cover Generator": "g3_cover_generator",
    "Wrap Cover Builder": "g3_wrap_builder", "Thumbnail Tester (Gate 2)": "g3_thumbnail_tester",
    "Cover Selector": "g3_cover_selector", "Art Generator": "g4_art_generator",
    "Page Composer + PDF": "g4_page_composer", "Compliance Checker (Gate 3)": "g4_compliance_checker",
    "Handoff Builder": "g5_handoff_builder", "Slot Ledger": "g5_slot_ledger",
    "Disclosure Checker": "g5_disclosure_checker", "Pin Designer": "g6_pin_designer",
    "Content Writer": "g6_content_writer", "Coordinator": "g6_coordinator",
    "Platform Publishers": "g6_publishers", "Performance Reader": "g6_performance_reader",
    "Creative Director": "g6_creative_director", "Outcome Sampler": "g7_outcome_sampler",
    "Threshold Tuner": "g7_threshold_tuner", "Scorekeeper": "g7_scorekeeper",
    "Backlog": "g1_backlog", "Book Factory": "g0_book_factory", "Brand Kit": "g6_brand_kit", "Brand Site": "g6_brand_site",
}
GROUP_IDS = {g for g, _, _ in GROUPS}


def overlay_state(out: list[dict], s: dict) -> list[dict]:
    """Each agent's own data/state file wins over the built-in roster. Agents not in
    the roster are added under their group, so they appear with no dashboard edit."""
    af = s["af"]
    by_id = {a["id"]: a for a in out}
    by_name = {a["name"].lower(): a for a in out}

    def find(aid: str, d: dict | None) -> dict:
        a = by_id.get(aid) or (by_name.get(str(d.get("name") or "").lower()) if d else None)
        if a is None:
            g = str((d or {}).get("group") or "").upper()
            if g not in GROUP_IDS:
                g = aid[:2].upper() if aid[:2].upper() in GROUP_IDS else "G0"
            a = {"id": aid, "group": g, "name": str((d or {}).get("name") or aid.replace("_", " ")), "kind": "code",
                 "status": "NOT YET CHECKED", "reason": "", "ticket": None, "last": None, "state": None, "source": "state"}
            out.append(a)
            by_id[aid] = a
        return a

    for aid, d in af["state"].items():
        a = find(aid, d)
        stt = str(d.get("status") or "").upper()
        a["status"] = stt if stt in STATUSES else "NOT YET CHECKED"
        a["reason"] = str(d.get("reason") or "") + ("" if stt in STATUSES else f" (status '{d.get('status')}' is not one we know)")
        a["kind"] = d.get("kind") if d.get("kind") in ("code", "AI", "you") else a["kind"]
        a["ticket"] = d.get("ticket") or a["ticket"]
        if d.get("name"):
            a["name"] = str(d["name"])
        lr = parse_ts(d.get("last_run"))
        a["last_at"] = lr
        a["last"] = f'{d.get("last_result") or "ran"} {local(lr)}' if lr else None      # AK-133: tooltips can't count
        a["last_word"] = (d.get("last_result") or "ran") if lr else None
        a["state"], a["source"] = d, "state"
    for aid, err in af["state_err"].items():
        a = find(aid, None)
        a["status"] = "NOT YET CHECKED"  # never LIVE on a file we can't read
        a["reason"] = f"Its state file data/state/{aid}.json {err}. Until the agent rewrites it, nothing is known."
        a["state"], a["source"] = None, "broken"
    return out


# --------------------------------------------------------------------------
# "Things only you can do", each derived from a check on real state.
# --------------------------------------------------------------------------

def actions(s: dict) -> list[dict]:
    a = []
    env, task = s["env"], s["task"]
    sl = s["slots"]
    if not sl["ok"]:
        a.append({"urgency": "NOW", "what": "The slot ledger can't be read",
                  "where": sl["path"], "why": "Until it is fixed nothing counts your KDP slots or HOLDs, and new entries are refused. "
                  "Problems: " + "; ".join(sl["errors"][:3]), "when": "Before you next publish or hold", "ticket": "AK-18"})
    # AK-181: a tripped HOLD wire (two deliberate HOLDs) is a Gate 1 fix for the agents, not a task for
    # the owner, so it shows on the Today slot card and the Slot Ledger agent row, not here. Empty slots are
    # not HOLDs at all; their real cause (usually her KDP upload) has its own card from the book factory.
    if env["canopy"] != "set":
        state = {"missing": "has no CANOPY_KEY line", "placeholder": "still has the template placeholder"}[env["canopy"]]
        when = f"Before the next sampler run ({task['next']})" if task.get("next") else "Before the next Monday 09:00 run"
        a.append({"urgency": "NOW", "what": "Paste your Canopy API key into the .env file",
                  "where": f"{s['root'] / '.env'}, on the line CANOPY_KEY=  (open it in Notepad, replace the placeholder, save)",
                  "why": f"The .env file {state}. The weekly rank sampler skipped its first run because of it, "
                         "and Gate 1 cannot score any niche. Every week without a sample is history lost for good.",
                  "when": when, "ticket": "AK-17"})
    if jstatus(s, "AK-6") not in ("Done", None):
        a.append({"urgency": "BEFORE BOOK 1", "what": "Check whether 8.5 × 11 in is a standard KDP trim size",
                  "where": "KDP → any paperback draft → Content → Print Options → 'Select a different size'",
                  "why": "Trim size locks when you publish. Changing it later needs a new edition and a new ISBN.",
                  "when": "Before the first real book (about 1 minute)", "ticket": "AK-6"})
    elif jstatus(s, "AK-6") is None:
        a.append({"urgency": "NOT YET CHECKED", "what": "AK-6 trim check: status unknown",
                  "where": "Jira AK-6", "why": "Jira could not be read, so this may or may not still be open.",
                  "when": "—", "ticket": "AK-6"})
    if not env["buffer"]:
        a.append({"urgency": "BEFORE MARKETING", "what": "Create the brand accounts, then sign up for Buffer Free",
                  "where": "On your computer: Pinterest business, Instagram professional, TikTok business, "
                           "YouTube on a new Google account; then buffer.com (free plan) and connect the first three",
                  "why": "Posting runs through Buffer, the free route those platforms approve. Claude cannot create accounts for you. "
                         "(Claude can only see Buffer once its key is in .env; the other accounts it cannot check.)",
                  "when": "Before the first book's marketing (HANDOVER §8.6). Not urgent today.", "ticket": "AK-15"})
    if not env["jira"]:
        a.append({"urgency": "OPTIONAL", "what": "Make a free Jira API token so this page shows ticket status live",
                  "where": "id.atlassian.com/manage/api-tokens → Create API token. Put JIRA_EMAIL=… and "
                           "JIRA_API_TOKEN=… in .env",
                  "why": f"Without it, ticket status here comes from a saved copy ({s['jira']['note']}).",
                  "when": "Whenever you like", "ticket": "AK-14"})
    if s["canopy"]["total"] >= 0.8 * CANOPY_FREE:
        a.append({"urgency": "LATER", "what": "Decide on Canopy pay-as-you-go ($0.01 per request after 100)",
                  "where": "Canopy account → billing. Only on your yes; nothing is upgraded now.",
                  "why": f"About {s['canopy']['total']} of the 100 free requests are used this month (partly estimated). "
                         "The free tier stops at 100 rather than billing, so this limits work; it costs nothing.",
                  "when": "When the limit starts to bite", "ticket": "AK-8"})
    return a


# --------------------------------------------------------------------------
# "Needs you" inbox (AK-21): every open item from data/needs/*.json, plus the
# checks above, as one list. the owner answers on the page; answers go to
# data/inbox/replies.jsonl and are copied to the item's Jira ticket.
# --------------------------------------------------------------------------

NEED_KINDS = {"account": ("👤", "an account to create"), "decision": ("⚖", "a decision"),
              "money": ("$", "money: needs your explicit yes"), "approval": ("✔", "an approval"),
              "info": ("ℹ", "information only you have"),
              "action": ("▶", "a short task only you can do (steps on the card)")}  # AK-181
DONE_SHOWN_DAYS = 7      # done items stay, faded, this long, then drop off
TICKET_RE = __import__("re").compile(r"^AK-\d{1,5}$")
FORM_TOKEN = __import__("secrets").token_urlsafe(16)  # per server start; blocks posts from other web pages
_reply_lock = threading.Lock()
STEP_NUM = __import__("re").compile(r"^\s*\d+[.)]\s*")


def effort_min(x: str | None) -> int | None:
    import re
    m = re.search(r"(\d+(?:\.\d+)?)\s*(min|m\b|h|hour)", str(x or ""), re.I)
    if not m:
        return None
    v = float(m.group(1))
    return int(v * 60) if m.group(2).lower().startswith("h") else int(v)


def need_due(n: dict) -> dt.date | None:
    import re
    for k in ("due_raw", "when"):
        m = re.search(r"\d{4}-\d{2}-\d{2}", str(n.get(k) or ""))
        if m:
            try:
                return dt.date.fromisoformat(m.group(0))
            except ValueError:
                pass
    return None


def as_list(v) -> list:
    return v if isinstance(v, list) else []


LANES = [("now", "⚠ Urgent or blocking"), ("money", "$ Money: needs your yes"), ("decision", "⚖ Decisions"),
         ("approval", "✔ Approvals"), ("action", "▶ Short tasks with steps"), ("account", "👤 Accounts to create"),
         ("info", "ℹ Things only you know or have")]


def need_lane(n: dict) -> str:
    """Urgent or blocking items first, then grouped by what kind of thing the owner has to do."""
    return "now" if n["why_now"] else n["kind"]


# The next book's next stage, and the agents that stage waits on.
STAGE_AGENTS = {
    "concept": {"g2_concept_writer", "g2_differentiator", "g2_title_subtitle", "g2_keyword_category"},
    "cover": {"g3_cover_generator", "g3_cover_selector", "g3_thumbnail_tester", "g3_wrap_builder"},
    "interior": {"g4_art_generator", "g4_page_composer"},
    "gate3": {"g4_compliance_checker"},
    "handoff": {"g5_handoff_builder", "g5_disclosure_checker", "g2_keyword_category", "g2_title_subtitle"},
    "published": {"g5_disclosure_checker", "g2_keyword_category", "g5_slot_ledger"},
    "measured": {"g7_outcome_sampler"},
}
URGENT_RULE = ("Shown on Today when it is overdue, marked now, due within 2 days, holds up the next step of the "
               "next book (that step's agents are listed in its ⛔ chips), or holds up 3 or more agents. "
               "Everything else waits on the Needs you tab.")


def next_book_step(s: dict) -> dict | None:
    """The first unpublished book (real books first) and its first unfinished stage."""
    for b in s["books"]:
        if b["stages"]["published"][0] == "done":
            continue
        for k, label, _ in STAGES:
            if b["stages"][k][0] != "done":
                return {"book": b["title"], "key": b["key"], "stage": k, "label": label, "agents": STAGE_AGENTS.get(k, set())}
    return None


def need_priority(n: dict, s: dict) -> list[str]:
    """Why this item belongs on Today, or [] if it can wait. The rule is URGENT_RULE."""
    if n["done"]:
        return []
    why = []
    today = s["now"].astimezone().date()
    if n["overdue"]:
        why.append(f'overdue since {n["due"].strftime("%d %b")}')
    elif n["now"]:
        why.append("needed now")
    elif n["due"] and (n["due"] - today).days <= 2:
        why.append(f'due {n["due"].strftime("%a %d %b")}')
    nx = s.get("next_step")
    if nx and ({n["agent"], *n["blocks"]} & nx["agents"]):
        why.append(f'next step for {nx["book"]}: {nx["label"]}')
    if len(set(n["blocks"])) >= 3:
        why.append(f'holds up {len(set(n["blocks"]))} agents')
    return why


# Items whose result can be seen without asking the owner: a key name present in .env, or a file on disk.
ENV_CHECKS = [
    (("cloudflare",), [("CF_API_TOKEN", "CLOUDFLARE_API_TOKEN"), ("CF_ACCOUNT_ID", "CLOUDFLARE_ACCOUNT_ID")]),
    (("buffer api key",), [("BUFFER_API_KEY",)]),
    (("canopy api key", "canopy key"), [("CANOPY_KEY",)]),
    (("jira api token", "jira token"), [("JIRA_EMAIL",), ("JIRA_API_TOKEN",)]),
    (("google cloud project",), [("YOUTUBE_CLIENT_ID",), ("YOUTUBE_CLIENT_SECRET",)]),
    (("youtube access",), [("YOUTUBE_REFRESH_TOKEN",)]),
    (("claim the website",), [("PINTEREST_SITE_VERIFY",)]),
]


def need_check(n: dict, env: dict, root: Path) -> dict | None:
    """{'met': bool, 'what': 'CF_API_TOKEN, CF_ACCOUNT_ID in .env'} when the item can be confirmed, else None.
    An agent can say how in its need: "check": {"env": ["NAME", ...]} or {"file": "path"}."""
    keys = env.get("keys_set") or set()
    c = n.get("check") or {}
    groups: list[tuple] = []
    if isinstance(c.get("env"), list):
        groups = [(str(k),) for k in c["env"] if isinstance(k, str)]
    elif isinstance(c.get("file"), str):
        f = (root / c["file"]).resolve()
        ok = f.is_relative_to(root.resolve()) and f.exists()
        return {"met": ok, "what": f'{c["file"]} exists'}
    elif c:
        return None  # json/api/manual/...: the needs checker evaluates these, not a guess from the words
    else:
        w = (n["what"] + " " + n["where"]).lower()
        if any(x in w for x in ("roll", "rotate", "replace", "revoke", "decide", "yes or no")):
            return None  # a key being present proves nothing here
        for words, gs in ENV_CHECKS:
            if any(x in w for x in words):
                groups = gs
                break
    if not groups:
        return None
    met = all(any(k in keys for k in g) for g in groups)
    names = ", ".join(next((k for k in g if k in keys), g[0]) for g in groups)
    return {"met": met, "what": f"{names} in .env"}


def need_trail(s: dict, r: dict | None, listed: bool, kind: str | None = None) -> dict:
    """AK-87: sent -> received -> acted on / done, from the reply and the asker's receipt in data/answers/acted.json."""
    if fa_mod is None or not r:
        return {"stage": "none" if not r else "sent", "late": False}
    rc = (s.get("receipts") or {}).get(f'{r.get("need_id")}@{r.get("at")}')
    if kind is None:
        kind = "job" if str(r.get("need_id") or "").startswith("dashboard-") else "agent"
    return fa_mod.trail(r, rc, listed, s["now"], kind)


ASKER_ICON = {"agent": ("🤖", "An agent asked. It reads your answer on its next run."),
              "job": ("⏰", "A scheduled check asked. It sees your answer on its next run."),
              "session": ("💬", "A build/ticket session asked. The lead session passes your answer to it, "
                                "and it is also copied to the ticket as a record.")}


def asker_chip(n: dict, s: dict) -> str:
    a = n.get("asker") or {"kind": "agent"}
    icon, tip = ASKER_ICON.get(a.get("kind"), ASKER_ICON["agent"])
    label = (f'session · {n["ticket"]}' if a.get("kind") == "session" and n.get("ticket")
             else "session" if a.get("kind") == "session" else n["agent_name"])
    return f'<span class="chip who" data-tip="{e(tip)}" tabindex="0">{icon} {e(label)}</span>'


def trail_html(t: dict, s: dict) -> str:
    """One line: ✉ sent → 📥 received → ✓ done, the steps not reached yet greyed; a red flag after 24 h unread."""
    if not t or t.get("stage") in (None, "none"):
        return ""
    names = s.get("_agent_names") or {}
    if t["stage"] == "gone":
        return (f'<div class="trail"><span class="on">✉ sent {ago_html(parse_ts(t.get("sent_at")))}</span> → '
                '<span class="warnx">card removed, but nobody recorded reading your answer</span></div>')
    order = ["sent", "received", "done"]
    st = "done" if t["stage"] in ("done", "acted") else t["stage"]
    reached = order[:order.index(st) + 1]
    sent_at = parse_ts(t.get("sent_at"))
    rec_at = parse_ts(t.get("received_at"))
    by = str(t.get("by") or "")
    by_txt = ("by Desk Lead, for the agent" if by == "g0_desk_lead" else "by the dashboard" if by == "dashboard"
              else ("by " + names.get(by, by.replace("_", " "))) if by
              else ("for " + names.get(str(t.get("agent") or ""), str(t.get("agent") or "").replace("_", " "))).strip()
              if t.get("agent") else "")
    v = t.get("verdict")
    last = ("✓ closed automatically" if t.get("auto") and t["stage"] == "done" else
            "✓ acted on" if t["stage"] == "acted" else
            "✓ done" if v in ("done", "confirmed") else "✓ closed: no" if v == "no" else
            "⏳ working on it" if t["stage"] == "received" else "✓ done")
    steps = [("sent", f'{e("✉ sent")} {ago_html(sent_at)}'),       # AK-133: ages count live in the browser
             ("received", e(f'📥 received{(" " + by_txt) if by_txt and by_txt != "for" else ""}')
              + ((" " + ago_html(rec_at)) if rec_at else "") if "received" in reached else e("📥 received")),
             ("done", e(last if st == "done" else ("⏳ acting on it" if st == "received" else "✓ done")))]
    if t.get("auto") and t["stage"] == "done":
        steps = [steps[0], ("done", e(last))]
    parts = [f'<span class="{"on" if k in reached else "off"}">{txt}</span>' for k, txt in steps]
    if v == "unconfirmed":
        parts.append('<span class="warnx">its own check does not see it done yet</span>')
    late = (f'<div class="nnote bad">⚠ Not picked up yet: sent {ago_html(sent_at)} and whoever asked has not read it '
            f'in {fa_mod.NOT_PICKED_UP_H if fa_mod else 24} h.</div>') if t.get("late") else ""
    return f'<div class="trail" aria-label="what happened to your answer">{" → ".join(parts)}</div>{late}'


def acted_on(s: dict) -> list[dict]:
    """Answers whose item its agent has since stopped listing: the answer was acted on.
    Newest first, last DONE_SHOWN_DAYS days."""
    live = {n["id"] for n in s["needs"]} | {x["id"] for n in s["needs"] for x in n.get("also", [])}
    cutoff = s["now"] - dt.timedelta(days=DONE_SHOWN_DAYS)
    seen, out = set(), []
    for r in reversed(s["replies"]["all"]):
        nid = str(r["need_id"])
        if nid in live or nid in seen or not r.get("_at") or r["_at"] < cutoff:
            continue
        seen.add(nid)
        out.append(r)
    return out


CREATE_WORDS = ("create", "sign up", "signup", "make", "open", "register", "set up")


def ask_domain(where: str) -> str:
    """The website an ask points at: 'dash.cloudflare.com/sign-up, then ...' -> 'cloudflare.com'."""
    import re
    m = re.search(r"([a-z0-9-]+(?:\.[a-z0-9-]+)+)", where.lower())
    if not m:
        return ""
    host = m.group(1)
    if host.endswith((".json", ".png", ".md", ".env", ".py", ".txt")):
        return ""
    parts = host.split(".")
    return ".".join(parts[-2:])


TOPIC_TASKS = ("spending", "email")   # topics, not one task: a renewal must never hide behind another money card


def same_task_key(n: dict) -> str | None:
    """Two asks are the same real-world task when an agent says so (a shared 'task' key),
    or when both ask to create an account on the same website."""
    if n.get("task") and str(n["task"]).strip().lower() not in TOPIC_TASKS:
        return "task:" + str(n["task"]).strip().lower()
    if n.get("same_as"):
        return "id:" + str(n["same_as"])
    w = n["what"].lower()
    dom = ask_domain(n["where"])
    if dom and (n["kind"] == "account" or "account" in w) and any(c in w for c in CREATE_WORDS):
        return "account:" + dom
    return None


def merge_same_ask(items: list[dict]) -> list[dict]:
    """One card per real-world task, listing every agent it unblocks, so nothing is done twice."""
    keep: dict[str, dict] = {}
    out = []
    for n in items:
        k = same_task_key(n)
        if k and k in keep:
            m = keep[k]
            for blk in n["blocks"] + [n["agent"]]:
                if blk not in m["blocks"]:
                    m["blocks"].append(blk)
            m["also"].append(n)
            if (effort_min(n["effort"]) or 0) > (effort_min(m["effort"]) or 0):
                m["effort"] = n["effort"]  # the bigger of the two asks covers both
            if len(n["steps"]) > len(m["steps"]):
                m["steps"] = n["steps"]
            continue
        n["also"] = []
        if k:
            n["blocks"] = n["blocks"] + ([n["agent"]] if n["agent"] not in n["blocks"] else [])
            keep[k] = n
        out.append(n)
    return out


NEED_CLOSED = ("done", "resolved", "closed")      # a needs-file "status" that means nothing is asked any more


def needs(s: dict) -> list[dict]:
    """One list: agents' needs files first, then the dashboard's own checks."""
    names = {a["id"]: a["name"] for a in s["agents"]}
    today = s["now"].astimezone().date()
    out, seen = [], set()
    for aid, items in s["af"]["needs"].items():
        for i, x in enumerate(items):
            if str(x.get("status") or "").strip().lower() in NEED_CLOSED:   # whoever asked has closed it (AK-8, 26 Dec)
                continue
            nid = str(x.get("id") or f"{aid}-{i + 1}")
            if nid in seen:
                nid = f"{nid}~{i + 1}"
            seen.add(nid)
            out.append({"id": nid, "agent": aid, "agent_name": names.get(aid, aid), "what": str(x["what"]),
                        "where": str(x.get("where") or ""), "why": str(x.get("why") or ""),
                        "when": str(x.get("when") or ""), "effort": str(x.get("effort") or ""),
                        "due_raw": str(x.get("due") or ""), "task": x.get("task"), "same_as": x.get("same_as"),
                        "check": x.get("check") if isinstance(x.get("check"), dict) else None,
                        "after": x.get("after") if isinstance(x.get("after"), dict) else None,
                        "kind": x.get("kind") if x.get("kind") in NEED_KINDS else "info",
                        "ticket": str(x.get("ticket") or "") or None,
                        "blocks": [str(b) for b in as_list(x.get("blocks")) if isinstance(b, (str, int))],
                        "steps": [str(t) for t in as_list(x.get("steps")) if isinstance(t, (str, int))],
                        "asker": fa_mod.asker(x, aid) if fa_mod else {"kind": "agent", "id": aid, "session": ""},
                        # AK-108/133: a card with a "default" is a notice ("We'll X on <day> unless you say no"),
                        # not a question: it never counts as open and shows in its own row with a No button.
                        "default": x["default"] if isinstance(x.get("default"), dict) else None,
                        "now": False})
    publishers_ask = bool(s["af"]["needs"].get("g6_publishers"))
    for x in actions(s):
        if publishers_ask and x["ticket"] == "AK-15":   # the Publishers' own steps replace this summary
            continue
        u = x["urgency"]
        slug = "".join(ch if ch.isalnum() else "-" for ch in x["what"].lower())[:40].strip("-")
        out.append({"id": f"dashboard-{slug}", "agent": "g0_run_monitor", "agent_name": "Dashboard check",
                    "what": x["what"], "where": x["where"], "why": x["why"], "when": x["when"], "effort": "",
                    "kind": "money" if x["ticket"] == "AK-8" else "account" if "account" in x["what"].lower() or "key" in x["what"].lower() else "decision",
                    "ticket": x["ticket"], "blocks": [], "steps": [], "now": u == "NOW", "optional": u in ("OPTIONAL", "LATER"),
                    "asker": {"kind": "job", "id": "g0_run_monitor", "session": ""}})
    out = merge_same_ask(out)
    rep = s["replies"]["by_need"]
    for n in out:
        n["reply"] = rep.get(n["id"])
        n["trail"] = need_trail(s, n["reply"], True, (n.get("asker") or {}).get("kind", "agent"))
        n["done"] = bool(n["reply"] and n["reply"].get("done"))
        n["due"] = need_due(n)
        n["overdue"] = bool(n["due"] and n["due"] < today) and not n["done"]
        n["mins"] = effort_min(n["effort"])
        n["why_now"] = need_priority(n, s)
        n["confirm"] = need_check(n, s["env"], s["root"])
        n["lane"] = need_lane(n)
    mark_later_and_reopened(s, out)
    # overdue and NOW first, then what blocks most agents, then dated, then the rest; optional last
    out.sort(key=lambda n: (n["done"], bool(n.get("later")), not (n["overdue"] or n["now"]), not n["why_now"], bool(n.get("optional")),
                            -len(n["blocks"]), n["due"] or dt.date.max))
    return out


def jira_post_comment(env: dict, ticket: str, text: str) -> tuple[str, str]:
    """('posted', id) or ('queued', why). Only AK-n tickets; never raises."""
    if not TICKET_RE.match(ticket or ""):
        return "skipped", "no valid AK ticket on this item"
    if not env.get("_jira_creds"):
        return "queued", "no Jira token in .env yet; a Claude session copies it across"
    email, token = env["_jira_creds"]
    base = os.environ.get("JIRA_BASE", JIRA_SITE)
    body = json.dumps({"body": {"type": "doc", "version": 1, "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": text[:30000]}]}]}}).encode()
    req = urllib.request.Request(f"{base}/rest/api/3/issue/{ticket}/comment", data=body, method="POST", headers={
        "Accept": "application/json", "Content-Type": "application/json",
        "Authorization": "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return "posted", str(json.loads(r.read().decode()).get("id", ""))
    except Exception as ex:
        why = (f"Jira said {ex.code}" if isinstance(ex, urllib.error.HTTPError)
               else "no connection" if isinstance(ex, (urllib.error.URLError, OSError)) else type(ex).__name__)
        return "queued", why


def reply_key(r: dict) -> str:
    """One key per answer: item, time and a short hash of what was said."""
    import hashlib
    h = hashlib.sha1(f'{r.get("text")}|{bool(r.get("done"))}'.encode("utf-8")).hexdigest()[:8]
    return f'{r.get("need_id")}@{r.get("at")}#{h}'


def sync_of(sync: dict, r: dict) -> dict:
    """The Jira-copy record for an answer; also finds records written before the key had a hash."""
    return sync.get(reply_key(r)) or sync.get(f'{r.get("need_id")}@{r.get("at")}') or {}


def sync_replies(root: Path, env: dict, limit: int = 5) -> dict:
    """Copy replies not yet on Jira. The sync file is rewritten atomically."""
    rs = read_replies(root)
    sync = dict(rs["sync"])
    tried = 0
    for r in rs["all"]:
        k = reply_key(r)
        if sync_of(sync, r).get("status") in ("posted", "skipped") or tried >= limit:
            continue
        tried += 1
        if looks_like_secret(str(r.get("text") or "")):
            sync[reply_key(r)] = {"status": "skipped", "detail": "looks like a credential: never sent to Jira",
                                  "at": utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), "ticket": r.get("ticket")}
            continue
        text = (f'the owner answered on the dashboard about "{r.get("what") or r["need_id"]}" ({r["need_id"]}): '
                f'{r.get("text") or "(no text)"}' + (" [marked done]" if r.get("done") else ""))
        status, detail = jira_post_comment(env, str(r.get("ticket") or ""), text)
        sync[k] = {"status": status, "detail": detail, "at": utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "ticket": r.get("ticket")}
    if tried:
        p = root / "data" / "inbox" / "jira_sync.json"
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(sync, indent=1), encoding="utf-8")
        os.replace(tmp, p)
    return sync


SECRET_MSG = ("That looks like a password or key. Don't paste it here: nothing was saved or sent. "
              "Put it in .env, or tell Claude in chat to do it.")
_SECRET_RES = [__import__("re").compile(p, __import__("re").I) for p in (
    r"cfat_", r"ATATT", r"(?<![a-z])sk-[a-z0-9_-]{8,}", r"gh[pousr]_[a-z0-9]{10,}", r"github_pat_", r"xox[abprs]-",
    r"AKIA[0-9A-Z]{12,}", r"\bbearer\s+\S{8,}", r"AIza[0-9a-z_-]{20,}", r"glpat-", r"-----BEGIN [A-Z ]*PRIVATE KEY",
    r"\b(pass(word)?|pwd|token|secret|api[ _-]?key|api)\s*[:=]",
    r"[0-9a-f]{32,}", r"[a-z0-9+/_=-]{32,}")]
DUP_WINDOW_S = 60
_sync_lock = threading.Lock()


def looks_like_secret(text: str) -> bool:
    """True for anything shaped like a credential. Errs on the side of refusing."""
    t = str(text or "")
    for rx in _SECRET_RES:
        for m in rx.finditer(t):
            s = m.group(0)
            if rx.pattern.startswith("[a-z0-9+/_=-]"):  # long run: needs a mix (not one long word or a path)
                if not (any(c.isdigit() for c in s) and any(c.isalpha() for c in s)) or s.count("/") > 2:
                    continue
            return True
    return False


def _sync_in_background(root: Path, env: dict) -> None:
    def run():
        with _sync_lock:
            try:
                sync_replies(root, env)
            except OSError:
                pass  # the reply is saved; the Jira copy is retried on the next answer or --sync-replies
    threading.Thread(target=run, daemon=True).start()


def save_reply(root: Path, s: dict, need_id: str, text: str, done: bool, background: bool = False) -> str | None:
    """Append one answer. Ticket and wording come from the live need, never from the form.
    Returns an error message, or None. Credentials are refused before anything is written;
    the same answer to the same item within a minute is saved only once."""
    n = next((x for x in s["needs"] if x["id"] == need_id or any(y["id"] == need_id for y in x.get("also", []))), None)
    if n is None:
        return "That item is no longer on the list (its agent may have removed it). Nothing was saved."
    text = text.strip()[:4000]
    if looks_like_secret(text):
        return SECRET_MSG
    if not text and not done:
        return "Type an answer, or press Done."
    now = utcnow()
    with _reply_lock:
        last = read_replies(root)["by_need"].get(n["id"])
        if (last and last.get("_at") and str(last.get("text") or "") == text and bool(last.get("done")) == done
                and 0 <= (now - last["_at"]).total_seconds() < DUP_WINDOW_S):
            return None  # a double click: already saved
    at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    recs = [{"need_id": x["id"], "at": at, "text": text, "done": done, "ticket": x["ticket"], "agent": x["agent"],
             "what": x["what"]} for x in [n] + n.get("also", [])]
    d = root / "data" / "inbox"
    with _reply_lock:
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "replies.jsonl", "a", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs))
            fh.flush()
            os.fsync(fh.fileno())
    if background:
        _sync_in_background(root, s["env"])
    else:
        with _sync_lock:
            try:
                sync_replies(root, s["env"])
            except OSError:
                pass  # the reply itself is saved; the Jira copy is retried next time
    return None


# --------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------

CSS = """
:root{--bg:#f6f3ee;--card:#fffdf9;--ink:#24211d;--mute:#6d665c;--faint:#a39b8f;--line:#e3ddd2;--soft:#efe9df;
--live:#2f8a4f;--partly:#b07a0c;--wait:#2f6fb5;--build:#7a4fb5;--none:#9a9286;--bad:#b83a32;--accent:#8a5a2b;
--seq:#8a5a2b;--seq-soft:#e8d6c2;--you:#c03d78}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#1b1916;--card:#24211d;--ink:#eee8de;
--mute:#a8a094;--faint:#7d766b;--line:#3a352e;--soft:#2c2823;--live:#5cc07c;--partly:#e2a83a;--wait:#6ea6e8;
--build:#b08be0;--none:#857e72;--bad:#e8665c;--accent:#d9a46c;--seq:#d9a46c;--seq-soft:#4a3a2a;--you:#f07cb0}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.5 "Segoe UI",system-ui,-apple-system,sans-serif}
header{position:sticky;top:0;background:var(--bg);border-bottom:1px solid var(--line);z-index:5}
.top{max-width:1180px;margin:0 auto;padding:12px 16px 0;display:flex;flex-wrap:wrap;align-items:baseline;gap:6px 16px}
.brand{font-weight:700;font-size:17px}.brand small{font-weight:400;color:var(--mute);margin-left:8px;font-size:14px}.fresh{margin-left:auto;color:var(--mute);font-size:12.5px}
nav{max-width:1180px;margin:0 auto;padding:6px 10px 0;display:flex;gap:2px;overflow-x:auto}
nav a{padding:8px 12px;color:var(--mute);text-decoration:none;border-bottom:3px solid transparent;white-space:nowrap}
nav a.on{color:var(--ink);border-color:var(--accent);font-weight:600}
main{max-width:1180px;margin:0 auto;padding:18px 16px 60px}
h1{font-size:22px;margin:0 0 12px}h2{font-size:15px;margin:26px 0 10px;color:var(--mute);text-transform:uppercase;letter-spacing:.06em}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.row{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}
.meta{font-size:12.5px;color:var(--mute)}
code{font-family:Consolas,monospace;font-size:12.5px}a{color:var(--accent)}
/* status */
.st{display:inline-flex;align-items:center;gap:4px;font-size:11px;font-weight:700;letter-spacing:.04em;white-space:nowrap}
.c-LIVE{color:var(--live)}.c-PARTLY{color:var(--partly)}.c-WAITING{color:var(--wait)}.c-BEING{color:var(--build)}
.c-NOT{color:var(--none)}.c-BAD{color:var(--bad)}.c-UNK{color:var(--faint)}.c-YOUW{color:var(--you)}.c-IDLE{color:var(--wait)}.c-FAIL{color:var(--bad)}
.tag{display:inline-block;font-size:10.5px;font-family:Consolas,monospace;padding:0 5px;border-radius:4px;background:var(--soft);color:var(--mute)}
.lbl{font-size:10px;font-weight:700;letter-spacing:.05em;padding:1px 5px;border-radius:4px;border:1px dashed var(--faint);color:var(--mute);white-space:nowrap}
.lbl.LIVE,.lbl.REAL{border-style:solid;border-color:var(--live);color:var(--live)}
.lbl.DELAYED,.lbl.ESTIMATED{border-color:var(--partly);color:var(--partly)}
/* hover explanations */
[data-tip]{position:relative;cursor:help}
[data-tip]:hover::after,[data-tip]:focus::after{content:attr(data-tip);position:absolute;left:0;top:100%;margin-top:6px;z-index:9;
width:max-content;max-width:min(340px,80vw);white-space:normal;background:var(--ink);color:var(--bg);font:12.5px/1.45 "Segoe UI",sans-serif;
font-weight:400;letter-spacing:0;text-transform:none;padding:8px 10px;border-radius:8px;box-shadow:0 4px 14px rgba(0,0,0,.2)}
details>summary{cursor:pointer;color:var(--mute);font-size:13px;list-style:none}details>summary::-webkit-details-marker{display:none}
details>summary::before{content:"\\25B8 ";}details[open]>summary::before{content:"\\25BE ";}
/* today */
.act{display:grid;grid-template-columns:auto 1fr;gap:4px 12px;align-items:start;border-left:6px solid var(--none)}
.act.NOW{border-left-color:var(--bad)}.act.BEFORE{border-left-color:var(--partly)}
.act .big{font-size:26px;line-height:1}.act h3{margin:0;font-size:16px}.act .when{font-size:12.5px;color:var(--mute)}
.kv{display:grid;grid-template-columns:56px 1fr;gap:3px 10px;font-size:13.5px;margin-top:6px}.kv b{color:var(--mute);font-weight:600}
.moneybox .mgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:16px}
.mlist{list-style:none;margin:6px 0 0;padding:0;display:flex;flex-direction:column;gap:5px;font-size:13px}
.mlist li{display:grid;grid-template-columns:46px 1fr auto;gap:6px;align-items:baseline}.mdate{color:var(--mute);font-variant-numeric:tabular-nums}
.mname{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.mamt{font-variant-numeric:tabular-nums}.mlist li .meta{grid-column:2 / 4;margin-top:-4px}
.pcoff.safe{border-left:6px solid var(--live)}.pcoff.busy{border-left:6px solid var(--partly)}
.pcbar{position:relative;display:flex;height:34px;margin:12px 0 2px;border-radius:8px;overflow:hidden;border:1px solid var(--line)}
.pcseg{display:flex;align-items:center;justify-content:center;font-style:normal;font-size:12px;color:#fff;overflow:hidden;white-space:nowrap}
.pcseg.b{background:var(--partly)}.pcseg.q{background:var(--live)}.pcnow{position:absolute;top:-2px;bottom:-2px;width:3px;background:var(--ink);box-shadow:0 0 0 1px var(--card)}
.pcticks{position:relative;height:16px;font-size:11px;color:var(--mute)}.pcticks span{position:absolute;transform:translateX(-2px)}
.pclist{list-style:none;margin:10px 0 0;padding:0;display:flex;flex-direction:column;gap:6px;font-size:13px}.pclist b{font-variant-numeric:tabular-nums}
.pcwarn{margin-top:10px;padding:10px 12px;border-radius:8px;background:var(--bad);color:#fff;font-size:14px}.pcwarn.soft{background:var(--soft);color:var(--ink);border:1px solid var(--partly)}
.hero{font-size:34px;font-weight:700;line-height:1.1}.hero small{font-size:15px;color:var(--mute);font-weight:400}
.slots{display:flex;gap:10px;margin:8px 0}.slot{width:46px;height:62px;border:2px dashed var(--faint);border-radius:6px;display:grid;place-items:center;color:var(--faint);font-size:20px}
.slot.used{border:2px solid var(--live);background:var(--soft);color:var(--live)}
.slot.held{border:2px solid var(--partly);background:var(--soft);color:var(--partly)}.slot.q{border-color:var(--bad);color:var(--bad)}
.slotcard.bad{border:2px solid var(--bad)}.slotrow{display:flex;gap:16px;align-items:center}
.slots.big .slot{width:58px;height:78px;font-size:26px}
.reset{flex:1;min-width:110px}.cd{font-size:22px;font-weight:700}
.wkbar{height:8px;border-radius:99px;background:var(--soft);overflow:hidden;margin:6px 0 2px}.wkbar span{display:block;height:100%;background:var(--wait)}
.wkd{display:flex;justify-content:space-between;font-size:10px;color:var(--faint)}.wkd i{font-style:normal}
.hist{display:flex;gap:6px;margin-top:10px;flex-wrap:wrap}.wk{display:flex;gap:2px}
.wk b{width:12px;height:16px;border-radius:2px;border:1px dashed var(--faint)}
.wk b.used{background:var(--live);border:none}.wk b.held{background:var(--partly);border:none}
.wk b.silent{border:1.5px dashed var(--bad)}.wk b.pre{border:1px dotted var(--line)}
.sbar{display:flex;height:16px;border-radius:99px;overflow:hidden;gap:2px;margin:8px 0}
.sbar i{display:block;height:100%}
.legend{display:flex;flex-wrap:wrap;gap:6px 14px;font-size:12.5px;color:var(--mute)}
.legend span{display:inline-flex;align-items:center;gap:5px}.sw{width:10px;height:10px;border-radius:3px;display:inline-block}
.dots{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:6px}
.dot{width:18px;height:18px;border-radius:50%;display:inline-block}
/* diagrams */
figure{margin:0}figcaption{font-size:12.5px;color:var(--mute);margin-top:8px}
svg.dia{width:100%;height:auto;display:block;font-family:"Segoe UI",system-ui,sans-serif}
.dia .node{fill:var(--card);stroke-width:2.5}.dia a:hover .node{filter:brightness(.97);stroke-width:3.5}
.dia .s-LIVE{stroke:var(--live)}.dia .s-PARTLY{stroke:var(--partly)}.dia .s-WAITING{stroke:var(--wait)}
.dia .s-BEING{stroke:var(--build)}.dia .s-NOT{stroke:var(--none);stroke-dasharray:6 5}.dia .s-YOU{stroke:var(--accent)}
.dia .f-LIVE{fill:var(--live)}.dia .f-PARTLY{fill:var(--partly)}.dia .f-WAITING{fill:var(--wait)}.dia .f-BEING{fill:var(--build)}
.dia .f-NOT{fill:var(--none)}.dia .f-YOU{fill:var(--accent)}.dia .s-UNK{stroke:var(--faint);stroke-dasharray:2 4}.dia .f-UNK{fill:var(--faint)}
.dia .s-YOUW{stroke:var(--you);stroke-width:3.5}.dia .f-YOUW{fill:var(--you)}.dia .s-IDLE{stroke:var(--wait);stroke-dasharray:1 5;stroke-linecap:round}
.dia .f-IDLE{fill:var(--wait)}.dia .s-FAIL{stroke:var(--bad);stroke-width:3.5}.dia .f-FAIL{fill:var(--bad)}
.dia .t{fill:var(--ink);font-size:13.5px;font-weight:600}.dia .m{fill:var(--mute);font-size:11.5px}.dia .k{font-size:10.5px;font-weight:700;letter-spacing:.04em}
.dia .edge{stroke:var(--faint);stroke-width:2;fill:none}.dia .edge.fb{stroke-dasharray:5 5}
.dia .el{fill:var(--mute);font-size:11px}.dia .arrow{fill:var(--faint)}
.dia .grp{fill:var(--soft);stroke:var(--line);stroke-width:1.5}.dia .gh{fill:var(--ink);font-size:13px;font-weight:700}
.dia .chip{fill:var(--card);stroke-width:2}.dia .ct{fill:var(--ink);font-size:12px}.dia .badge{fill:var(--accent)}.dia .bt{fill:var(--bg);font-size:11px;font-weight:700}
.scroll{overflow-x:auto}.scroll svg.dia{min-width:820px}
/* charts */
svg.ch{width:100%;height:auto;display:block;font-family:"Segoe UI",system-ui,sans-serif}svg.ch.spark{width:120px;flex:none}svg.ch.strip{max-width:560px}svg.ch.hist{max-width:640px}svg.ch.gauge{max-width:260px;margin:0 auto}
.ch .ax{stroke:var(--line);stroke-width:1}.ch .tl{fill:var(--mute);font-size:11px}.ch .bar{fill:var(--seq)}
.ch .zone{fill:var(--live);opacity:.08}.ch .zl{fill:var(--live);font-size:11px;font-weight:600}
.ch .pt{fill:var(--seq);stroke:var(--card);stroke-width:2}.ch .pt.ours{fill:var(--live)}
.ch .ln{stroke:var(--seq);stroke-width:2;fill:none}.ch .val{fill:var(--ink);font-size:12px;font-weight:600}
.ch .hit:hover .pt,.ch .hit:hover .bar{opacity:.75}
.gauge .trk{stroke:var(--soft)}.gauge .g1{stroke:var(--live)}.gauge .g2{stroke:var(--wait)}.gauge .g3{stroke:var(--partly)}
.gauge .cap{stroke:var(--ink);stroke-width:2}.gauge .gv{fill:var(--ink);font-size:30px;font-weight:700}.gauge .gk{fill:var(--mute);font-size:12px}
/* books */
.book{display:grid;grid-template-columns:120px 1fr;gap:16px}
.cover{width:120px;aspect-ratio:8.5/11;border-radius:6px;object-fit:contain;background:var(--soft);border:1px solid var(--line)}
.coverrow{display:flex;gap:8px;flex-wrap:wrap;margin-top:6px}.cover.mini{width:64px}
.nocover{display:grid;place-items:center;color:var(--faint);font-size:12px;text-align:center;border:2px dashed var(--line)}
.steps{display:flex;gap:3px;margin:10px 0 4px}.steps div{flex:1;height:10px;border-radius:3px;background:var(--soft)}
.steps .done{background:var(--live)}.steps .part{background:var(--partly)}
.stepl{display:flex;gap:3px;font-size:11px;color:var(--mute)}.stepl span{flex:1;text-align:center}
table{width:100%;border-collapse:collapse;font-size:13.5px}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:middle}
th{color:var(--mute);font-weight:600;font-size:12px}td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}.tw{overflow-x:auto}
/* needs inbox (AK-21) */
.nstat{display:flex;flex-wrap:wrap;gap:8px 28px;align-items:baseline;margin-bottom:10px}.nstat .hero{font-size:28px}
.ngrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(300px,100%),1fr));gap:12px}
.need{display:flex;flex-direction:column;gap:6px;border-left:6px solid var(--wait)}.need.late{border-left-color:var(--bad);box-shadow:0 0 0 2px var(--bad) inset}
.need.done{opacity:.45;border-left-color:var(--live)}.need h3{margin:0;font-size:15.5px;line-height:1.3}
.nhead{display:flex;gap:10px;align-items:flex-start}.kico{flex:none;width:34px;height:34px;border-radius:50%;display:grid;place-items:center;font-size:17px;background:var(--soft);color:var(--ink)}
.k-money{background:var(--bad);color:#fff}.k-account{background:var(--wait);color:#fff}.k-decision{background:var(--partly);color:#fff}.k-approval{background:var(--live);color:#fff}
.chips{display:flex;flex-wrap:wrap;gap:4px;margin-top:3px}.chip{font-size:11.5px;padding:1px 7px;border-radius:99px;background:var(--soft);color:var(--mute);overflow-wrap:anywhere}
.chip.bad{background:var(--bad);color:#fff;font-weight:700}.chip.ok{background:var(--live);color:#fff;font-weight:700}.chip.warn{background:var(--partly);color:#fff}
.drow{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center;justify-content:space-between;padding:8px 0;border-bottom:1px solid var(--line)}.drow:last-child{border-bottom:0}.dwhat{flex:1 1 260px;min-width:0;overflow-wrap:anywhere}.nobtn{white-space:nowrap}
.tneed{display:flex;gap:10px;align-items:center;color:inherit;text-decoration:none;border-left:5px solid var(--bad)}.tneed:hover{border-color:var(--accent)}
.tneed h3{margin:0;font-size:14.5px}.tsum{font-size:15px;margin:6px 0 10px}.tsum a{font-weight:700}
.acted{display:flex;gap:8px;align-items:center;font-size:13px;padding:4px 0;border-bottom:1px solid var(--line)}.chip.both{background:var(--accent);color:var(--bg);font-weight:700}.chip.blk{border:1px solid var(--line);background:none}
.where{font-size:13px;overflow-wrap:anywhere}
.fs{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:2px 0 12px;font-size:12.5px}.fs .chip{font-size:12px}
.fr-ontime{color:var(--live)}.fr-late{color:var(--partly)}.fr-stopped,.fr-failed,.fr-never{color:var(--bad)}.fr-ondemand,.fr-unknown{color:var(--mute)}
.fd-ontime{fill:var(--live)}.fd-late{fill:var(--partly)}.fd-stopped,.fd-failed,.fd-never{fill:var(--bad)}.fd-ondemand{fill:var(--wait)}.fd-unknown{fill:var(--faint)}
.stale{opacity:.6}.stale::before{content:"⚠ out of date";display:inline-block;background:var(--bad);color:#fff;font-size:11.5px;font-weight:700;padding:1px 7px;border-radius:99px;margin-bottom:6px}
.cl{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(170px,100%),1fr));gap:10px}
.clc{padding:8px;display:flex;flex-direction:column;gap:5px}.clc .ph{display:block;aspect-ratio:3/4;border-radius:8px;overflow:hidden;background:var(--soft);position:relative}
.clc .ph img{width:100%;height:100%;object-fit:cover;display:block}.clc .ph .play{position:absolute;inset:auto 6px 6px auto;background:#000a;color:#fff;border-radius:99px;padding:1px 8px;font-size:12px}
.clc .ph .none{display:flex;height:100%;align-items:center;justify-content:center;font-size:30px;color:var(--mute)}
.clf{display:flex;flex-wrap:wrap;gap:5px;margin:6px 0 10px}.clf a{text-decoration:none}.clf .on{outline:2px solid var(--accent)}
.clcount{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:8px}.clcount .card{padding:6px 12px;text-align:center;min-width:86px}.clcount b{font-size:22px;display:block}
.wl{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(290px,100%),1fr));gap:10px}.wlc{border-top:4px solid var(--line)}
.wlc.doing{border-color:var(--build)}.wlc.waiting{border-color:var(--you)}.wlc.done{border-color:var(--live)}
.wlc h3{margin:0 0 6px;font-size:14px}.wli{display:flex;gap:6px;align-items:baseline;font-size:13.5px;padding:4px 0;border-bottom:1px solid var(--line)}
.wli:last-child{border-bottom:0}.wli .w{flex:1;overflow-wrap:anywhere}.wli .meta{white-space:nowrap}.wli.auto .w{color:var(--mute)}
.veto{border-left:6px solid var(--partly)}.vhead{font-size:15.5px;margin-bottom:8px}
.vgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(250px,100%),1fr));gap:10px}
.vtile{display:flex;gap:10px;border:1px solid var(--line);border-radius:10px;padding:8px;background:var(--bg)}
.vthumb{flex:none;width:72px;height:96px;border-radius:6px;overflow:hidden;position:relative;display:grid;place-items:center;background:var(--soft);font-size:11px;color:var(--mute);text-align:center}
.vthumb img{width:100%;height:100%;object-fit:cover}.vthumb .play{position:absolute;color:#fff;font-size:22px;text-shadow:0 0 6px #000}
.vbody{display:flex;flex-direction:column;gap:4px;min-width:0}.vhook{font-size:13px;font-weight:600}
.inl button.stop{background:var(--bad);border-color:var(--bad);color:#fff;font-weight:700}.inl button.ok{background:var(--live);border-color:var(--live);color:#fff;font-weight:700}
.vagree{margin-top:10px;font-size:14px}
.xgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(260px,100%),1fr));gap:10px;margin-top:12px}.xbox{font-size:13.5px}
.xh{font-weight:700;font-size:13px;color:var(--mute);margin-bottom:4px}
.wplan{margin-bottom:12px}.wstrip{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:4px;margin:10px 0}
.wday{border:1px solid var(--line);border-radius:8px;padding:4px;text-align:center;min-height:88px;display:flex;flex-direction:column;gap:3px}
.wday.today{border:2px solid var(--accent)}.wday.past{opacity:.55}.wd{font-size:11px;color:var(--mute);line-height:1.2}
.wposts{display:flex;flex-direction:column;gap:2px;align-items:center}.pt{display:flex;gap:3px;align-items:center}
.pt small{font-size:11px;color:var(--mute);font-variant-numeric:tabular-nums}.wn{font-weight:700;font-size:13px;margin-top:auto}
.pq{font-style:normal;font-size:11px;width:18px;height:18px;border-radius:4px;display:grid;place-items:center;background:var(--soft)}
.pq.p-pinterest{background:#e60023;color:#fff}.pq.p-instagram{background:#c13584;color:#fff}.pq.p-tiktok{background:#111;color:#fff}.pq.p-youtube_shorts{background:#ff0000;color:#fff}
.cycle{font-size:13.5px;margin-top:8px}.need.later{opacity:.7;border-style:dashed}
.nnote{font-size:13.5px;margin-top:8px;padding:6px 8px;border-radius:8px;background:var(--soft)}.nnote.bad{border-left:4px solid var(--bad)}
.ceo{border-left:6px solid var(--accent);font-size:14px;display:flex;flex-direction:column;gap:2px}
.runson{font-size:14px}.nrun{margin-top:10px;display:flex;flex-wrap:wrap;gap:4px;align-items:center}.rf button.choice{background:var(--soft);font-weight:600;flex:0 1 auto}
.bweeks{display:flex;gap:4px;align-items:flex-end;height:70px;margin-top:6px;position:relative;border-bottom:1px solid var(--line)}
.bweeks::after{content:"";position:absolute;left:0;right:0;bottom:var(--cap);border-top:1px dashed var(--faint)}
.bw{flex:1;height:100%;display:flex;flex-direction:column;justify-content:flex-end;align-items:center}.bw i{display:block;width:70%;background:var(--live);border-radius:3px 3px 0 0;min-height:2px}
.bw span{font-size:9px;color:var(--faint)}
.rtrow{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(170px,100%),1fr));gap:10px}.rt{border-left:5px solid var(--live)}.rt.you{border-left-color:var(--you)}
.pgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(240px,100%),1fr));gap:12px}
.post{display:flex;flex-direction:column;gap:6px;padding:10px}.post img,.post video{width:100%;max-height:360px;object-fit:contain;border-radius:8px;background:var(--soft)}
.nomedia{height:160px;display:grid;place-items:center;border:2px dashed var(--bad);border-radius:8px;color:var(--bad);font-weight:700}
.cap{font-size:12.5px;white-space:pre-wrap;max-height:9.5em;overflow:auto;color:var(--ink)}.ptitle{font-size:13px}
h3.plat{margin:18px 0 8px;font-size:16px}.pf details summary{font-size:12.5px}.pf{flex-direction:column}
.inl button.okbig,.okbig{font:inherit;font-weight:700;padding:6px 14px;border-radius:10px;border:none;background:var(--live);color:#fff;cursor:pointer;margin:8px 0}
.vid{display:inline-block;padding:6px 8px;border:1px solid var(--line);border-radius:6px;font-size:12px}
.thumbs{display:flex;gap:6px;flex-wrap:wrap}.thumbs img{height:64px;max-width:110px;object-fit:contain;border-radius:6px;border:1px solid var(--line);background:#fff}
.stp .inl button,.where .inl button{padding:0 6px;font-size:12px}.stp{margin:4px 0;padding-left:20px;font-size:13px}.stp li{margin:2px 0}
.bubble{font-size:12.5px;background:var(--soft);border-radius:10px;padding:5px 9px;overflow-wrap:anywhere}
.trail{font-size:12px;margin-top:3px}.trail .on{font-weight:700;color:var(--live)}.trail .off{color:var(--faint)}.trail .warnx{color:var(--partly);margin-left:6px}
.acted .trail{flex-basis:100%;margin:0 0 0 22px}.acted{flex-wrap:wrap}.chip.who{border:1px solid var(--accent);background:none;color:var(--accent);font-weight:700}
.rf{display:flex;gap:6px;align-items:stretch;margin-top:auto}.rf textarea{flex:1;min-width:0;resize:vertical;font:inherit;font-size:13px;padding:5px 8px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink)}
.rf button{font:inherit;font-size:13px;padding:4px 10px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--ink);cursor:pointer}
.rf button.ok{background:var(--live);border-color:var(--live);color:#fff;font-weight:600}.rf.busy{opacity:.5}.rf.busy::after{content:"Saving…";font-size:12px;color:var(--mute)}
details.more{margin-top:12px}details.more>summary{font-size:14px;padding:4px 0}
.flash{padding:10px 14px;border-radius:10px;margin-bottom:10px;font-weight:600}.flash.ok{background:var(--live);color:#fff}.flash.bad{background:var(--bad);color:#fff}
.warnline{margin-bottom:10px;border-color:var(--bad)}
.lane{margin:14px 0 6px}.lanehead{font-weight:700;font-size:15px;margin-bottom:8px}.l-now .lanehead{color:var(--bad)}
.rf{flex-wrap:wrap}.rf textarea{flex:1 1 100%}.rf button{flex:1}
/* books (AK-22) */
.bgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(340px,100%),1fr));gap:12px}
.bookcard{display:grid;grid-template-columns:110px 1fr;gap:14px;color:inherit;text-decoration:none}.bookcard:hover{border-color:var(--accent);box-shadow:0 2px 10px rgba(0,0,0,.12)}
.bookcard .cover{width:110px}.btitle{font-size:17px;font-weight:700;margin-bottom:4px}
.pub{font-size:11.5px;font-weight:700;padding:1px 7px;border-radius:99px}.pub.yes{background:var(--live);color:#fff}.pub.draft{background:var(--partly);color:#fff}.pub.no{background:var(--soft);color:var(--mute)}
.track{display:flex;margin:10px 0 6px}.stg{flex:1;display:flex;flex-direction:column;align-items:center;position:relative;min-width:0}
.stg::before{content:"";position:absolute;top:10px;left:-50%;width:100%;height:3px;background:var(--line);z-index:0}.stg:first-child::before{display:none}
.stg.done::before,.stg.part::before{background:var(--live)}
.sc{width:22px;height:22px;border-radius:50%;border:2.5px solid var(--faint);background:var(--card);display:grid;place-items:center;font-size:11px;z-index:1}
.stg.done .sc{background:var(--live);border-color:var(--live)}.stg.part .sc{border-color:var(--partly);background:linear-gradient(90deg,var(--partly) 50%,var(--card) 50%)}
.stg.bad .sc{border-color:var(--bad);background:var(--bad)}.sl{font-size:10.5px;color:var(--mute);margin-top:3px;text-align:center;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
.track.big .sc{width:38px;height:38px;font-size:18px}.track.big .stg::before{top:18px;height:4px}.track.big .sl{font-size:12.5px}
.eta{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0}.eta .card{padding:8px 12px;min-width:150px;flex:1}
.eta b{display:block;font-size:17px}.eta .you{border-left:4px solid var(--you)}.eta.small{margin:6px 0 2px;gap:5px}
.eta.small .chip{font-size:12px}.snap{font-size:14px;font-weight:600;margin:4px 0}
.tl{display:flex;gap:0;overflow-x:auto;margin:10px 0 4px;padding-bottom:4px}.tl .st8{flex:1;min-width:92px;text-align:center;position:relative;font-size:12px}
.tl .st8::before{content:"";position:absolute;top:9px;left:0;right:0;height:3px;background:var(--line)}
.tl .st8 i{position:relative;display:inline-block;width:18px;height:18px;border-radius:99px;background:var(--card);border:3px solid var(--partly)}
.tl .st8.you i{border-color:var(--you)}.tl .st8.failed i{border-color:var(--bad);background:var(--bad)}
.tl .st8 .d{display:block;color:var(--mute)}
.rpill{display:inline-flex;gap:8px;align-items:center;border-radius:99px;padding:6px 14px;font-weight:700;color:#fff;background:var(--live)}
.rpill.low{background:var(--partly)}.rings{display:flex;flex-wrap:wrap;gap:12px;margin:10px 0}.rings figure{margin:0;text-align:center;flex:1;min-width:220px}
.mrow{display:grid;grid-template-columns:minmax(150px,1.3fr) 2fr minmax(120px,1fr);gap:10px;align-items:center;padding:6px 0;border-bottom:1px solid var(--line);font-size:13.5px}
.mrow:last-child{border-bottom:0}.mbar{height:12px;border-radius:99px;background:var(--soft);overflow:hidden}.mbar i{display:block;height:100%;border-radius:99px}
.mbar.none{background:repeating-linear-gradient(90deg,var(--line) 0 8px,transparent 8px 14px)}
details.mr>summary{list-style:none;cursor:pointer}details.mr>summary::before{content:none}details.mr>summary::-webkit-details-marker{display:none}
details.mr[open]{background:var(--soft);border-radius:8px}details.mr .more{font-size:12.5px;padding:2px 8px 8px;color:var(--mute)}
.pubhero{display:flex;gap:14px;align-items:center;font-size:30px;border-radius:12px;padding:14px 16px;border:1px solid var(--line);background:var(--card)}
.pubhero b{font-size:18px}.pubhero.yes{border:2px solid var(--live)}.pubhero.draft{border:2px solid var(--partly)}.pubhero.no{color:var(--mute)}
.cgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(260px,100%),1fr));gap:12px}.cgrid.wide{grid-template-columns:repeat(auto-fill,minmax(min(420px,100%),1fr))}
.cover.big{width:100%}.sheet,.wrapimg{width:100%;border-radius:6px;border:1px solid var(--line);background:#fff}
.flip{display:flex;gap:12px;overflow-x:auto;scroll-snap-type:x mandatory;padding:6px 2px 12px}.flip figure{flex:0 0 min(320px,80%);scroll-snap-align:start}
.flip img{width:100%;aspect-ratio:8.5/11;object-fit:contain;background:#fff;border:1px solid var(--line);border-radius:4px;box-shadow:0 2px 8px rgba(0,0,0,.15)}
iframe.pdf{width:100%;height:70vh;border:1px solid var(--line);border-radius:8px;background:#fff;margin-top:8px}
.md{font-size:13.5px;margin-top:8px}.md h3,.md h4,.md h5{margin:14px 0 6px}.md p{margin:6px 0}
.inl{display:inline}.inl button{font:inherit;font-size:13px;padding:3px 10px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--ink);cursor:pointer}
.fdir{margin-top:10px}.flist{margin:4px 0;padding-left:20px;font-size:13px}.flist li{overflow-wrap:anywhere}
/* agent + business (AK-23) */
.ahero{border-left:6px solid var(--none)}.ahero.s-LIVE{border-left-color:var(--live)}.ahero.s-PARTLY{border-left-color:var(--partly)}
.ahero.s-WAITING,.ahero.s-IDLE{border-left-color:var(--wait)}.ahero.s-YOUW{border-left-color:var(--you)}.ahero.s-FAIL{border-left-color:var(--bad)}
.chip.youw{background:var(--you);color:var(--bg);font-weight:700;text-decoration:none}.ahero.s-BEING{border-left-color:var(--build)}.ahero.s-UNK{border-left-color:var(--bad)}.ahero.s-YOU{border-left-color:var(--accent)}
.io{display:grid;grid-template-columns:1fr auto 1fr;gap:10px;align-items:center}.ioarrow{text-align:center;color:var(--mute);font-size:14px}
@media (max-width:640px){.io{grid-template-columns:1fr}.ioarrow{transform:rotate(90deg)}}
pre.raw{font:12px/1.4 Consolas,monospace;background:var(--soft);padding:10px;border-radius:8px;overflow:auto;max-height:420px}
.empty{display:flex;gap:12px;align-items:center;border:2px dashed var(--line);border-radius:12px;padding:14px 16px;color:var(--mute)}.empty .big{font-size:26px}
.krgrid{display:grid;grid-template-columns:repeat(10,minmax(0,34px));gap:6px;margin-top:8px}
.kr{display:inline-block;width:100%;aspect-ratio:1;min-width:14px;border-radius:6px;border:2px dashed var(--line)}.legend .kr{width:12px;height:12px;min-width:12px}
.kr.hit{background:var(--live);border:2px solid var(--live)}.kr.miss{background:var(--none);border:2px solid var(--none)}.kr.pend{border:2px solid var(--wait)}
@media (max-width:640px){.book{grid-template-columns:84px 1fr}.cover{width:84px}}
.autop{display:flex;flex-wrap:wrap;gap:20px;border-width:3px;margin-bottom:12px}
.autop.green{border-color:var(--live)}.autop.amber{border-color:var(--partly)}.autop.red{border-color:var(--bad)}
.autop .acol{flex:1 1 300px;min-width:0;overflow-wrap:anywhere}
.abig{font-size:1.7rem;font-weight:700;line-height:1.25;margin:4px 0 10px}
.adays{display:flex;gap:18px;margin-bottom:8px}
.aday{display:flex;flex-direction:column;align-items:center;font-size:.85rem}
.aday i{width:44px;height:44px;border-radius:50%;margin-bottom:4px}
.aday.ok i{background:var(--live)}.aday.short i{background:var(--partly)}.aday.bad i{background:var(--bad)}
"""

ICON = {"LIVE": "✔", "PARTLY BUILT": "◐", "WAITING": "⏸", "WAITING ON YOU": "✋", "IDLE": "☾", "CHECK FAILED": "✖",
        "BEING BUILT": "⚒", "NOT BUILT YET": "○", UNKNOWN: "?"}
CLS = {"WAITING ON YOU": "YOUW", "IDLE": "IDLE", "CHECK FAILED": "FAIL", UNKNOWN: "UNK", "YOU": "YOU"}


def cls(status: str) -> str:
    return CLS.get(status) or status.split()[0]


def st(status: str, tip: str = "") -> str:
    tip = tip or STATUS_HELP.get(status, "")
    t = f' data-tip="{e(tip)}" tabindex="0"' if tip else ""
    return f'<span class="st c-{cls(status)}"{t}>{ICON.get(status, "")} {e(status)}</span>'


def lbl(label: str, title: str = "") -> str:
    t = f' data-tip="{e(title)}" tabindex="0"' if title else ""
    return f'<span class="lbl {e(label.split()[0])}"{t}>{e(label)}</span>'


def tlink(t: str | None, s: dict | None = None) -> str:
    if not t:
        return '<span class="meta">no ticket yet</span>'
    stt = jstatus(s, t) if s else None
    return (f'<a href="{JIRA_SITE}/browse/{e(t)}" target="_blank" rel="noopener">{e(t)}</a>'
            + (f' <span class="meta">{e(stt)}</span>' if stt else ""))


def need_chip(a: dict) -> str:
    """A link to the card that blocks this agent, when one does."""
    if not a.get("need_link"):
        return ""
    n = a["needs_open"]
    return (f'<a class="chip youw" href="{a["need_link"]}" data-tip="{e(n[0]["what"])}">✋ {len(n)} for you →</a>')


def tip_text(a: dict, s: dict) -> str:
    t = f'{a["name"]} ({a["kind"]}) — {a["status"]}: {STATUS_HELP.get(a["status"], "")} {a["reason"]}'
    if a.get("note"):
        t += f' ({a["note"]})'
    if a.get("needs_open"):
        t += f' Waiting on you for: {a["needs_open"][0]["what"]}.'
    if a.get("last"):
        t += f' Last run: {a["last"]}.'
    if a.get("ticket"):
        t += f' Ticket {a["ticket"]}' + (f' ({jstatus(s, a["ticket"])})' if jstatus(s, a["ticket"]) else "") + "."
    return t


def status_legend() -> str:
    return ('<div class="legend">' + "".join(f'<span>{st(x)}</span>' for x in DISPLAY)
            + '<span class="meta">hover any status for what it means</span></div>')


ARROW_DEFS = ('<defs><marker id="ah" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
              '<path d="M0,0 L10,5 L0,10 z" class="arrow"/></marker></defs>')


# ---------------------------------------------------------------- Today

_PATH_RE = __import__("re").compile(
    r"(?:[A-Za-z]:[\\/]|(?<![\w./\\-])(?:examples|out)[\\/])[^\s,;'\"()<>|*?]+")
IMG_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")


def resolve_path(raw: str, root: Path) -> tuple[str | None, str]:
    """('examples/brand/x.png', 'file'|'dir'|'missing') for a path inside examples/ or out/; (None, 'outside') otherwise.
    Absolute paths count only when they point into this project; nothing else is ever linked."""
    raw = raw.replace("\x08", "\\b").rstrip(".:")  # a JSON "\b" typo turns "brand\bios" into a backspace
    try:
        rp = Path(raw)
        full = (rp if rp.is_absolute() else root / raw.replace("\\", "/")).resolve()
        rel = full.relative_to(root.resolve()).as_posix()
    except (OSError, ValueError, RuntimeError):
        return None, "outside"
    if rel.split("/")[0] not in ("examples", BOOK_HOME):
        return None, "outside"
    return rel, ("dir" if full.is_dir() else "file" if full.is_file() else "missing")


def linkify(text: str, root: Path) -> str:
    """Escape text; turn project file paths into links (files) or open-folder buttons (folders)."""
    out, last = [], 0
    text = str(text or "").replace("\x08", "\\b")  # repair the JSON "\b" typo before matching
    for m in _PATH_RE.finditer(text):
        out.append(e(text[last:m.start()]))
        raw = m.group(0)
        rel, kind = resolve_path(raw, root)
        label = e(raw.rsplit("\\", 1)[-1].rsplit("/", 1)[-1] or raw)
        if kind == "file" and Path(rel).suffix.lower() in MEDIA:
            folder = rel.rsplit("/", 1)[0]
            out.append(f'<a href="{file_url(rel)}" target="_blank" rel="noopener" data-tip="{e(rel)}">📄 {label}</a> '
                       + open_button(folder, "📂"))
        elif kind == "file":
            out.append(f'<code data-tip="{e(rel)}">{label}</code> ' + open_button(rel.rsplit("/", 1)[0], "📂"))
        elif kind == "dir":
            out.append(f'<code>{e(rel)}/</code> ' + open_button(rel, "📂 Open folder"))
        elif kind == "missing":
            out.append(f'<code>{e(raw)}</code> <span class="c-BAD" data-tip="Not on disk yet" tabindex="0">✗ not found</span>')
        else:
            out.append(e(raw))
        last = m.end()
    out.append(e(text[last:]))
    return "".join(out)


def need_images(n: dict, root: Path) -> list[str]:
    """Existing images an item mentions, for thumbnails on its card (at most 6)."""
    seen: list[str] = []
    for txt in [n["where"], *n["steps"]]:
        for m in _PATH_RE.finditer(str(txt).replace("\x08", "\\b")):
            rel, kind = resolve_path(m.group(0), root)
            if kind == "file" and rel.lower().endswith(IMG_EXT) and rel not in seen:
                seen.append(rel)
    return seen[:6]


def need_card(n: dict, s: dict) -> str:
    icon, kdesc = NEED_KINDS[n["kind"]]
    cl = ("need" + (" late" if n["overdue"] or n["now"] else "") + (" done" if n["done"] else "")
          + (" later" if n.get("later") else "") + (" reopened" if n.get("reopened") else ""))
    chips = [asker_chip(n, s)]
    for w in n.get("why_now") or []:
        chips.append(f'<span class="chip bad" data-tip="{e(URGENT_RULE)}" tabindex="0">⚠ {e(w)}</span>')
    cf = n.get("confirm")
    if n.get("later"):
        chips.append('<span class="chip" data-tip="Not possible yet. It moves up by itself when it is." tabindex="0">⏳ coming later</span>')
    if n.get("reopened"):
        chips.append(f'<span class="chip bad" data-tip="{e(n["reopened"])}" tabindex="0">↩ open again</span>')
    elif n["done"] and not n.get("checkable", True):
        chips.append('<span class="chip" data-tip="Nothing here can see this step, so your ✓ Done is what counts" tabindex="0">✓ your word</span>')
    if cf and n["done"]:
        chips.append(f'<span class="chip ok" data-tip="Checked just now: {e(cf["what"])}" tabindex="0">✓ confirmed</span>' if cf["met"] else
                     f'<span class="chip warn" data-tip="Not found yet: {e(cf["what"])}" tabindex="0">marked done, not confirmed yet</span>')
    elif cf and cf["met"]:
        chips.append(f'<span class="chip ok" data-tip="Found: {e(cf["what"])}. Press Done to close it." tabindex="0">✓ looks done already</span>')
    if n["effort"]:
        chips.append(f'<span class="chip" data-tip="Your time" tabindex="0">⏱ {e(n["effort"])}</span>')
    if n["when"]:
        chips.append(f'<span class="chip" data-tip="When" tabindex="0">📅 {e(n["when"])}</span>')
    names = s.get("_agent_names") or {}
    blocks = "".join(f'<span class="chip blk" data-tip="Waiting on this" tabindex="0">⛔ {e(names.get(str(b), str(b).replace("_", " ")))}</span>'
                     for b in n["blocks"])
    if n.get("also"):
        chips.append(f'<span class="chip both" data-tip="{len(n["also"]) + 1} agents asked for this same task; doing it once answers all of them" '
                     f'tabindex="0">✦ one task, {len(n["also"]) + 1} asks</span>')
    steps = "".join(f'<li>{linkify(STEP_NUM.sub("", x), s["root"])}</li>' for x in n["steps"])
    thumbs = need_images(n, s["root"])
    r = n["reply"]
    bubble = ""
    if r:
        sy = sync_of(s["replies"]["sync"], r)
        jira = ({"posted": ("✓ on Jira", "LIVE"), "skipped": ("not for Jira", "NOT")}.get(sy.get("status"))
                or ("⏳ waiting to copy to Jira", "PARTLY"))
        auto = r.get("by") == "needs_checks"
        bubble = (f'<div class="bubble"><b>{"✓ closed automatically" if auto else "You pressed ✓ Done" if n.get("reopened") else "✓ Done" if r.get("done") else "You"}</b> · {ago_html(r.get("_at"))}'
                  f'{(": " + e(str(r.get("text"))[:300])) if r.get("text") else ""}'
                  f' <span class="st c-{jira[1]}" data-tip="{e(sy.get("detail") or "not tried yet")}" tabindex="0">{jira[0]}</span>'
                  f'{trail_html(n.get("trail") or {}, s)}</div>')
    notes = ""
    if n.get("later"):
        notes += f'<div class="nnote later">⏳ {e(n["later"])}</div>'
    if n.get("reopened"):
        notes += (f'<div class="nnote bad">↩ You pressed ✓ Done {ago_html((r or {}).get("_at"))}, but {e(n["reopened"])}. '
                  'So it\'s open again. Press ✓ Done once more when it\'s really there.</div>')
    elif not n["done"] and not n.get("later") and not n.get("checkable", True):
        notes += ('<div class="nnote">✋ We can\'t see this one from here. Press ✓ Done once you\'ve done it, '
                  'and it stays done.</div>')
    form = "" if n["done"] or n.get("later") else (
        f'<form method="post" action="/reply" class="rf" onsubmit="var f=this;setTimeout(function(){{f.querySelectorAll(\'button\').forEach(function(b){{b.disabled=true}});f.classList.add(\'busy\')}},0)">'
        f'<input type="hidden" name="t" value="{FORM_TOKEN}">'
        f'<input type="hidden" name="id" value="{e(n["id"])}">'
        + ("".join(f'<button name="choice" value="{e(o)}" class="choice">{e(o)}</button>' for o in need_choices(n))
           if need_choices(n) else "") +
        f'<textarea name="text" rows="1" maxlength="4000" placeholder="Answer here. Never type a password." aria-label="Your answer"></textarea>'
        f'<button name="done" value="0" data-tip="Saves your answer and copies it to {e(n["ticket"] or "the ticket")}">Send</button>'
        f'<button name="done" value="1" class="ok" data-tip="Marks it done (an answer is optional)">✓ Done</button></form>')
    return (f'<div class="card {cl}" id="n-{e(n["id"])}"><div class="nhead"><span class="kico k-{e(n["kind"])}" '
            f'data-tip="{e(kdesc)}" tabindex="0">{icon}</span><div><h3>{e(n["what"])}</h3><div class="chips">{"".join(chips)}</div></div></div>'
            + (f'<div class="where">📍 {linkify(n["where"], s["root"])}</div>' if n["where"] else "")
            + (f'<div class="thumbs">' + "".join(
                f'<a href="{file_url(r)}" target="_blank" rel="noopener" data-tip="{e(r)}"><img src="{thumb_url(r)}" alt="{e(r)}" loading="lazy" decoding="async"></a>'
                for r in thumbs) + '</div>' if thumbs else "")
            + (f'<div class="chips">{blocks}</div>' if blocks else "")
            + f'<details><summary>why{" · " + str(len(n["steps"])) + " steps" if steps else ""} · ticket</summary>'
            f'<p class="meta">{e(n["why"])}</p>' + (f'<ol class="stp">{steps}</ol>' if steps else "")
            + f'<div class="meta">{tlink(n["ticket"], s)} · asked by <a href="/agent/{e(n["agent"])}">{e(n["agent_name"])}</a>'
            + "".join(f' · also {e(x["agent_name"])} ({tlink(x["ticket"], s)})' for x in n.get("also", [])) + '</div></details>'
            + notes + bubble + form + '</div>')


def is_open(n: dict) -> bool:
    """A real ask that is still waiting on the owner: not answered, not 'coming later', not a default notice."""
    return not n["done"] and not n.get("later") and not n.get("default")


def default_due(n: dict) -> dt.datetime | None:
    return parse_ts(str((n.get("default") or {}).get("due_at") or ""))


def defaults_row(s: dict) -> str:
    """AK-108/133: '🕒 Happening unless you say no'. Each default once, with when it goes ahead and one No button.
    No writes {"need_id", "text": "No", "done": true}; defaults.status() reads that as a veto."""
    items = [n for n in s["needs"] if n.get("default") and not n["done"]]
    if not items:
        return ""
    items.sort(key=lambda n: default_due(n) or dt.datetime.max.replace(tzinfo=dt.timezone.utc))
    rows = []
    for n in items:
        d, due = n["default"], default_due(n)
        will = str(d.get("will") or "").strip()
        if not will or will.lower() == "none":          # a card built from a missing value: show its own words
            will = re.sub(r"^We'll\s+|\s+unless you say no$", "", n["what"])
        if not will or will.lower().startswith("none"):
            will = f"take the default for {n['agent_name']} (the card does not say what)"
        when = (f'goes ahead {e(local(due))}' + (' <span class="chip warn">due now: the agent acts on its next run</span>'
                                                 if due <= s["now"] else "")) if due else \
            '<span class="chip bad">no readable time: it will not go ahead</span>'
        rows.append(
            f'<div class="drow" id="n-{e(n["id"])}"><div class="dwhat"><b>We&#39;ll {e(will)}</b>'
            f'<div class="meta">{when} · {e(n["agent_name"])}{(" · " + tlink(n["ticket"], s)) if n.get("ticket") else ""}'
            + (f' · <span data-tip="{e(n["why"])}" tabindex="0">why ⓘ</span>' if n.get("why") else "") + '</div></div>'
            f'<form method="post" action="/reply" class="inl" onsubmit="var f=this;setTimeout(function(){{f.querySelectorAll(\'button\').forEach(function(b){{b.disabled=true}})}},0)">'
            f'<input type="hidden" name="t" value="{FORM_TOKEN}"><input type="hidden" name="id" value="{e(n["id"])}">'
            f'<input type="hidden" name="text" value="No">'
            f'<button name="done" value="1" class="nobtn" data-tip="Stops it. Nothing happens and the card goes.">✋ No, don&#39;t</button></form></div>')
    return (f'<details class="more drows" open><summary>🕒 Happening unless you say no · {len(items)} '
            f'<span class="meta">nothing to do; press No only to stop one</span></summary><div class="card">'
            + "".join(rows) + '</div></details>')


def inbox(s: dict, flash: str = "") -> str:
    ns = s["needs"]
    cutoff = s["now"] - dt.timedelta(days=DONE_SHOWN_DAYS)
    open_ = [n for n in ns if is_open(n)]
    coming = [n for n in ns if not n["done"] and n.get("later") and not n.get("default")]
    done = [n for n in ns if n["done"] and (n["reply"].get("_at") or s["now"]) >= cutoff]
    late = sum(1 for n in open_ if n["why_now"])
    mins = sum(n["mins"] or 0 for n in open_)
    unknown_mins = sum(1 for n in open_ if n["mins"] is None)
    blocked = {b for n in open_ for b in n["blocks"]}
    h = [flash, '<div class="nstat">',
         f'<div><span class="hero">{len(open_)}</span><span class="meta"> open</span></div>',
         f'<div class="{"c-BAD" if late else "meta"}" data-tip="{e(URGENT_RULE)}" tabindex="0"><span class="hero">{late}</span> ⚠ urgent or blocking</div>',
         f'<div data-tip="{unknown_mins} item(s) give no time estimate" tabindex="0"><span class="hero">≈{mins // 60}h {mins % 60:02d}m</span>'
         f'<span class="meta"> of your time</span></div>',
         f'<div data-tip="{e(", ".join(sorted(blocked)) or "nothing")}" tabindex="0"><span class="hero">{len(blocked)}</span>'
         f'<span class="meta"> agents waiting on you</span></div></div>']
    bad = dict(s["af"]["needs_err"])
    if bad or s["replies"]["bad"] or s["replies"]["error"]:
        msg = "; ".join(f"data/needs/{k}.json: {v}" for k, v in bad.items())
        if s["replies"]["bad"]:
            msg += f'; {s["replies"]["bad"]} unreadable line(s) in data/inbox/replies.jsonl (skipped)'
        if s["replies"]["error"]:
            msg += f'; replies file unreadable ({s["replies"]["error"]})'
        h.append(f'<div class="card warnline"><span class="st c-BAD">⚠ some asks may be missing</span> '
                 f'<span class="meta">{e(msg.strip("; "))}</span></div>')
    if not open_:
        h.append('<div class="card need"><div class="nhead"><span class="kico k-approval">✔</span><h3>Nothing is waiting on you.</h3></div></div>')
    for lane, title in LANES:
        items = [n for n in open_ if n["lane"] == lane]
        if not items:
            continue
        mins_l = sum(n["mins"] or 0 for n in items)
        h.append(f'<div class="lane l-{lane}"><div class="lanehead">{title} <span class="meta">{len(items)} · ≈{mins_l // 60}h {mins_l % 60:02d}m</span></div><div class="ngrid">')
        first, rest = items[:6], items[6:]
        h.append("".join(need_card(n, s) for n in first) + '</div>')
        if rest:
            h.append(f'<details class="more"><summary>+{len(rest)} more (≈{sum(x["mins"] or 0 for x in rest)} min)</summary>'
                     '<div class="ngrid">' + "".join(need_card(n, s) for n in rest) + '</div></details>')
        h.append('</div>')
    h.append(defaults_row(s))
    if coming:
        h.append(f'<details class="more"><summary>⏳ {len(coming)} coming later: not possible yet, nothing to do now</summary>'
                 '<div class="ngrid">' + "".join(need_card(n, s) for n in coming) + '</div></details>')
    if done:
        h.append(f'<details class="more"><summary>✉ {len(done)} answered, waiting for the agent to act</summary><div class="ngrid">'
                 + "".join(need_card(n, s) for n in done) + '</div></details>')
    acted = s.get("acted") or []
    if acted:
        h.append(f'<details class="more"><summary>✓ {len(acted)} acted on in the last {DONE_SHOWN_DAYS} days</summary><div class="card">'
                 + "".join(f'<div class="acted"><span class="c-LIVE">✓</span><b>{e(str(r.get("what") or r["need_id"]))}</b>'
                           f'<span class="meta">{tlink(r.get("ticket"), s)}</span>{trail_html(need_trail(s, r, False), s)}</div>'
                           for r in acted) + '</div></details>')
    return "".join(h)


def freshness(s: dict) -> str:
    """Who keeps this up to date: the page's own read time, and each agent's last run."""
    import math
    now = s["now"]
    ran = [a for a in s["agents"] if a.get("last_at")]
    never = [a for a in s["agents"] if not a.get("last_at")]
    x0, x1 = 30, 900
    ticks = [(0, "now"), (1, "1 h"), (24, "1 day"), (168, "1 week"), (720, "30 days +")]
    hx = lambda hrs: x0 + math.log10(1 + max(0, min(hrs, 720))) / math.log10(721) * (x1 - x0)
    dots = []
    for i, a in enumerate(sorted(ran, key=lambda a: a["last_at"])):
        hrs = (now - a["last_at"]).total_seconds() / 3600
        dots.append(f'<a href="/agent/{e(a["id"])}"><title>{e(a["name"])}: {e((a.get("fresh") or {}).get("label") or "")}. Last run {e(a["last"] or "")} ({e(local(a["last_at"]))})</title>'
                    f'<circle class="fd-{e((a.get("fresh") or {}).get("state", "unknown"))}" cx="{hx(hrs):.1f}" cy="{20 + (i % 4) * 11}" r="6.5" stroke="var(--card)" stroke-width="2"/></a>')
    axis = "".join(f'<line class="ax" x1="{hx(v):.1f}" x2="{hx(v):.1f}" y1="64" y2="69"/>'
                   f'<text class="tl" x="{hx(v):.1f}" y="82" text-anchor="middle">{lab}</text>' for v, lab in ticks)
    svg = (f'<svg class="ch dia" viewBox="0 0 960 90" role="img" aria-label="Each agent placed by how long ago it last ran">'
           f'<rect class="zone" x="{x0}" y="8" width="{hx(24) - x0:.1f}" height="54" rx="6"/>'
           f'<text class="zl" x="{hx(24) + 6:.1f}" y="20">← ran in the last day</text>'
           f'<line class="ax" x1="{x0}" x2="{x1}" y1="64" y2="64"/>{axis}{"".join(dots)}</svg>')
    q = sum(1 for r in s["replies"]["all"]
            if sync_of(s["replies"]["sync"], r).get("status") not in ("posted", "skipped"))
    nev = ", ".join(a["name"] for a in never)
    tally = {}
    for a in s["agents"]:
        if a.get("source") == "state":
            k = (a.get("fresh") or {}).get("state", "unknown")
            tally[k] = tally.get(k, 0) + 1
    order = ["failed", "stopped", "never", "late", "ontime", "ondemand", "unknown"]
    words = {"ontime": "on time", "late": "late", "stopped": "stopped", "failed": "last run failed", "never": "never ran",
             "ondemand": "run when needed", "unknown": "no schedule known"}
    counts = "".join(f'<span class="fr-{k}"><b>{tally[k]}</b> {words[k]}</span>' for k in order if tally.get(k))
    return (f'<h2>Who keeps this up to date</h2><figure class="card">'
            f'<div class="legend">{counts}</div>{svg}'
            f'<figcaption>Each dot is an agent, placed by its last run and coloured by whether that is on time for its schedule. '
            f'This page re-reads every file each time it opens (last read {e(local(now))}). '
            f'<span data-tip="{e(nev)}" tabindex="0"><b>{len(never)}</b> have no recorded run yet ⓘ</span>'
            + (f' · <span class="st c-PARTLY" data-tip="Answers are saved on this computer. They go to Jira once a JIRA_API_TOKEN '
               f'is in .env, or when a Claude session copies them." tabindex="0">⏳ {q} answer(s) waiting to copy to Jira</span>' if q else "")
            + '</figcaption></figure>')


FRESH_ICON = {"ontime": "●", "late": "◐", "stopped": "✖", "failed": "✖", "never": "✖", "ondemand": "☾", "unknown": "?"}
FRESH_CHIP = {"ontime": "ok", "late": "warn", "stopped": "bad", "failed": "bad", "never": "bad", "ondemand": "blk", "unknown": "blk"}


def fresh_chip(a: dict) -> str:
    """One agent: on time / late / stopped / last run failed / never ran / runs when needed / no schedule known."""
    f = a.get("fresh") or {}
    stt = f.get("state", "unknown")
    return (f'<span class="chip {FRESH_CHIP.get(stt, "blk")}" data-tip="{e(f.get("tip") or "")}" tabindex="0">'
            f'{FRESH_ICON.get(stt, "?")} {e(f.get("label") or "not checked yet")}</span>')


def fresh_strip(s: dict, page: str) -> str:
    """Under the menu on every page: each source this page is built from, and how old it is."""
    src = [x for x in s.get("sources") or [] if x["page"] == page]
    if not src:
        return ""
    chips = []
    for x in src:
        if x["at"] is None:
            chips.append(f'<span class="chip blk" data-tip="Feeds: {e(x["feeds"])}. {e(x["why"] or "")}" tabindex="0">? {e(x["label"])} · not checked yet</span>')
            continue
        if x["state"] == "ondemand":             # its job is switched off on purpose: resting, not out of date
            chips.append(f'<span class="chip blk" data-tip="Feeds: {e(x["feeds"])}. {e(x["why"] or "")}" tabindex="0">'
                         f'☾ {e(x["label"])} · paused</span>')
            continue
        kind = {"ontime": "ok", "late": "warn"}.get(x["state"], "bad")
        word = {"ontime": "", "late": " · late", "stopped": " · out of date"}.get(x["state"], "")
        chips.append(f'<span class="chip {kind}" data-tip="Feeds: {e(x["feeds"])}. Read {e(local(x["at"]))}; it may be up to {x["max_h"]:g} h old before it counts as late." tabindex="0">'
                     f'{e(x["label"])} · {ago_html(x["at"])}{word}</span>')
    return f'<div class="fs"><span class="meta">Updated:</span>{"".join(chips)}</div>'


WORK_DONE_H = 48      # "done" stays in the top list this long; older ones fold away
WORK_LANES = [("doing", "🔧 Being worked on"), ("waiting", "✋ Waiting on you"), ("done", "✓ Finished")]


def work_feed(s: dict, area: str | None = None, ticket: str | None = None, limit: int = 6, title: str = "Work & fixes") -> str:
    """What Claude sessions are fixing, what is waiting on the owner, what was finished. Hover a line for the why."""
    w = s.get("work") or {}
    if w.get("error"):
        return f'<h2>{e(title)}</h2><div class="card meta">{lbl("NOT YET CHECKED")} The work log cannot be read: {e(w["error"])}</div>'
    items = [i for i in w.get("items", []) if (not area or i["area"] == area) and (not ticket or i["ticket"] == ticket)]
    if (area or ticket) and not items:
        return ""
    now = s["now"]
    recent = lambda i: i["at"] and (now - i["at"]).total_seconds() <= WORK_DONE_H * 3600
    cols = []
    for key, label in WORK_LANES:
        rows = [i for i in items if i["status"] == key]
        top = [i for i in rows if key != "done" or recent(i)][:limit]
        rest = [i for i in rows if i not in top][:30]
        line = lambda i: (
            f'<div class="wli{" auto" if i["auto"] else ""}"' + (f' data-tip="{e(i["why"])}" tabindex="0"' if i["why"] else "") + '>'
            f'<span class="w">{e(i["what"])}'
            + (' <span class="chip warn" data-tip="Marked as being worked on, but nothing new was written for 2 days. It may have stopped." tabindex="0">⚠ quiet 2 days</span>' if i["stale"] else "")
            + (' <span class="chip blk" data-tip="Read from the code history. Nobody has written a plain note for this change yet." tabindex="0">from code history</span>' if i["kind"] == "merge" else "")
            + (' <span class="chip blk" data-tip="Jira says this ticket is In Progress. No session has written a note about it, so it may already be finished and just not closed." tabindex="0">open in Jira</span>' if i["kind"] == "ticket" else "")
            + f'</span><span class="meta">{tlink(i["ticket"]) if i["ticket"] else ""} {ago_html(i["at"]) if i["at"] else ""}</span></div>')
        head = f'{label} · {len(rows) if key != "done" else len(top)}' + (f' <span class="meta">last {WORK_DONE_H} h</span>' if key == "done" else "")
        body = "".join(line(i) for i in top) or '<div class="meta">Nothing.</div>'
        if key == "waiting" and not area and not ticket:
            cards = sum(1 for n in s.get("needs") or [] if not n.get("done") and not n.get("later"))
            if cards:
                body = (f'<div class="wli"><span class="w"><a href="/needs"><b>{cards}</b> card(s) in Needs you →</a></span></div>'
                        + ("" if not top else "".join(line(i) for i in top)))
                head = f'{label} · {len(rows) + cards}'
        more = (f'<details><summary class="meta">{len(rest)} earlier</summary>{"".join(line(i) for i in rest)}</details>' if rest else "")
        cols.append(f'<div class="card wlc {key}"><h3>{head}</h3>{body}{more}</div>')
    notes = []
    if w.get("git_note"):
        notes.append(f'{lbl("NOT YET CHECKED")} finished work cannot be read from the code history ({e(w["git_note"])}); only written notes show.')
    if not w.get("jira_live"):
        notes.append(f'{lbl("DELAYED")} Jira is not being read live, so "being worked on" shows written notes only.')
    if w.get("bad"):
        notes.append(f'⚠ {w["bad"]} damaged line(s) in data/worklog.jsonl were skipped.')
    return (f'<h2>{e(title)}</h2><div class="wl">{"".join(cols)}</div>'
            + (f'<div class="meta" style="margin-top:4px">{" · ".join(notes)}</div>' if notes else ""))


def today_needs(s: dict) -> str:
    """Only what is urgent or blocking, as compact cards; everything else is one click away."""
    open_ = [n for n in s["needs"] if is_open(n)]
    hot = [n for n in open_ if n["why_now"]]
    mins = sum(n["mins"] or 0 for n in open_)
    nx = s.get("next_step")
    h = [f'<div class="tsum" data-tip="{e(URGENT_RULE)}" tabindex="0"><b>{len(open_)}</b> open · <b class="{"c-BAD" if hot else ""}">{len(hot)}</b> urgent or blocking · '
         f'≈{mins // 60}h{mins % 60:02d} total → <a href="/needs">Needs you</a>'
         + (f' <span class="meta">· next step: {e(nx["book"])} → {e(nx["label"])}</span>' if nx else "") + '</div>']
    if s["af"]["needs_err"]:
        h.append(f'<div class="card warnline"><span class="st c-BAD">⚠ some asks may be missing</span> <span class="meta">'
                 f'{len(s["af"]["needs_err"])} needs file(s) could not be read fully. <a href="/needs">Details →</a></span></div>')
    if not hot:
        h.append('<div class="card meta">✔ Nothing urgent. <a href="/needs">Everything else →</a></div>')
        return "".join(h)
    h.append('<div class="ngrid">')
    for n in hot[:8]:
        icon = NEED_KINDS[n["kind"]][0]
        h.append(f'<a class="card tneed" href="/needs#n-{e(n["id"])}"><span class="kico k-{e(n["kind"])}">{icon}</span><div>'
                 f'<h3>{e(n["what"])}</h3><div class="chips">'
                 + "".join(f'<span class="chip bad">⚠ {e(w)}</span>' for w in n["why_now"])
                 + (f'<span class="chip">⏱ {e(n["effort"])}</span>' if n["effort"] else "")
                 + (f'<span class="chip both">✦ {len(n["also"]) + 1} asks</span>' if n.get("also") else "")
                 + '</div></div></a>')
    h.append('</div>' + (f'<div class="meta" style="margin-top:6px"><a href="/needs">+{len(hot) - 8} more urgent →</a></div>' if len(hot) > 8 else ""))
    return "".join(h)


def page_needs(s: dict, flash: str = "") -> str:
    return '<h1>Needs you</h1>' + inbox(s, flash)


CUR_SYM = {"CAD": "CA$", "USD": "US$", "EUR": "€", "GBP": "£"}


def money_txt(amount, cur: str) -> str:
    return f'{CUR_SYM.get(cur, cur + " ")}{amount:,.2f}'


def short_date(d: dt.date) -> str:
    return f"{d.day} {d.strftime('%b')}"


def money_box(s: dict) -> str:
    """Today's Money box: charged lately, charged next, this month so far. All numbers from the ledger and live meters."""
    m = s.get("money") or {"ok": False, "why": "not read"}
    if not m.get("ok"):
        return (f'<div class="card moneybox"><b>💳 Money</b> <span class="st c-BAD">⚠ not known right now</span> '
                f'<span class="meta">The spend ledger {e(m.get("why") or "")}.</span></div>')
    today = s["now"].astimezone(TZ).date()
    rec = "".join(
        f'<li><span class="mdate">{short_date(r["date"])}</span><span class="mname">{e(r["name"])}</span>'
        f'<b class="mamt">{money_txt(r["amount"], r["currency"])}</b></li>' for r in m["recent"][:4]) or '<li class="meta">Nothing charged lately</li>'
    nxt = []
    for r in m["next"][:4]:
        days = (r["date"] - today).days
        if r.get("known"):
            amt = money_txt(r["amount"], r["currency"]) + ("*" if r["kind"] == "usage" else "")
        else:
            amt = "amount not set"
        nxt.append(f'<li><span class="mdate">{short_date(r["date"])}</span><span class="mname">{e(r["name"])}</span>'
                   f'<b class="mamt">{amt}</b><span class="meta"> in {days} d</span></li>')
    nxt_h = "".join(nxt) or '<li class="meta">No renewals on the ledger</li>'
    mo = m["month"]
    cur_txt = " + ".join(money_txt(v, c) for c, v in mo["by_cur"].items() if v) or "nothing yet"
    bars = ""
    for a in mo["accrued"]:
        cap = a.get("cap") or 0
        pct = min(100, a["amount"] / cap * 100) if cap else 0
        bars += (f'<div class="meta">{e(a["name"].split(" ")[0])}: {money_txt(a["amount"], a["currency"])} of {money_txt(cap, a["currency"])} cap</div>'
                 f'<div class="wkbar" data-tip="Counted live from the request log" tabindex="0"><span style="width:{pct:.0f}%;background:var(--accent)"></span></div>')
    foot = '<div class="meta">* so far this month; billed at month end</div>' if any(r.get("kind") == "usage" and r.get("known") for r in m["next"][:4]) else ""
    return ('<div class="card moneybox"><div class="mgrid">'
            f'<div><div class="meta">💳 Charged lately</div><ul class="mlist">{rec}</ul></div>'
            f'<div><div class="meta">⏭ Charged next</div><ul class="mlist">{nxt_h}</ul>{foot}</div>'
            f'<div><div class="meta">{e(mo["label"])} so far</div><div class="hero">≈CA${mo["cad"]:,.2f}</div>'
            f'<div class="meta">{e(cur_txt)}</div>{bars}<a class="meta" href="/cost">Cost →</a></div>'
            '</div></div>')


def usage_block(s: dict) -> str:
    """Cost page: usage-based spend counted live (never typed in)."""
    m = s.get("money") or {}
    if not m.get("ok"):
        return ""
    h = ['<h2>Usage-based spend (live)</h2><div class="row">']
    for u in m.get("usage", []):
        if "months" in u:
            if not u["months"]:
                h.append(f'<div class="card"><b>{e(u["name"])}</b><div class="st c-BAD">⚠ usage not known</div><div class="meta">{e(u.get("why") or "no paid lookups recorded")}</div></div>')
                continue
            rows = "".join(
                f'<tr><td>{e(x["month"])}</td><td class="num">{x["n"]} lookups</td><td class="num"><b>{money_txt(x["usd"], "USD")}</b></td>'
                f'<td style="width:35%"><div class="wkbar"><span style="width:{min(100, x["usd"] / u["cap"] * 100) if u["cap"] else 0:.0f}%;background:var(--accent)"></span></div></td></tr>'
                for x in u["months"])
            h.append(f'<div class="card tw"><b>{e(u["name"])}</b><div class="meta">{money_txt(u["unit"], "USD")} a paid lookup · cap {money_txt(u["cap"], "USD")} a month · counted from the request log</div>'
                     f'<table>{rows}</table></div>')
        else:
            used = u.get("used")
            body = (f'<div class="hero">{money_txt(used, u["currency"])}<small> of {money_txt(u["prepaid"], u["currency"])} used</small></div>'
                    if used is not None else f'<div class="st c-BAD">⚠ use not known</div><div class="meta">{e(u.get("why") or "")}</div>')
            h.append(f'<div class="card"><b>{e(u["name"])}</b>{body}<div class="meta">prepaid credit, counted from the use log</div></div>')
    h.append('</div>')
    return "".join(h)


def read_pc_schedule(root: Path) -> dict:
    """AK-88: data/state/pc_schedule.json (the Truth Auditor refreshes it). Never raises. {'ok': False, 'why': ...} when
    the file is missing, damaged or has no usable windows; otherwise windows as minutes plus the facts."""
    d, why = _load_json(root / "data" / "state" / "pc_schedule.json")
    if why:
        return {"ok": False, "why": why}
    tb = d.get("table") if isinstance(d, dict) else None
    if not isinstance(tb, dict) or not isinstance(tb.get("windows"), list):
        return {"ok": False, "why": "it has no schedule table yet"}

    def mins(x) -> int | None:
        try:
            h, m = str(x).split(":")
            v = int(h) * 60 + int(m)
            return v if 0 <= v <= 1440 else None
        except (ValueError, TypeError):
            return None

    wins = []
    for w in tb["windows"]:
        if not isinstance(w, dict):
            continue
        a, b = mins(w.get("from")), mins(w.get("to"))
        if a is None or b is None or b <= a:
            continue
        jobs = w.get("jobs") if isinstance(w.get("jobs"), list) else []
        wins.append({"a": a, "b": b, "busy": bool(w.get("busy")), "jobs": [str(j) for j in jobs],
                     "if_off": str(w.get("if_off") or "")})
    wins.sort(key=lambda w: w["a"])
    if not wins:
        return {"ok": False, "why": "it lists no usable time windows"}
    f = tb.get("facts") if isinstance(tb.get("facts"), dict) else {}

    def num(k):
        v = f.get(k)
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    return {"ok": True, "windows": wins, "tasks": num("tasks"), "can_wake": num("can_wake_pc"),
            "catch_up": num("catch_up_after_miss"), "note": str(tb.get("note") or ""),
            "updated": parse_ts(str(d.get("last_run") or ""))}


def pc_hhmm(m: int) -> str:
    m = 0 if m >= 1440 else m
    return f"{m // 60:02d}:{m % 60:02d}"


def pc_now(pc: dict, minute: int) -> dict:
    """Where 'now' falls: safe or busy, until when (same-kind neighbouring windows are joined), and which jobs."""
    ws = pc["windows"]
    i = next((k for k, w in enumerate(ws) if w["a"] <= minute < w["b"]), None)
    if i is None:
        return {"known": False}
    busy, end, jobs = ws[i]["busy"], ws[i]["b"], list(ws[i]["jobs"])
    k = i + 1
    while k < len(ws) and ws[k]["busy"] == busy and ws[k]["a"] == end:
        end = ws[k]["b"]
        jobs += [j for j in ws[k]["jobs"] if j not in jobs]
        k += 1
    return {"known": True, "busy": busy, "until": end, "jobs": jobs, "i": i}


def pc_off_panel(s: dict, minute: int | None = None) -> str:
    """AK-88: Today's 'When can I turn my PC off?' card: big answer, 24-hour bar, what-if-off list, wake warning."""
    pc = s.get("pc_off") or {"ok": False, "why": "not read"}
    head = '<h2>When can I turn my PC off?</h2>'
    if not pc.get("ok"):
        return (head + f'<div class="card pcoff"><span class="st c-BAD">⚠ Not known right now</span> '
                f'<span class="meta">The PC schedule file {e(pc.get("why") or "")}. '
                'The Truth Auditor rewrites it every 15 minutes, so this fills in by itself.</span></div>')
    if minute is None:
        ln = s["now"].astimezone(TZ)
        minute = ln.hour * 60 + ln.minute
    nw = pc_now(pc, minute)
    if not nw["known"]:
        big = '<div class="hero">Not known<small> — the time now is outside the schedule</small></div>'
        cls = ""
    elif nw["busy"]:
        names = ", ".join(nw["jobs"][:3]) + (f" +{len(nw['jobs']) - 3} more" if len(nw["jobs"]) > 3 else "")
        big = f'<div class="hero">Busy until {pc_hhmm(nw["until"])}<small>: {e(names or "scheduled jobs")}</small></div>'
        cls = " busy"
    else:
        big = f'<div class="hero">Safe to turn off now<small>, until {pc_hhmm(nw["until"])}</small></div>'
        cls = " safe"
    segs, labels = [], []
    for k, w in enumerate(pc["windows"]):
        pct = (w["b"] - w["a"]) / 1440 * 100
        jobs = ", ".join(w["jobs"]) if w["busy"] else "nothing scheduled"
        tip = f'{pc_hhmm(w["a"])}–{pc_hhmm(w["b"])} · {"busy" if w["busy"] else "quiet"}: {jobs}'
        lab = f'{len(w["jobs"])} job{"s" if len(w["jobs"]) != 1 else ""}' if w["busy"] else "quiet"
        segs.append(f'<i class="pcseg {"b" if w["busy"] else "q"}" style="width:{pct:.2f}%" data-tip="{e(tip)}" tabindex="0">'
                    f'<span>{e(lab)}</span></i>')
    here = f'<b class="pcnow" style="left:{minute / 1440 * 100:.2f}%" data-tip="Now" tabindex="0"></b>'
    ticks = "".join(f'<span style="left:{h / 24 * 100:.1f}%">{h:02d}</span>' for h in (0, 6, 12, 18))
    bar = f'<div class="pcbar">{"".join(segs)}{here}</div><div class="pcticks">{ticks}</div>'
    rows = []
    for w in pc["windows"]:
        what = w["if_off"] or ("little harm" if not w["busy"] else "something runs late")
        rows.append(f'<li class="{"b" if w["busy"] else "q"}"><b>{pc_hhmm(w["a"])}–{pc_hhmm(w["b"])}</b> '
                    f'<span class="chip {"warn" if w["busy"] else "ok"}">{"busy" if w["busy"] else "quiet"}</span> '
                    f'<span>If off: {e(what)}</span></li>')
    warn = ""
    cw, n = pc.get("can_wake"), pc.get("tasks")
    if cw == 0:
        warn = ('<div class="pcwarn"><b>⚠ The PC will not wake itself.</b> No task can wake it, so jobs wait until the PC is '
                'on again, then catch up' + (f' ({pc["catch_up"]} of {n} do)' if pc.get("catch_up") is not None and n else "") + '.</div>')
    elif cw is not None and n and cw < n:
        warn = (f'<div class="pcwarn soft">Only {cw} of {n} tasks can wake a sleeping PC; the rest wait until it is on, '
                'then catch up.</div>')
    upd = f' <span class="meta">Schedule read {ago_html(pc["updated"])}.</span>' if pc.get("updated") else ""
    return (head + f'<div class="card pcoff{cls}">{big}{bar}<ul class="pclist">{"".join(rows)}</ul>{warn}{upd}</div>')


# ---- AK-213: "Are we fully autonomous?" and "Do we need a build session?" (top of Today)
AUTO_MIN_SENT = 6          # posts confirmed sent per day
AUTO_DAYS = 3              # complete Toronto days in a row
AUTO_STUCK_H = 24          # a Supervisor finding failing longer than this was not fixed by self-repair
AUDIT_MAX_AGE_D = 8        # the self-audit is weekly


def _day_of(t: dt.datetime | None) -> dt.date | None:
    return t.astimezone(TZ).date() if t else None


def autonomy_days(root: Path, now: dt.datetime) -> dict:
    """Sent and expired posts for each of the last AUTO_DAYS complete Toronto days, and today so far.
    Sent: the post's LATEST event is 'sent' (never planned or scheduled), on the day it went out.
    Expired: a slot that expired, on the slot's own day, unless the post still went out that same day
    (re-planning a missed post must not erase the miss)."""
    rows, bad = read_jsonl(root / "data" / "g6" / "post_ledger.jsonl", limit=200_000)
    due: dict[str, dt.datetime] = {}
    last: dict[str, tuple[str, dt.datetime | None]] = {}
    missed: set[tuple[str, dt.date]] = set()
    for r in rows:
        pid, ev = str(r.get("post_id") or ""), str(r.get("event") or r.get("status") or "").lower()
        if not pid or not ev:
            continue
        slot = parse_ts(r.get("due_at"))
        if slot:
            due[pid] = slot
        last[pid] = (ev, parse_ts(r.get("sent_at") or r.get("at")))
        if ev == "expired":
            day = _day_of(due.get(pid) or parse_ts(r.get("at")))
            if day:
                missed.add((pid, day))
    sent = {(pid, _day_of(at)) for pid, (ev, at) in last.items() if ev == "sent" and at}
    missed -= sent
    today = _day_of(now)

    def one(day):
        n, x = sum(1 for _, d in sent if d == day), sum(1 for _, d in missed if d == day)
        return {"date": day, "sent": n, "expired": x, "pass": n >= AUTO_MIN_SENT and x == 0}

    days = [one(today - dt.timedelta(days=i)) for i in range(AUTO_DAYS, 0, -1)]
    return {"days": days, "today": one(today), "rows": len(last), "bad": bad}


def autonomy_verdict(a: dict) -> dict:
    """{"state": green|amber|red, "passed", "earliest": first morning it could turn green}."""
    passed = sum(1 for d in a["days"] if d["pass"])
    if any(d["expired"] for d in a["days"]):
        state = "red"
    elif a["rows"] and not a["bad"] and passed == AUTO_DAYS:
        state = "green"
    else:
        state = "amber"
    streak = 0
    for d in reversed(a["days"]):
        if not d["pass"]:
            break
        streak += 1
    today = a["today"]["date"]
    wait = AUTO_DAYS + 1 if a["today"]["expired"] else max(1, AUTO_DAYS - streak)
    return {"state": state, "passed": passed, "earliest": None if state == "green" else today + dt.timedelta(days=wait)}


def build_reasons(s: dict, a: dict) -> tuple[list[dict], list[dict]]:
    """(reasons a build session is needed, things only the owner can do). Read from signals that already exist."""
    root, now = s["root"], s["now"]
    build, you = [], []

    def closed(ticket):
        return (jstatus(s, ticket) or "").lower() == "done"

    audit, _ = _load_json(root / "data" / "weekly_audit" / "latest.json")
    audit = audit if isinstance(audit, dict) else {}
    problems = [p for p in as_list(audit.get("problems")) if isinstance(p, dict) and p.get("title")]
    posts = next((p for p in problems if p.get("id") == "posts-expired"), None)

    last2 = a["days"][-2:]
    if not a["rows"]:
        build.append({"what": "Posts can't be counted", "why": "the post ledger is missing or empty", "ticket": None})
    elif not any(d["pass"] for d in last2):
        t = (posts or {}).get("ticket")
        build.append({"what": f"Under {AUTO_MIN_SENT} posts a day", "ticket": None if closed(t) else t,
                      "why": "2 days running (" + ", ".join(f'{d["sent"]} sent' + (f', {d["expired"]} expired' if d["expired"] else "")
                                                           for d in last2) + ")"})

    sup = read_supervisor(s)
    if not sup["ok"]:
        build.append({"what": "Self-repair is not watching", "why": sup["why"], "ticket": None})
    mem, _ = _load_json(root / "data" / "supervisor" / "memory.json")
    since = (mem or {}).get("fail_seen") if isinstance(mem, dict) else None
    since = since if isinstance(since, dict) else {}
    for f in sup["fail"]:
        if f.get("mode", "live") != "live":
            continue
        act = f.get("action") if isinstance(f.get("action"), dict) else {}
        first = parse_ts(since.get(str(f.get("id"))))
        hours = (now - first).total_seconds() / 3600 if first else 0
        if act.get("type") == "ask_owner":
            you.append({"what": str(act.get("title") or f["what"]), "why": str(f["what"]), "ticket": None})
        elif act.get("type") == "open_ticket" or hours > AUTO_STUCK_H:
            build.append({"what": str(act.get("title") or f["what"]), "ticket": None,
                          "why": f"self-repair could not fix it ({int(hours)} h)" if hours > AUTO_STUCK_H
                          else "the Supervisor says it needs a fix ticket"})

    state, _ = _load_json(root / "data" / "state" / "g0_weekly_audit.json")
    ran = parse_ts(state.get("last_run")) if isinstance(state, dict) else None
    if not ran or (now - ran).days >= AUDIT_MAX_AGE_D:
        build.append({"what": "Weekly self-audit is not running",
                      "why": f"last ran {local(ran)}" if ran else "it has no record of a run", "ticket": None})
    for p in problems:
        if closed(p.get("ticket")) or any(b["ticket"] and b["ticket"] == p.get("ticket") for b in build):
            continue
        build.append({"what": str(p["title"]), "why": "found by the weekly self-audit", "ticket": p.get("ticket")})
    rec, _ = _load_json(root / "data" / "self_repair" / "memory.json")
    rec = rec.get("recurring") if isinstance(rec, dict) else None
    for playbook, r in (rec.items() if isinstance(rec, dict) else []):
        t = r.get("ticket") if isinstance(r, dict) else None
        if t and not closed(t):
            build.append({"what": f"Same repair keeps re-running ({playbook.replace('-', ' ')})",
                          "why": "a fix that repeats is not fixing the cause", "ticket": t})
    return build, you


def autonomy_panel(s: dict) -> str:
    try:
        a = autonomy_days(s["root"], s["now"])
        v = autonomy_verdict(a)
        build, you = build_reasons(s, a)
    except Exception as ex:  # one odd file must not take Today down, and must not look green
        return (f'<div class="card autop amber" id="autonomy" data-verdict="unknown"><div class="abig">⏳ Autonomy: could not check</div>'
                f'<div class="meta">{e(type(ex).__name__)}: {e(str(ex))[:200]}</div></div>')
    icon, head = {"green": ("✅", "Fully autonomous"), "amber": ("⏳", "Not autonomous yet"),
                  "red": ("🔴", "Not autonomous yet")}[v["state"]]

    def dmy(d):
        return f"{d.day} {d:%b}"

    dots = "".join(
        f'<div class="aday {"ok" if d["pass"] else "bad" if d["expired"] else "short"}"><i></i>'
        f'<b>{dmy(d["date"])}</b><span>{d["sent"]} sent</span><span>{d["expired"]} expired</span></div>' for d in a["days"])
    line = f'{v["passed"]} of {AUTO_DAYS} days passed'
    if v["earliest"]:
        line += f' — earliest ✅ {dmy(v["earliest"])}'
    t = a["today"]
    foot = f'Pass = {AUTO_MIN_SENT}+ sent, 0 expired · today so far: {t["sent"]} sent, {t["expired"]} expired'
    if not a["rows"]:
        foot = "No post ledger to count from."
    elif a["bad"]:
        foot += f' · ⚠ {a["bad"]} unreadable ledger line(s)'

    def item(r, mine):
        link = tlink(r["ticket"], s) if r["ticket"] else ('<a href="/needs">Needs you →</a>' if mine else "")
        return (f'<li>{"<b>You:</b> " if mine else ""}{e(r["what"][:110])}'
                f'<span class="meta"> — {e(str(r["why"])[:110])}</span> {link}</li>')

    items = [item(r, True) for r in you] + [item(r, False) for r in build]
    more = f'<div class="meta">+{len(items) - 3} more</div>' if len(items) > 3 else ""
    ask = ("🛠 Yes — a build session is needed" if build else "👍 No — the business is fixing itself")
    days = ",".join(f'{d["date"].isoformat()}:{d["sent"]}:{d["expired"]}' for d in a["days"])
    return (f'<div class="card autop {v["state"]}" id="autonomy" data-verdict="{v["state"]}" data-days="{days}">'
            f'<div class="acol"><div class="meta">Are we fully autonomous?</div><div class="abig">{icon} {head}</div>'
            f'<div class="adays">{dots}</div><div><b>{line}</b></div><div class="meta">{foot}</div></div>'
            f'<div class="acol"><div class="meta">Do we need a build session?</div><div class="abig">{ask}</div>'
            + (f'<ul class="flist">{"".join(items[:3])}</ul>{more}' if items else "") + '</div></div>')


def page_today(s: dict, flash: str = "") -> str:
    h = ['<h1>Today</h1>', flash, money_box(s), autonomy_panel(s), ceo_note(s), today_posts(s), '<h2>Needs you now</h2>', today_needs(s), veto_card(s),
         health_row(s), work_feed(s), f'<div class="card" style="margin-top:8px">{runs_on_line(s)}</div>',
         pc_off_panel(s)]

    # three visual tiles: slots, budget, system
    c = s["canopy"]
    counts = {k: 0 for k in DISPLAY}
    for a in s["agents"]:
        counts[a["status"] if a["status"] in counts else UNKNOWN] += 1
    total = max(1, len(s["agents"]))
    col = {"LIVE": "var(--live)", "PARTLY BUILT": "var(--partly)", "WAITING ON YOU": "var(--you)", "IDLE": "var(--wait)",
           "CHECK FAILED": "var(--bad)", "BEING BUILT": "var(--build)", "NOT BUILT YET": "var(--none)", UNKNOWN: "var(--faint)"}
    h.append('<h2>At a glance</h2><div class="row">')
    h.append(slot_tile(s))
    h.append(f'<div class="card"><div class="meta">Canopy requests this month</div>'
             f'<div class="hero">{c["total"]}<small> / {CANOPY_FREE}</small></div>{budget_bar(c)}'
             f'<a class="meta" href="/cost">Cost →</a></div>')
    h.append(f'<div class="card"><div class="meta">Agents by status</div><div class="hero">{counts["LIVE"]}<small> of {len(s["agents"])} live</small></div>'
             '<div class="sbar">' + "".join(f'<i style="width:{counts[k] / total * 100:.1f}%;background:{col[k]}" data-tip="{counts[k]} {e(k)}"></i>'
                                            for k in counts if counts[k]) + '</div>'
             '<div class="legend">' + "".join(f'<span><i class="sw" style="background:{col[k]}"></i>{counts[k]} {e(k.lower())}</span>'
                                             for k in counts if counts[k]) + '</div><a class="meta" href="/agents">Agents →</a></div>')
    h.append('</div>')

    # runs as dots
    db, task = s["db"], s["task"]
    h.append(freshness(s))
    h.append('<h2>Recent runs</h2><div class="card">')
    if not db["ok"]:
        h.append(f'<span class="st c-BAD">⚠ Rank archive unreadable</span> <span class="meta">{e(db["error"] or "")} — {e(db["path"])}</span>')
    elif db["error"]:
        h.append(f'<span class="st c-BAD">⚠ Rank archive incomplete</span> <span class="meta">{e(db["error"])}. The sampler recreates missing tables on its next run.</span>')
    elif not db["runs"]:
        h.append(f'<span class="meta">No sampler run recorded yet.</span> {lbl("NOT YET CHECKED")}')
    else:
        dotc = {"OK": "var(--live)", "PARTIAL": "var(--partly)", "SKIPPED": "var(--wait)", "FAILED": "var(--bad)"}
        h.append('<div class="meta">Rank sampler, oldest → newest</div><div class="dots">')
        for r in reversed(db["runs"][:12]):
            stt = r.get("status") or "?"
            tip = (f'{stt} · {local(parse_ts(r.get("started_at")))} · planned {r.get("planned") or 0}, '
                   f'sampled {r.get("sampled") or 0}, failed {r.get("failed") or 0}' + (f' · {r.get("note")}' if r.get("note") else ""))
            h.append(f'<span class="dot" style="background:{dotc.get(stt, "var(--none)")}" data-tip="{e(tip)}" tabindex="0"></span>')
        last = db["runs"][0]
        h.append(f'<span class="meta">last: <b>{e(last.get("status") or "?")}</b> {ago_html(parse_ts(last.get("started_at")))}</span></div>')
        h.append('<div class="legend" style="margin-top:8px">' + "".join(
            f'<span><i class="sw" style="background:{v}"></i>{k.lower()}</span>' for k, v in dotc.items()) + '</div>')
    if task["found"]:
        h.append(f'<div class="meta" style="margin-top:8px">Next scheduled run: <b>{e(task["next"] or "?")}</b> {lbl("LIVE", "Read from Windows Task Scheduler just now")}</div>')
    elif task["checked"]:
        h.append('<div class="meta" style="margin-top:8px"><span class="st c-BAD">⚠ Weekly task not installed</span> — run tools/install_weekly_sampler.ps1</div>')
    h.append('<div class="meta" style="margin-top:4px" data-tip="Gates and builders run on demand inside a Claude session and do not log their runs yet." tabindex="0">Gates and builders: runs not logged yet ⓘ</div></div>')
    return "".join(h)


def slot_tile(s: dict) -> str:
    """Two slot tiles for this week, a week strip with the reset, and the last 8 weeks."""
    sl = s["slots"]
    tip_reset = (f"KDP's week resets Sunday 00:00 UTC: {local(sl['reset'])} on this computer. "
                 "Unused slots do not roll over. Source: KDP Community post, 21 Sep 2026 (updated 5 Oct).")
    if not sl["ok"] or not sl["formats"]:
        return (f'<div class="card slotcard bad"><div class="meta">KDP slots this week</div>'
                f'<div class="slots big">' + '<div class="slot q">?</div>' * SLOTS_PER_WEEK + '</div>'
                f'<div class="st c-BAD" data-tip="{e("; ".join(sl["errors"]))}" tabindex="0">⚠ ledger unreadable</div></div>')
    f = sl["formats"].get("paperback") or next(iter(sl["formats"].values()))
    tiles = []
    for t in f["tiles"]:
        en = t["entry"]
        if t["state"] == "used":
            tiles.append(f'<div class="slot used" data-tip="{e(en.get("title") or "")} · {e(local(en["_at"]))}" tabindex="0">📘</div>')
        elif t["state"] == "held":
            tiles.append(f'<div class="slot held" data-tip="HOLD · {e(en.get("reason") or "")} · {e(local(en["_at"]))}" tabindex="0">⏸</div>')
        else:
            tiles.append('<div class="slot" data-tip="Free slot this week" tabindex="0">+</div>')
    frac = 1 - sl["until_reset"].total_seconds() / (7 * 86400)
    days = "".join(f'<i>{d}</i>' for d in "SMTWTFS")
    secs = int(sl["until_reset"].total_seconds())
    cd = f"{secs // 86400}d {secs % 86400 // 3600}h" if secs >= 86400 else f"{secs // 3600}h {secs % 3600 // 60}m"
    hist = "".join('<span class="wk">' + "".join(f'<b class="{x}"></b>' for x in w["tiles"]) + '</span>'
                   for w in sl["history"])
    drafts = (f'<span class="lbl" data-tip="Created in KDP, not yet submitted: {e(", ".join(d["title"] for d in f["drafts"]))}" '
              f'tabindex="0">{len(f["drafts"])} draft</span>') if f["drafts"] else ""
    streak = len(sl["streak"])
    alarm = (f'<div class="st c-BAD" data-tip="Two HOLDs in a row means Gate 1 is broken (AK-5)." tabindex="0">⚠ {streak} HOLDs in a row</div>'
             if sl["tripped"] else
             f'<div class="meta" data-tip="One more HOLD trips the wire: two in a row means Gate 1 is broken." tabindex="0">⏸ {streak} of 2</div>'
             if streak else "")
    gap = empty_slots_text(sl)
    gap = f'<div class="meta" data-tip="{e(gap)}" tabindex="0">⏳ {e(gap)}</div>' if gap else ""
    empty = "" if sl["n_entries"] else lbl("NOT YET CHECKED", "Nothing recorded yet. After you publish or HOLD, tell Claude, or run tools/slot_ledger.py.")
    return (f'<div class="card slotcard{" bad" if sl["tripped"] else ""}"><div class="meta">KDP slots this week {drafts} {empty}</div>'
            f'<div class="slotrow"><div class="slots big">{"".join(tiles)}</div>'
            f'<div class="reset" data-tip="{e(tip_reset)}" tabindex="0"><div class="cd">⟳ {e(cd)}</div>'
            f'<div class="wkbar"><span style="width:{frac * 100:.1f}%"></span></div><div class="wkd">{days}</div></div></div>'
            f'{alarm}{gap}<div class="hist" data-tip="Last 8 weeks, oldest first. Green = published, amber = HOLD, red dashed = empty: nothing recorded (not a HOLD), faint = before tracking began." tabindex="0">{hist}</div></div>')


def budget_bar(c: dict) -> str:
    parts = [(c["sampler"], "var(--live)", f'{c["sampler"]} weekly sampler (logged)'),
             (c["other_logged"], "var(--wait)", f'{c["other_logged"]} other (logged)'),
             (c["unlogged_n"], "var(--partly)", f'≈{c["unlogged_n"]} Gate 1 testing (estimated from AK-8, not logged)')]
    free = max(0, CANOPY_FREE - c["total"])
    segs = "".join(f'<i style="width:{n}%;background:{col}" data-tip="{e(t)}"></i>' for n, col, t in parts if n)
    segs += f'<i style="width:{free}%;background:var(--soft)" data-tip="{free} left"></i>' if free else ""
    leg = "".join(f'<span><i class="sw" style="background:{col}"></i>{e(t.split(" (")[0])}</span>' for n, col, t in parts if n)
    return f'<div class="sbar">{segs}</div><div class="legend">{leg}<span><i class="sw" style="background:var(--soft)"></i>{free} left</span></div>'


# ---------------------------------------------------------------- Workflow

def node(x, y, w, hgt, title, group, status, tip, href, badge=None, sub=None):
    c = cls(status)
    out = [f'<a href="{href}"><title>{e(tip)}</title>',
           f'<rect class="node s-{c}" x="{x}" y="{y}" width="{w}" height="{hgt}" rx="12"/>',
           f'<text class="m" x="{x + 12}" y="{y + 20}">{e(group)}</text>',
           f'<text class="t" x="{x + 12}" y="{y + 42}">{e(title)}</text>',
           f'<circle class="f-{c}" cx="{x + 17}" cy="{y + 63}" r="5"/>',
           f'<text class="k" x="{x + 27}" y="{y + 67}" fill="currentColor">{e(status if status != "YOU" else "YOU")}</text>']
    if sub:
        out.append(f'<text class="m" x="{x + 12}" y="{y + hgt - 10}">{e(sub)}</text>')
    if badge:
        bw = 14 + 7 * len(badge)
        out.append(f'<rect class="badge" x="{x + w - bw - 8}" y="{y + 8}" width="{bw}" height="20" rx="10"/>'
                   f'<text class="bt" x="{x + w - bw / 2 - 8}" y="{y + 22}" text-anchor="middle">{e(badge)}</text>')
    out.append('</a>')
    return "".join(out)


def edge(d, label=None, lx=None, ly=None, fb=False, anchor="middle"):
    out = f'<path class="edge{" fb" if fb else ""}" d="{d}" marker-end="url(#ah)"/>'
    if label:
        out += f'<text class="el" x="{lx}" y="{ly}" text-anchor="{anchor}">{e(label)}</text>'
    return out


def page_workflow(s: dict) -> str:
    A = AgentMap(s["agents"])
    concepts = s["files"]["concepts"]
    covers = s["files"]["covers"]
    W, H, G = 150, 92, 62
    X = [20 + i * (W + G) for i in range(6)]
    Y1, Y2, Y3 = 76, 276, 450

    def a_tip(name, extra=""):
        a = A[name]
        return tip_text(a, s) + (" " + extra if extra else "")

    full = sum(1 for c in covers if c["size"] and c["size"][0] >= 2550)
    bl = (A["Backlog"].get("state") or {}).get("metrics") or {}
    bl = bl if isinstance(bl, dict) else {}
    bf = (A["Book Factory"].get("state") or {}).get("metrics") or {}
    bf = bf if isinstance(bf, dict) else {}
    real_concepts = sum(1 for c in concepts if c["_kind"] == "REAL")
    stat = lambda n: A[n]["status"]
    svg = [f'<svg class="dia" viewBox="0 0 1260 560" role="img" aria-label="The book pipeline: niches flow through three gates into a backlog, '
           f'the best two a week become books you publish, and their sales feed back into the archive.">{ARROW_DEFS}',
           '<text class="m" x="108" y="64">FRONT HALF — runs all the time, fills a backlog</text>',
           '<text class="m" x="108" y="264">BACK HALF — twice a week, one book per slot</text>',
           f'<text class="m" x="{X[3]}" y="438">AFTER PUBLISHING</text>',
           '<text class="m" x="20" y="438">RUNS EACH BOOK END TO END</text>']
    row1 = [
        ("Rank archive", "G1 · weekly", stat("Archive Sampler"), a_tip("Archive Sampler"), "/niches",
         f'{s["db"]["n_asins"]}' if s["db"]["ok"] else None, f'{s["db"]["n_obs"]} observations' if s["db"]["ok"] else "unreadable"),
        ("Demand scout", "G1", stat("Keyword Scout"), a_tip("Keyword Scout"), "/agents#G1", None, None),
        ("Gate 1 · niche", "G1", stat("Niche Scorer (Gate 1)"), a_tip("Niche Scorer (Gate 1)"), "/niches",
         str(len(concepts)) if concepts else None, "pass · fail · unsure"),
        ("Concept", "G2", stat("Concept Writer"), a_tip("Concept Writer"), "/books", str(len(concepts)) if concepts else None, "title · angle · keywords"),
        ("Gate 2 · cover", "G3", stat("Thumbnail Tester (Gate 2)"), a_tip("Thumbnail Tester (Gate 2)",
         f"{len(covers)} test covers, {full} at full 2550 px size."), "/books", None, f"{full}/{len(covers)} covers full size"),
        ("Backlog", "G1 · ranked", stat("Backlog"), a_tip("Backlog"), "/agent/g1_backlog",
         str(bl.get("ready")) if isinstance(bl.get("ready"), int) else None,
         (f'{bl.get("ready", 0)} ready · {bl.get("status_needs_gate1", 0)} need Gate 1' if bl else "no backlog file yet")),
    ]
    row2 = [
        ("Slot ledger", "G5", stat("Slot Ledger"), a_tip("Slot Ledger"), "/today",
         (f'{(s["slots"]["formats"].get("paperback") or {}).get("left", "?")} left' if s["slots"]["ok"] else "!"),
         f"{SLOTS_PER_WEEK} a week or HOLD"),
        ("Interior", "G4", stat("Page Composer + PDF"), a_tip("Page Composer + PDF", "Needs an art generator (not built)."), "/agents#G4", None, "art → pages → PDF"),
        ("Gate 3 · print", "G4", stat("Compliance Checker (Gate 3)"), a_tip("Compliance Checker (Gate 3)"), "/agents#G4", None, "must pass"),
        ("Handoff", "G5", stat("Handoff Builder"), a_tip("Handoff Builder"), "/books",
         str(len(s["files"]["handoffs"])) if s["files"]["handoffs"] else None, "your KDP checklist"),
        ("You publish", "you", "YOU", "You drive the KDP wizard by hand, about 15 minutes per book. No bot touches KDP (AK-2).", "/books", None, "≈15 min in KDP"),
        ("Outcome", "G7", stat("Outcome Sampler"), a_tip("Outcome Sampler"), "/agents#G7", None, "rank & sales after"),
    ]
    row3 = [
        ("Marketing assets", "G6", stat("Pin Designer"), a_tip("Pin Designer"), "/marketing", None, "pins · videos"),
        ("Posting", "G6 · Buffer", stat("Platform Publishers"), a_tip("Platform Publishers"), "/marketing", None, "Pinterest first"),
    ]
    for i, n in enumerate(row1):
        svg.append(node(X[i], Y1, W, H, *n))
    for i, n in enumerate(row2):
        svg.append(node(X[i], Y2, W, H, *n))
    svg.append(node(X[0], Y3, W, H, "Book Factory", "G0 · each book", stat("Book Factory"), a_tip("Book Factory"),
                    "/agent/g0_book_factory", str(bf.get("books")) if bf.get("books") else None,
                    f'{bf.get("books_finished", 0)} done · {bf.get("books_failed", 0)} failed' if bf else "no status file yet"))
    svg.append(node(X[3], Y3, W, H, *row3[0]))
    svg.append(node(X[4], Y3, W, H, *row3[1]))
    lab1 = ["what sells", "keywords", "PASS", "concept", "cover"]
    for i in range(5):
        x0, x1, y = X[i] + W, X[i + 1], Y1 + H / 2
        svg.append(edge(f"M{x0},{y} L{x1 - 2},{y}", lab1[i], (x0 + x1) / 2, y - 8))
    lab2 = ["slot", "PDF", "passes", "checklist", "live"]
    for i in range(5):
        x0, x1, y = X[i] + W, X[i + 1], Y2 + H / 2
        svg.append(edge(f"M{x0},{y} L{x1 - 2},{y}", lab2[i], (x0 + x1) / 2, y - 8))
    # backlog -> slot ledger
    bx, by = X[5] + W / 2, Y1 + H
    sx = X[0] + W / 2
    svg.append(edge(f"M{bx},{by} L{bx},{by + 40} L{sx},{by + 40} L{sx},{Y2 - 2}", "best 2 a week, or HOLD", (bx + sx) / 2, by + 34))
    # publish -> marketing; marketing -> posting
    px = X[4] + W / 2
    svg.append(edge(f"M{X[3] + W / 2},{Y2 + H} L{X[3] + W / 2},{Y3 - 2}", "art", X[3] + W / 2 + 8, Y2 + H + 26, anchor="start"))
    svg.append(edge(f"M{X[3] + W},{Y3 + H / 2} L{X[4] - 2},{Y3 + H / 2}", "assets", (X[3] + W + X[4]) / 2, Y3 + H / 2 - 8))
    svg.append(edge(f"M{X[4] + W},{Y3 + H / 2} L{X[5] + W / 2},{Y3 + H / 2} L{X[5] + W / 2},{Y2 + H + 2}", "traffic", X[5] + W / 2 + 8, Y3 + H / 2 - 8, anchor="start"))
    # outcome -> rank archive feedback loop
    ox = X[5] + W
    svg.append(edge(f"M{ox},{Y2 + 30} L{ox + 12},{Y2 + 30} L{ox + 14},{24} L{X[0] + W / 2},{24} L{X[0] + W / 2},{Y1 - 2}",
                    "our ranks feed back in", (ox + X[0]) / 2, 18, fb=True))
    svg.append('</svg>')
    h = ['<h1>Workflow</h1>', status_legend(),
         f'<figure class="card scroll" style="margin-top:12px">{"".join(svg)}<figcaption>Hover any box for its reason and ticket; '
         'click to open its page. Every status comes from the agent\'s own status file. Thick pink border = waiting on you, '
         'dotted blue = idle (normal), red = its last check failed. Orange badges count what is sitting at that stage. '
         f'Ticket status: {lbl(s["jira"]["label"], s["jira"]["note"])}</figcaption></figure>']
    return "".join(h)


# ---------------------------------------------------------------- Agents

def page_agents(s: dict) -> str:
    by = {g: [a for a in s["agents"] if a["group"] == g] for g, _, _ in GROUPS}
    titles = {g: t for g, t, _ in GROUPS}
    purposes = {g: p for g, _, p in GROUPS}
    GW, CH, CS = 230, 30, 36
    cols = [20, 310, 600, 890]
    gh = lambda n: 44 + n * CS + 6
    Hrow = gh(max(len(v) for v in by.values()))
    Y1, Y2 = 40, 40 + Hrow + 70
    pos = {"G1": (cols[0], Y1), "G2": (cols[1], Y1), "G3": (cols[2], Y1), "G0": (cols[3], Y1),
           "G7": (cols[0], Y2), "G6": (cols[1], Y2), "G5": (cols[2], Y2), "G4": (cols[3], Y2)}
    Htot = Y2 + Hrow + 20
    svg = [f'<svg class="dia" viewBox="0 0 1140 {Htot}" role="img" aria-label="Agents in their eight groups, arranged in the order work flows between them, each coloured by status.">{ARROW_DEFS}']
    for g, (x, y) in pos.items():
        members = by[g]
        hh = gh(len(members))
        svg.append(f'<g id="{g}"><title>{e(g)} {e(titles[g])}: {e(purposes[g])}</title>'
                   f'<rect class="grp" x="{x}" y="{y}" width="{GW}" height="{hh}" rx="14"/>'
                   f'<text class="gh" x="{x + 14}" y="{y + 26}">{g} · {e(titles[g])}</text></g>')
        for i, a in enumerate(members):
            cy = y + 40 + i * CS
            c = cls(a["status"] if a["kind"] != "you" else "YOU")
            svg.append(f'<a href="/agent/{e(a["id"])}"><title>{e(tip_text(a, s))}</title>'
                       f'<rect class="chip s-{c}" x="{x + 10}" y="{cy}" width="{GW - 20}" height="{CH}" rx="8"/>'
                       f'<circle class="f-{c}" cx="{x + 24}" cy="{cy + CH / 2}" r="5"/>'
                       f'<text class="ct" x="{x + 36}" y="{cy + 19}">{e(a["name"][:27])}</text>'
                       f'<text class="m" x="{x + GW - 16}" y="{cy + 19}" text-anchor="end">{e("rules" if a["kind"] == "code (rules)" else a["kind"])}</text></a>')
    # flow arrows between groups
    def right(g): x, y = pos[g]; return x + GW, y + 60
    def left(g): x, y = pos[g]; return x, y + 60
    for a_, b_, lab in (("G1", "G2", "niches"), ("G2", "G3", "concepts")):
        (x0, y0), (x1, y1) = right(a_), left(b_)
        svg.append(edge(f"M{x0},{y0} L{x1 - 2},{y1}", lab, (x0 + x1) / 2, y0 - 8))
    x3, y3 = pos["G3"]
    x4, y4 = pos["G4"]
    svg.append(edge(f"M{x3 + GW / 2},{y3 + gh(len(by['G3']))} L{x3 + GW / 2},{Y2 - 30} L{x4 + GW / 2},{Y2 - 30} L{x4 + GW / 2},{Y2 - 2}",
                    "slot picked", (x3 + x4 + GW) / 2, Y2 - 36))
    for a_, b_, lab in (("G4", "G5", "PDF"), ("G5", "G6", "book"), ("G6", "G7", "traffic")):
        (x0, y0), (x1, y1) = left(a_), right(b_)
        svg.append(edge(f"M{x0},{y0} L{x1 + 2},{y1}", lab, (x0 + x1) / 2, y0 - 8))
    x7, y7 = pos["G7"]
    svg.append(edge(f"M{x7 + GW / 2},{Y2 - 2} L{x7 + GW / 2},{Y1 + gh(len(by['G1'])) + 2}", fb=True))
    svg.append(f'<text class="el" x="{x7 + GW / 2 + 8}" y="{(Y1 + gh(len(by["G1"])) + Y2) / 2 + 4}">ranks tune Gate 1</text>')
    x0g, y0g = pos["G0"]
    svg.append(f'<text class="el" x="{x0g + GW / 2}" y="{y0g + gh(len(by["G0"])) + 18}" text-anchor="middle">watches every group</text>')
    svg.append('</svg>')

    h = ['<h1>Agents</h1>', status_legend(),
         f'<figure class="card scroll" style="margin-top:12px">{"".join(svg)}<figcaption>Hover an agent for why it has that status; '
         f'click to open its page; pink = waiting on you, dotted = idle (normal), red = check failed. <span class="tag">code</span> plain program · <span class="tag">rules</span> code following rules and templates, no AI model · <span class="tag">AI</span> really calls an AI model (none do yet) · '
         f'<span class="tag">you</span> your decision. Ticket status: {lbl(s["jira"]["label"], s["jira"]["note"])}</figcaption></figure>']
    h.append('<details style="margin-top:14px"><summary>Every agent as a list (reason, last run, ticket)</summary><div class="card tw" style="margin-top:8px"><table>'
             '<tr><th>Group</th><th>Agent</th><th>Status</th><th>Why</th><th>Ticket</th></tr>')
    for a in s["agents"]:
        h.append(f'<tr id="a-{e(a["name"])}"><td>{e(a["group"])}</td><td><a href="/agent/{e(a["id"])}">{e(a["name"])}</a> <span class="tag">{e(a["kind"])}</span></td>'
                 f'<td>{st(a["status"])}{need_chip(a)}</td><td class="meta">{e(a["reason"])}'
                 f'{(" · ⚠ " + e(a["note"])) if a.get("note") else ""}{(" Last run: " + (e(a["last_word"]) + " " + ago_html(a["last_at"]) if a.get("last_word") and a.get("last_at") else e(a["last"])) + ".") if a["last"] else ""} {fresh_chip(a) if a.get("source") == "state" else ""}</td>'
                 f'<td>{tlink(a["ticket"], s)}</td></tr>')
    h.append('</table></div></details>')
    h.append(incidents_block(s, full=True))
    h.append(work_feed(s, area="agents", limit=4, title="Agents: work & fixes"))
    return "".join(h)


# ---------------------------------------------------------------- charts

def log_x(rank: float, x0: float, x1: float, lo: float = 1, hi: float = 10_000_000) -> float:
    import math
    r = min(max(rank, lo), hi)
    return x0 + (math.log10(r) - math.log10(lo)) / (math.log10(hi) - math.log10(lo)) * (x1 - x0)


def rank_axis(x0, x1, y, ticks=(1, 10, 100, 1000, 10_000, 100_000, 1_000_000, 10_000_000)):
    out = [f'<line class="ax" x1="{x0}" x2="{x1}" y1="{y}" y2="{y}"/>']
    for t in ticks:
        x = log_x(t, x0, x1)
        out.append(f'<line class="ax" x1="{x}" x2="{x}" y1="{y}" y2="{y + 4}"/>'
                   f'<text class="tl" x="{x}" y="{y + 17}" text-anchor="middle">{t:,}</text>')
    return "".join(out)


def sparkline(points: list[int], w=120, h=30) -> str:
    """Rank over time; lower rank is better, so better is drawn higher."""
    import math
    if not points:
        return f'<svg class="ch spark" viewBox="0 0 {w} {h}" role="img" aria-label="no rank yet"><line class="ax" x1="2" x2="{w - 2}" y1="{h / 2}" y2="{h / 2}" stroke-dasharray="3 4"/></svg>'
    lg = [math.log10(max(1, p)) for p in points]
    lo, hi = min(lg), max(lg)
    span = (hi - lo) or 1
    xs = [4 + i * (w - 8) / max(1, len(points) - 1) for i in range(len(points))]
    ys = [4 + (v - lo) / span * (h - 8) if hi != lo else h / 2 for v in lg]
    path = " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}" for i, (x, y) in enumerate(zip(xs, ys)))
    return (f'<svg class="ch spark" viewBox="0 0 {w} {h}" role="img" aria-label="rank over time: {", ".join(f"{p:,}" for p in points)}">'
            + (f'<path class="ln" d="{path}"/>' if len(points) > 1 else "")
            + f'<circle class="pt" cx="{xs[-1]:.1f}" cy="{ys[-1]:.1f}" r="4"/></svg>')


# ---------------------------------------------------------------- Books

def niche_numbers(c: dict) -> dict:
    import re
    t = c.get("niche_evidence") or ""
    out = {}
    for k, pat in (("best", r"Best competitor rank:\s*\**([\d,]+)"), ("median", r"Median competitor rank:\s*\**([\d,]+)")):
        m = re.search(pat, t)
        if m:
            out[k] = int(m.group(1).replace(",", ""))
    return out


BOOK_HOME = "out"   # AK-22: every real book lives in out/<book_id>/ (git-ignored); examples/ holds worked examples only
SKIP_OUT = {"handoff", "logs", "log", "tmp", "cache"}
STAGES = [("concept", "Concept", "💡"), ("cover", "Cover", "🖼"), ("interior", "Interior", "📄"), ("gate3", "Print check", "✅"),
          ("handoff", "Handoff", "📋"), ("published", "Published", "📘"), ("measured", "Sales", "📈")]
MEDIA = {".webm": "video/webm", ".mov": "video/quicktime", ".md": "text/plain; charset=utf-8", ".txt": "text/plain; charset=utf-8", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".pdf": "application/pdf",
         ".mp4": "video/mp4", ".gif": "image/gif", ".webp": "image/webp"}


def classify(rel: str) -> str:
    """What a file in a book folder is, from its path and name."""
    p = rel.lower()
    parts = p.split("/")
    name = parts[-1]
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    if name == "00-checklist.md":
        return "checklist"
    if ext == "pdf":
        return "wrap" if "wrap" in name or "cover" in name else "interior_pdf" if "interior" in p or "page" in name or "book" in name else "pdf"
    if ext in ("png", "jpg", "jpeg", "webp"):
        if "thumbnails" in p:
            return "thumb"
        if name.endswith("-guides.png") or ("wrap" in name and "cover" not in parts):
            return "wrap_preview"
        if "sheet" in name or "placeholder" in name:
            return "sheet"
        if "art" in parts or name.startswith(("accepted", "rejected")) or "/art/" in p:
            return "art"
        if "interior" in parts or "pages" in parts or "page" in name:
            return "page"
        if "cover" in p:
            return "cover"
        if "marketing" in parts or "pins" in parts:
            return "marketing"
        return "image"
    if ext in ("mp4", "gif"):
        return "marketing"
    return "other"


def read_books(s: dict) -> list[dict]:
    """One entry per book: real ones from out/<book_id>/, worked examples from examples/."""
    root = s["root"]
    concepts: dict[str, list] = {}
    for c in s["files"]["concepts"]:
        concepts.setdefault(str(c.get("concept_id")), []).append(c)
    books: dict[str, dict] = {}

    def best(cs: list) -> dict:  # the richest, newest copy of a concept
        return sorted(cs, key=lambda c: (len(c), str(c.get("generated", ""))))[-1]

    od = root / BOOK_HOME
    if od.is_dir():
        for d in sorted(x for x in od.iterdir() if x.is_dir() and x.name.lower() not in SKIP_OUT):
            mine = [c for cid, cs in concepts.items() for c in cs
                    if c["_file"].startswith(f"{BOOK_HOME}/{d.name}/") or cid.endswith(d.name) or cid == d.name]
            # a book folder has a concept, a live record or a factory record; build folders (.wrangler, site) are not books
            if d.name.startswith(".") or not (mine or (d / "live.json").is_file() or (d / "factory.json").is_file()
                                               or (d / "concept.json").is_file()):
                continue
            books[d.name] = {"key": d.name, "kind": "REAL", "home": d, "concept": best(mine) if mine else {},
                             "concept_ids": {str(c.get("concept_id")) for c in mine}, "sources": sorted(c["_file"] for c in mine)}
    taken = {cid for b in books.values() for cid in b["concept_ids"]}
    for cid, cs in concepts.items():
        if cid in taken:
            continue
        real = [c for c in cs if c["_kind"] == "REAL"]
        home = (root / best(real)["_file"]).parent if real else root / "examples"
        books[cid] = {"key": cid, "kind": "REAL" if real else "WORKED EXAMPLE", "home": home, "sources": sorted(c["_file"] for c in cs),
                      "concept": best(real or cs), "concept_ids": {cid}}
    out = []
    for b in books.values():
        files = []
        try:
            for p in sorted(b["home"].rglob("*")):
                if p.is_file() and "__pycache__" not in p.parts:
                    rel = p.relative_to(root).as_posix()
                    files.append({"rel": rel, "in": p.relative_to(b["home"]).as_posix(), "kind": classify(p.relative_to(b["home"]).as_posix()),
                                  "bytes": p.stat().st_size, "size": png_size(p) if p.suffix.lower() == ".png" else None})
        except OSError:
            pass
        mark_placeholders(files, b["home"])
        b["files"] = files
        c = b["concept"]
        b["title"] = str(c.get("title") or b["key"].replace("-", " ").title())
        b["stages"] = book_stages(b, s)
        out.append(b)
    out.sort(key=lambda b: (b["kind"] != "REAL", b["title"]))
    return out


def mark_placeholders(files: list[dict], home: Path) -> None:
    """Test and placeholder covers must not be offered as options. A cover or wrap is a placeholder when
    its name says so, or when the book has a covers.json and the file is not listed in one (wraps: not in
    or under a folder that has a covers.json)."""
    listed, official = set(), []
    for x in files:
        if x["in"].rsplit("/", 1)[-1].lower() == "covers.json":
            d, _ = _load_json(home / x["in"])
            folder = x["in"].rsplit("/", 1)[0] if "/" in x["in"] else ""
            official.append(folder)
            for o in as_list((d or {}).get("options") if isinstance(d, dict) else None):
                f = o.get("file") if isinstance(o, dict) else o if isinstance(o, str) else None
                if f:
                    listed.add(f"{folder}/{f}".lstrip("/").lower())
    for x in files:
        name = x["in"].lower()
        x["placeholder"] = "placeholder" in name
        if official and x["kind"] == "cover" and name not in listed:
            x["placeholder"] = True
        if official and x["kind"] in ("wrap", "wrap_preview") and not any(name.startswith(f + "/") or not f for f in official):
            x["placeholder"] = True


def book_stages(b: dict, s: dict) -> dict:
    """Each stage: (state, note). state: done | part | todo | bad."""
    f = lambda k: [x for x in b["files"] if x["kind"] == k and not x.get("placeholder")]
    c, st = b["concept"], {}
    st["concept"] = ("done", f'{c.get("concept_id")} · {c.get("generated", "?")}') if c else ("todo", "no concept file in this folder yet")
    covers = f("cover")
    full = [x for x in covers if x["size"] and x["size"][0] >= 2550]
    chosen = [x for x in covers if any(w in x["in"].lower() for w in ("final", "chosen", "picked"))] or (
        [x for x in covers if x["rel"].endswith(str(c.get("cover_file")))] if c.get("cover_file") else [])
    st["cover"] = (("done", f'picked: {chosen[0]["in"]}') if chosen else
                   ("part", f"{len(covers)} options ({len(full)} full size), waiting for your pick") if covers else ("todo", "no cover options yet"))
    pdf, pages, art = f("interior_pdf"), f("page"), f("art")
    st["interior"] = (("done", pdf[0]["in"]) if pdf else ("part", f"{len(pages)} pages, {len(art)} artworks so far") if pages or art
                      else ("todo", "no pages yet"))
    g3 = None
    for x in b["files"]:
        if "compliance" in x["in"].lower() and x["in"].endswith(".json"):
            d, _ = _load_json(s["root"] / x["rel"])
            g3 = d if isinstance(d, dict) else {"verdict": "unreadable"}
    v = str((g3 or {}).get("verdict") or (g3 or {}).get("result") or "").upper()
    st["gate3"] = (("done", "PASS") if v == "PASS" else ("bad", f"{v or 'unreadable'}: see the report") if g3 else
                   ("todo", "runs on the finished interior PDF"))
    st["handoff"] = ("done", f("checklist")[0]["in"]) if f("checklist") else ("todo", "built once cover and interior exist")
    pub = book_slot(b, s)
    b["slot"] = pub
    st["published"] = (("done", f'{pub["kind"]} {local(pub["_at"])}') if pub and pub["kind"] in ("publish", "submit") else
                       ("part", f'draft in KDP since {local(pub["_at"])}') if pub else ("todo", "not published"))
    sold = book_sales(b, s)
    b["sales"] = sold
    st["measured"] = (("done", f'{sold.get("copies", 0)} copies') if sold else
                      ("todo", "tracked by the Outcome Sampler after publishing"))
    return st


def _norm(t: str) -> str:
    return "".join(ch for ch in str(t).lower() if ch.isalnum())


def book_slot(b: dict, s: dict) -> dict | None:
    """The slot-ledger line for this book, matched on title or concept id."""
    keys = {_norm(b["title"])} | {_norm(x) for x in b["concept_ids"]} | {_norm(b["key"])}
    hits = [en for en in s.get("slot_entries", [])
            if en.get("kind") in ("publish", "submit", "draft") and (_norm(en.get("title") or "") in keys or _norm(en.get("concept_id") or "") in keys)]
    return max(hits, key=lambda x: x["_at"]) if hits else None


def book_sales(b: dict, s: dict) -> dict | None:
    d = s["af"]["state"].get("g7_outcome_sampler") or {}
    keys = {_norm(b["title"])} | {_norm(x) for x in b["concept_ids"]}
    for t in as_list(d.get("titles")):
        if isinstance(t, dict) and (_norm(t.get("title") or "") in keys or _norm(t.get("concept_id") or "") in keys):
            return {"copies": t.get("copies_sold") or t.get("copies") or t.get("units") or 0,
                    "royalty": t.get("royalty_usd") or t.get("royalty") or 0, "raw": t}
    return None


def slot_week(at: dt.datetime) -> str:
    """KDP's slot week starts Sunday 00:00 UTC."""
    ws = (at - dt.timedelta(days=(at.weekday() + 1) % 7)).replace(hour=0, minute=0, second=0, microsecond=0)
    return ws.strftime("Sun %d %b %Y")


def file_url(rel: str) -> str:
    return "/file?p=" + urllib.parse.quote(rel)


def stage_track(b: dict, big: bool = False) -> str:
    """Concept → … → Sales, as linked circles. Done = filled, part = half, todo = hollow."""
    cells = []
    for k, label, icon in STAGES:
        state, note = b["stages"][k]
        cells.append(f'<div class="stg {state}" data-tip="{e(label)}: {e(note)}" tabindex="0"><span class="sc">{icon if state != "todo" else ""}</span>'
                     f'<span class="sl">{e(label)}</span></div>')
    return f'<div class="track{" big" if big else ""}">{"".join(cells)}</div>'


def md_html(md: str) -> str:
    """Just enough Markdown for the handoff checklist: headings, tables, lists, bold, code."""
    import re

    def inline(t: str) -> str:
        t = e(t)
        t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
        return re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", t)
    out, table, lst = [], [], False
    for line in md.splitlines() + [""]:
        if line.startswith("|"):
            cells = [x.strip() for x in line.strip().strip("|").split("|")]
            if not all(set(x) <= set("-: ") for x in cells):
                table.append(cells)
            continue
        if table:
            out.append('<div class="tw"><table>' + "".join(
                "<tr>" + "".join(f"<{'th' if i == 0 else 'td'}>{inline(x)}</{'th' if i == 0 else 'td'}>" for x in r) + "</tr>"
                for i, r in enumerate(table)) + "</table></div>")
            table = []
        m = re.match(r"^\s*(?:[-*]|\d+\.)\s+(.*)", line)
        if m:
            if not lst:
                out.append("<ul>")
                lst = True
            out.append(f"<li>{inline(m.group(1))}</li>")
            continue
        if lst:
            out.append("</ul>")
            lst = False
        h = re.match(r"^(#{1,4})\s+(.*)", line)
        if h:
            out.append(f"<h{len(h.group(1)) + 2}>{inline(h.group(2))}</h{len(h.group(1)) + 2}>")
        elif line.strip() == "---":
            out.append("<hr>")
        elif line.strip():
            out.append(f"<p>{inline(line)}</p>")
    return "".join(out)


def human_bytes(n: int) -> str:
    return f"{n / 1e6:.1f} MB" if n >= 1e6 else f"{n / 1e3:.0f} KB" if n >= 1e3 else f"{n} B"


def open_button(rel_dir: str, label: str = "📂 Open folder") -> str:
    return (f'<form method="post" action="/open" class="inl"><input type="hidden" name="t" value="{FORM_TOKEN}">'
            f'<input type="hidden" name="p" value="{e(rel_dir)}"><button data-tip="Opens this folder in File Explorer on this computer">{label}</button></form>')


def page_books(s: dict) -> str:
    books = s["books"]
    real = [b for b in books if b["kind"] == "REAL"]
    pub = sum(1 for b in books if b["stages"]["published"][0] == "done")
    h = ['<h1>Books</h1><div class="nstat">',
         f'<div><span class="hero">{len(real)}</span><span class="meta"> real books in {BOOK_HOME}/</span></div>',
         f'<div><span class="hero">{len(books) - len(real)}</span><span class="meta"> worked examples</span></div>',
         f'<div><span class="hero c-LIVE">{pub}</span><span class="meta"> published</span></div></div>',
         f'<div class="meta" style="margin-bottom:10px" data-tip="Every book has one home: {e(str(s["root"] / BOOK_HOME))}\\<book>. '
         f'Worked examples live in examples/." tabindex="0">📁 Each book lives in <code>{BOOK_HOME}/&lt;book&gt;/</code> ⓘ · click a book to open it</div>']
    if not books:
        h.append(f'<div class="card meta">No books yet: nothing in {BOOK_HOME}/ and no worked example.</div>')
    h.append(books_owner_strip(s))
    h.append('<div class="bgrid">')
    for b in books:
        covers = [x for x in b["files"] if x["kind"] == "cover" and x["size"] and not x.get("placeholder")]
        covers.sort(key=lambda x: -(x["size"][0]))
        img = (f'<img class="cover" src="{thumb_url(covers[0]["rel"], 240)}" alt="Cover option for {e(b["title"])}" loading="lazy" decoding="async">' if covers
               else '<div class="cover nocover">no cover yet</div>')
        st_pub = b["stages"]["published"][0]
        lv = book_live(s, b)
        fs = None if lv else book_factory_stage(s, b)
        badge = (f'<span class="pub yes" data-tip="ASIN {e(lv["asin"])}" tabindex="0">🟢 Live on Amazon</span>' if lv else
                 f'<span class="pub draft" data-tip="{e(str(fs.get("reason") or ""))}" tabindex="0">🏭 {e(str(fs.get("stage_label") or fs.get("stage") or "being made"))}</span>' if fs else
                 '<span class="pub yes">📘 Published</span>' if st_pub == "done" else
                 '<span class="pub draft">✎ Draft in KDP</span>' if st_pub == "part" else '<span class="pub no">Not published</span>')
        h.append(f'<a class="card bookcard" href="/book/{urllib.parse.quote(b["key"])}">{img}<div>'
                 f'<div class="btitle">{e(b["title"])}</div><div>{lbl(b["kind"])} {badge}</div>'
                 f'{book_eta_chips(s, fs)}{stage_track(b)}<div class="meta" data-tip="Read from: {e(", ".join(b.get("sources") or []) or "no concept file")}. '
                 f'Files in: {e(b["home"].relative_to(s["root"]).as_posix())}/" tabindex="0">📁 {e(b["home"].relative_to(s["root"]).as_posix())}/ · '
                 f'{len(b["files"])} files · {len(b.get("sources") or [])} concept file(s) · open →</div></div></a>')
    h.append('</div>')
    h.append(work_feed(s, area="books", limit=4, title="Books: work & fixes"))
    return "".join(h)


def page_book(s: dict, key: str) -> str:
    b = next((x for x in s["books"] if x["key"] == key), None)
    if b is None:
        return (f'<h1>Book not found</h1><div class="card">No book called <code>{e(key)}</code>. '
                f'<a href="/books">← All books</a></div>')
    root, c = s["root"], b["concept"]
    F = lambda k: [x for x in b["files"] if x["kind"] == k and not x.get("placeholder")]
    home_rel = b["home"].relative_to(root).as_posix()
    st_pub, pub_note = b["stages"]["published"]
    sl = b.get("slot")
    h = [f'<div class="meta"><a href="/books">← All books</a></div>',
         f'<h1>{e(b["title"])} {lbl(b["kind"], "A worked example, not a real book" if b["kind"] != "REAL" else "A real book")}</h1>',
         f'<div class="meta">{e(str(c.get("subtitle") or ""))}</div>']
    # status hero: published? + where stored
    lv = book_live(s, b)
    fs = book_factory_stage(s, b)
    if lv:
        pub = (f'<div class="pubhero yes">🟢 <div><b>Live on Amazon</b><div class="meta">since {e(local(lv["since"]))} · ASIN {e(lv["asin"])} · '
               f'<a href="{e(lv["url"])}" target="_blank" rel="noopener">open on Amazon ↗</a></div></div></div>')
    elif fs:
        pub = (f'<div class="pubhero draft">🏭 <div><b>Being made: {e(str(fs.get("stage_label") or fs.get("stage")))}</b>'
               f'<div class="meta">{e(str(fs.get("reason") or ""))}</div></div></div>')
    elif st_pub == "done":
        pub = (f'<div class="pubhero yes">📘 <div><b>Published</b><div class="meta">{e(pub_note)} · '
               f'used one of the 2 KDP slots in the week starting {e(slot_week(sl["_at"]))}</div></div></div>')
    elif st_pub == "part":
        pub = f'<div class="pubhero draft">✎ <div><b>Draft in KDP</b><div class="meta">{e(pub_note)}; no slot used until you submit</div></div></div>'
    else:
        nxt = next(((lab, b["stages"][k][1]) for k, lab, _ in STAGES if b["stages"][k][0] != "done"), None)
        pub = (f'<div class="pubhero no">○ <div><b>Not published</b><div class="meta">No KDP slot used. '
               + (f'Next: <b>{e(nxt[0])}</b> ({e(nxt[1])})' if nxt else "") + '</div></div></div>')
    h.append(f'<div class="row" style="margin-top:12px">{pub}'
             f'<div class="card"><div class="meta">Stored in</div><div style="overflow-wrap:anywhere"><code>{e(str(b["home"]))}</code></div>'
             f'<div style="margin-top:6px">{open_button(home_rel)}</div></div></div>')
    h.append(worldwide_line(s, b))
    h.append(book_when(s, fs if not lv else None))
    h.append(f'<h2>Where it is</h2><div class="card">{stage_track(b, big=True)}</div>')

    mk = read_marketing(s, b)
    if mk is not None:
        h.append(f'<div class="card" style="margin-top:12px">📣 <a href="/marketing#mk-{e(b["key"])}"><b>Marketing content</b></a> '
                 f'<span class="meta">{len(mk["posts"])} posts · {len(mk["pins"])} pins · {len(mk["videos"])} videos · see and approve them →</span></div>')
    # covers
    covers = sorted(F("cover"), key=lambda x: (-(x["size"] or (0, 0))[0], x["in"]))
    h.append(f'<h2>Cover options · {len(covers)}</h2>')
    if covers:
        h.append('<div class="cgrid">' + "".join(
            f'<figure class="card"><a href="{file_url(x["rel"])}" target="_blank" rel="noopener">'
            f'<img class="cover big" src="{thumb_url(x["rel"])}" alt="{e(x["in"])}" loading="lazy" decoding="async"></a>'
            f'<figcaption>{"<b class=c-LIVE>★ your pick</b> · " if any(w in x["in"].lower() for w in ("final", "chosen", "picked")) else ""}'
            f'{e(x["in"].rsplit("/", 1)[-1])} · '
            + (f'{x["size"][0]}×{x["size"][1]} px ' + ('<span class="c-LIVE">✔ print size</span>' if x["size"][0] >= 2550 else '<span class="c-BAD">✗ too small to print</span>')
               if x["size"] else "") + '</figcaption></figure>' for x in covers) + '</div>')
    else:
        h.append('<div class="card meta">No cover options yet. The Cover Generator (G3) puts them in <code>covers/</code> here.</div>')
    ph = [x for x in b["files"] if x.get("placeholder") and x["kind"] in ("cover", "wrap", "wrap_preview")
          and x["rel"].lower().endswith(".png")]
    if ph:
        h.append(f'<details style="margin-top:8px"><summary>Test / placeholder images · {len(ph)} (not options)</summary><div class="cgrid">'
                 + "".join(f'<figure class="card" style="opacity:.6"><img class="cover big" src="{thumb_url(x["rel"])}" alt="{e(x["in"])}" loading="lazy" decoding="async">'
                           f'<figcaption>{e(x["in"])}</figcaption></figure>' for x in ph) + '</div></details>')
    sheets = F("sheet")
    if sheets:
        h.append('<details><summary>Overview sheets</summary><div class="cgrid">' + "".join(
            f'<a href="{file_url(x["rel"])}" target="_blank" rel="noopener"><img class="sheet" src="{thumb_url(x["rel"])}" alt="{e(x["in"])}" loading="lazy" decoding="async"></a>'
            for x in sheets if x["rel"].lower().endswith(".png")) + '</div></details>')

    # flip-through
    pages, art, ipdf = F("page"), F("art"), F("interior_pdf")
    h.append(f'<h2>Inside the book</h2>')
    if pages or art:
        items = pages or art
        h.append(f'<div class="meta">{"Interior pages" if pages else "Artwork so far (not laid out as pages yet)"} · {len(items)} · scroll sideways →</div>'
                 '<div class="flip">' + "".join(
                     f'<figure><a href="{file_url(x["rel"])}" target="_blank" rel="noopener"><img src="{thumb_url(x["rel"])}" alt="{e(x["in"])}" loading="lazy" decoding="async"></a>'
                     f'<figcaption>{i + 1} · {e(x["in"].rsplit("/", 1)[-1])}</figcaption></figure>' for i, x in enumerate(items)) + '</div>')
    if ipdf:
        h.append(f'<details><summary>📄 Interior PDF: {e(ipdf[0]["in"])} ({human_bytes(ipdf[0]["bytes"])})</summary>'
                 f'<iframe class="pdf" loading="lazy" src="{file_url(ipdf[0]["rel"])}" title="Interior PDF"></iframe></details>')
    if not (pages or art or ipdf):
        h.append('<div class="card meta">No pages yet. The Art Generator (G4) and Page Composer fill this in.</div>')

    # wrap
    wraps, wprev = F("wrap"), F("wrap_preview")
    h.append(f'<h2>Wrap cover (back · spine · front) · {len(wraps)}</h2>')
    if wraps or wprev:
        h.append('<div class="cgrid wide">' + "".join(
            f'<figure class="card"><a href="{file_url(x["rel"])}" target="_blank" rel="noopener"><img class="wrapimg" src="{thumb_url(x["rel"])}" alt="{e(x["in"])}" loading="lazy" decoding="async"></a>'
            f'<figcaption>{e(x["in"].rsplit("/", 1)[-1])} <span class="meta">preview with guides</span></figcaption></figure>' for x in wprev) + "".join(
            f'<div class="card"><a href="{file_url(x["rel"])}" target="_blank" rel="noopener">📄 {e(x["in"].rsplit("/", 1)[-1])}</a> '
            f'<span class="meta">{human_bytes(x["bytes"])} · the print file you upload</span></div>' for x in wraps) + '</div>')
    else:
        h.append('<div class="card meta">No wrap yet. It is built once a cover is picked and the page count is final.</div>')

    # checklist
    ck = F("checklist")
    h.append('<h2>Your KDP checklist</h2>')
    if ck:
        try:
            md = (root / ck[-1]["rel"]).read_text(encoding="utf-8", errors="replace")
            h.append(f'<details class="card"><summary>📋 Open the checklist ({e(ck[-1]["in"])}) · '
                     f'{md.count("|") // 3} fields</summary><div class="md">{md_html(md)}</div></details>')
        except OSError as ex:
            h.append(f'<div class="card"><span class="st c-BAD">⚠ checklist unreadable</span> {e(type(ex).__name__)}</div>')
    else:
        h.append('<div class="card meta">Not built yet: the Handoff Builder makes it once cover and interior exist.</div>')

    # every file
    by: dict[str, list] = {}
    for x in b["files"]:
        by.setdefault(x["in"].rsplit("/", 1)[0] if "/" in x["in"] else ".", []).append(x)
    total = sum(x["bytes"] for x in b["files"])
    h.append(f'<h2>Every file · {len(b["files"])} · {human_bytes(total)}</h2><details class="card"><summary>Show the files, by folder</summary>')
    for d, xs in sorted(by.items()):
        rel_d = home_rel if d == "." else f"{home_rel}/{d}"
        h.append(f'<div class="fdir"><b>📁 {e(d if d != "." else b["home"].name)}</b> {open_button(rel_d, "📂")}</div><ul class="flist">')
        for x in xs:
            nm = e(x["in"].rsplit("/", 1)[-1])
            link = f'<a href="{file_url(x["rel"])}" target="_blank" rel="noopener">{nm}</a>' if Path(x["rel"]).suffix.lower() in MEDIA else nm
            h.append(f'<li>{link} <span class="meta">{human_bytes(x["bytes"])} · {e(x["kind"].replace("_", " "))}</span></li>')
        h.append('</ul>')
    h.append('</details>')
    if c:
        h.append(f'<details style="margin-top:12px"><summary>Why it earned a slot</summary><p class="meta">{e(str(c.get("why_slot", "")))}</p></details>')
    return "".join(h)


def open_folder(root: Path, rel: str) -> str | None:
    """Open a book folder in Explorer. Only folders under out/ or examples/. AK-88b: the dashboard runs in Windows
    session 0 (no desktop), so the request goes to an Interactive helper task in the owner's own session."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import open_folder_helper
        return open_folder_helper.open_for_owner(root, rel)
    except (OSError, ValueError) as ex:
        return f"Could not open the folder ({type(ex).__name__})."


# ---------------------------------------------------------------- one agent (AK-23)

def flat_metrics(m, prefix: str = "") -> list[tuple[str, float]]:
    """Numbers from a metrics block, one level of nesting, booleans left out."""
    out = []
    if not isinstance(m, dict):
        return out
    for k, v in m.items():
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            out.append((prefix + str(k).replace("_", " "), float(v)))
        elif isinstance(v, dict) and not prefix:
            out += flat_metrics(v, str(k).replace("_", " ") + " · ")
    return out[:24]


def fmt_num(v: float, unit: str = "") -> str:
    if unit == "%":
        return f"{v:.1f}"
    return f"{v:,.0f}" if float(v).is_integer() else f"{v:,.2f}"


def hbars(rows: list[tuple[str, float]], unit: str = "", w: int = 560, note: str = "") -> str:
    """Horizontal bars, one hue, value labels at the bar end, hover title on each row."""
    if not rows:
        return ""
    mx = max((v for _, v in rows), default=0) or 1
    lw, bh, gap = 190, 18, 8
    H = len(rows) * (bh + gap) + 6
    g = []
    for i, (k, v) in enumerate(rows):
        y = 4 + i * (bh + gap)
        bw = max(0.0, v) / mx * (w - lw - 70)
        g.append(f'<g class="hit"><title>{e(k)}: {fmt_num(v, unit)}{unit}</title><rect x="0" y="{y - 3}" width="{w}" height="{bh + 6}" fill="transparent"/>'
                 f'<text class="tl" x="{lw - 8}" y="{y + 13}" text-anchor="end">{e(k[:30])}</text>'
                 + (f'<path class="bar" d="M{lw},{y} h{max(bw - 4, 0):.1f} q4,0 4,4 v{bh - 8} q0,4 -4,4 h{-max(bw - 4, 0):.1f} z"/>' if bw > 0 else
                    f'<line class="ax" x1="{lw}" x2="{lw}" y1="{y}" y2="{y + bh}"/>')
                 + f'<text class="val" x="{lw + bw + 6:.1f}" y="{y + 13}">{fmt_num(v, unit)}{e(unit)}</text></g>')
    return (f'<svg class="ch" viewBox="0 0 {w} {H}" style="max-width:{w}px" role="img" aria-label="{e(note or "bar chart")}">'
            + "".join(g) + '</svg>')


def path_link(root: Path, p: str) -> str:
    """A path from a state file: linked when it is a viewable file, ✓/✗ for whether it exists."""
    clean = str(p).split(" (")[0].strip()
    if "<" in clean or "*" in clean:
        return f'<span class="meta" data-tip="a pattern: one file per book" tabindex="0">◌</span> <code>{e(p)}</code>'
    full = root / clean
    exists = full.exists()
    mark = '<span class="c-LIVE" data-tip="exists" tabindex="0">✓</span>' if exists else '<span class="c-BAD" data-tip="not found on disk" tabindex="0">✗</span>'
    if exists and full.is_file() and full.suffix.lower() in MEDIA and clean.split("/")[0] in (BOOK_HOME, "examples"):
        return f'{mark} <a href="{file_url(clean)}" target="_blank" rel="noopener"><code>{e(p)}</code></a>'
    if clean.startswith("data/state/") and clean.endswith(".json"):
        return f'{mark} <a href="/agent/{e(Path(clean).stem)}"><code>{e(p)}</code></a>'
    return f'{mark} <code>{e(p)}</code>'


def page_agent(s: dict, aid: str) -> str:
    a = next((x for x in s["agents"] if x["id"] == aid), None)
    if a is None:
        return f'<h1>Agent not found</h1><div class="card">No agent <code>{e(aid)}</code>. <a href="/agents">← All agents</a></div>'
    d = a.get("state") or {}
    root = s["root"]
    c = cls(a["status"] if a["kind"] != "you" else "YOU")
    hon = str(d.get("honesty") or ("not yet checked" if a["source"] != "state" else ""))
    h = ['<div class="meta"><a href="/agents">← All agents</a></div>',
         f'<h1>{e(a["name"])} <span class="tag">{e(a["kind"])}</span></h1>',
         f'<div class="row"><div class="card ahero s-{c}"><div class="meta">{e(a["group"])} · {e(dict((g, t) for g, t, _ in GROUPS).get(a["group"], ""))}</div>'
         f'<div style="font-size:22px;margin:4px 0">{st(a["status"])} {need_chip(a)}</div><div>{e(a["reason"])}</div>'
         + (f'<div class="meta">⚠ {e(a["note"])}</div>' if a.get("note") else "")
         + f'<div class="meta" style="margin-top:6px">{tlink(a["ticket"], s)}'
         + (f' · data: {lbl(hon.upper(), "How far to trust these numbers")}' if hon else "") + '</div></div>']
    # last run + quality
    lr = a.get("last_at")
    res = str(d.get("last_result") or "")
    rc = {"OK": "LIVE", "FAILED": "BAD", "SKIPPED": "WAITING"}.get(res.upper(), "NOT")
    h.append(f'<div class="card"><div class="meta">Last run</div><div class="hero" style="font-size:24px">{ago_html(lr) if lr else "never"}</div>'
             f'<div class="meta">{e(local(lr))} · <b class="c-{rc}">{e(res or "no result")}</b></div>'
             f'<div class="chips">{fresh_chip(a)}</div><div class="meta">{e((a.get("fresh") or {}).get("tip") or "")}</div>')
    q = d.get("quality") if isinstance(d.get("quality"), dict) else {}
    if q:
        sc = q.get("score")
        verdict = str(q.get("verdict") or ("checked" if sc is not None else "not yet checked"))
        vc = {"PASS": "LIVE", "WARN": "PARTLY", "FAIL": "BAD"}.get(verdict.upper(), "NOT")
        h.append(f'<div class="meta" style="margin-top:10px">Quality check</div><div><b class="c-{vc}">{e(verdict)}</b>'
                 + (f' · score {e(str(sc))}' if sc is not None else "") + f' <span class="meta">by {e(str(q.get("checked_by") or "?"))}'
                 + (f', {ago_html(parse_ts(q.get("checked_at")))}' if q.get("checked_at") else "") + '</span></div>'
                 + (f'<div class="meta">{e(str(q.get("note") or ""))}</div>' if q.get("note") else ""))
    else:
        h.append(f'<div class="meta" style="margin-top:10px">Quality check</div><div>{lbl("NOT YET CHECKED", "The Verifier (G0) has not checked this agent yet")}</div>')
    h.append('</div></div>')
    h.append(needs_to_run_line(s, a))
    h.append(agent_explainer(s, a))
    if a["id"] == "g0_ceo":
        h.append(decisions_block(s))
    if a["source"] == "built-in":
        h.append(f'<div class="card meta" style="margin-top:12px">This agent has no status file yet (<code>data/state/{e(aid)}.json</code>), '
                 'so this page shows the built-in description. It fills in by itself once the agent writes one.</div>')
    elif a["source"] == "broken":
        h.append(f'<div class="card warnline" style="margin-top:12px"><span class="st c-BAD">⚠ status file unreadable</span> '
                 f'<span class="meta">{e(s["af"]["state_err"].get(aid, ""))}</span></div>')
    # inputs → agent → outputs
    ins = [str(x) for x in as_list(d.get("inputs")) if isinstance(x, (str, int))]
    outs = [x for x in as_list(d.get("outputs")) if isinstance(x, dict) and x.get("path")]
    if ins or outs:
        h.append('<h2>What it reads → what it makes</h2><div class="io"><div class="card"><div class="meta">Reads</div><ul class="flist">'
                 + ("".join(f'<li>{path_link(root, x)}</li>' for x in ins) or '<li class="meta">nothing listed</li>')
                 + f'</ul></div><div class="ioarrow">→ <b>{e(a["name"])}</b> →</div><div class="card"><div class="meta">Makes</div><ul class="flist">'
                 + ("".join(f'<li>{e(str(x.get("label") or ""))}<br>{path_link(root, str(x["path"]))}</li>' for x in outs) or '<li class="meta">nothing listed</li>')
                 + '</ul></div></div>')
    ms = flat_metrics(d.get("metrics"))
    h.append('<h2>Its numbers</h2>')
    h.append(f'<figure class="card">{hbars(ms, note=a["name"] + " metrics")}<figcaption>From <code>data/state/{e(aid)}.json</code> · '
             f'{e(local(lr)) if lr else "no run yet"}</figcaption></figure>' if ms else
             '<div class="card meta">No numbers reported yet.</div>')
    mine = [n for n in s["needs"] if n["agent"] == aid or any(x["agent"] == aid for x in n.get("also", []))]
    if mine:
        h.append(f'<h2>Waiting on you · {sum(1 for n in mine if is_open(n))}</h2><div class="ngrid">'
                 + "".join(need_card(n, s) for n in mine) + '</div>')
    extra = {k: v for k, v in d.items() if k not in ("agent_id", "name", "group", "kind", "status", "reason", "ticket", "last_run",
                                                     "last_result", "inputs", "outputs", "metrics", "quality", "honesty")}
    if extra:
        txt = json.dumps(extra, indent=1, ensure_ascii=False, default=str)
        h.append(f'<details style="margin-top:14px"><summary>Everything else it reports ({len(extra)} fields)</summary>'
                 f'<pre class="raw">{e(txt[:20000])}{"…" if len(txt) > 20000 else ""}</pre></details>')
    if a.get("ticket"):
        h.append(work_feed(s, ticket=a["ticket"], limit=4, title=f'Work & fixes on {a["ticket"]}'))
    return "".join(h)


# ---------------------------------------------------------------- business numbers (AK-23)

def empty_state(what: str, agent: str, aid: str, s: dict) -> str:
    a = AgentMap(s["agents"])[agent]
    return (f'<div class="empty"><span class="big">○</span><div><b>{e(what)}</b><div class="meta">Filled by '
            f'<a href="/agent/{e(a["id"])}">{e(agent)}</a> · {st(a["status"])} {tlink(a["ticket"], s)}</div></div></div>')


def read_jsonl(p: Path, limit: int = 20000) -> tuple[list[dict], int]:
    rows, bad = [], 0
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
            if line.strip():
                try:
                    r = json.loads(line)
                    rows.append(r) if isinstance(r, dict) else None
                    bad += 0 if isinstance(r, dict) else 1
                except ValueError:
                    bad += 1
    except OSError:
        pass
    return rows, bad


POST_BUCKET = {"posted": "posted", "sent": "posted", "published": "posted", "live": "posted", "done": "posted",
               "planned": "queued", "queued": "queued", "scheduled": "queued", "sending": "queued", "approved": "queued",
               "pending": "queued", "uncertain": "queued", "deferred": "queued"}


# AK-78: the ledger writes "event" (planned, sending, scheduled, failed; sent / error from the Buffer sync).
# Older rows wrote "status". Latest line per post wins.
EVENT_STATE = {"planned": "draft", "draft": "draft", "approved": "draft", "pending": "draft", "deferred": "draft",
               "sending": "sending", "uncertain": "sending",
               "scheduled": "queued", "queued": "queued",
               "sent": "posted", "posted": "posted", "published": "posted", "live": "posted", "done": "posted",
               "failed": "failed", "error": "failed", "rejected": "failed"}
SYNC_EVENTS = {"sent", "posted", "published", "live", "error", "synced", "buffer_sync"}


def post_ledger_view(root: Path) -> dict:
    """{"posts": {post_id: {state, platform, due_at, posted_at, why, link}}, "synced": did anything ever report
    back what really went out, "bad", "exists"}."""
    p = root / "data" / "g6" / "post_ledger.jsonl"
    rows, bad = read_jsonl(p)
    posts: dict[str, dict] = {}
    synced = False
    for r in rows:
        pid = r.get("post_id")
        if not pid:
            continue
        pid = str(pid)
        ev = str(r.get("event") or r.get("status") or "").lower()
        cur = posts.setdefault(pid, {"state": "draft", "platform": None, "due_at": None, "posted_at": None, "why": "",
                                     "link": None})
        parts = pid.split(":")
        cur["platform"] = str(r.get("platform") or cur["platform"] or (parts[1] if len(parts) > 2 else "?"))
        due = parse_ts(r.get("due_at") or r.get("scheduled_at") or r.get("send_at"))
        if due:
            cur["due_at"] = due
        if ev in SYNC_EVENTS or r.get("synced_at") or str(r.get("source") or "").startswith("buffer"):
            synced = True
        if ev not in EVENT_STATE:
            continue
        cur["state"] = EVENT_STATE[ev]
        cur["why"] = str(r.get("why") or r.get("error") or r.get("note") or "") if cur["state"] == "failed" else ""
        if cur["state"] == "posted":
            cur["posted_at"] = parse_ts(r.get("sent_at") or r.get("posted_at") or r.get("at"))
            cur["link"] = next((str(r[k]) for k in ("url", "link", "permalink", "post_url", "live_url")
                                if str(r.get(k) or "").startswith("https://")), cur["link"])
    return {"posts": posts, "synced": synced, "bad": bad, "exists": p.exists()}


def post_view(s: dict) -> dict:
    if "_post_view" not in s:
        s["_post_view"] = post_ledger_view(s["root"])
    return s["_post_view"]


def post_time(s: dict, pid: str):
    """When a post goes (or went) out: the Buffer send time if recorded, else its scheduled time. None if unknown."""
    v = post_view(s)["posts"].get(pid) or {}
    return v.get("posted_at") or v.get("due_at")


def posts_by_platform(root: Path) -> tuple[dict, int, bool]:
    """Latest status of every post in the G6 post ledger, bucketed per platform."""
    v = post_ledger_view(root)
    out: dict[str, dict] = {}
    for r in v["posts"].values():
        b = {"posted": "posted", "queued": "queued", "failed": "failed"}.get(r["state"], "not posted")
        out.setdefault(str(r["platform"] or "?"), {"posted": 0, "queued": 0, "failed": 0, "not posted": 0})[b] += 1
    return out, v["bad"], v["exists"]


def stacked_rows(data: dict, keys: list[tuple[str, str]], w: int = 620) -> str:
    """One stacked bar per row, status-coloured segments with a 2px gap; legend above."""
    lw, bh, gap = 120, 22, 10
    tot_mx = max((sum(v.values()) for v in data.values()), default=0) or 1
    H = len(data) * (bh + gap) + 4
    g = []
    for i, (name, v) in enumerate(sorted(data.items())):
        y = 2 + i * (bh + gap)
        x = lw
        g.append(f'<text class="tl" x="{lw - 8}" y="{y + 15}" text-anchor="end">{e(name[:16])}</text>')
        for k, colour in keys:
            n = v.get(k, 0)
            if not n:
                continue
            sw = n / tot_mx * (w - lw - 50)
            g.append(f'<g class="hit"><title>{e(name)}: {n} {e(k)}</title><rect x="{x:.1f}" y="{y}" width="{max(sw - 2, 1):.1f}" height="{bh}" rx="3" fill="{colour}"/></g>')
            x += sw
        g.append(f'<text class="val" x="{x + 6:.1f}" y="{y + 15}">{sum(v.values())}</text>')
    leg = "".join(f'<span><i class="sw" style="background:{c}"></i>{e(k)}</span>' for k, c in keys)
    return (f'<div class="legend" style="margin-bottom:6px">{leg}</div><svg class="ch" viewBox="0 0 {w} {H}" style="max-width:{w}px" '
            f'role="img" aria-label="posts per platform by status">{"".join(g)}</svg>')


def kill_rule_grid(k: dict) -> str:
    """20 title slots: green hit, grey miss, outlined pending, dashed not yet published; the target is 3 hits."""
    hits = int(k.get("hits") or 0)
    decided = int(k.get("decided") or 0)
    published = int(k.get("published") or 0)
    after = int(k.get("after_titles") or 20)
    need = int(k.get("target_hits") or 3)
    cells = []
    for i in range(after):
        cl, tip = (("hit", "hit") if i < hits else ("miss", "not a hit") if i < decided else
                   ("pend", "published, too early to tell") if i < published else ("future", "not published yet"))
        cells.append(f'<i class="kr {cl}" data-tip="Title {i + 1}: {tip}" tabindex="0"></i>')
    state = str(k.get("state") or "OPEN").upper()
    sc = {"PASSED": "LIVE", "MET": "LIVE", "FAILED": "BAD", "KILL": "BAD", "TRIPPED": "BAD"}.get(state, "WAITING")
    return (f'<div class="nstat"><div><span class="hero c-LIVE">{hits}</span><span class="meta"> of {need} hits needed</span></div>'
            f'<div><span class="hero">{published}</span><span class="meta"> of the first {after} titles published</span></div>'
            f'<div class="st c-{sc}" style="font-size:14px">{e(state)}</div></div><div class="krgrid">{"".join(cells)}</div>'
            '<div class="legend" style="margin-top:8px"><span><i class="kr hit"></i>hit</span><span><i class="kr miss"></i>not a hit</span>'
            '<span><i class="kr pend"></i>too early</span><span><i class="kr future"></i>not published</span></div>'
            + (f'<div class="meta" style="margin-top:6px">{e(str(k.get("text")))}</div>' if k.get("text") else ""))


def page_business(s: dict) -> str:
    root, st_ = s["root"], s["af"]["state"]
    h = ['<h1>Sales</h1>', sales_empty_note(s)]
    # sales and royalty per book
    g7 = st_.get("g7_outcome_sampler") or {}
    titles = [t for t in as_list(g7.get("titles")) if isinstance(t, dict)]
    num = lambda t, *ks: next((float(t[k]) for k in ks if isinstance(t.get(k), (int, float)) and not isinstance(t.get(k), bool)), 0.0)
    copies = [(str(t.get("title") or t.get("asin") or "?"), num(t, "copies_sold", "copies", "units", "net_units")) for t in titles]
    royalty = [(str(t.get("title") or t.get("asin") or "?"), num(t, "royalty_usd", "royalty")) for t in titles]
    m = g7.get("metrics") if isinstance(g7.get("metrics"), dict) else {}
    tot_c = m.get("copies_sold_total", sum(v for _, v in copies))
    tot_r = m.get("royalty_usd_total", sum(v for _, v in royalty))
    spent = sum(float(x.get("amount_usd") or 0) for x in ((s["files"]["ledger"] or {}).get("spend") or []) if isinstance(x, dict))
    h.append('<h2>Sales</h2><div class="row">'
             f'<div class="card"><div class="meta">Copies sold, all books</div><div class="hero">{tot_c:,.0f}</div></div>'
             f'<div class="card"><div class="meta">Royalty earned</div><div class="hero">${float(tot_r or 0):,.2f}</div></div>'
             f'<div class="card" data-tip="Royalty minus money spent (AK-8 ledger). Spent so far: ${spent:,.2f}" tabindex="0"><div class="meta">Profit so far</div>'
             f'<div class="hero {"c-LIVE" if float(tot_r or 0) - spent >= 0 else "c-BAD"}">${float(tot_r or 0) - spent:,.2f}</div></div></div>')
    if titles:
        h.append('<div class="row" style="margin-top:12px">'
                 f'<figure class="card"><div class="meta">Copies per book</div>{hbars(sorted(copies, key=lambda x: -x[1]), note="copies per book")}</figure>'
                 f'<figure class="card"><div class="meta">Royalty per book (USD)</div>{hbars(sorted(royalty, key=lambda x: -x[1]), note="royalty per book")}</figure></div>')
    else:
        h.append(empty_state("No sales yet: nothing published, or no KDP report dropped in yet", "Outcome Sampler", "g7_outcome_sampler", s))
    # kill rule
    sk = st_.get("g7_scorekeeper") or {}
    k = sk.get("kill_rule") if isinstance(sk.get("kill_rule"), dict) else None
    h.append('<h2>The kill rule: 3 hits in the first 20 titles</h2>')
    if k:
        km = sk.get("metrics") if isinstance(sk.get("metrics"), dict) else {}
        k = {**k, "target_hits": km.get("kill_rule_target_hits", 3), "after_titles": km.get("kill_rule_after_titles", 20)}
        defin = (sk.get("definition") or {}).get("hit") if isinstance(sk.get("definition"), dict) else None
        tip = f' data-tip="A hit: {e(str(defin))}" tabindex="0"' if defin else ""
        h.append(f'<div class="card"{tip}>{kill_rule_grid(k)}</div>')
    else:
        h.append(empty_state("Not scored yet", "Scorekeeper", "g7_scorekeeper", s))
    # posts per platform
    h.append('<h2>Posts per platform</h2>')
    pp, bad, exists = posts_by_platform(root)
    if pp:
        h.append(f'<figure class="card">{stacked_rows(pp, [("posted", "var(--live)"), ("queued", "var(--wait)"), ("failed", "var(--bad)"), ("not posted", "var(--faint)")])}'
                 f'<figcaption>From the Coordinator\'s post ledger, latest status of each post'
                 + (f' · <span class="c-BAD">{bad} unreadable line(s) skipped</span>' if bad else "") + '</figcaption></figure>')
    else:
        h.append(empty_state("Nothing posted or queued yet" + (" (the post ledger is empty)" if exists else ""), "Coordinator", "g6_coordinator", s))
    sched = (st_.get("g6_coordinator") or {}).get("schedule_next_7_days")
    if isinstance(sched, dict) and sched:
        days = sorted(sched)[:7]
        rows = {d: {p: int(n) for p, n in (sched[d] or {}).items() if isinstance(n, (int, float))} for d in days if isinstance(sched[d], dict)}
        plats = sorted({p for v in rows.values() for p in v})
        h.append('<div class="card" style="margin-top:12px"><div class="meta">Queued for the next 7 days</div><div class="tw"><table><tr><th></th>'
                 + "".join(f'<th class="num">{e(d[5:])}</th>' for d in rows) + '</tr>'
                 + "".join(f'<tr><td>{e(p)}</td>' + "".join(f'<td class="num">{rows[d].get(p, 0) or "·"}</td>' for d in rows) + '</tr>' for p in plats)
                 + '</table></div></div>')
    # engagement and quality per post
    h.append('<h2>How posts are doing</h2>')
    ps, _ = _load_json(root / "data" / "performance" / "post_status.json")
    posts = (ps or {}).get("posts") if isinstance(ps, dict) else None
    measured = [(pid, r) for pid, r in (posts or {}).items() if isinstance(r, dict) and isinstance(r.get("impressions"), (int, float))
                and not isinstance(r.get("impressions"), bool)]
    if measured:
        rows = sorted(((f'{r.get("platform", "?")} · {pid[-12:]}', (100 * float(r.get("engagements") or 0) / r["impressions"]) if r["impressions"] else 0)
                       for pid, r in measured), key=lambda x: -x[1])[:20]
        h.append(f'<figure class="card"><div class="meta">Engagement rate per post (saves, clicks, likes ÷ views)</div>{hbars(rows, unit="%", note="engagement per post")}'
                 f'<figcaption>{len(measured)} posts measured · {e(str((ps or {}).get("note") or ""))[:240]}</figcaption></figure>')
    else:
        h.append(empty_state("No post numbers yet", "Performance Reader", "g6_performance_reader", s))
    sc_, _ = _load_json(root / "data" / "performance" / "angle_scores.json")
    plat_scores = (sc_ or {}).get("platforms") if isinstance(sc_, dict) else None
    if isinstance(plat_scores, dict) and plat_scores:
        rows = []
        for plat, kinds in plat_scores.items():
            for val, v in ((kinds or {}).get("angle") or {}).items() if isinstance(kinds, dict) else []:
                if isinstance(v, dict) and v.get("impressions"):
                    rows.append((f"{plat} · {val}", round(100 * float(v.get("engagements") or 0) / float(v["impressions"]), 2)))
        if rows:
            h.append(f'<figure class="card" style="margin-top:12px"><div class="meta">Which creative angle works (engagement %)</div>'
                     f'{hbars(sorted(rows, key=lambda x: -x[1])[:16], unit="%", note="engagement by angle")}</figure>')
    # owner questions: are the staff working?
    late = [a for a in s["agents"] if a.get("last_at") and (s["now"] - a["last_at"]).days >= 8 and a["status"] == "LIVE"]
    failed = [a for a in s["agents"] if str((a.get("state") or {}).get("last_result") or "").upper() == "FAILED"]
    h.append('<h2>Is everyone working?</h2><div class="row">'
             f'<a class="card" href="/agents" style="color:inherit;text-decoration:none"><div class="meta">Failed on their last run</div>'
             f'<div class="hero {"c-BAD" if failed else "c-LIVE"}">{len(failed)}</div><div class="meta">{e(", ".join(a["name"] for a in failed) or "none")}</div></a>'
             f'<a class="card" href="/agents" style="color:inherit;text-decoration:none"><div class="meta">LIVE but silent for 8+ days</div>'
             f'<div class="hero {"c-PARTLY" if late else "c-LIVE"}">{len(late)}</div><div class="meta">{e(", ".join(a["name"] for a in late) or "none")}</div></a>'
             f'<a class="card" href="/today" style="color:inherit;text-decoration:none"><div class="meta">Agents waiting on you</div>'
             f'<div class="hero">{len({b for n in s["needs"] if is_open(n) for b in n["blocks"]})}</div><div class="meta">see Needs you →</div></a></div>')
    return "".join(h)


# ---------------------------------------------------------------- marketing gallery (AK-51)

POSTS_NEED_ID = "g6_content_writer-approve-week-1"   # "Read the first week of draft posts and say yes or what to change"
PLATFORMS = [("pinterest", "Pinterest", "📌"), ("instagram", "Instagram", "📷"), ("tiktok", "TikTok", "🎵"),
             ("youtube_shorts", "YouTube Shorts", "▶")]
VIDEO_EXT = (".mp4", ".webm", ".mov")


def post_anchor(pid: str) -> str:
    return "p-" + re.sub(r"[^A-Za-z0-9]+", "-", pid).strip("-")


def read_marketing(s: dict, b: dict) -> dict | None:
    """A book's out/<book>/marketing/ folder: posts, pins, videos, manifest. None if the folder doesn't exist."""
    md = b["home"] / "marketing"
    if not md.is_dir():
        return None
    root = s["root"]
    out = {"dir": md, "rel": md.relative_to(root).as_posix(), "posts": [], "error": None, "manifest": None,
           "pins": [], "videos": []}
    d, err = _load_json(md / "posts" / "posts.json")
    if err:
        out["error"] = f"posts/posts.json {err}"
    else:
        items = d.get("posts") if isinstance(d, dict) else d
        if not isinstance(items, list):
            out["error"] = "posts/posts.json has no list of posts"
            items = []
        bad = 0
        for x in items:
            if not isinstance(x, dict) or not x.get("post_id"):
                bad += 1
                continue
            copy = x.get("copy") if isinstance(x.get("copy"), dict) else {}
            asset = str(x.get("asset_path") or "").replace("\\", "/").lstrip("/")
            rel, kind = resolve_path(f'{out["rel"]}/{asset}', root) if asset else (None, "missing")
            if rel is None:
                kind = "outside"
            poster = None
            if rel and rel.lower().endswith(VIDEO_EXT):
                cand = rel.rsplit(".", 1)[0] + "_cover.jpg"
                poster = cand if (root / cand).is_file() else None
            out["posts"].append({
                "id": str(x["post_id"]), "platform": str(x.get("platform") or "other"), "date": str(x.get("date") or ""),
                "angle": str(x.get("angle") or ""), "hook": str(x.get("hook") or ""),
                "text": str(copy.get("text") or x.get("text") or ""), "title": str(copy.get("title") or ""),
                "asset": asset, "rel": rel if kind == "file" else None, "asset_state": kind, "poster": poster})
        if bad:
            out["error"] = f"{bad} post(s) in posts.json could not be read"
        out["posts"].sort(key=lambda p: (p["date"], p["id"]))
    m, merr = _load_json(md / "manifest.json")
    out["manifest"] = m if isinstance(m, dict) else None
    for p in sorted(md.rglob("*")):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            if "pins" in p.parts and p.suffix.lower() in IMG_EXT:
                out["pins"].append(rel)
            elif p.suffix.lower() in VIDEO_EXT:
                out["videos"].append(rel)
    return out


def post_status(root: Path) -> dict[str, str]:
    """post_id -> draft | sending | queued | posted | failed, from the Coordinator's post ledger (latest line wins)."""
    return {k: v["state"] for k, v in post_ledger_view(root)["posts"].items()}


def post_reviews(s: dict) -> dict[str, dict]:
    """post_id -> her latest answer about that post ('[post_id] Approved' / '[post_id] Change: ...')."""
    out = {}
    for r in s["replies"]["all"]:
        m = re.match(r"^\[([^\]]+)\]\s*(Approved|Change:|Stop\b:?)\s*(.*)$", str(r.get("text") or ""), re.S)
        if r.get("need_id") in (POSTS_NEED_ID, VETO_NEED_ID, ESCALATE_NEED_ID) and m:
            out[m.group(1)] = {"ok": m.group(2) == "Approved", "stop": m.group(2).startswith("Stop"),
                               "text": m.group(3), "at": r.get("_at")}
    return out


STATUS_CHIP = {"draft": ("✎ draft", "warn"), "queued": ("⏳ queued in Buffer", "blk"), "posted": ("✓ posted", "ok"),
               "failed": ("✖ failed", "bad"), "sending": ("… sending, no answer recorded", "warn")}
PLAT_NOUN = {"pinterest": "Pinterest pin", "instagram": "Instagram video", "tiktok": "TikTok", "youtube_shorts": "YouTube Short"}


def _toronto():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/Toronto")
    except Exception:  # no tz database on this machine: the laptop's own clock (it is in Toronto)
        return None


TZ = _toronto()


def hhmm(when) -> str:
    return when.astimezone(TZ).strftime("%H:%M") if when else ""


def post_card(p: dict, s: dict, stat: dict, rev: dict, need_open: bool) -> str:
    if p["rel"] and p["rel"].lower().endswith(VIDEO_EXT):
        media = (f'<video controls preload="none" playsinline src="{file_url(p["rel"])}"'
                 + (f' poster="{file_url(p["poster"])}"' if p["poster"] else "") + '></video>')
    elif p["rel"]:
        media = f'<a href="{file_url(p["rel"])}" target="_blank" rel="noopener"><img src="{thumb_url(p["rel"])}" alt="post image" loading="lazy" decoding="async"></a>'
    else:
        media = (f'<div class="nomedia" data-tip="{e(p["asset"] or "no file named")}" tabindex="0">✗ '
                 f'{"file missing" if p["asset_state"] == "missing" else "no picture" if not p["asset"] else "not allowed"}</div>')
    sc = STATUS_CHIP.get(stat.get(p["id"], "draft"), STATUS_CHIP["draft"])
    pv = post_view(s)["posts"].get(p["id"]) or {}
    when = post_time(s, p["id"])
    fail = (f'<div class="nnote bad">✖ Failed: {e(pv["why"][:240] or "no reason recorded")}</div>'
            if stat.get(p["id"]) == "failed" else "")
    r = rev.get(p["id"])
    review = ("" if not r else f'<span class="chip ok">👍 approved</span>' if r["ok"] else
              '<span class="chip bad">⏸ stopped</span>' if r.get("stop") else
              f'<span class="chip both" data-tip="{e(r["text"])}" tabindex="0">✎ change asked</span>')
    form = ""
    if need_open and not (r and r["ok"]):
        form = (f'<form method="post" action="/reply" class="rf pf" onsubmit="var f=this;setTimeout(function(){{f.querySelectorAll(\'button\').forEach(function(b){{b.disabled=true}});f.classList.add(\'busy\')}},0)">'
                f'<input type="hidden" name="t" value="{FORM_TOKEN}"><input type="hidden" name="id" value="{POSTS_NEED_ID}">'
                f'<input type="hidden" name="post" value="{e(p["id"])}">'
                f'<button name="act" value="approve" class="ok">👍 Approve</button>'
                f'<details><summary>✎ Change this</summary><textarea name="text" rows="2" maxlength="2000" '
                f'placeholder="What should change? Never type a password." aria-label="What to change"></textarea>'
                f'<button name="act" value="change">Send</button></details></form>')
    return (f'<div class="card post" id="{post_anchor(p["id"])}">{media}<div class="chips">'
            f'<span class="chip">📅 {e(p["date"])}{(" " + hhmm(when)) if when else ""}</span>'
            + (f'<span class="chip" data-tip="angle">#{e(p["angle"])}</span>' if p["angle"] else "")
            + f'<span class="chip {sc[1]}">{sc[0]}</span>{review}</div>{fail}'
            + (f'<b class="ptitle">{e(p["title"])}</b>' if p["title"] else "")
            + f'<div class="cap">{e(p["text"])}</div>{form}</div>')


def gallery(s: dict, b: dict, mk: dict) -> str:
    stat = post_status(s["root"])
    rev = dict(post_reviews(s))
    appr, _ = _load_json(s["root"] / "data" / "g6" / "approvals.json")   # the reviewer's record, incl. "approve the whole week"
    for k in (appr if isinstance(appr, dict) else {}):
        bk, _, pid = str(k).partition("|")
        if bk == b["key"] and pid and pid not in rev:
            rev[pid] = {"ok": True, "stop": False, "text": "", "at": None}
    need = next((n for n in s["needs"] if n["id"] == POSTS_NEED_ID or any(x["id"] == POSTS_NEED_ID for x in n.get("also", []))), None)
    need_open = bool(need and not need["done"])
    posts = mk["posts"]
    ok = sum(1 for p in posts if (rev.get(p["id"]) or {}).get("ok"))
    ch = sum(1 for p in posts if p["id"] in rev and not rev[p["id"]]["ok"])
    h = [f'<div class="card" id="mk-{e(b["key"])}"><div class="nstat"><div><span class="hero">{len(posts)}</span><span class="meta"> posts</span></div>'
         f'<div><span class="hero">{len(mk["pins"])}</span><span class="meta"> pins</span></div>'
         f'<div><span class="hero">{len(mk["videos"])}</span><span class="meta"> videos</span></div>'
         f'<div><span class="hero c-LIVE">{ok}</span><span class="meta"> approved</span> · <span class="hero">{ch}</span><span class="meta"> changes asked</span></div></div>']
    if posts:
        h.append('<div class="sbar">' + (f'<i style="width:{ok / len(posts) * 100:.1f}%;background:var(--live)" data-tip="{ok} approved"></i>' if ok else "")
                 + (f'<i style="width:{ch / len(posts) * 100:.1f}%;background:var(--you)" data-tip="{ch} changes asked"></i>' if ch else "")
                 + f'<i style="width:{(len(posts) - ok - ch) / len(posts) * 100:.1f}%;background:var(--soft)" data-tip="not reviewed yet"></i></div>')
    if need_open:
        h.append(f'<form method="post" action="/reply" class="inl"><input type="hidden" name="t" value="{FORM_TOKEN}">'
                 f'<input type="hidden" name="id" value="{POSTS_NEED_ID}"><input type="hidden" name="text" value="Approved the whole first week of drafts">'
                 f'<button name="done" value="1" class="okbig" data-tip="Closes the ask \'{e(need["what"])}\'">✓ Approve the whole week</button></form> '
                 f'<span class="meta">or approve / change each post below</span>')
    elif need and need["done"]:
        h.append('<span class="chip ok">✓ week approved</span>')
    if mk["error"]:
        h.append(f'<div class="warnline card"><span class="st c-BAD">⚠ some posts can\'t be shown</span> <span class="meta">{e(mk["error"])}</span></div>')
    h.append(f' <span class="meta">📁 <code>{e(mk["rel"])}/</code></span> {open_button(mk["rel"], "📂")}</div>')
    shown = set()
    for key, label, icon in PLATFORMS + [(None, "Other", "•")]:
        ps = [p for p in posts if (p["platform"] == key if key else p["platform"] not in {k for k, _, _ in PLATFORMS})]
        if not ps:
            continue
        h.append(f'<h3 class="plat">{icon} {label} <span class="meta">{len(ps)}</span></h3><div class="pgrid">'
                 + "".join(post_card(p, s, stat, rev, need_open) for p in ps) + '</div>')
        shown.update(p["rel"] for p in ps if p["rel"])
    extra = [r for r in mk["pins"] + mk["videos"] if r not in shown]
    if extra:
        h.append(f'<details class="more"><summary>Made but not in any post yet · {len(extra)}</summary><div class="thumbs">'
                 + "".join(f'<a href="{file_url(r)}" target="_blank" rel="noopener" data-tip="{e(r)}">'
                           + (f'<img src="{thumb_url(r)}" alt="{e(r)}" loading="lazy" decoding="async">' if not r.lower().endswith(VIDEO_EXT) else f'<span class="vid">▶ {e(r.rsplit("/", 1)[-1][:24])}</span>')
                           + '</a>' for r in extra) + '</div></details>')
    return "".join(h)


def page_marketing_gallery(s: dict) -> str:
    out = []
    for b in s["books"]:
        mk = read_marketing(s, b)
        if mk is None:
            continue
        out.append(f'<h2>📣 {e(b["title"])}</h2>' + gallery(s, b, mk))
    if not out:
        return ('<h2>Content</h2>' + empty_state("No marketing content yet (no out/<book>/marketing/ folder)",
                                                 "Content Writer", "g6_content_writer", s))
    return "".join(out)


# ---------------------------------------------------------------- evening veto card (AK-58, data from AK-57)

VETO_NEED_ID = "g6_content_reviewer-veto"          # "[post_id] Stop"
ESCALATE_NEED_ID = "g6_content_reviewer-explicit-ok"  # "[post_id] Approved"
VETO_STATE = {"goes_unless_stopped": ("⏰ goes unless you stop it", "warn"), "cleared": ("✓ cleared to go", "ok"),
              "stopped": ("⏸ stopped", "bad"), "changed": ("✎ change asked", "both"), "held": ("⏸ held", "blk")}


def read_veto(root: Path) -> dict:
    """data/g6/veto_queue.json (g6.veto_queue/v1). {'doc': dict|None, 'error': str|None, 'exists': bool}."""
    p = root / "data" / "g6" / "veto_queue.json"
    if not p.exists():
        return {"doc": None, "error": None, "exists": False}
    d, err = _load_json(p)
    if err or not isinstance(d, dict):
        return {"doc": None, "error": err or "it is not a JSON object", "exists": True}
    return {"doc": d, "error": None, "exists": True}


def veto_post_ids(doc: dict | None) -> tuple[set, set]:
    """(post ids in a veto window, post ids escalated for an explicit OK)."""
    if not doc:
        return set(), set()
    win = {str(p.get("post_id")) for w in as_list(doc.get("windows")) if isinstance(w, dict)
           for p in as_list(w.get("posts")) if isinstance(p, dict) and p.get("post_id")}
    t = doc.get("tonight") if isinstance(doc.get("tonight"), dict) else {}
    win |= {str(p.get("post_id")) for p in as_list(t.get("posts")) if isinstance(p, dict) and p.get("post_id")}
    esc = {str(x.get("post_id")) for x in as_list(doc.get("escalated")) if isinstance(x, dict) and x.get("post_id")}
    return win, esc


def veto_media(s: dict, post: dict) -> str:
    """A small thumbnail for a queued post: its image, or a video's cover frame."""
    book, asset = str(post.get("book") or ""), str(post.get("asset_path") or "").replace("\\", "/").lstrip("/")
    if not asset:
        return '<div class="vthumb none">no picture</div>'
    b = next((x for x in s["books"] if x["key"] == book or book in x["concept_ids"]), None)
    base = (b["home"] if b else s["root"] / BOOK_HOME / book) / "marketing"
    try:
        rel0 = (base / asset).resolve().relative_to(s["root"].resolve()).as_posix()
    except (ValueError, OSError):
        return '<div class="vthumb none">✗ not allowed</div>'
    rel, kind = resolve_path(rel0, s["root"])
    if rel is None:
        return '<div class="vthumb none">✗ not allowed</div>'
    if kind != "file":
        return '<div class="vthumb none">✗ file missing</div>'
    if rel.lower().endswith(VIDEO_EXT):
        cover = rel.rsplit(".", 1)[0] + "_cover.jpg"
        img = cover if (s["root"] / cover).is_file() else None
        return (f'<a class="vthumb" href="{file_url(rel)}" target="_blank" rel="noopener">'
                + (f'<img src="{thumb_url(img)}" alt="video cover" loading="lazy" decoding="async">' if img else "")
                + '<span class="play">▶</span></a>')
    return f'<a class="vthumb" href="{file_url(rel)}" target="_blank" rel="noopener"><img src="{thumb_url(rel)}" alt="post" loading="lazy" decoding="async"></a>'


def veto_tile(s: dict, p: dict, need_id: str, act: str) -> str:
    plat = {k: i for k, _, i in PLATFORMS}.get(str(p.get("platform")), "•")
    stt = VETO_STATE.get(str(p.get("state") or ""))
    why = p.get("why")
    why_txt = "; ".join(str(x) for x in why) if isinstance(why, list) else str(why or "")
    pid = str(p.get("post_id") or "")
    can_act = bool(pid) and (act == "approve" or str(p.get("state")) in ("goes_unless_stopped", "cleared", "held", ""))
    btn = ""
    if can_act:
        label = "👍 Approve" if act == "approve" else "✋ Stop"
        cls_ = "ok" if act == "approve" else "stop"
        btn = (f'<form method="post" action="/reply" class="inl" onsubmit="var f=this;setTimeout(function(){{f.querySelectorAll(\'button\').forEach(function(b){{b.disabled=true}})}},0)">'
               f'<input type="hidden" name="t" value="{FORM_TOKEN}"><input type="hidden" name="id" value="{need_id}">'
               f'<input type="hidden" name="post" value="{e(pid)}"><input type="hidden" name="back" value="/today">'
               f'<button name="act" value="{act}" class="{cls_}">{label}</button></form>')
    return (f'<div class="vtile">{veto_media(s, p)}<div class="vbody"><div class="chips"><span class="chip">{plat} {e(str(p.get("platform") or "?"))}</span>'
            + (f'<span class="chip {stt[1]}">{stt[0]}</span>' if stt else "")
            + (f'<span class="chip" data-tip="quality score (AK-55)" tabindex="0">★ {e(str(p.get("score")))}</span>' if p.get("score") is not None else "")
            + f'</div><div class="vhook">{e(str(p.get("hook") or p.get("text_excerpt") or pid))[:140]}</div>'
            + (f'<div class="meta" data-tip="{e(why_txt)}" tabindex="0">{e(why_txt[:90])}</div>' if why_txt else "")
            + f'{btn}</div></div>')


def veto_card(s: dict) -> str:
    """Today: what goes out tomorrow unless the owner stops it, and what needs her explicit OK."""
    v = read_veto(s["root"])
    if not v["exists"]:
        if "g6_content_reviewer" in s["af"]["state"]:
            return ('<h2>Tomorrow\'s posts</h2><div class="card meta">The Content Reviewer has not written its queue yet '
                    '(data/g6/veto_queue.json). Nothing goes out without it.</div>')
        return ""
    if v["error"]:
        return (f'<h2>Tomorrow\'s posts</h2><div class="card warnline"><span class="st c-BAD">⚠ the post queue can\'t be read</span> '
                f'<span class="meta">data/g6/veto_queue.json {e(v["error"])}. The reviewer fails closed: nothing auto-posts until it rebuilds it.</span></div>')
    d = v["doc"]
    upd = parse_ts(d.get("updated"))
    t = d.get("tonight") if isinstance(d.get("tonight"), dict) else None
    posts = [p for p in as_list((t or {}).get("posts")) if isinstance(p, dict)]
    esc = [x for x in as_list(d.get("escalated")) if isinstance(x, dict)]
    late = [x for x in as_list(d.get("late_stops")) if isinstance(x, dict)]
    ag = d.get("agreement") if isinstance(d.get("agreement"), dict) else {}
    dl = parse_ts((t or {}).get("deadline"))
    going = [p for p in posts if p.get("state") in ("goes_unless_stopped", "cleared")]
    h = ['<h2>Tomorrow\'s posts</h2><div class="card veto">']
    head = (f'<b>These {len(going)} post{"s" if len(going) != 1 else ""} go out tomorrow at 07:30 unless you stop them</b>'
            if going else '<b>Nothing is set to go out tomorrow</b>')
    h.append(f'<div class="vhead">{head}'
             + (f' <span class="chip warn" data-tip="After this, silence counts as yes for these posts" tabindex="0">⏰ stop by {e(local(dl))}</span>' if dl and going else "")
             + (' <span class="chip bad">⏸ PAUSED: nothing posts</span>' if d.get("paused") else "") + '</div>')
    if upd and (s["now"] - upd).total_seconds() > 26 * 3600:
        h.append(f'<div class="warnline card"><span class="st c-BAD">⚠ this list is {ago_html(upd)} old</span> '
                 f'<span class="meta">The reviewer has not run since {e(local(upd))}, so tomorrow\'s list may be out of date.</span></div>')
    if posts:
        h.append('<div class="vgrid">' + "".join(veto_tile(s, p, VETO_NEED_ID, "stop") for p in posts[:12]) + '</div>'
                 + (f'<div class="meta"><a href="/marketing">+{len(posts) - 12} more →</a></div>' if len(posts) > 12 else ""))
    if esc:
        h.append(f'<h3 class="plat">👍 Needs your OK first · {len(esc)} <span class="meta" data-tip="First post on a platform, a new format, a borderline score, wellness words, brand names, or no score yet" tabindex="0">why ⓘ</span></h3>'
                 '<div class="vgrid">' + "".join(veto_tile(s, x, ESCALATE_NEED_ID, "approve") for x in esc[:8]) + '</div>'
                 + (f'<div class="meta"><a href="/marketing">+{len(esc) - 8} more in the gallery →</a></div>' if len(esc) > 8 else ""))
    for x in late:
        h.append(f'<div class="warnline card"><span class="st c-BAD">⚠ stopped too late</span> <span class="meta">'
                 f'{e(str(x.get("post_id") or "?"))} was already in Buffer: delete it there.</span></div>')
    rate, dec = ag.get("agreement_rate"), ag.get("decided") or 0
    cold = ag.get("cold_start", rate is None) or rate is None
    h.append('<div class="vagree" data-tip="How often the reviewer\'s picks match what you decide. Below 10 decided posts it is a cold start: too few to trust." tabindex="0">'
             + (f'🤝 reviewer agrees with you: <b>cold start</b> <span class="meta">{dec} of 10 decided so far</span>' if cold else
                f'🤝 reviewer agrees with you: <b>{float(rate) * 100:.0f}%</b> <span class="meta">of {dec} decided</span>')
             + (' <span class="chip bad">breaker on: everything needs your OK</span>' if ag.get("breaker") else "") + '</div>')
    h.append('</div>')
    return "".join(h)


# ---------------------------------------------------------------- plain-language agent pages + week plan (AK-68)

MARKETING_AGENTS = {"g6_content_writer", "g6_content_reviewer", "g6_coordinator", "g6_publishers",
                    "g6_creative_director", "g6_performance_reader"}
_doc_cache: dict = {}


def code_fact(rel: str, pattern: str, root: Path | None = None) -> str | None:
    """A value read from the code itself (so the page never repeats a typed-in number)."""
    for base in [root, HERE] if root else [HERE]:
        try:
            m = re.search(pattern, (base / rel).read_text(encoding="utf-8", errors="replace"), re.M)
            if m:
                return m.group(1)
        except OSError:
            continue
    return None


def agent_doc(aid: str, root: Path) -> str | None:
    """The first paragraph of the agent's own script docstring: what it does, in its author's words."""
    import ast
    for base in (root, HERE):
        for p in (base / "tools" / "agents" / f"{aid}.py", base / "tools" / f"{aid}.py"):
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            key = (str(p), mt)
            if key not in _doc_cache:
                try:
                    doc = ast.get_docstring(ast.parse(p.read_text(encoding="utf-8", errors="replace"))) or ""
                except (SyntaxError, ValueError, OSError):
                    doc = ""
                para = doc.strip().split("\n\n")[0].replace("\n", " ").strip()
                _doc_cache[key] = para[:420]
            return _doc_cache[key] or None
    return None


def wiring_of(s: dict, aid: str) -> dict:
    """What runs this agent, from the Truth Auditor's report: {'how': str|None, 'finding': str|None, 'checked': iso}."""
    rep, err = _load_json(s["root"] / "data" / "truth" / "report.json")
    if err or not isinstance(rep, dict):
        return {"how": None, "finding": None, "checked": None}
    how = None
    w = rep.get("wiring") if isinstance(rep.get("wiring"), dict) else None
    if w and isinstance(w.get(aid), str):
        how = w[aid]
    finding = next((str(f.get("real") or "") for f in as_list(rep.get("findings"))
                    if isinstance(f, dict) and f.get("check") == "wiring" and f.get("subject") == aid), None)
    return {"how": how, "finding": finding, "checked": rep.get("generated_at")}


def week_plan(s: dict) -> list[dict]:
    """Per book with posts: the drafted weeks (7-day blocks from the first post date), posts per day and
    platform, approved / posted / stopped counts, the next week's brief date, and the route per platform."""
    import datetime as _d
    root = s["root"]
    stat = post_status(root)
    rev = post_reviews(s)
    appr, _ = _load_json(root / "data" / "g6" / "approvals.json")
    appr = appr if isinstance(appr, dict) else {}
    lead = code_fact("tools/agents/g6_golive.py", r"^NEXT_BRIEF_LEAD_DAYS\s*=\s*(\d+)", root)
    lead_days = int(lead) if lead else None
    today = s["now"].astimezone().date()
    out = []
    for b in s["books"]:
        mk = read_marketing(s, b)
        if not mk or not mk["posts"]:
            continue
        dated = []
        for p in mk["posts"]:
            try:
                dated.append((_d.date.fromisoformat(p["date"][:10]), p))
            except ValueError:
                continue
        if not dated:
            continue
        first = min(d for d, _ in dated)
        last = max(d for d, _ in dated)
        weeks: dict[int, dict] = {}
        for d, p in dated:
            wk = (d - first).days // 7
            w = weeks.setdefault(wk, {"start": first + _d.timedelta(days=7 * wk), "days": {}, "posts": []})
            w["posts"].append(p)
            w["days"].setdefault(d, {}).setdefault(p["platform"], 0)
            w["days"][d][p["platform"]] += 1
        for w in weeks.values():
            ps = w["posts"]
            w["end"] = w["start"] + _d.timedelta(days=6)
            w["approved"] = sum(1 for p in ps if (rev.get(p["id"]) or {}).get("ok") or f'{b["key"]}|{p["id"]}' in appr)
            w["stopped"] = sum(1 for p in ps if (rev.get(p["id"]) or {}).get("stop") or stat.get(p["id"]) == "failed")
            w["posted"] = sum(1 for p in ps if stat.get(p["id"]) == "posted") if post_view(s)["synced"] else None
            w["queued"] = sum(1 for p in ps if stat.get(p["id"]) == "queued")
            w["per_day"] = (min(sum(v.values()) for v in w["days"].values()), max(sum(v.values()) for v in w["days"].values()))
            w["platforms"] = {}
            for p in ps:
                w["platforms"][p["platform"]] = w["platforms"].get(p["platform"], 0) + 1
        nxt = last + _d.timedelta(days=1)
        brief_file = mk["dir"] / "posts" / f"brief-{nxt.isoformat()}.json"
        out.append({"book": b, "mk": mk, "weeks": [weeks[k] for k in sorted(weeks)], "today": today,
                    "next_start": nxt, "brief_due": (nxt - _d.timedelta(days=lead_days)) if lead_days is not None else None,
                    "brief_written": brief_file.exists(), "lead_days": lead_days})
    return out


def route_label(s: dict, plat: str) -> tuple[str, str]:
    """(icon+label, tooltip) for how a platform's posts go out, from the Publishers' state and .env key names."""
    pub = AgentMap(s["agents"])["Platform Publishers"].get("state") or {}
    r = (pub.get("routes") or {}).get(plat) if isinstance(pub.get("routes"), dict) else None
    if not isinstance(r, dict):
        return "? route unknown", "The Platform Publishers' status file doesn't list this platform."
    route = str(r.get("route") or "?")
    ready = r.get("ready")
    if plat == "tiktok" and route == "buffer":
        lab = ("📱 phone reminder", "Buffer sends a reminder to your phone and you tap to post (about once a day). "
               "This switches to direct posting once TikTok approves our app (AK-64).")
    elif plat == "tiktok":
        lab = ("⚡ direct (TikTok app)", "Posted by TikTok's own Business API: no phone tap.")
    elif route == "buffer":
        lab = ("⚡ Buffer, automatic", "Buffer posts it at the scheduled time.")
    elif route == "youtube":
        lab = ("⚡ YouTube, automatic", "Uploaded through the YouTube Data API.")
    elif route == "rss":
        lab = ("⚡ RSS feed", "Pinterest picks it up from our site feed.")
    else:
        lab = (route, "")
    if not ready:
        return "⏸ " + lab[0].split(" ", 1)[-1] + " (not ready)", f'{lab[1]} Not ready: {r.get("why") or "no reason given"}.'
    return lab


def week_strip(s: dict, w: dict) -> str:
    """Seven day columns, one coloured square per post, by platform."""
    import datetime as _d
    icons = {k: i for k, _, i in PLATFORMS}
    cols = []
    today = s["now"].astimezone().date()
    for i in range(7):
        d = w["start"] + _d.timedelta(days=i)
        plats = w["days"].get(d, {})
        n = sum(plats.values())
        day_posts = sorted((p for p in w["posts"] if p["date"][:10] == d.isoformat()),
                           key=lambda p: (post_time(s, p["id"]) or s["now"].replace(year=9999), p["id"]))
        stat = post_view(s)["posts"]
        sq = ""
        for p in day_posts:
            k, when = p["platform"], post_time(s, p["id"])
            stt = (stat.get(p["id"]) or {}).get("state", "draft")
            tap = k == "tiktok" and route_label(s, k)[0].startswith("📱")
            tip = (f'{hhmm(when) or "time not set yet"} {PLAT_NOUN.get(k, k)}{" (your tap)" if tap else ""} · '
                   f'{STATUS_CHIP.get(stt, STATUS_CHIP["draft"])[0]}')
            sq += (f'<span class="pt" data-tip="{e(tip)}" tabindex="0"><i class="pq p-{e(k)}">{icons.get(k, "•")}</i>'
                   f'<small>{hhmm(when) or "–"}</small></span>')
        cols.append(f'<div class="wday{" today" if d == today else ""}{" past" if d < today else ""}"><div class="wd">{d.strftime("%a")}<br><b>{d.day}</b></div>'
                    f'<div class="wposts">{sq}</div><div class="wn">{n or "·"}</div></div>')
    return '<div class="wstrip">' + "".join(cols) + '</div>'


def week_summary(s: dict, compact: bool = False) -> str:
    """This week / next week, for the Marketing page and the marketing agents' pages."""
    plans = week_plan(s)
    if not plans:
        return empty_state("No drafted posts yet (no posts.json for any book)", "Content Writer", "g6_content_writer", s)
    h = []
    for pl in plans:
        b, today = pl["book"], pl["today"]
        cur = next((w for w in pl["weeks"] if w["start"] <= today <= w["end"]), None) or \
            next((w for w in pl["weeks"] if w["start"] > today), None) or pl["weeks"][-1]
        n = len(cur["posts"])
        lo, hi = cur["per_day"]
        when = ("this week" if cur["start"] <= today <= cur["end"] else "next" if cur["start"] > today else "last drafted week")
        h.append(f'<div class="card wplan"><div class="vhead"><b>📣 {e(b["title"])}: {n} posts {when}</b> '
                 f'<span class="meta">{e(cur["start"].strftime("%a %d %b"))} – {e(cur["end"].strftime("%a %d %b"))} · '
                 f'{lo if lo == hi else f"{lo}–{hi}"} a day</span></div>')
        h.append('<div class="chips">' + "".join(
            f'<span class="chip" data-tip="{e(route_label(s, k)[1])}" tabindex="0">{i} {e(lbl_)} <b>{cur["platforms"].get(k, 0)}</b> · {e(route_label(s, k)[0])}</span>'
            for k, lbl_, i in PLATFORMS if cur["platforms"].get(k)) + '</div>')
        h.append(week_strip(s, cur))
        posted = cur["posted"] or 0
        segs = [(posted, "var(--live)", "posted"), (cur["queued"], "var(--wait)", "queued in Buffer"),
                (max(0, cur["approved"] - posted - cur["queued"] - cur["stopped"]), "var(--seq)", "approved, waiting for its day"),
                (cur["stopped"], "var(--bad)", "stopped / failed")]
        rest = max(0, n - sum(x for x, _, _ in segs))
        h.append('<div class="sbar">' + "".join(f'<i style="width:{v / n * 100:.1f}%;background:{c}" data-tip="{v} {e(t)}"></i>' for v, c, t in segs if v)
                 + (f'<i style="width:{rest / n * 100:.1f}%;background:var(--soft)" data-tip="{rest} not approved yet"></i>' if rest else "") + '</div>'
                 '<div class="legend">' + "".join(
                     f'<span><i class="sw" style="background:{c}"></i>{v} {e(t)}</span>' if not (t == "posted" and cur["posted"] is None) else
                     f'<span data-tip="Nothing has reported back from Buffer yet, so we can\'t tell what went out" tabindex="0">'
                     f'<i class="sw" style="background:{c}"></i>posted: not checked yet</span>' for v, c, t in segs)
                 + f'<span><i class="sw" style="background:var(--soft)"></i>{rest} not approved yet</span></div>')
        # does it keep coming? the weekly cycle with real dates
        nxt, due = pl["next_start"], pl["brief_due"]
        if due is None:
            cyc = '<span class="meta">Next week\'s timing can\'t be read from the code (g6_golive.py).</span>'
        else:
            st_ = ("✓ written" if pl["brief_written"] else "⚠ late" if today > due else "due today" if today == due else f"due {due.strftime('%a %d %b')}")
            cyc = (f'🔁 <b>It keeps coming, every week.</b> Next week starts <b>{e(nxt.strftime("%a %d %b"))}</b>: '
                   f'its brief is {e(st_)} ({pl["lead_days"]} days before this week ends) → Content Writer drafts → '
                   f'Content Reviewer checks → you can stop any post until the evening before → it goes out.')
        h.append(f'<div class="cycle">{cyc}</div>')
        if len(pl["weeks"]) > 1 and not compact:
            h.append('<details><summary>Other drafted weeks</summary>' + "".join(
                f'<div class="meta">{e(w["start"].strftime("%d %b"))}–{e(w["end"].strftime("%d %b"))}: {len(w["posts"])} posts</div>{week_strip(s, w)}'
                for w in pl["weeks"] if w is not cur) + '</details>')
        h.append(f'<div class="meta"><a href="/marketing#mk-{e(b["key"])}">See every post →</a></div></div>')
    return "".join(h)


def agent_explainer(s: dict, a: dict) -> str:
    """What I do / What triggers me / What I made / What's next, from live data only."""
    d = a.get("state") or {}
    doc = agent_doc(a["id"], s["root"])
    w = wiring_of(s, a["id"])
    lr = a.get("last_at")
    own = d.get("trigger") if isinstance(d.get("trigger"), str) else None
    trig = (f'⏰ {e(own)}' if own else f'⏰ {e(w["how"])}' if w["how"] else
            f'<span class="c-BAD">⚠ {e(w["finding"])}</span>' if w["finding"] else
            ('<span class="meta">Not traced yet: the Truth Auditor\'s report doesn\'t list what runs each agent.</span>'))
    trig += f'<div class="meta">last ran {ago_html(lr)}' + (f' · {e(str(d.get("last_result") or ""))}' if d.get("last_result") else "") + '</div>'
    outs = [x for x in as_list(d.get("outputs")) if isinstance(x, dict) and x.get("path")]
    made = "".join(f'<li>{e(str(x.get("label") or ""))} {path_link(s["root"], str(x["path"]))}</li>' for x in outs[:6])
    ms = flat_metrics(d.get("metrics"))[:4]
    made_nums = " · ".join(f'<b>{fmt_num(v)}</b> {e(k)}' for k, v in ms)
    nxt = []
    for n in a.get("needs_open") or []:
        nxt.append(f'<li>✋ waiting on you: <a href="/needs#n-{e(n["id"])}">{e(n["what"])}</a></li>')
    for n in a.get("needs_later") or []:
        nxt.append(f'<li>later: {e(n["what"])} <span class="meta">({e(n["when"])})</span></li>')
    if a.get("note"):
        nxt.append(f'<li>⚠ {e(a["note"])}</li>')
    if not nxt:
        nxt.append(f'<li>{e(a["reason"] or "nothing pending")}</li>')
    h = ['<div class="xgrid">',
         f'<div class="card xbox"><div class="xh">🧩 What I do</div><div>{e(doc) if doc else e(a["reason"]) or "<span class=meta>no description in its code</span>"}</div></div>',
         f'<div class="card xbox"><div class="xh">⏰ What triggers me</div><div>{trig}</div></div>',
         f'<div class="card xbox"><div class="xh">📦 What I made</div><div>{made_nums or ""}</div><ul class="flist">{made or "<li class=meta>nothing listed</li>"}</ul></div>',
         f'<div class="card xbox"><div class="xh">➡ What\'s next</div><ul class="flist">{"".join(nxt)}</ul></div>',
         '</div>']
    if a["id"] in MARKETING_AGENTS:
        h.append('<h2>This week\'s posts</h2>' + week_summary(s, compact=True))
    return "".join(h)


def spend_block(s: dict) -> str:
    """Cost page: paid services and renewals from the Spend Tracker (AK-65)."""
    d = s["af"]["state"].get("g0_spend_tracker")
    h = ['<h2>Subscriptions and renewals</h2>']
    if not d:
        err = s["af"]["state_err"].get("g0_spend_tracker")
        return "".join(h) + (f'<div class="card warnline"><span class="st c-BAD">⚠ spend file unreadable</span> <span class="meta">{e(err)}</span></div>' if err
                             else empty_state("No spend ledger yet", "Spend Tracker", "g0_spend_tracker", s))
    m = d.get("metrics") if isinstance(d.get("metrics"), dict) else {}
    h.append('<div class="row">'
             f'<div class="card"><div class="meta">A year, recurring</div><div class="hero">CA${num(m.get("yearly_cad")):,.2f}</div>'
             f'<div class="meta">≈CA${num(m.get("monthly_cad")):,.2f} a month · {num(m.get("paid_items")):.0f} paid of {num(m.get("tracked_items")):.0f} tracked</div></div>'
             f'<div class="card"><div class="meta">One-off this year</div><div class="hero">CA${num(m.get("one_time_cad_this_year")):,.2f}</div></div>'
             f'<div class="card"><div class="meta">Renewal reminders open</div><div class="hero {"c-BAD" if num(m.get("open_reminders")) else ""}">{num(m.get("open_reminders")):.0f}</div>'
             f'<div class="meta"><a href="/needs">Needs you →</a></div></div></div>')
    ren = [x for x in as_list(d.get("next_renewals")) if isinstance(x, dict)]
    if ren:
        rows = []
        for x in ren[:8]:
            dl = num(x.get("days_left"), -1)
            frac = max(0.0, min(1.0, 1 - dl / 365)) if dl >= 0 else 0
            col = "var(--bad)" if 0 <= dl <= 7 else "var(--partly)" if 0 <= dl <= 30 else "var(--live)"
            rows.append(f'<tr><td>{e(str(x.get("name") or "?"))}</td><td class="num">CA${num(x.get("amount_cad")):,.2f}</td>'
                        f'<td>{e(str(x.get("next_renewal") or "?"))}</td><td style="width:35%"><div class="wkbar" data-tip="{dl:.0f} days left" tabindex="0">'
                        f'<span style="width:{frac * 100:.0f}%;background:{col}"></span></div></td>'
                        f'<td class="meta">{e(str(x.get("auto_renew") or ""))}</td></tr>')
        h.append('<div class="card tw" style="margin-top:12px"><table><tr><th>Renews</th><th class="num">Amount</th><th>Next renewal</th>'
                 '<th>Closer →</th><th>Auto-renew</th></tr>' + "".join(rows) + '</table></div>')
    un = [str(x) for x in as_list(d.get("unverified")) if x]
    if un:
        h.append(f'<div class="card meta" style="margin-top:12px" data-tip="Listed as free, but nobody has confirmed the plan yet" tabindex="0">'
                 f'❔ Free but not yet confirmed: {e(", ".join(un))}</div>')
    if d.get("totals_note"):
        h.append(f'<div class="meta">{e(str(d["totals_note"]))} · {lbl(str(d.get("honesty") or "LIVE").upper(), "How far to trust these numbers")}</div>')
    return "".join(h)


# ---------------------------------------------------------------- owner answers on existing pages (AK-69)

def book_live(s: dict, b: dict) -> dict | None:
    """out/<book>/live.json (written by the email agent from KDP's 'your book is live' email)."""
    d, err = _load_json(b["home"] / "live.json")
    if err or not isinstance(d, dict) or not d.get("asin"):
        return None
    url = str(d.get("url") or "")
    if not url.startswith("https://www.amazon."):
        url = f'https://www.amazon.com/dp/{d["asin"]}'
    return {"asin": str(d["asin"]), "url": url, "since": parse_ts(d.get("since")), "source": str(d.get("source") or "")}


BOOK_EST_NOTE = ("Estimates, not promises. The Book Factory works them out on every run from its own pace "
                 "(page art at night on the free image allowance, the run at 19:15) and the slot ledger "
                 "(2 paperbacks a KDP week, the week resets Saturday 19:00 Toronto). KDP review takes up to 72 h.")


def _ts_local(x) -> str:
    t_ = parse_ts(str(x)) if x else None
    return t_.astimezone().strftime("%a %d %b") if t_ else "unknown"


def book_targets(s: dict, fs: dict | None) -> dict | None:
    """The factory's estimate for this book, or None. Adds "_stale" when the factory itself is out of date."""
    tg = (fs or {}).get("targets")
    if not isinstance(tg, dict):
        return None
    a = AgentMap(s["agents"]).by_id.get("g0_book_factory") or {}
    tg = dict(tg, _stale=(a.get("fresh") or {}).get("state") in ("late", "stopped", "failed", "never"))
    tg["steps"] = [x for x in as_list(tg.get("steps")) if isinstance(x, dict)]
    return tg


def book_eta_chips(s: dict, fs: dict | None) -> str:
    """Books card: snapshot + three dates, each 'about'."""
    tg = book_targets(s, fs)
    if not tg:
        return ""
    if tg.get("stopped"):
        return f'<div class="snap c-BAD">⚠ {e(str(tg["stopped"]))[:140]}</div><div class="meta">No dates until this is fixed.</div>'
    chips = []
    if tg.get("ready"):
        chips.append(f'<span class="chip" data-tip="{e(BOOK_EST_NOTE)}" tabindex="0">📦 ready for you ~{e(_ts_local(tg["ready"]))}</span>')
    if tg.get("publish_by"):
        chips.append(f'<span class="chip">📅 publish by {e(_ts_local(tg["publish_by"]))}</span>')
    if tg.get("live_by"):
        chips.append(f'<span class="chip">🟢 live ~{e(_ts_local(tg["live_by"]))}</span>')
    if tg["_stale"]:
        chips.append('<span class="chip warn" data-tip="The Book Factory has not run on time, so these dates are old." tabindex="0">⚠ out of date</span>')
    return (f'<div class="snap">{e(str(tg.get("snapshot") or ""))}</div>'
            + (f'<div class="eta small chips">{"".join(chips)}</div>' if chips else ""))


def book_when(s: dict, fs: dict | None) -> str:
    """Book page: when each step left is expected, as a timeline, and the three dates that matter to the owner."""
    tg = book_targets(s, fs)
    if not tg:
        return ""
    made = parse_ts(str(tg.get("computed_at") or ""))
    head = (f'<h2>When <span class="meta">estimates, worked out {ago_html(made)}</span></h2>'
            + (f'<div class="card warnline">⚠ The Book Factory has not run on time, so these dates are from {e(local(made))}.</div>' if tg["_stale"] else ""))
    if tg.get("stopped"):
        return head + f'<div class="card warnline">⚠ {e(str(tg["stopped"]))}. No dates until this is fixed.</div>'
    planned = parse_ts(str(tg["planned"]) + "T23:59:59") if tg.get("planned") else None
    ready = parse_ts(str(tg.get("ready") or ""))
    tiles = [("📦 Ready for you to publish", f'~{_ts_local(tg.get("ready"))}', "the handoff package, when the factory finishes"),
             ("📅 Publish by", _ts_local(tg.get("publish_by")), "end of the first KDP week with a free paperback slot"),
             ("🟢 Live on Amazon", f'~{_ts_local(tg.get("live_by"))}', "up to 72 h after you publish, if you publish the day it is ready")]
    h = [head, f'<div class="snap">{e(str(tg.get("snapshot") or ""))}</div><div class="eta">']
    h += [f'<div class="card" data-tip="{e(tip)}" tabindex="0"><span class="meta">{e(lab)}</span><b>{e(val)}</b></div>' for lab, val, tip in tiles]
    h.append('</div>')
    if planned and ready and ready > planned:
        h.append(f'<div class="meta">⚠ The plan was to publish by {e(planned.strftime("%a %d %b"))}; it now looks like about {e(_ts_local(tg.get("ready")))}.</div>')
    cells = "".join(f'<div class="st8{" you" if x.get("you") else ""} {e(str(x.get("status") or ""))}" '
                    f'data-tip="{e(str(x.get("label")))}: about {e(_ts_local(x.get("eta")))}' + (f' · waits until {e(str(x["you"]))}' if x.get("you") else "")
                    + f'" tabindex="0"><i></i><span>{e(str(x.get("label")))}</span><span class="d">~{e(_ts_local(x.get("eta")))}</span>'
                    + ('<span class="d c-YOUW">✋ you</span>' if x.get("you") else "") + '</div>' for x in tg["steps"])
    if cells:
        h.append(f'<div class="card"><div class="tl">{cells}</div>'
                 f'<div class="meta">{e(BOOK_EST_NOTE)} Assumes: {e("; ".join(str(a) for a in as_list(tg.get("assumes"))))}.</div></div>')
    return "".join(h)


def book_factory_stage(s: dict, b: dict) -> dict | None:
    st = s["af"]["state"].get("g0_book_factory") or {}
    keys = {b["key"]} | set(b.get("concept_ids") or [])
    return next((x for x in as_list(st.get("books")) if isinstance(x, dict) and str(x.get("book_id")) in keys), None)


def books_per_week(s: dict) -> list[tuple[str, int]]:
    """KDP weeks (Sunday start, UTC) and how many titles were published or submitted in each, last 8 weeks."""
    import datetime as _d
    now = s["now"]
    start = (now - _d.timedelta(days=(now.weekday() + 1) % 7)).replace(hour=0, minute=0, second=0, microsecond=0)
    weeks = [(start - _d.timedelta(days=7 * i)) for i in range(7, -1, -1)]
    out = []
    for w in weeks:
        n = sum(1 for en in s.get("slot_entries", []) if en.get("kind") in ("publish", "submit")
                and en.get("_at") and w <= en["_at"] < w + _d.timedelta(days=7))
        out.append((w.strftime("%d %b"), n))
    return out


def books_owner_strip(s: dict) -> str:
    """Books page: what's live (with the Amazon link), what's in the factory, and books per week."""
    h = []
    lives = [(b, book_live(s, b)) for b in s["books"]]
    live = [(b, lv) for b, lv in lives if lv]
    fac = s["af"]["state"].get("g0_book_factory") or {}
    in_fac = [x for x in as_list(fac.get("books")) if isinstance(x, dict)]
    wk = books_per_week(s)
    cap = SLOTS_PER_WEEK
    h.append('<div class="row">')
    h.append(f'<div class="card"><div class="meta">Live on Amazon</div><div class="hero c-LIVE">{len(live)}</div>'
             + "".join(f'<div>🟢 <a href="{e(lv["url"])}" target="_blank" rel="noopener">{e(b["title"])}</a> '
                       f'<span class="meta">ASIN {e(lv["asin"])} · since {e(local(lv["since"]))}</span></div>' for b, lv in live)
             + ('' if live else '<div class="meta">none yet</div>') + '</div>')
    h.append(f'<div class="card"><div class="meta">Being made <a class="meta" href="/agent/g0_book_factory">(Book Factory)</a></div>'
             f'<div class="hero">{len(in_fac)}</div>'
             + "".join(f'<div>🏭 <b>{e(str(x.get("book_id")))}</b>: {e(str(x.get("stage_label") or x.get("stage") or "?"))} '
                       f'<span class="meta">({e(str(x.get("status") or ""))}) {e(str(x.get("reason") or ""))[:110]}</span>'
                       + (f'<div class="meta">📦 ready ~{e(_ts_local(x["targets"]["ready"]))} · 📅 publish by {e(_ts_local(x["targets"].get("publish_by")))}</div>'
                          if isinstance(x.get("targets"), dict) and x["targets"].get("ready") else "") + '</div>' for x in in_fac)
             + ('' if in_fac else '<div class="meta">no book in the factory</div>') + '</div>')
    mx = max([cap] + [n for _, n in wk]) or 1
    bars = "".join(f'<div class="bw" data-tip="week of {e(d)}: {n} published" tabindex="0"><i style="height:{n / mx * 100:.0f}%"></i><span>{e(d[:2])}</span></div>' for d, n in wk)
    h.append(f'<div class="card"><div class="meta">Books a week <span data-tip="KDP allows {cap} new paperbacks a week; the line is that cap" tabindex="0">ⓘ</span></div>'
             f'<div class="hero">{wk[-1][1]}<small> this week · cap {cap}</small></div>'
             f'<div class="bweeks" style="--cap:{cap / mx * 100:.0f}%">{bars}</div></div>')
    h.append('</div>')
    return "".join(h)


def today_posts(s: dict) -> str:
    """Today: what goes out today, with thumbnails, and whether it needs her tap."""
    today = s["now"].astimezone().date().isoformat()
    stat = post_status(s["root"])
    items = []
    for b in s["books"]:
        mk = read_marketing(s, b)
        if not mk:
            continue
        for p in mk["posts"]:
            if p["date"][:10] == today:
                items.append((b, p))
    if not items:
        return ""
    tiles = []
    for b, p in items:
        rl = route_label(s, p["platform"])
        st_ = stat.get(p["id"], "draft")
        chip = STATUS_CHIP.get(st_, STATUS_CHIP["draft"])
        when = post_time(s, p["id"])
        tap = rl[0].startswith("📱")
        media = veto_media(s, {"book": b["key"], "asset_path": p["asset"]})
        tiles.append(f'<div class="vtile">{media}<div class="vbody"><div class="chips">'
                     f'<span class="chip">{ {k: i for k, _, i in PLATFORMS}.get(p["platform"], "•") } {e(hhmm(when) + " " if when else "")}{e(p["platform"])}</span>'
                     f'<span class="chip {chip[1]}">{chip[0]}</span>'
                     f'<span class="chip {"both" if tap else ""}" data-tip="{e(rl[1])}" tabindex="0">{e(rl[0])}</span></div>'
                     f'<div class="vhook">{e(p["hook"] or p["text"][:80])}</div></div></div>')
    return (f'<h2>Posting today · {len(items)}</h2><div class="card"><div class="vgrid">{"".join(tiles)}</div>'
            f'<div class="meta" style="margin-top:6px"><a href="/marketing">This week →</a></div></div>')


SUP_MAX_AGE_H = 1          # the Supervisor runs every 10 minutes; older than this, its list is not trusted
INC_CHIP = {"open": ("○ no guard yet", "bad", "It was fixed by hand, but no automatic check would catch it if it came back."),
            "partly closed": ("◐ partly guarded", "warn", "An automatic check now catches the main case; part is still to do."),
            "closed": ("🛡 guarded", "ok", "An automatic check now catches this, and was proven by replaying the original failure.")}


def read_supervisor(s: dict) -> dict:
    """The Supervisor's findings and incident register. {"ok", "why", "at", "fail", "unknown", "incidents"}. Never raises."""
    out = {"ok": False, "why": None, "at": None, "fail": [], "unknown": [], "incidents": []}
    d, err = _load_json(s["root"] / "data" / "supervisor" / "findings.json")
    if not isinstance(d, dict):
        out["why"] = ("the Supervisor has not written its list yet" if err and "opened" in err else f"its list {err or 'is not readable'}")
        return out
    out["at"] = parse_ts(d.get("at"))
    age = (s["now"] - out["at"]).total_seconds() / 3600 if out["at"] else None
    if age is None or age > SUP_MAX_AGE_H:
        out["why"] = f"the Supervisor last checked at {local(out['at'])}; it should check every 10 minutes"
    else:
        out["ok"] = True
    out["fail"] = [f for f in as_list(d.get("fail")) if isinstance(f, dict) and f.get("what")]
    out["unknown"] = [f for f in as_list(d.get("unknown")) if isinstance(f, dict) and f.get("what")]
    out["incidents"] = [i for i in as_list(d.get("incidents")) if isinstance(i, dict) and i.get("title")]
    extra = {}
    try:
        for row in read_jsonl(s["root"] / "data" / "supervisor" / "incidents.jsonl")[0]:
            if isinstance(row, dict) and row.get("id"):
                extra[str(row["id"])] = row
    except Exception:
        pass
    for i in out["incidents"]:
        r = extra.get(str(i.get("id")), {})
        for k in ("date", "ticket", "fixed", "symptom"):
            i.setdefault(k, r.get(k))
    return out


def problem_lines(s: dict, sup: dict) -> list[str]:
    """What the Supervisor says is wrong right now, one line each, with what is being done about it."""
    out = []
    for f in sup["fail"]:
        act = f.get("action") if isinstance(f.get("action"), dict) else {}
        doing = {"open_ticket": "🎫 ticket opened", "rerun": "↻ re-run automatically", "ask": "✋ asked you",
                 "card": "✋ asked you"}.get(str(act.get("type")), "👁 being watched")
        urgent = f.get("urgent") or f.get("severity") in ("high", "critical")
        out.append(f'{"✖" if urgent else "⚠"} {e(str(f["what"]))[:200]} '
                   f'<span class="chip blk" data-tip="{e(str(act.get("text") or "The Supervisor is watching it."))[:300]}" tabindex="0">{doing}</span>')
    for f in sup["unknown"]:
        out.append(f'? Could not check: {e(str(f["what"]))[:180]}')
    return out


def incidents_block(s: dict, sup: dict | None = None, full: bool = False) -> str:
    """Known problems: each one found so far, and whether an automatic check now guards against it."""
    sup = sup or read_supervisor(s)
    inc = sup["incidents"]
    if not inc:
        return ""
    order = {"open": 0, "partly closed": 1, "closed": 2}
    inc = sorted(inc, key=lambda i: (order.get(str(i.get("status")), 0), str(i.get("id"))))
    n = {k: sum(1 for i in inc if i.get("status") == k) for k in order}
    seg = "".join(f'<i style="width:{n[k] / len(inc) * 100:.1f}%;background:var(--{c})" data-tip="{n[k]} {e(INC_CHIP[k][0][2:])}"></i>'
                  for k, c in (("closed", "live"), ("partly closed", "partly"), ("open", "bad")) if n[k])
    row = lambda i: (
        f'<div class="wli" data-tip="{e(str(i.get("symptom") or ""))[:220]} — {e(str(i.get("why") or ""))[:220]}" tabindex="0">'
        f'<span class="chip {INC_CHIP.get(str(i.get("status")), INC_CHIP["open"])[1]}">{INC_CHIP.get(str(i.get("status")), INC_CHIP["open"])[0]}</span>'
        f'<span class="w">{e(str(i["title"]))}'
        + (f' <span class="chip ok" data-tip="{e(str(i["fixed"]))[:300]}" tabindex="0">✓ fixed</span>' if i.get("fixed") else "")
        + f'</span><span class="meta">{tlink(i.get("ticket"), s) if TICKET_RE.match(str(i.get("ticket") or "")) else ""} {e(str(i.get("date") or ""))}</span></div>')
    openish = [i for i in inc if i.get("status") != "closed"]
    closed = [i for i in inc if i.get("status") == "closed"]
    body = "".join(row(i) for i in openish) or '<div class="meta">Every known problem now has an automatic check.</div>'
    rest = (f'<details{" open" if full else ""}><summary class="meta">{len(closed)} guarded</summary>{"".join(row(i) for i in closed)}</details>' if closed else "")
    stale = "" if sup["ok"] else f'<div class="meta">{lbl("DELAYED")} {e(sup["why"] or "")}</div>'
    return (f'<h2>Known problems · {n["closed"]} of {len(inc)} guarded</h2><div class="card">'
            f'<div class="sbar">{seg}</div><div class="legend"><span>Each problem found so far. Hover for what happened.</span></div>'
            f'{stale}{body}{rest}</div>')


def health_row(s: dict) -> str:
    """Today: anything broken. One green line when everything is fine."""
    problems = []
    sup = read_supervisor(s)
    if sup["why"] and (s["root"] / "data" / "supervisor").is_dir():
        problems.append(f'⚠ <a href="/agent/g0_supervisor">Problem check</a> is out of date: {e(sup["why"])}. The list below may be missing something.')
    problems += problem_lines(s, sup)
    for a in s["agents"]:
        if a["status"] == "CHECK FAILED":
            problems.append(f'✖ <a href="/agent/{e(a["id"])}">{e(a["name"])}</a>: {e(a["reason"])[:140]}')
    for a in s["agents"]:
        f = a.get("fresh") or {}
        if f.get("state") in ("stopped", "never") and a.get("source") == "state":
            problems.append(f'✖ <a href="/agent/{e(a["id"])}">{e(a["name"])}</a> {e(f["label"])}: {e(f.get("tip") or "")[:140]}')
        elif f.get("state") == "late":
            problems.append(f'◐ <a href="/agent/{e(a["id"])}">{e(a["name"])}</a> is late: {e(f.get("tip") or "")[:140]}')
    rep, err = _load_json(s["root"] / "data" / "truth" / "report.json")
    if isinstance(rep, dict):
        for c in as_list(rep.get("checks")):
            if isinstance(c, dict) and c.get("status") == "fail" and c.get("name") in ("tasks", "freshness", "contract"):
                problems.append(f'⚠ Truth Auditor: <b>{e(str(c.get("name")))}</b> check failed: {e(str(c.get("note") or ""))[:140]}')
        for f in as_list(rep.get("findings")):
            if isinstance(f, dict) and f.get("severity") == "critical":
                problems.append(f'⚠ {e(str(f.get("claim") or f.get("subject") or ""))[:120]}: {e(str(f.get("real") or ""))[:120]}')
    login = ai_login_problem(s["root"])
    if login:
        problems.append(f'⚠ <b>Claude Code sign-in</b> looks missing or expired, so AI jobs can\'t run: {e(login)}. '
                        'Open a terminal and run <code>claude</code> once to sign in again (the Claude app itself is not needed).')
    beats = []
    for aid, label, max_h in (("g0_drive_backup", "🛡 backup", 30), ("g8_email_agent", "✉ email", 2)):
        a = AgentMap(s["agents"]).by_id.get(aid)
        if not a:
            continue
        lr = a.get("last_at")
        bad = (not lr) or (s["now"] - lr).total_seconds() > max_h * 3600 or a["status"] == "CHECK FAILED"
        beats.append(f'<a class="chip {"bad" if bad else "ok"}" href="/agent/{aid}" data-tip="{e(a["reason"])}">{label} {ago_html(lr)}</a>')
        if bad:
            problems.append(f'⚠ <a href="/agent/{aid}">{label}</a> last ran {ago_html(lr)}')
    trust = (rep or {}).get("trust") if isinstance(rep, dict) else None
    if isinstance(trust, dict) and isinstance(trust.get("score"), (int, float)) and trust["score"] < 60:
        problems.append(f'⚠ <a href="/agent/g0_truth_auditor">The dashboard\'s own truth score is {num(trust["score"]):.0f}/100</a>: '
                        f'{e(str(trust.get("label") or "some of what it shows may be out of date"))}')
    tchip = (f'<a class="chip {"ok" if num((trust or {}).get("score")) >= 90 else "warn"}" href="/agent/g0_truth_auditor" '
             f'data-tip="{e(str((trust or {}).get("label") or ""))}">🔎 dashboard truth {num((trust or {}).get("score")):.0f}/100</a>') if trust else ""
    checked = (f' <span class="meta">checked {ago_html(sup["at"])}</span>' if sup["at"] else
               f' {lbl("NOT YET CHECKED", "The Supervisor has not written its list of problems yet")}')
    if not problems:
        return (f'<h2>Anything broken?{checked}</h2><div class="card"><span class="c-LIVE">✔ Nothing broken.</span> '
                f'<span class="chips" style="display:inline-flex">{"".join(beats)}{tchip}</span></div>' + incidents_block(s, sup))
    more = (f'<details><summary class="meta">{len(problems) - 8} more</summary><ul class="flist">'
            + "".join(f'<li>{p}</li>' for p in problems[8:40]) + '</ul></details>') if len(problems) > 8 else ""
    return (f'<h2>Anything broken? · {len(problems)}{checked}</h2><div class="card warnline"><ul class="flist">'
            + "".join(f'<li>{p}</li>' for p in problems[:8]) + f'</ul>{more}'
            + f'<div class="chips">{"".join(beats)}{tchip}</div></div>' + incidents_block(s, sup))


KIND_LABEL = {"pinterest_pin": "📌 pin", "video_ai_hands": "✋ hands video", "video_timelapse": "🎨 colouring video",
              "video_closeup": "🔍 close-up video", "video_flipthrough": "📖 flip-through", "video_kenburns": "🎞 slow zoom"}
USE_CHIP = {"posted": "ok", "queued": "both", "planned": "blk", "drafted": "blk", "failed": "bad", "missed": "bad"}
USE_RANK = ["failed", "missed", "posted", "queued", "planned", "drafted"]
CL_STATUSES = ["posted", "queued", "planned", "drafted", "failed", "missed", "not used yet", "test only, not for posting"]
CL_MAX_AGE_H = 14


def read_content_index(s: dict) -> dict:
    """data/g6/content_index.json (AK-72): everything made and where it went. Never raises.
    {"books": [...], "at", "why": reason it can't be trusted | None, "links": {post_id: use}}"""
    out = {"books": [], "at": None, "why": None, "links": {}}
    d, err = _load_json(s["root"] / "data" / "g6" / "content_index.json")
    if not isinstance(d, dict) or not isinstance(d.get("books"), list):
        out["why"] = ("the list of content has not been built yet" if err and "opened" in err
                      else f"the list of content {err or 'is not in the expected shape'}")
        return out
    out["at"] = parse_ts(d.get("generated_at"))
    age = (s["now"] - out["at"]).total_seconds() / 3600 if out["at"] else None
    if age is None or age > CL_MAX_AGE_H:
        out["why"] = f"the list of content was last rebuilt at {local(out['at'])}, so newer pictures, videos or posts may be missing"
    for b in d["books"]:
        if not isinstance(b, dict):
            continue
        assets = []
        for a in as_list(b.get("assets")):
            if not isinstance(a, dict) or not a.get("id"):
                continue
            a = dict(a, uses=[u for u in as_list(a.get("uses")) if isinstance(u, dict)])
            for u in a["uses"]:
                if u.get("post_id"):
                    out["links"][str(u["post_id"])] = u
            assets.append(a)
        out["books"].append({"slug": str(b.get("slug") or "?"), "title": str(b.get("title") or b.get("slug") or "?"),
                             "counts": b.get("counts") if isinstance(b.get("counts"), dict) else {}, "assets": assets})
    return out


def content_library(s: dict) -> str:
    """Marketing: every picture and video made, as cards, with where each one was posted and the live link."""
    ci = read_content_index(s)
    if not ci["books"]:
        return (f'<h2 id="library">Content library</h2><div class="card meta">{lbl("NOT YET CHECKED")} {e((ci["why"] or "nothing listed yet").capitalize())}. '
                'It is rebuilt by the marketing runs; nothing here is typed by hand.</div>')
    q = s.get("q") or {}
    pick = lambda k: (q.get(k) or [""])[0]
    f_status, f_plat, f_book = pick("cl"), pick("pl"), pick("bk")
    link = lambda **kw: "/marketing?" + urllib.parse.urlencode({k: v for k, v in dict({"cl": f_status, "pl": f_plat, "bk": f_book}, **kw).items() if v}) + "#library"
    h = [f'<h2 id="library">Content library <span class="meta">list rebuilt {ago_html(ci["at"])}</span></h2>']
    if ci["why"]:
        h.append(f'<div class="card warnline">⚠ {e(ci["why"].capitalize())}.</div>')
    books = [b for b in ci["books"] if not f_book or b["slug"] == f_book]
    tot = {}
    for b in books:
        for a in b["assets"]:
            tot[str(a.get("status"))] = tot.get(str(a.get("status")), 0) + 1
    made = sum(tot.values())
    tiles = [f'<a class="card{" on" if not f_status else ""}" href="{e(link(cl=""))}"><b>{made}</b><span class="meta">made</span></a>']
    for k in CL_STATUSES:
        if tot.get(k) or k in ("posted", "queued", "not used yet"):
            warn = k == "not used yet" and tot.get(k) or k in ("failed", "missed")
            tiles.append(f'<a class="card{" on" if f_status == k else ""}" href="{e(link(cl=k))}"><b class="{"c-BAD" if k in ("failed", "missed") else "c-PARTLY" if warn else ""}">{tot.get(k, 0)}</b>'
                         f'<span class="meta">{e(k.split(",")[0])}</span></a>')
    h.append(f'<div class="clcount clf">{"".join(tiles)}</div>')
    chips = [f'<a class="chip{" on" if not f_plat else ""}" href="{e(link(pl=""))}">all platforms</a>']
    chips += [f'<a class="chip{" on" if f_plat == k else ""}" href="{e(link(pl=k))}">{icon} {e(label)}</a>' for k, label, icon in PLATFORMS]
    if len(ci["books"]) > 1:
        chips.append('<span class="meta">·</span>' + f'<a class="chip{" on" if not f_book else ""}" href="{e(link(bk=""))}">all books</a>')
        chips += [f'<a class="chip{" on" if f_book == b["slug"] else ""}" href="{e(link(bk=b["slug"]))}">{e(b["title"])}</a>' for b in ci["books"]]
    h.append(f'<div class="clf">{"".join(chips)}</div>')
    cards = []
    old = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    rows = [(parse_ts(a.get("made_at")) or old, b, a) for b in books for a in b["assets"]
            if (not f_status or str(a.get("status")) == f_status) and (not f_plat or any(u.get("platform") == f_plat for u in a["uses"]))]
    rows.sort(key=lambda r: r[0], reverse=True)
    icon_of = {k: i for k, _, i in PLATFORMS}
    for made_at, b, a in rows[:120]:
        f, th = str(a.get("file") or ""), str(a.get("thumbnail") or "")
        video = f.lower().endswith(VIDEO_EXT)
        inner = (f'<img loading="lazy" decoding="async" src="{e(thumb_url(th))}" alt="">' if th and th.lower().endswith(IMG_EXT)
                 else f'<span class="none">{"▶" if video else "🖼"}</span>')
        missing = a.get("exists") is False
        ph = (f'<a class="ph" href="{e(file_url(f))}" target="_blank" rel="noopener">{inner}{"<span class=play>▶ play</span>" if video else ""}</a>' if f and not missing
              else f'<span class="ph">{inner}</span>')
        use_chips = []
        for pk, plabel, _ in PLATFORMS:
            us = [u for u in a["uses"] if u.get("platform") == pk]
            if not us:
                continue
            best = min(us, key=lambda u: USE_RANK.index(str(u.get("status"))) if str(u.get("status")) in USE_RANK else 99)
            stt = str(best.get("status") or "?")
            url = next((str(u["url"]) for u in us if u.get("url") and str(u["url"]).startswith("https://")), None)
            when = parse_ts(best.get("sent_at")) or parse_ts(best.get("due_at"))
            tip = f'{plabel}: {stt}' + (f' {local(when)}' if when else f' (for {best.get("date")})' if best.get("date") else "") \
                + (f'. {best.get("why")}' if best.get("why") else "") \
                + ("" if url or stt != "posted" else ". Posted by phone: TikTok gives no link." if pk == "tiktok" else ". Link not received yet.") \
                + (f' · {len(us)} posts use it' if len(us) > 1 else "")
            body = f'{icon_of.get(pk, "•")} {e(stt)}{" ↗" if url else ""}'
            use_chips.append(f'<a class="chip {USE_CHIP.get(stt, "blk")}" href="{e(url)}" target="_blank" rel="noopener" data-tip="{e(tip)}">{body}</a>' if url
                             else f'<span class="chip {USE_CHIP.get(stt, "blk")}" data-tip="{e(tip)}" tabindex="0">{body}</span>')
        if not use_chips:
            stt = str(a.get("status") or "not used yet")
            use_chips.append(f'<span class="chip {"warn" if stt == "not used yet" else "blk"}">{e(stt.split(",")[0])}</span>')
        cards.append(f'<div class="card clc">{ph}<div class="chips"><span class="chip">{e(KIND_LABEL.get(str(a.get("kind")), str(a.get("kind") or "?").replace("_", " ")))}</span>'
                     + ('<span class="chip warn" data-tip="Made with AI: it carries the platform\'s AI label when posted." tabindex="0">AI</span>' if a.get("ai_label_needed") else "")
                     + ('<span class="chip bad" data-tip="The file is listed but is not on this computer." tabindex="0">file missing</span>' if missing else "")
                     + f'</div><div class="meta">made {e(made_at.astimezone().strftime("%d %b")) if made_at > old else "date unknown"}'
                     + (f' · {e(b["title"])}' if len(ci["books"]) > 1 else "") + f'</div><div class="chips">{"".join(use_chips)}</div></div>')
    h.append(f'<div class="cl">{"".join(cards)}</div>' if cards else '<div class="card meta">Nothing matches this filter.</div>')
    if len(rows) > 120:
        h.append(f'<div class="meta">Showing the newest 120 of {len(rows)}.</div>')
    return "".join(h)


def posted_log(s: dict) -> str:
    """Marketing: every post that went out, newest first, with its live link when the publisher recorded one."""
    v = post_view(s)
    posted = [dict(r, post_id=k) for k, r in v["posts"].items() if r["state"] == "posted"]
    if not v["synced"]:
        return ('<h2>Posted · not checked yet</h2><div class="card meta">Nothing has reported back from Buffer yet, so this '
                'page can\'t tell which posts went out. Queued posts are on the week strip above.</div>')
    h = [f'<h2>Posted · {len(posted)}</h2>']
    if not posted:
        return "".join(h) + ('<div class="card meta">Nothing has gone out yet. Posts appear here, with their live link, '
                             'as soon as the Coordinator records them.</div>')
    posted.sort(key=lambda r: r.get("posted_at") or r.get("due_at") or s["now"].replace(year=1), reverse=True)
    trs = []
    links = read_content_index(s)["links"]
    for r in posted[:40]:
        u = links.get(str(r.get("post_id"))) or {}
        link = r.get("link") or (u.get("url") if str(u.get("url") or "").startswith("https://") else None)
        when = parse_ts(u.get("sent_at")) or r.get("posted_at") or r.get("due_at")
        trs.append(f'<tr><td>{e(local(when))}</td><td>{ {k: i for k, _, i in PLATFORMS}.get(str(r.get("platform")), "•") } {e(str(r.get("platform") or "?"))}</td>'
                   f'<td>{e(str(r.get("post_id")))[:48]}</td><td>' + (f'<a href="{e(link)}" target="_blank" rel="noopener">open ↗</a>' if link else
                                                                    '<span class="meta">' + ("posted by phone: TikTok gives no link" if str(r.get("platform")) == "tiktok"
                                                                                             else "link not received yet") + '</span>') + '</td></tr>')
    return "".join(h) + '<div class="card tw"><table><tr><th>When</th><th>Where</th><th>Post</th><th>Live</th></tr>' + "".join(trs) + '</table></div>'


def routes_row(s: dict) -> str:
    """Marketing: per platform, automatic or needs her."""
    tiles = []
    for k, label, icon in PLATFORMS:
        rl = route_label(s, k)
        you = rl[0].startswith("📱") or "not ready" in rl[0]
        tiles.append(f'<div class="card rt {"you" if you else ""}" data-tip="{e(rl[1])}" tabindex="0"><div class="meta">{icon} {e(label)}</div>'
                     f'<b>{"✋ needs you" if you else "⚡ automatic"}</b><div class="meta">{e(rl[0])}</div></div>')
    return '<h2>How each platform posts</h2><div class="rtrow">' + "".join(tiles) + '</div>'


def sales_empty_note(s: dict) -> str:
    """Sales: an honest note while no KDP report has been imported."""
    import datetime as _d
    d = s["af"]["state"].get("g7_outcome_sampler") or {}
    m = d.get("metrics") if isinstance(d.get("metrics"), dict) else {}
    if num(m.get("titles_tracked")) > 0:
        return ""
    live = [b for b in s["books"] if book_live(s, b)]
    if not live:
        return ""
    inbox = s["root"] / "data" / "kdp_reports" / "inbox"
    waiting = len([p for p in inbox.iterdir() if p.is_file()]) if inbox.is_dir() else 0
    today = s["now"].astimezone().date()
    monday = today + _d.timedelta(days=(7 - today.weekday()) % 7 or 7)
    return (f'<div class="card" style="border-left:6px solid var(--wait)">📭 <b>No sales numbers yet.</b> '
            f'{e(", ".join(b["title"] for b in live))} is live, but no KDP report has been imported. '
            f'<span class="meta">The first one comes on Monday {e(monday.strftime("%d %b"))}: drop it on the "Drop KDP report here" icon. '
            f'{waiting} file(s) waiting in the drop folder. · {e(str(d.get("reason") or ""))}</span></div>')


# ---------------------------------------------------------------- chief of staff, away mode, choices (AK-75)

CHOICE_RE = re.compile(r"\bReply:\s*(.+?)\s*\.?\s*$", re.I)


def need_choices(n: dict) -> list[str]:
    """'... Reply: stays home / comes with me' -> ['stays home', 'comes with me'] (2 to 6 short options)."""
    m = CHOICE_RE.search(n.get("what") or "")
    if not m:
        return []
    opts = [o.strip(" '\"") for o in m.group(1).split("/")]
    opts = [o for o in opts if o and len(o) <= 40]
    return opts if 2 <= len(opts) <= 6 else []


def ceo_note(s: dict) -> str:
    """Today: the latest chief-of-staff note, at most 8 lines."""
    d = s["root"] / "data" / "ceo" / "notes"
    notes = sorted(d.glob("*.md")) if d.is_dir() else []
    if not notes:
        if "g0_ceo" in s["af"]["state"]:
            return ('<h2>Chief of staff</h2><div class="card meta">No note yet: the first one comes with the next morning round. '
                    '<a href="/agent/g0_ceo">What it does →</a></div>')
        return ""
    p = notes[-1]
    try:
        lines = [l.rstrip() for l in p.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
    except OSError as ex:
        return f'<h2>Chief of staff</h2><div class="card warnline">⚠ note unreadable ({e(type(ex).__name__)})</div>'
    body = "".join(f'<div>{e(l.lstrip("#").strip()) if l.startswith("#") else e(l)}</div>' for l in lines[:8])
    more = len(lines) - 8
    try:
        wrote = dt.datetime.fromtimestamp(p.stat().st_mtime, dt.timezone.utc)
    except OSError:
        wrote = None
    hrs = (s["now"] - wrote).total_seconds() / 3600 if wrote else None
    old = hrs is None or hrs > 26
    aged = ("" if hrs is not None and hrs < 3 else
            '<div class="meta">🕒 Written ' + ago_html(wrote) + '. Numbers in it are from then; the boxes below are live.</div>')
    return (f'<h2>Chief of staff · {e(p.stem)} <span class="meta">written {ago_html(wrote)}</span></h2>'
            f'<div class="card ceo{" stale" if old else ""}">{aged}{body}'
            + (f'<div class="meta">+{more} more line(s) in <code>data/ceo/notes/{e(p.name)}</code></div>' if more > 0 else "")
            + '<div class="meta"><a href="/agent/g0_ceo">Decisions it took →</a></div></div>')


def read_away(root: Path) -> dict:
    d, err = _load_json(root / "data" / "ceo" / "away.json")
    if err or not isinstance(d, dict):
        return {"away": False, "since": None, "error": err if (root / "data" / "ceo" / "away.json").exists() else None}
    return {"away": d.get("away") is True, "since": parse_ts(d.get("since")), "error": None}


def write_away(root: Path, away: bool) -> None:
    p = root / "data" / "ceo" / "away.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"away": away, "since": utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), "by": "dashboard"}), encoding="utf-8")
    os.replace(tmp, p)


def runs_on_line(s: dict) -> str:
    """Today: where the business runs, and the away switch. Answers 'does the laptop need to be on?'"""
    import socket
    rep, _ = _load_json(s["root"] / "data" / "truth" / "report.json")
    wiring = rep.get("wiring") if isinstance(rep, dict) and isinstance(rep.get("wiring"), dict) else None
    host = socket.gethostname()
    av = read_away(s["root"])
    read_by = code_fact("tools/agents/g0_ceo.py", r"(away\.json)", s["root"])
    note = ("the chief of staff reads this switch" if read_by else
            "saved, but nothing acts on it yet: the chief of staff starts reading it in AK-71 slice 4")
    tasks = f'{len(set(v.split(" -> ")[0] for v in wiring.values()))} scheduled tasks run {len(wiring)} agents' if wiring else "Windows scheduled tasks run the agents"
    btn = (f'<form method="post" action="/away" class="inl"><input type="hidden" name="t" value="{FORM_TOKEN}">'
           f'<input type="hidden" name="away" value="{"0" if av["away"] else "1"}">'
           f'<button class="{"ok" if av["away"] else ""}" data-tip="{e(note)}">{"🏠 I\'m back" if av["away"] else "✈ I\'m going away"}</button></form>')
    return (f'<div class="runson" data-tip="{e(tasks)} on this computer. If it is off, asleep or closed in a bag, nothing runs: '
            f'no posts, no backups, no email checks." tabindex="0">💻 Runs on: <b>this laptop ({e(host)})</b>. It must be on and awake. '
            f'<span class="meta">The Claude app is only needed for building and fixing, not for daily running.</span> '
            f'{"<span class=\'chip both\'>✈ away since " + e(local(av["since"])) + "</span>" if av["away"] else ""} {btn} '
            f'<span class="meta">{e(note)}</span>'
            + (f' <span class="c-BAD">⚠ away.json unreadable</span>' if av["error"] else "") + '</div>')


def decisions_block(s: dict) -> str:
    """g0_ceo page: every decision it took, with the rule it used and whether it was done."""
    rows, bad = read_jsonl(s["root"] / "data" / "ceo" / "decisions.jsonl", limit=500)
    rows = [r for r in rows if r.get("what")][-30:][::-1]
    pri = s["root"] / "docs" / "owner-operating-principles.md"
    h = [f'<h2>Decisions · {len(rows)}</h2>']
    h.append('<div class="meta">The rules it follows: ' + (
        '<a href="/doc/owner-operating-principles" target="_blank" rel="noopener">your operating principles ↗</a>' if pri.is_file()
        else '<span class="c-BAD">docs/owner-operating-principles.md is missing</span>') + '</div>')
    if not rows:
        return "".join(h) + '<div class="card meta">No decisions yet.</div>'
    chip = {"done": ("✓ done", "ok"), "card": ("✋ asked you", "both"), "refused": ("✖ not allowed", "bad"), "queued": ("⏳ queued", "warn"),
            "dry": ("dry run", "blk")}
    trs = []
    for r in rows:
        c = chip.get(str(r.get("done")), (str(r.get("done") or "?"), "blk"))
        trs.append(f'<tr><td class="meta">{e(local(parse_ts(r.get("at"))))}</td><td>{e(str(r.get("what")))[:120]}</td>'
                   f'<td><span class="chip" data-tip="{e(str(r.get("why") or ""))}" tabindex="0">{e(str(r.get("rule") or "?"))}</span></td>'
                   f'<td><span class="chip {c[1]}" data-tip="{e(str(r.get("result") or ""))[:300]}" tabindex="0">{e(c[0])}</span></td></tr>')
    return "".join(h) + ('<div class="card tw"><table><tr><th>When</th><th>What</th><th>Rule</th><th>Done?</th></tr>' + "".join(trs) + '</table></div>'
                         + (f'<div class="meta">{bad} unreadable line(s) skipped</div>' if bad else ""))


def worldwide_line(s: dict, b: dict) -> str:
    """Books: where the book is sold, read from its own KDP checklist (the settings the owner entered)."""
    ck = [x for x in b["files"] if x["kind"] == "checklist"]
    if not ck:
        return ""
    try:
        raw = (s["root"] / ck[-1]["rel"]).read_bytes()
    except OSError:
        return ""
    try:
        md = raw.decode("utf-8")
    except UnicodeDecodeError:
        md = raw.decode("cp1252", errors="replace")  # some checklists were saved in Windows encoding

    def field(name):
        m = re.search(r"^\|\s*" + re.escape(name) + r"\s*\|\s*(.+?)\s*\|\s*$", md, re.M | re.I)
        return re.sub(r"[*`]", "", m.group(1)).strip() if m else None
    terr, prim, exp = field("Territories"), field("Primary marketplace"), field("Expanded Distribution")
    if not (terr or exp):
        return ""
    world = terr and "all" in terr.lower()
    return (f'<div class="card" style="margin-top:12px">🌍 <b>{"Sold worldwide" if world else "Where it sells"}:</b> '
            f'{e(terr or "?")}' + (f' · main shop {e(prim)}' if prim else "")
            + (f' · Expanded Distribution: <b>{e(exp.split(" ")[0].rstrip("—-"))}</b>' if exp else "")
            + (f' <span class="meta" data-tip="{e(exp)}" tabindex="0">why ⓘ</span>' if exp and len(exp) > 3 else "")
            + f' <span class="meta">from {e(ck[-1]["in"])}</span></div>')


def answer_questions(root: Path, answers: dict[str, str]) -> int:
    """Mark the owner's logged chat questions as answered on the dashboard (data/ceo/questions.jsonl)."""
    p = root / "data" / "ceo" / "questions.jsonl"
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    out, n = [], 0
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            out.append(ln)
            continue
        q = str(r.get("question") or "")
        for key, where in answers.items():
            if key.lower() in q.lower() and str(r.get("answered_where") or "").startswith("not on dashboard"):
                r["answered_where"] = where
                n += 1
        out.append(json.dumps(r, ensure_ascii=False))
    if n:
        tmp = p.with_suffix(".jsonl.tmp")
        tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
        os.replace(tmp, p)
    return n


# ---------------------------------------------------------------- what each agent needs to run (AK-76)

INTERNET_AGENTS = {"g6_publishers", "g8_email_agent", "g0_drive_backup", "g6_performance_reader", "g6_brand_site",
                   "g1_archive_sampler", "g1_keyword_scout", "g1_niche_scorer"}  # they call an outside service
AUTH_RE = re.compile(r"log ?in|logged out|not authenticated|auth|401|403|credential|api key|token (has )?expired|"
                     r"oauth|cli not found|claude cli", re.I)


def needs_to_run(s: dict, a: dict) -> list[tuple[str, str, str]]:
    """(icon, label, why) for what this agent needs, from live data: the auditor's wiring map, uses_ai."""
    d = a.get("state") or {}
    rep, _ = _load_json(s["root"] / "data" / "truth" / "report.json")
    wiring = rep.get("wiring") if isinstance(rep, dict) and isinstance(rep.get("wiring"), dict) else None
    out = []
    if (wiring and a["id"] in wiring) or isinstance(d.get("trigger"), str):
        out.append(("💻", "Laptop on and awake", f'Run by Windows: {(wiring or {}).get(a["id"]) or d.get("trigger")}. '
                                                 'If the laptop sleeps or is off, this agent does not run.'))
    elif a["kind"] == "you":
        out.append(("🙋", "You", "This step is you."))
    elif wiring is None:
        out.append(("❔", "Not traced yet", "The Truth Auditor hasn't saved which scheduled task runs each agent yet. "
                                           "Every scheduled agent needs the laptop on and awake."))
    else:
        out.append(("✋", "Run by hand", "No scheduled task runs it (Truth Auditor): it runs only when a session starts it."))
    if uses_ai(d):
        out.append(("🔑", "Claude Code sign-in", "Calls AI through the Claude Code command line on your plan. The Claude app does "
                                                 "NOT need to be open, but the Claude Code login must stay valid."))
    if a["id"] in INTERNET_AGENTS or uses_ai(d):
        out.append(("🌐", "Internet", "Talks to an outside service (or to the AI)."))
    out.append(("🚫", "Claude app: not needed", "Only building and fixing (the lead and build sessions) needs the Claude app open."))
    return out


def needs_to_run_line(s: dict, a: dict) -> str:
    return ('<div class="nrun"><span class="meta">Needs to run:</span> ' + "".join(
        f'<span class="chip" data-tip="{e(w)}" tabindex="0">{i} {e(l)}</span>' for i, l, w in needs_to_run(s, a)) + '</div>')


def ai_login_problem(root: Path) -> str | None:
    """A Claude Code sign-in problem, read from the AI run log: the newest attempt after the last success
    whose reason looks like a missing or expired login. None if the last run worked or there's no log."""
    rows, _ = read_jsonl(root / "data" / "ai_usage.jsonl", limit=200)
    rows = [r for r in rows if r.get("at")]
    if not rows:
        return None
    rows.sort(key=lambda r: str(r.get("at")))
    for r in reversed(rows):
        st = str(r.get("status") or "")
        if st == "ok":
            return None
        why = str(r.get("why") or r.get("error") or "")
        if st in ("unavailable", "invalid", "failed", "error") and AUTH_RE.search(why):
            return f'{why[:160]} (at {local(parse_ts(r.get("at")))})'
    return None


# ---------------------------------------------------------------- cards that aren't possible yet / can't be checked (AK-77)

def needs_check_status(root: Path) -> dict:
    """The needs checker's last run (data/truth/needs_checks.json): {"at": datetime|None, "cards": {need_id: row}}."""
    d, _ = _load_json(root / "data" / "truth" / "needs_checks.json")
    d = d if isinstance(d, dict) else {}
    cards = {str(c["need_id"]): c for c in as_list(d.get("cards")) if isinstance(c, dict) and c.get("need_id")}
    return {"at": parse_ts(d.get("generated_at")), "cards": cards}


def _strs(v) -> list[str]:
    return [v] if isinstance(v, str) else [str(x) for x in as_list(v) if isinstance(x, (str, int))]


def after_unmet(n: dict, s: dict, live: dict) -> str | None:
    """Why a card isn't possible yet, from its "after" field, or None when it can be done now.
    "after": {"needs_done": [ids], "env": [KEYS], "date": "YYYY-MM-DD", "why": "plain reason"}; every part must hold.
    A part that can't be read never hides the card."""
    a = n.get("after")
    if not isinstance(a, dict) or not a:
        return None
    keys = s["env"].get("keys_set") or set()
    rep_ = s["replies"]["by_need"]
    miss = []
    for k in _strs(a.get("env")):
        if k not in keys:
            miss.append(f"{k} is in .env")
    for d in _strs(a.get("needs_done")):
        r = rep_.get(d)
        if d in live and not (r and r.get("done")):
            miss.append(f'“{live[d]}” is done')
    if isinstance(a.get("date"), str):
        try:
            if s["now"].astimezone().date() < dt.date.fromisoformat(a["date"][:10]):
                miss.append(a["date"][:10])
        except ValueError:
            pass
    if not miss:
        return None
    why = str(a.get("why") or "").strip() or "Not possible yet"
    return f'{why}. It moves up by itself once {" and ".join(miss)}.'


def need_checkable(n: dict) -> bool:
    """Can a check see this card being done? Manual cards and cards with no check can't."""
    c = n.get("check") or {}
    st = str((n.get("auto") or {}).get("status") or "")
    if c.get("manual") or st == "manual":
        return False
    if n.get("agent") == "g0_run_monitor" or n.get("confirm") is not None:
        return True
    return st in ("met", "not_met", "unknown", "agent") or any(
        k in c for k in ("env", "file", "glob", "json", "jsonl", "email", "api", "agent"))


def plain_missing(ev: str) -> str:
    m = re.fullmatch(r"\s*([A-Z0-9_, ]+?) not in \.env\s*", ev or "")
    if m:
        ks = [k.strip() for k in m.group(1).split(",") if k.strip()]
        return (f"the key {ks[0]} isn't in the .env file yet" if len(ks) == 1
                else f"the keys {', '.join(ks)} aren't in the .env file yet")
    m = re.fullmatch(r"\s*nothing matches (\S+) yet\s*", ev or "")
    if m:
        return f"no file in {m.group(1)} yet"
    return (ev or "the check didn't find it yet").strip()


def reopen_reason(n: dict, nc: dict, env: dict, root: Path) -> str | None:
    """She pressed ✓ Done, but the card's own check finds it isn't done: why, in plain words. Only an explicit
    check reopens a card (a guessed one stays 'marked done, not confirmed yet'); an API error never does."""
    r = n.get("reply")
    if not (r and r.get("done")) or r.get("by") == "needs_checks":
        return None
    c = n.get("check") or {}
    keys = env.get("keys_set") or set()
    if isinstance(c.get("env"), list):
        miss = [str(k) for k in c["env"] if isinstance(k, str) and k not in keys]
        if miss:
            return plain_missing(", ".join(miss) + " not in .env")
    elif isinstance(c.get("file"), str) and n.get("confirm") and not n["confirm"]["met"]:
        return f"the file {c['file']} isn't there yet"
    row = n.get("auto") or {}
    at = r.get("_at")
    if row.get("status") == "not_met" and nc.get("at") and at and nc["at"] > at:
        return plain_missing(str(row.get("evidence") or ""))
    return None


def mark_later_and_reopened(s: dict, out: list[dict]) -> None:
    nc = needs_check_status(s["root"])
    live = {n["id"]: n["what"] for n in out}
    for n in out:
        n["auto"] = nc["cards"].get(n["id"])
        n["reopened"] = reopen_reason(n, nc, s["env"], s["root"])
        if n["reopened"]:
            n["done"] = False
        n["later"] = None if n["done"] else after_unmet(n, s, live)
        n["checkable"] = need_checkable(n)
        if n["later"]:
            n["why_now"], n["overdue"], n["now"] = [], False, False


# ---------------------------------------------------------------- Niches

def page_niches(s: dict) -> str:
    import math
    db = s["db"]
    h = ['<h1>Niches</h1>']
    res = s["files"]["niche_results"]
    rows = [(r.get("keyword"), r.get("verdict"), r["_file"], local(r["_mtime"]), r["_kind"]) for r in res]
    for c in s["files"]["concepts"]:
        if "PASS" in (c.get("why_slot") or ""):
            rows.append(((c.get("keywords") or ["?"])[0], "PASS", c["_file"], c.get("generated", "?"), "REAL RUN"))
    vc = {k: sum(1 for r in rows if r[1] == k) for k in ("PASS", "FAIL", "INSUFFICIENT-DATA")}
    h.append('<div class="row">' + "".join(
        f'<div class="card"><div class="hero c-{c_}">{vc[k]}</div><div class="meta">{e(k.lower().replace("-", " "))}</div></div>'
        for k, c_ in (("PASS", "LIVE"), ("FAIL", "BAD"), ("INSUFFICIENT-DATA", "PARTLY"))) +
        f'<div class="card"><div class="hero">{db["n_asins"] if db["ok"] else "—"}</div><div class="meta">books tracked</div></div></div>')
    if rows:
        h.append('<div class="card" style="margin-top:12px"><div class="legend">' + "".join(
            f'<span><b class="c-{"LIVE" if v == "PASS" else "BAD" if v == "FAIL" else "PARTLY"}">{e(str(v))}</b> {e(str(kw))} '
            f'<span class="meta">{e(str(when))}</span> {lbl(kind, f)}</span>' for kw, v, f, when, kind in rows) + '</div>'
            '<div class="meta" style="margin-top:6px" data-tip="Gate 1 saves a verdict only when run with --json. The two other niches assessed on 2026-11-07 were not saved." tabindex="0">'
            'Only saved verdicts appear ⓘ</div></div>')

    h.append('<h2>Where the tracked books rank</h2>')
    if not db["ok"]:
        h.append(f'<div class="card"><span class="st c-BAD">⚠ Archive unreadable</span> <span class="meta">{e(db["error"] or "")}</span></div>')
        return "".join(h)
    if db["error"]:
        h.append(f'<div class="card"><span class="st c-BAD">⚠ Archive incomplete</span> <span class="meta">{e(db["error"])}</span></div>')
    snaps = db["snapshots"]
    if not snaps:
        h.append(f'<div class="card meta">The archive holds no observations yet. {lbl("NOT YET CHECKED")}</div>')
        return "".join(h)
    by: dict[str, list] = {}
    for r in snaps:
        by.setdefault(r["asin"], []).append(r)
    latest = parse_ts(snaps[0]["observed_at"])
    age = "LIVE" if latest and (utcnow() - latest).days < 8 else "DELAYED"
    books = [(asin, rs) for asin, rs in by.items() if isinstance(rs[0].get("books_rank"), int)]

    # histogram, decade bins
    bins = [(1, 100), (100, 1_000), (1_000, 10_000), (10_000, 100_000), (100_000, 1_000_000), (1_000_000, 10**9)]
    names = ["top 100", "100–1k", "1k–10k", "10k–100k", "100k–1M", "1M+"]
    cnt = [sum(1 for _, rs in books if lo <= rs[0]["books_rank"] < hi) for lo, hi in bins]
    mx = max(cnt) or 1
    W_, H_, x0, bw, gap, base = 640, 220, 30, 90, 12, 180
    bars = []
    for i, n in enumerate(cnt):
        x = x0 + i * (bw + gap)
        bh = n / mx * 140
        bars.append(f'<g class="hit"><title>{names[i]}: {n} books</title><rect x="{x}" y="20" width="{bw}" height="{base - 20}" fill="transparent"/>'
                    + (f'<path class="bar" d="M{x},{base} L{x},{base - bh + 4} Q{x},{base - bh} {x + 4},{base - bh} L{x + bw - 4},{base - bh} Q{x + bw},{base - bh} {x + bw},{base - bh + 4} L{x + bw},{base} Z"/>' if n else "")
                    + f'<text class="val" x="{x + bw / 2}" y="{base - bh - 6}" text-anchor="middle">{n}</text>'
                    f'<text class="tl" x="{x + bw / 2}" y="{base + 18}" text-anchor="middle">{names[i]}</text></g>')
    zone_w = 4 * (bw + gap) - gap
    hist = (f'<svg class="ch hist" viewBox="0 0 {W_} {H_}" role="img" aria-label="Tracked books by Books rank band: '
            + ", ".join(f"{names[i]} {cnt[i]}" for i in range(len(cnt))) + '">'
            f'<rect class="zone" x="{x0 - 6}" y="8" width="{zone_w + 12}" height="{base - 8}" rx="8"/>'
            f'<text class="zl" x="{x0}" y="22">hit zone (rank ≤ 100,000)</text>{"".join(bars)}'
            f'<line class="ax" x1="{x0 - 6}" x2="{W_ - 10}" y1="{base}" y2="{base}"/></svg>')
    # dot strip of every book
    x0s, x1s = 24, 900
    dots = []
    for asin, rs in sorted(books, key=lambda kv: kv[1][0]["books_rank"]):
        r = rs[0]
        x = log_x(r["books_rank"], x0s, x1s)
        ours = " ours" if r.get("is_ours") else ""
        dots.append(f'<g class="hit"><title>{e((r.get("title") or asin)[:80])} — rank {r["books_rank"]:,}, {r.get("ratings_total") or "?"} ratings, '
                    f'{e(r.get("price") or "?")}. Seen {e(local(parse_ts(r["observed_at"])))}.</title>'
                    f'<circle class="pt{ours}" cx="{x:.1f}" cy="{30 + (hash(asin) % 5) * 7}" r="7"/></g>')
    strip = (f'<svg class="ch" viewBox="0 0 960 90" role="img" aria-label="Each tracked book on a log scale of Books rank">'
             f'<rect class="zone" x="{x0s}" y="18" width="{log_x(100_000, x0s, x1s) - x0s:.1f}" height="44"/>{"".join(dots)}'
             f'{rank_axis(x0s, x1s, 66)}</svg>')
    h.append(f'<div class="row"><figure class="card">{hist}<figcaption>Books per rank band. Lower rank = more sales. '
             f'Newest data {ago_html(latest)} {lbl(age, "Age of the newest rank observation")}</figcaption></figure></div>')
    h.append(f'<figure class="card" style="margin-top:12px">{strip}<figcaption>Every tracked book, by Books rank (log scale). '
             'Hover a dot for its title. Green dots would be ours; none are published yet.</figcaption></figure>')

    # table view with sparklines
    h.append('<h2>Rank over time</h2><div class="card tw"><table><tr><th>Book</th><th>Trend</th><th class="num">Rank now</th>'
             '<th class="num">Ratings</th><th class="num">Seen</th></tr>')
    for asin, rs in sorted(books, key=lambda kv: (-len(kv[1]), kv[1][0]["books_rank"])):
        r = rs[0]
        pts = [x["books_rank"] for x in reversed(rs) if isinstance(x.get("books_rank"), int)]
        delta = ""
        if len(pts) > 1:
            d = pts[-1] - pts[0]
            delta = f' <span class="{"c-LIVE" if d < 0 else "c-BAD"}" data-tip="{len(pts)} observations; lower is better" tabindex="0">{"▲" if d < 0 else "▼"} {abs(d):,}</span>'
        h.append(f'<tr><td>{e((r.get("title") or asin)[:58])}<div class="meta">{e(asin)}</div></td><td>{sparkline(pts)}</td>'
                 f'<td class="num">{r["books_rank"]:,}{delta}</td><td class="num">{r.get("ratings_total") or "—"}</td>'
                 f'<td class="num meta">{len(pts)}× · {ago_html(parse_ts(r["observed_at"]))}</td></tr>')
    h.append('</table></div>')
    if all(len(v) == 1 for v in by.values()):
        h.append('<div class="meta">One observation per book so far; trend lines grow with each weekly sample.</div>')
    return "".join(h)


# ---------------------------------------------------------------- Marketing

def page_marketing(s: dict) -> str:
    A = AgentMap(s["agents"])
    m = s["files"]["manifests"]
    buf = s["env"]["buffer"]
    pp, _, _ = posts_by_platform(s["root"])
    posted = sum(v["posted"] for v in pp.values())
    routes = (A["Platform Publishers"].get("state") or {}).get("routes")
    routes = routes if isinstance(routes, dict) else {}
    h = ['<h1>Marketing</h1><div class="row">',
         f'<div class="card"><div class="hero">{posted}</div><div class="meta">posts published '
         f'{lbl("LIVE", "Counted from the Coordinator post ledger") if pp else lbl("NOT YET CHECKED", "No post ledger yet")}</div></div>',
         f'<div class="card"><div class="hero">{len(m)}</div><div class="meta">asset sets made</div></div>',
         f'<div class="card"><div class="hero">—</div><div class="meta">clicks / saves {lbl("NOT YET CHECKED")}</div></div></div>']
    h.append('<h2>This week / next week</h2>' + week_summary(s))
    h.append(routes_row(s))
    h.append(posted_log(s))
    h.append(content_library(s))
    h.append(work_feed(s, area="marketing", limit=4, title="Marketing: work & fixes"))
    h.append(page_marketing_gallery(s))
    # route diagram
    plats = [("Pinterest", "Buffer + RSS"), ("TikTok", "Buffer"), ("Instagram", "Buffer"), ("Reddit · Facebook", "you post"), ("YouTube Shorts", "own API project")]
    svg = [f'<svg class="dia" viewBox="0 0 980 330" role="img" aria-label="Marketing routes: assets go through Buffer to Pinterest, TikTok and Instagram, through our own API to YouTube, and you post to Reddit and Facebook.">{ARROW_DEFS}']
    svg.append(node(20, 119, 190, 92, "Pins & videos", "G6 · per book", A["Pin Designer"]["status"], tip_text(A["Pin Designer"], s), "/agents#G6", str(len(m)) if m else None, "from the book's art"))
    svg.append(node(300, 60, 190, 92, "Buffer Free", "G6 · scheduler", A["Platform Publishers"]["status"],
                    tip_text(A["Platform Publishers"], s) + (" Buffer key found in .env." if buf else " Needs your Buffer account."), "/agents#G6", None, "official, free"))
    svg.append(node(300, 190, 190, 92, "Drafts for you", "G6 · writer", A["Content Writer"]["status"], tip_text(A["Content Writer"], s), "/agents#G6", None, "Reddit, Facebook"))
    ys = [20, 80, 140, 200, 260]
    for i, (p, route) in enumerate(plats):
        rk = {"Pinterest": "pinterest", "TikTok": "tiktok", "Instagram": "instagram", "YouTube Shorts": "youtube_shorts"}.get(p)
        r = routes.get(rk) if rk else None
        if route == "you post":
            stt, tip = "YOU", f"{p}: Claude drafts, you post."
        elif isinstance(r, dict):
            stt = "LIVE" if r.get("ready") else ("WAITING ON YOU" if A["Platform Publishers"].get("needs_open") else "IDLE")
            tip = f'{p}: {r.get("route") or route}. ' + ("Ready." if r.get("ready") else f'Not ready: {r.get("why") or "no reason given"}.')
        else:
            stt, tip = UNKNOWN, f"{p}: the Platform Publishers' status file does not list this route."
        c_ = cls(stt)
        svg.append(f'<g><title>{e(tip)}</title><rect class="node s-{c_}" x="640" y="{ys[i]}" width="230" height="50" rx="10"/>'
                   f'<circle class="f-{c_}" cx="657" cy="{ys[i] + 25}" r="5"/><text class="t" x="670" y="{ys[i] + 22}">{e(p)}</text>'
                   f'<text class="m" x="670" y="{ys[i] + 39}">{e(route)}</text></g>')
    svg.append(edge("M210,165 L270,165 L270,106 L298,106", "", 0, 0))
    svg.append(edge("M210,165 L270,165 L270,236 L298,236", "", 0, 0))
    for i in range(3):
        svg.append(edge(f"M490,106 L560,106 L560,{ys[i] + 25} L638,{ys[i] + 25}", None))
    svg.append(edge(f"M210,165 L240,165 L240,315 L600,315 L600,{ys[4] + 25} L638,{ys[4] + 25}", "YouTube API", 420, 310))
    svg.append(edge(f"M490,236 L560,236 L560,{ys[3] + 25} L638,{ys[3] + 25}", None))
    svg.append('</svg>')
    h.append(f'<h2>Routes</h2><figure class="card scroll">{"".join(svg)}<figcaption>Every route is official and free (AK-15). '
             'Hover for status. We never claim a pin caused a sale; we compare timing only.</figcaption></figure>')
    return "".join(h)


# ---------------------------------------------------------------- Cost

def gauge(value: float, cap: float, segs: list[tuple[float, str, str]], label: str, sub: str, marker: float | None = None) -> str:
    import math
    R, cx, cy, sw = 80, 110, 100, 18

    def pt(f):
        a = math.pi * (1 - f)
        return cx + R * math.cos(a), cy - R * math.sin(a)

    def arc(f0, f1, klass, tip=""):
        f0, f1 = max(0, min(1, f0)), max(0, min(1, f1))
        if f1 - f0 <= 0.0005:
            return ""
        (x0, y0), (x1, y1) = pt(f0), pt(f1)
        t = f"<title>{e(tip)}</title>" if tip else ""
        return f'<path class="{klass}" d="M{x0:.1f},{y0:.1f} A{R},{R} 0 0 1 {x1:.1f},{y1:.1f}" fill="none" stroke-width="{sw}">{t}</path>'

    out = [f'<svg class="ch gauge" viewBox="0 0 220 130" role="img" aria-label="{e(label)}: {e(sub)}">', arc(0, 1, "trk")]
    f = 0.0
    for v, klass, tip in segs:
        if cap and v:
            out.append(arc(f, f + v / cap, klass, tip))
            f += v / cap
    if marker is not None and cap:
        mx, my = pt(marker / cap)
        ix, iy = cx + (R - sw) * (mx - cx) / R, cy + (R - sw) * (my - cy) / R
        ox, oy = cx + (R + sw) * (mx - cx) / R, cy + (R + sw) * (my - cy) / R
        out.append(f'<line class="cap" x1="{ix:.1f}" y1="{iy:.1f}" x2="{ox:.1f}" y2="{oy:.1f}"><title>cap {marker:g}</title></line>')
    out.append(f'<text class="gv" x="{cx}" y="{cy - 8}" text-anchor="middle">{e(label)}</text>'
               f'<text class="gk" x="{cx}" y="{cy + 22}" text-anchor="middle">{e(sub)}</text></svg>')
    return "".join(out)


def num(v, default=0.0) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else default


def ai_usage_block(s: dict) -> str:
    """Cost page: AI model use (AK-59 pilot, data/ai_usage_summary.json, ai.usage_summary/v1)."""
    root = s["root"]
    p = root / "data" / "ai_usage_summary.json"
    h = ['<h2>AI model use</h2>']
    if not p.exists():
        return "".join(h) + (f'<div class="card meta">No agent has called an AI model yet. {lbl("NOT YET CHECKED")} '
                             'Every agent runs on code and rules until one says otherwise.</div>')
    d, err = _load_json(p)
    if err or not isinstance(d, dict):
        return "".join(h) + (f'<div class="card warnline"><span class="st c-BAD">⚠ AI usage file unreadable</span> '
                             f'<span class="meta">data/ai_usage_summary.json {e(err or "is not a JSON object")}</span></div>')
    td = d.get("today") if isinstance(d.get("today"), dict) else {}
    cap = d.get("cap") if isinstance(d.get("cap"), dict) else {}
    upd = parse_ts(d.get("updated"))
    runs, cost = num(td.get("runs")), num(td.get("cost_usd"))
    cap_runs, cap_cost = num(cap.get("runs")), num(cap.get("cost_usd"))
    per = cost / runs if runs else 0.0
    stale = bool(upd and (s["now"] - upd).total_seconds() > 26 * 3600)
    reached = bool(cap.get("reached"))
    h.append('<div class="row">')
    h.append(f'<figure class="card">{gauge(runs, cap_runs or max(runs, 1), [(runs, "g3" if reached else "g1", f"{runs:.0f} runs today")], f"{runs:.0f}", f"of {cap_runs:.0f} runs a day" if cap_runs else "runs today", marker=cap_runs or None)}'
             f'<figcaption>AI runs today · {e(str(td.get("day") or "?"))} '
             + (f'<span class="chip bad">cap reached: AI paused until tomorrow</span>' if reached else
                f'<span class="meta">· {num(cap.get("runs_left")):.0f} left</span>' if cap.get("enabled") else '<span class="chip warn">no daily cap set</span>')
             + '</figcaption></figure>')
    h.append(f'<figure class="card">{gauge(cost, cap_cost or max(cost, 0.01), [(cost, "g3" if reached else "g2", f"${cost:.2f} today")], f"${cost:.2f}", f"of ${cap_cost:.2f} a day" if cap_cost else "today", marker=cap_cost or None)}'
             f'<figcaption data-tip="{e(str(d.get("billing") or ""))}" tabindex="0">List-price equivalent, not a bill ⓘ · ≈${per:.3f} per run</figcaption></figure>')
    fails = num(td.get("failed")) + num(td.get("capped"))
    h.append(f'<div class="card"><div class="meta">Today</div><div class="hero">{runs:.0f}<small> runs</small></div>'
             f'<div class="meta">{num(td.get("input_tokens")):,.0f} tokens in · {num(td.get("output_tokens")):,.0f} out</div>'
             f'<div class="{"c-BAD" if fails else "meta"}">{num(td.get("failed")):.0f} failed · {num(td.get("capped")):.0f} stopped by the cap</div>'
             f'<div class="meta">updated {ago_html(upd)} ' + (lbl("DELAYED", "Not rewritten for over a day") if stale else lbl("LIVE", "Rewritten on every AI run")) + '</div></div>')
    h.append('</div>')
    days = [x for x in as_list(d.get("days")) if isinstance(x, dict)][-7:]
    if days:
        h.append(f'<figure class="card" style="margin-top:12px"><div class="meta">Last 7 days: list-price cost a day (USD)</div>'
                 f'{hbars([(str(x.get("day") or "?")[5:], round(num(x.get("cost_usd")), 2)) for x in days], note="AI cost per day")}'
                 + (f'<figcaption>daily limit: ${cap_cost:.2f}</figcaption>' if cap_cost else "") + '</figure>')
    by = d.get("by_agent_today") if isinstance(d.get("by_agent_today"), dict) else {}
    names = s.get("_agent_names") or {}
    if by:
        h.append('<div class="card tw" style="margin-top:12px"><table><tr><th>Agent</th><th class="num">Runs</th><th class="num">OK</th>'
                 '<th class="num">Failed</th><th class="num">Cost today</th></tr>'
                 + "".join(f'<tr><td><a href="/agent/{e(str(k))}">{e(names.get(k, str(k)))}</a></td><td class="num">{num(v.get("runs")):.0f}</td>'
                           f'<td class="num">{num(v.get("ok")):.0f}</td><td class="num">{num(v.get("failed")):.0f}</td>'
                           f'<td class="num">${num(v.get("cost_usd")):.2f}</td></tr>'
                           for k, v in by.items() if isinstance(v, dict)) + '</table></div>')
    # memory per AI run, from the per-run log (last 300 rows only)
    rows, _ = read_jsonl(root / "data" / "ai_usage.jsonl", limit=300)
    peaks = [num(r.get("peak_mb")) for r in rows if num(r.get("peak_mb"))]
    lows = [num(r.get("free_mb_min")) for r in rows if num(r.get("free_mb_min"))]
    lowmem = sum(1 for r in rows if r.get("status") == "low_memory")
    if peaks or lowmem:
        h.append(f'<div class="card meta" style="margin-top:12px">💾 Memory per AI run: peak up to <b>{max(peaks):.0f} MB</b>' if peaks else
                 '<div class="card meta" style="margin-top:12px">💾')
        h.append((f' · lowest free memory seen {min(lows):.0f} MB' if lows else "")
                 + (f' · <span class="c-BAD">{lowmem} run(s) skipped for low memory</span>' if lowmem else "") + '</div>')
    errs = [str(x) for x in as_list(d.get("errors")) if x]
    if errs:
        h.append(f'<div class="card warnline"><span class="st c-BAD">⚠ AI run errors</span> <span class="meta">{e("; ".join(errs)[:400])}</span></div>')
    return "".join(h)


RES_ICON = {"claude_5h": "🧠", "claude_week": "🧠", "ai_jobs_today": "🤖", "cloudflare_neurons": "🎨", "canopy": "🔎",
            "buffer_queue": "📮", "fal_credit": "🎬", "drive_space": "🛡", "ram": "💻", "youtube_quota": "▶", "awake": "⏰"}
RES_MAX_AGE_MIN = 30
_res_cache: dict = {}


def read_resources(s: dict) -> dict | None:
    """AK-86: the resource panel. The meters' own state file when fresh, else measured now (at most once a minute)."""
    root = s["root"]
    d, _ = _load_json(root / "data" / "state" / "resource_meters.json")
    pnl = d.get("panel") if isinstance(d, dict) else None
    at = parse_ts(str((pnl or {}).get("updated") or "")) if isinstance(pnl, dict) else None
    if isinstance(pnl, dict) and at and (s["now"] - at).total_seconds() <= RES_MAX_AGE_MIN * 60:
        return pnl
    c = _res_cache.get(str(root))
    if c and time.time() - c[0] < 60:
        return c[1]
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "agents"))
        import resource_meters
        pnl = resource_meters.collect(str(root))
    except Exception:
        pnl = pnl if isinstance(pnl, dict) else None      # an old panel, shown with its age, beats nothing
    _res_cache[str(root)] = (time.time(), pnl)
    return pnl


def _label_text(m: dict) -> str:
    lab = str(m.get("label") or "not yet checked")
    at = parse_ts(str(m.get("as_of") or ""))
    return f"measured {local(at)}" if lab == "measured" and at else lab


def claude_ring(m: dict, pace: float | None = None, title: str = "") -> str:
    """Used (solid) + available for building (light) + reserved for the business (dark), with a pace tick."""
    import math
    r, cx, cy, sw = 62, 80, 80, 16
    C = 2 * math.pi * r
    used = m.get("used")
    split = m.get("split") if isinstance(m.get("split"), dict) else {}
    res = num(split.get("reserved_for_business_pct"))
    known = isinstance(used, (int, float)) and m.get("label") not in ("not metered yet", "not yet checked")
    stale = bool(m.get("stale"))               # AK-86: an old reading is still shown, greyed, never as "?"
    arc = lambda start, pct, col, extra="": (
        f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{col}" stroke-width="{sw}" {extra}'
        f'stroke-dasharray="{C * max(0, pct) / 100:.1f} {C:.1f}" stroke-dashoffset="{-C * start / 100:.1f}" transform="rotate(-90 {cx} {cy})"/>')
    parts = [f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="var(--soft)" stroke-width="{sw}"'
             + ('' if known else ' stroke-dasharray="6 6"') + '/>']
    if known:
        u = max(0.0, min(100.0, float(used)))
        if res:
            parts.append(arc(100 - res, res, "var(--line)", 'opacity=".95" '))
            parts.append(arc(100 - res, 0.6, "var(--ink)"))
        parts.append(arc(0, u, "var(--faint)" if stale else "var(--live)" if u < 100 - res else "var(--partly)" if u < 95 else "var(--bad)"))
        mid = f'{100 - u:.0f}%'
    else:
        mid = "?"
    if pace is not None:
        a = math.radians(pace / 100 * 360 - 90)
        parts.append(f'<line x1="{cx + (r - 12) * math.cos(a):.1f}" y1="{cy + (r - 12) * math.sin(a):.1f}" '
                     f'x2="{cx + (r + 12) * math.cos(a):.1f}" y2="{cy + (r + 12) * math.sin(a):.1f}" stroke="var(--ink)" stroke-width="3">'
                     f'<title>{pace:.0f}% of the week has gone</title></line>')
    parts.append(f'<text x="{cx}" y="{cy + 4}" text-anchor="middle" style="font-size:28px;font-weight:700;fill:var(--ink)">{e(mid)}</text>'
                 f'<text x="{cx}" y="{cy + 24}" text-anchor="middle" style="font-size:11px;fill:var(--mute)">{"left" if known else ""}</text>')
    tip = (f'{m.get("name")}: ' + (f'{num(used):.0f}% used. ' if known else "not yet checked. ")
           + ("This reading is old, so the real figure may be higher. " if stale and known else "")
           + (f'The dark band, {res:.0f}%, is kept for the business; the light band, '
              f'{num(split.get("available_for_building_pct")):.0f}%, is free for building. ' if res else "")
           + str(m.get("scope") or ""))
    refill = parse_ts(str(m.get("next_refill") or ""))
    return (f'<figure class="card" data-tip="{e(tip)}" tabindex="0"><div class="meta">{e(title)}</div>'
            f'<svg viewBox="0 0 160 160" width="160" height="160" role="img" aria-label="{e(tip)}"'
            + (' style="opacity:.55"' if stale else "") + f'>{"".join(parts)}</svg>'
            + f'<figcaption class="meta">{e(str(m.get("display") or _label_text(m)))}'
            + (' · <b class="c-PARTLY">old reading</b>' if stale and known else "")
            + (f' · resets {e(local(refill))}' if refill else "") + '</figcaption></figure>')


def meter_row(m: dict) -> str:
    left = m.get("left_pct")
    lab = str(m.get("label") or "not yet checked")
    unknown = lab in ("not metered yet", "not yet checked") or not isinstance(left, (int, float))
    col = "var(--live)" if not unknown and left > 30 else "var(--partly)" if not unknown and left >= 10 else "var(--bad)"
    bar = ('<div class="mbar none"></div>' if unknown else f'<div class="mbar"><i style="width:{max(2, left):.0f}%;background:{col}"></i></div>')
    used, lim, unit = m.get("used"), m.get("limit"), str(m.get("unit") or "")
    fmt = lambda v: f"{v:,.2f}".rstrip("0").rstrip(".") if isinstance(v, float) else f"{v:,}" if isinstance(v, int) else "?"
    right = (lab if unknown else f'{fmt(used)} of {fmt(lim)} {unit}') + (" · estimate" if lab == "estimate" else "")
    refill = m.get("next_refill")
    rt = parse_ts(str(refill or ""))
    refill_txt = local(rt) if rt else str(refill or "")
    ub = m.get("used_by") if isinstance(m.get("used_by"), dict) else {}
    ub_txt = ", ".join(f'{k}: {v.get("runs") if isinstance(v, dict) else v}' for k, v in list(ub.items())[:8])
    more = "".join(f'<div>{lab_}: {e(str(val))}</div>' for lab_, val in (("Used by", ub_txt), ("Rule", m.get("rule")), ("Note", m.get("note")),
                                                                          ("Label", _label_text(m))) if val)
    return (f'<details class="mr"><summary class="mrow"><span>{RES_ICON.get(str(m.get("id")), "•")} {e(str(m.get("name") or "?"))}</span>{bar}'
            f'<span class="meta">{e(right)}' + (f'<br>refills {e(refill_txt)}' if refill_txt else "") + f'</span></summary><div class="more">{more}</div></details>')


def resources_block(s: dict) -> str:
    """Cost page: every limited resource, what is kept for the business, and what is waiting for room (AK-86)."""
    pnl = s["resources"] if "resources" in s else read_resources(s)
    if not isinstance(pnl, dict) or not isinstance(pnl.get("meters"), list):
        return f'<h2>Resources this week / month</h2><div class="card meta">{lbl("NOT YET CHECKED")} The resource meters could not be read.</div>'
    meters = [m for m in pnl["meters"] if isinstance(m, dict)]
    by = {m.get("id"): m for m in meters}
    upd = parse_ts(str(pnl.get("updated") or ""))
    low = pnl.get("mode") != "normal"
    h = [f'<h2>Resources this week / month <span class="meta">measured {ago_html(upd)}</span></h2>',
         f'<div class="rpill{" low" if low else ""}">{"⚠ Low-resource mode" if low else "✔ Business running normally"}</div>'
         + (f'<div class="meta" style="margin-top:4px">{e(str(pnl.get("why") or ""))}</div>' if low else "")]
    gov, _ = _load_json(s["root"] / "data" / "state" / "usage_governor.json")
    pace = (((gov or {}).get("usage") or {}).get("week_elapsed_pct") if isinstance(gov, dict) else None)
    rings = []
    if by.get("claude_5h"):
        rings.append(claude_ring(by["claude_5h"], None, "Claude · this 5 h"))
    if by.get("claude_week"):
        rings.append(claude_ring(by["claude_week"], num(pace) if isinstance(pace, (int, float)) else None, "Claude · this week"))
    if rings:
        v = (by.get("claude_5h") or {}).get("building_verdict") or {}
        verdict = str(v.get("verdict") or "")
        verdict = "" if verdict.lower() in ("unknown", "none") else verdict
        chip = {"go": "ok", "slow down": "warn", "stop": "bad"}.get(verdict, "blk")
        h.append(f'<div class="rings">{"".join(rings)}</div>'
                 f'<div class="chips"><span class="chip {chip}" data-tip="{e(str(v.get("why") or "not yet checked"))}" tabindex="0">'
                 f'🔨 Building: {e(verdict or "not yet checked")}</span>'
                 '<span class="meta">dark band: kept for the business · light band: free for building · line: how much of the week has gone</span></div>')
        jobs = by.get("ai_jobs_today") or {}
        ub = jobs.get("used_by") if isinstance(jobs.get("used_by"), dict) else {}
        if ub:
            h.append('<div class="meta" style="margin-top:6px">Claude use today by the business\'s own agents: '
                     + ", ".join(f'<b>{e(str(k))}</b> {e(str(v.get("runs") if isinstance(v, dict) else v))}' for k, v in ub.items())
                     + '. The rest is build sessions, your chats and the private project, which the account meter can\'t separate.</div>')
    rows = [m for m in meters if m.get("id") not in ("claude_5h", "claude_week")]
    h.append('<div class="card" style="margin-top:10px">' + "".join(meter_row(m) for m in rows) + '</div>')
    dfr = [x for x in as_list(pnl.get("deferred_today")) if isinstance(x, dict)]
    if dfr:
        h.append('<h2>Waiting for room · ' + str(len(dfr)) + '</h2><div class="card">' + "".join(
            f'<div class="wli"><span>🕒</span><span class="w"><b>{e(str(x.get("agent_id") or x.get("agent") or "?"))}</b> '
            f'{e(str(x.get("why") or x.get("reason") or ""))[:140]}</span><span class="meta">next window '
            f'{e(local(parse_ts(str(x.get("next_window") or x.get("next") or ""))) if parse_ts(str(x.get("next_window") or x.get("next") or "")) else str(x.get("next_window") or "?"))}</span></div>'
            for x in dfr[-10:]) + '</div>')
    else:
        h.append('<h2>Waiting for room</h2><div class="card meta">🕒 Nothing waiting.</div>')
    return "".join(h)


def page_cost(s: dict) -> str:
    c, led = s["canopy"], s["files"]["ledger"]
    h = ['<h1>Cost</h1>', resources_block(s), '<h2>Money and lookups</h2><div class="row">']
    segs = [(c["sampler"], "g1", f'{c["sampler"]} weekly sampler (logged)'),
            (c["other_logged"], "g2", f'{c["other_logged"]} other logged'),
            (c["unlogged_n"], "g3", f'≈{c["unlogged_n"]} Gate 1 testing, estimated from AK-8 (not logged)')]
    over = c["total"] + (SAMPLER_CAP - c["sampler"]) > CANOPY_FREE
    h.append(f'<figure class="card">{gauge(c["total"], CANOPY_FREE, segs, str(c["total"]), f"of {CANOPY_FREE} free · {c["month"]}")}'
             f'<figcaption>{budget_bar(c).split("</div>", 1)[1]}</figcaption>'
             + (f'<div class="meta" style="margin-top:8px"><span class="st c-PARTLY" data-tip="The sampler may use up to {SAMPLER_CAP} a month by its own count, '
                f'but cannot see the unlogged Gate 1 use. The free tier stops at 100 rather than billing, so this pauses work but costs nothing. '
                f'Whether Canopy counts by calendar month or from your signup date is not yet checked." tabindex="0">⚠ may run out this month ⓘ</span></div>' if over else "")
             + (f'<div class="meta">{lbl("NOT YET CHECKED")} request log unreadable</div>' if not s["db"]["ok"] else "")
             + '</figure>')
    h.append(f'<figure class="card">{gauge(c["sampler"], SAMPLER_CAP, [(c["sampler"], "g1", "logged sampler requests")], str(c["sampler"]), f"of {SAMPLER_CAP} sampler cap")}'
             f'<figcaption>Weekly rank sampler {lbl("LIVE", "Counted from the request log in archive.db")}'
             + (f' · {c["failed"]} failed (still counted)' if c["failed"] else "") + '</figcaption></figure>')
    if led:
        spent = sum(float(x.get("amount_usd") or 0) for x in led.get("spend", []))
        ceil = float(led.get("money_ceiling_usd", 0) or 0)
        h.append(f'<figure class="card">{gauge(spent, ceil or 1, [(spent, "g3", f"${spent:,.2f} spent")], f"${spent:,.0f}", f"spent · ceiling ${ceil:,.0f}")}'
                 f'<figcaption data-tip="{e(led.get("money_ceiling_note", ""))}" tabindex="0">Money, from the AK-8 ledger ⓘ</figcaption></figure>')
    else:
        h.append(f'<div class="card"><span class="st c-BAD">⚠ Ledger file unreadable</span> <span class="meta">({e(s["files"]["ledger_error"] or "missing")}). AK-8 in Jira is the record.</span></div>')
    h.append('</div>')
    if led:
        h.append('<h2>Accounts</h2><div class="row">')
        for a in led.get("accounts", []):
            h.append(f'<div class="card"><div style="font-weight:600">{e(a.get("name", ""))}</div><div class="hero" style="font-size:22px">${float(a.get("cost_usd") or 0):,.2f}</div>'
                     f'<div class="meta">{e(a.get("plan", ""))} · {tlink(a.get("ticket"))}</div></div>')
        h.append('</div><p class="meta">From data/ledger.json, a local copy of AK-8. If they disagree, AK-8 wins.</p>')
    h.append(usage_block(s))
    h.append(spend_block(s))
    h.append(ai_usage_block(s))
    h.append(work_feed(s, area="cost", limit=4, title="Cost: work & fixes"))
    return "".join(h)


RENDER = {"today": page_today, "needs": page_needs, "workflow": page_workflow, "agents": page_agents, "books": page_books, "business": page_business,
          "niches": page_niches, "marketing": page_marketing, "cost": page_cost}



def render(page: str, s: dict, flash: str = "", key: str = "") -> str:
    try:
        body = (page_today(s, flash) if page == "today" else page_needs(s, flash) if page == "needs"
                else flash + page_book(s, key) if page == "book"
                else page_agent(s, key) if page == "agent"
                else flash + RENDER[page](s))
    except Exception as ex:  # one broken page must not take the whole dashboard down
        body = (f'<h1>This page hit an error</h1><div class="card warn">{e(type(ex).__name__)}: {e(str(ex))}</div>'
                '<p>The other pages still work. Tell Claude what you see here.</p>')
    here = {"book": "books", "agent": "agents"}.get(page, page)
    nav = "".join(f'<a href="/{k}" class="{"on" if k == here else ""}">{v}</a>' for k, v in PAGES)
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta http-equiv="refresh" content="300"><title>KDP Business</title><style>{CSS}</style></head><body>'
            f'<header><div class="top"><span class="brand">KDP Business<small>colouring books</small></span>'
            f'<span class="fresh">Read from real state {e(local(s["now"]))} ({ago_html(s["now"])}) · refreshes every 5 min'
            + (' · <b class="c-PARTLY" title="The dashboard was updated. It restarts itself within 5 minutes to show the new version.">⟳ new version loading</b>' if code_is_stale() else "")
            + f'</span></div><nav>{nav}</nav></header>'
            f'<main>{fresh_strip(s, here)}{body}</main><script>{AGO_JS}</script></body></html>')


# --------------------------------------------------------------------------
# Server and launcher
# --------------------------------------------------------------------------

_last_state: dict = {}  # the state behind the last page shown, so Send/Done answers fast

# AK-82 speed: every page used to re-read every file, ask git and Task Scheduler, and sometimes Jira, on every
# click (0.5-6 s). Now one snapshot of all the state is kept. A click is answered from it at once; when it is
# older than SNAP_FRESH_S a fresh one is built in the background (one at a time), so the next click shows it.
# After the owner saves an answer the snapshot is rebuilt before her page reloads, so her click always shows.
# The page header says when the snapshot was read, so "updated X ago" stays true.
SNAP_FRESH_S = 20
SNAP_MAX_S = 600            # older than this (laptop asleep, nobody looking): the page waits for the rebuild...
SNAP_WAIT_S = 5.0           # ...but never longer than this (AK-133); then the old snapshot answers, age shown
_snap: dict = {"s": None, "at": 0.0, "id": 0, "busy": False}
_snap_lock = threading.Lock()
_html: dict = {}            # (snapshot id, page, key, query) -> rendered bytes


PREWARM = ("today", "needs", "agents", "books", "marketing", "cost")


def _rebuild(root: Path, allow_jira: bool, prewarm: bool = False) -> dict:
    s = collect(root, allow_jira)
    with _snap_lock:
        _snap.update(s=s, at=time.time(), id=_snap["id"] + 1)
        _html.clear()
    if prewarm:                                       # background only: the pages she clicks most are ready
        for pg in PREWARM:
            try:
                cached_page(pg, "", {}, lambda pg=pg: render(pg, dict(s, q={})))
            except Exception:
                pass
    return s


def _start_rebuild(root: Path, allow_jira: bool) -> threading.Thread | None:
    """One background rebuild at a time. Returns its thread, or None when one is already running."""
    with _snap_lock:
        if _snap["busy"]:
            return None
        _snap["busy"] = True

    def run():
        try:
            _rebuild(root, allow_jira, prewarm=True)
        except Exception:
            pass                      # the old snapshot stays; its time in the header says how old it is
        finally:
            _snap["busy"] = False
    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th


def snapshot(root: Path, allow_jira: bool) -> dict:
    """The current state for a page. Fast: built in the background except when there is none.

    AK-133: a very old snapshot (laptop asleep, nobody looking) is rebuilt in the background and the page waits up
    to SNAP_WAIT_S for it. A rebuild takes 7-16 s on a busy laptop, so waiting for all of it made pages time out
    (Truth Auditor: /today, /needs, /workflow "no answer in 10 s"). If it is not ready in time the old snapshot
    answers, and the header shows how old it is, counted live in the browser, plus a "refreshing" note."""
    age = time.time() - _snap["at"]
    if _snap["s"] is None:
        return _rebuild(root, allow_jira)
    if age > SNAP_FRESH_S:
        _start_rebuild(root, allow_jira)
        if age > SNAP_MAX_S:
            t0 = time.time()
            while _snap["busy"] and time.time() - t0 < SNAP_WAIT_S:
                time.sleep(0.05)
    return _snap["s"]


def invalidate() -> None:
    """Something the owner did changed the state: the next page is built fresh."""
    with _snap_lock:
        _snap["at"] = 0.0
        _snap["s"] = None
        _html.clear()


def cached_page(page: str, key: str, q: dict, make) -> bytes:
    """One rendered page per snapshot (and per filter). Rendering is not repeated for the same snapshot."""
    k = (_snap["id"], page, key, tuple(sorted((a, tuple(b)) for a, b in q.items())))
    hit = _html.get(k)
    if hit is None:
        hit = make().encode()
        if len(_html) > 60:
            _html.clear()
        _html[k] = hit
    return hit


def make_handler(root: Path, allow_jira: bool):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path.strip("/") or "today"
            if path == "health":
                body, ctype, code = f'{MARKER} code={"stale" if code_is_stale() else "current"}'.encode(), "text/plain", 200
            elif path == "file":
                fp = allowed_file(root, urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("p", [""])[0])
                if fp is not None:
                    return self.send_file(fp)
                body, ctype, code = b"not found", "text/plain", 404
            elif path.startswith("doc/"):
                name = re.sub(r"[^a-z0-9_-]", "", path[4:].lower())
                fp = (HERE if not (root / "docs").is_dir() else root) / "docs" / f"{name}.md"
                if name and fp.is_file():
                    body, ctype, code = fp.read_bytes(), "text/plain; charset=utf-8", 200
                else:
                    body, ctype, code = b"not found", "text/plain", 404
            elif path == "thumb":
                qq = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                fp = allowed_file(root, qq.get("p", [""])[0])
                if fp is not None:
                    return self.send_file(thumb_file(root, fp, qq.get("w", ["360"])[0]))
                body, ctype, code = b"not found", "text/plain", 404
            elif path.startswith("agent/"):
                key = urllib.parse.unquote(path[6:])
                s_ = snapshot(root, allow_jira)
                body, ctype, code = cached_page("agent", key, {}, lambda: render("agent", s_, key=key)), \
                    "text/html; charset=utf-8", 200
            elif path.startswith("book/"):
                key = urllib.parse.unquote(path[5:])
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                s_ = snapshot(root, allow_jira)
                body, ctype, code = cached_page("book", key, q, lambda: render("book", s_, flash_html(q), key=key)), \
                    "text/html; charset=utf-8", 200
            elif path in RENDER:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                s0 = snapshot(root, allow_jira)
                _last_state["s"] = s0
                s_ = dict(s0, q=q)                        # the filters are this request's own, never shared
                body, ctype, code = cached_page(path, "", q, lambda: render(path, s_, flash_html(q))), \
                    "text/html; charset=utf-8", 200
            else:
                body, ctype, code = b"Not found. Try /today", "text/plain", 404
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def send_file(self, fp: Path):
            """Stream a file in 64 KB pieces, honouring a single 'Range: bytes=a-b' so videos can seek."""
            size = fp.stat().st_size
            start, end, code = 0, size - 1, 200
            m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range") or "")
            if m and size:
                a, b_ = m.group(1), m.group(2)
                if a:
                    start, end = int(a), min(int(b_) if b_ else size - 1, size - 1)
                elif b_:
                    start, end = max(0, size - int(b_)), size - 1
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
            self.send_response(code)
            self.send_header("Content-Type", MEDIA[fp.suffix.lower()])
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                with open(fp, "rb") as fh:
                    fh.seek(start)
                    left = end - start + 1
                    while left > 0:
                        chunk = fh.read(min(65536, left))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
            except (ConnectionError, OSError):
                pass  # the browser stopped reading (normal when a video seeks)

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path.strip("/")
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            origin = self.headers.get("Origin")
            port = self.server.server_port
            host_ok = not origin or origin in (f"http://{HOST}:{port}", f"http://localhost:{port}")
            if path not in ("reply", "open", "away") or not 0 <= n <= 20000 or not host_ok:
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            f = urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", errors="replace"))
            g = lambda k: (f.get(k) or [""])[0]
            back = self.headers.get("Referer") or "/today"
            back = urllib.parse.urlparse(back).path or "/today"
            if path == "away":
                err = None if g("t") == FORM_TOKEN else "This page was out of date. Please try again."
                if not err:
                    try:
                        write_away(root, g("away") == "1")
                        invalidate()
                    except OSError as ex:
                        err = f"Could not save away mode ({type(ex).__name__})."
                self.send_response(303)
                self.send_header("Location", "/today" + ("?" + urllib.parse.urlencode({"err": err}) if err else ""))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path == "open":
                err = open_folder(root, g("p")) if g("t") == FORM_TOKEN else "This page was out of date. Please try again."
                self.send_response(303)
                self.send_header("Location", back + ("?" + urllib.parse.urlencode({"err": err}) if err else ""))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if g("t") != FORM_TOKEN:
                err = "This page was out of date, so nothing was saved. It has been reloaded: please try again."
            else:
                try:
                    s_ = _last_state.get("s")
                    if not s_ or not any(x["id"] == g("id") or any(y["id"] == g("id") for y in x.get("also", [])) for x in s_["needs"]):
                        s_ = collect(root, allow_jira)
                    if g("post"):
                        s_ = with_reply_need(s_, g("id"))
                        err, text = post_reply_text(s_, g("id"), g("post"), g("act"), g("text"))
                        if not err:
                            err = save_reply(root, s_, g("id"), text, False, background=True)
                    elif g("choice"):
                        n_ = next((x for x in s_["needs"] if x["id"] == g("id")), None)
                        if n_ is None or g("choice") not in need_choices(n_):
                            err = "That choice isn't one of this card's options. Nothing was saved."
                        else:
                            err = save_reply(root, s_, g("id"), g("choice"), False, background=True)
                    else:
                        err = save_reply(root, s_, g("id"), g("text"), g("done") == "1", background=True)
                except OSError as ex:
                    err = f"Could not save your answer ({type(ex).__name__}). Earlier answers are untouched."
            q = urllib.parse.urlencode({"err": err} if err else {"saved": g("id")})
            invalidate()                                  # her answer shows on the page she lands on
            self.send_response(303)
            if g("post") and g("back") == "/today":
                self.send_header("Location", f"/today?{q}")
            elif g("post"):
                self.send_header("Location", f"/marketing?{q}#{post_anchor(g('post'))}")
            else:
                self.send_header("Location", f"/needs?{q}" + ("" if err else f"#n-{urllib.parse.quote(g('id'))}"))
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass
    return H


def with_reply_need(s: dict, need_id: str) -> dict:
    """The reviewer's reply-only asks (veto, explicit OK) may not be listed in a needs file;
    give the reply route a stand-in so the same secret, repeat and Jira rules apply."""
    if need_id not in (VETO_NEED_ID, ESCALATE_NEED_ID) or any(
            n["id"] == need_id or any(x["id"] == need_id for x in n.get("also", [])) for n in s["needs"]):
        return s
    stand_in = {"id": need_id, "agent": "g6_content_reviewer", "agent_name": "Content Reviewer", "ticket": "AK-57",
                "what": "Tomorrow's posts: stop any you don't want" if need_id == VETO_NEED_ID
                else "Posts the reviewer won't send without your OK", "also": [], "done": False}
    return {**s, "needs": s["needs"] + [stand_in]}


def post_reply_text(s: dict, need_id: str, post_id: str, act: str, text: str) -> tuple[str | None, str]:
    """The answer text for one post. The post must really be in a gallery; the wording is built here, not taken from the form."""
    win, esc = veto_post_ids(read_veto(s["root"])["doc"])
    if need_id == POSTS_NEED_ID:
        known = {p["id"] for b in s["books"] for mk in [read_marketing(s, b)] if mk for p in mk["posts"]}
    elif need_id == VETO_NEED_ID:
        known = win
    elif need_id == ESCALATE_NEED_ID:
        known = esc | win
    else:
        return "That button belongs to a different ask. Nothing was saved.", ""
    if post_id not in known:
        return "That post is no longer in the list. Nothing was saved.", ""
    if act == "stop":
        return None, f"[{post_id}] Stop"
    if act == "approve":
        return None, f"[{post_id}] Approved"
    if act == "change":
        if not text.strip():
            return "Type what should change, then press Send.", ""
        return None, f"[{post_id}] Change: {text.strip()[:2000]}"
    return "Unknown button. Nothing was saved.", ""


def flash_html(q: dict) -> str:
    if q.get("err"):
        return f'<div class="flash bad">⚠ {e(q["err"][0][:300])}</div>'
    if q.get("saved") and q["saved"][0] == VETO_NEED_ID:
        return '<div class="flash ok">⏸ Stopped. That post will not go out; the reviewer records it.</div>'
    if q.get("saved") and q["saved"][0] in (POSTS_NEED_ID, ESCALATE_NEED_ID):
        return '<div class="flash ok">✓ Saved. The Content Writer reads it from your answers.</div>'
    if q.get("saved"):
        return '<div class="flash ok">✓ Saved. Claude reads it from data/inbox/replies.jsonl and the ticket.</div>'
    return ""


def allowed_file(root: Path, rel: str) -> Path | None:
    """Book files only: images, PDFs, videos and text under examples/ or out/, nothing else."""
    try:
        p = (root / rel).resolve()
        if (MEDIA.get(p.suffix.lower()) and p.is_file() and p.stat().st_size < 300_000_000
                and any(p.is_relative_to((root / d).resolve()) for d in ("examples", BOOK_HOME))):
            return p
    except (OSError, ValueError):
        pass
    return None


THUMB_DIR = ("out", ".thumbs")


def thumb_url(rel: str, w: int = 360) -> str:
    """A small copy of a picture for a card. The full picture stays one click away (file_url)."""
    return "/thumb?" + urllib.parse.urlencode({"p": rel, "w": w})


def thumb_file(root: Path, src: Path, w: str) -> Path:
    """A JPEG at most w px wide, made once per picture version and kept in out/.thumbs. The original on any error."""
    try:
        w_ = max(80, min(1200, int(w)))
        if src.suffix.lower() not in IMG_EXT:
            return src
        st = src.stat()
        key = __import__("hashlib").sha1(f"{src}|{st.st_mtime_ns}|{st.st_size}|{w_}".encode()).hexdigest()[:20]
        out = root.joinpath(*THUMB_DIR) / f"{key}.jpg"
        if out.is_file():
            return out
        from PIL import Image
        with Image.open(src) as im:
            im.draft("RGB", (w_, w_ * 3))           # JPEG: decode small, so memory stays low
            im.thumbnail((w_, w_ * 3))
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_suffix(".tmp")
            im.convert("RGB").save(tmp, "JPEG", quality=78, optimize=True)
            os.replace(tmp, out)
        return out
    except Exception:
        return src


def serve_file(root: Path, rel: str) -> tuple[bytes, str, int]:
    p = allowed_file(root, rel)
    if p is None:
        return b"not found", "text/plain", 404
    return p.read_bytes(), MEDIA[p.suffix.lower()], 200


def ours_running(port: int) -> bool | None:
    """True: our dashboard answers. False: port free. None: something else holds it."""
    try:
        with urllib.request.urlopen(f"http://{HOST}:{port}/health", timeout=2) as r:
            return r.read().decode(errors="replace").strip().startswith(MARKER) or None
    except urllib.error.HTTPError:
        return None
    except (urllib.error.URLError, OSError):
        with socket.socket() as so:
            so.settimeout(1)
            return None if so.connect_ex((HOST, port)) == 0 else False


def tell(msg: str) -> None:
    print(msg)  # no-op under pythonw, where there is no console
    if os.name == "nt" and sys.stdout is None:  # started from the shortcut: show a box instead
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, msg, "KDP dashboard", 0x30)
        except Exception:
            pass


def launch(root: Path, port: int, allow_jira: bool) -> int:
    state = ours_running(port)
    url = f"http://{HOST}:{port}/today"
    if state is None:
        tell(f"Port {port} is in use by something else, so the KDP dashboard cannot start. Tell Claude.")
        return 1
    if state is False:
        exe = Path(sys.executable)
        w = exe.with_name("pythonw.exe")
        args = [str(w if w.exists() else exe), str(Path(__file__).resolve()), "--root", str(root), "--port", str(port)]
        if not allow_jira:
            args.append("--no-jira")
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                 | getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0
        p = subprocess.Popen(args, creationflags=flags, close_fds=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        try:
            (HERE / "data").mkdir(exist_ok=True)
            (HERE / "data" / "dashboard.pid").write_text(str(p.pid))
        except OSError:
            pass
        for _ in range(40):
            time.sleep(0.25)
            if ours_running(port):
                break
        else:
            tell("The KDP dashboard did not start within 10 seconds. Tell Claude.")
            return 1
    webbrowser.open(url)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="KDP business dashboard")
    ap.add_argument("--root", type=Path, default=HERE, help="project folder to read state from")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--open", action="store_true", help="start the server if needed and open the browser")
    ap.add_argument("--render", choices=list(RENDER), help="print one page's HTML and exit")
    ap.add_argument("--no-jira", action="store_true", help="never call Jira; use the snapshot")
    ap.add_argument("--sync-replies", action="store_true", help="copy the owner's saved answers to Jira, then exit")
    a = ap.parse_args()
    if a.port == 8765:
        print("8765 is the private dashboard's port. Use another.")
        return 2
    root = a.root.resolve()
    if a.sync_replies:
        sync = sync_replies(root, read_env(root), limit=100)
        left = sum(1 for v in sync.values() if v.get("status") == "queued")
        print(f"{len(sync)} answers known; {left} still waiting for Jira.")
        return 0 if not left else 1
    if a.render:
        sys.stdout.reconfigure(encoding="utf-8")
        print(render(a.render, collect(root, not a.no_jira)))
        return 0
    if a.open:
        return launch(root, a.port, not a.no_jira)
    srv = ThreadingHTTPServer((HOST, a.port), make_handler(root, not a.no_jira))
    threading.Thread(target=lambda: _rebuild(root, not a.no_jira, prewarm=True), daemon=True).start()   # ready before the first click
    print(f"KDP dashboard on http://{HOST}:{a.port}/  (reading {root})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
