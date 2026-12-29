"""Incident replays for the Supervisor (AK-77).

Each function re-creates one real incident in a throw-away folder, runs the Supervisor's checks on it, and
then runs them again on a healthy copy. It returns
    {"expected": [check ids that must fire], "caught": [those that did], "false_alarms": [fired on the healthy copy]}
An incident is only "closed" when its replay shows every expected check firing and no false alarm
(g0_supervisor.cmd_replay writes data/supervisor/proofs.json). The same functions are the test suite.
Nothing here touches the real Task Scheduler, the network or the live data. Stdlib only.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import g0_supervisor as sv  # noqa: E402
import kdp_tasks  # noqa: E402

NOW = dt.datetime(2026, 11, 13, 14, 0, tzinfo=dt.timezone.utc)


def ago(hours: float) -> str:
    return (NOW - dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def put(root: Path, rel: str, data) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return p


def task(root: Path, **kw) -> dict:
    t = {"no_start_on_battery": False, "stop_on_battery": False, "start_when_available": True, "wake_to_run": True,
         "enabled": True, "command": str(put(root, "python/pythonw.exe", "")), "arguments": f'"{root}\\tools\\agents\\g6_runner.py" daily',
         "workdir": str(root), "registered": ago(100), "triggers": [], "state": "Ready", "last_result": 0, "last_run": ago(2),
         "next_run": None, "exists": True, "error": None, "read_at": ago(0), "logon_type": "S4U", "priority": 4}
    t.update(kw)
    return t


def fleet(root: Path, t: dict, last_run_h: float = 2, extra_agent: bool = False) -> tuple[dict, dict]:
    """A one-task fleet: 'KDP Marketing coordinator' runs g6_runner.py, which imports g6_worker."""
    put(root, "tools/agents/g6_runner.py", "import g6_worker\n")
    put(root, "tools/agents/g6_worker.py", "x = 1\n")
    put(root, "data/state/g6_runner.json", {"last_run": ago(last_run_h)})
    put(root, "data/state/g6_worker.json", {"last_run": ago(last_run_h)})
    if extra_agent:                                            # built, has a status file, but nothing leads to it
        put(root, "tools/agents/g6_orphan.py", "y = 2\n")
        put(root, "data/state/g6_orphan.json", {"last_run": None})
    reg = {"tasks": {"KDP Marketing coordinator": {"max_gap_h": 14, "evidence": [{"state": "g6_runner"}], "rerun": "never",
                                                   "critical": False, "installer": "tools/install_marketing_schedule.ps1"}},
           "on_demand": {}, "limits": {"quarantine_after_failures": 3, "quarantine_window_h": 24}}
    return reg, {"tasks": {"KDP Marketing coordinator": t}}


def fired(findings: list[dict]) -> list[str]:
    return sorted({f["check"] for f in findings if f["status"] == "fail" and f.get("mode", "live") == "live"})


def with_root(fn):
    def wrapper():
        root = Path(tempfile.mkdtemp(prefix="sup_replay_"))
        try:
            return fn(root)
        finally:
            shutil.rmtree(root, ignore_errors=True)
    wrapper.__name__, wrapper.__doc__ = fn.__name__, fn.__doc__
    return wrapper


def fleet_checks(root: Path, reg: dict, cache: dict) -> list[dict]:
    return (sv.check_deadman(root, reg, cache, {}, NOW) + sv.check_tasks(root, reg, cache, {}, NOW)
            + sv.check_wiring(root, reg, cache))


@with_root
def inc_01(root: Path) -> dict:
    """Tasks silently skipped on battery: the default setting was on, Windows refused the start, nothing ran."""
    reg, cache = fleet(root, task(root, no_start_on_battery=True, stop_on_battery=True, last_result=kdp_tasks.BLOCKED,
                                  last_run=ago(20)), last_run_h=20)
    caught = fired(fleet_checks(root, reg, cache))
    reg, cache = fleet(root, task(root))
    return {"expected": ["deadman", "result-code", "task-settings"], "caught": caught, "false_alarms": fired(fleet_checks(root, reg, cache))}


@with_root
def inc_02(root: Path) -> dict:
    """The scheduled Python was missing libraries: an agent imports something that Python cannot load."""
    put(root, "tools/agents/g6_runner.py", "import json\nimport kdp_lib_that_is_not_installed\n")
    libs = sv.third_party_imports(root)
    caught = fired(sv.check_imports(sys.executable, libs))
    put(root, "tools/agents/g6_runner.py", "import json\nimport os\n")
    return {"expected": ["preflight-imports"], "caught": caught,
            "false_alarms": fired(sv.check_imports(sys.executable, sv.third_party_imports(root)))}


def _usage(root: Path, bad: int, good: int, free: int) -> None:
    rows = [{"agent_id": "g6_content_reviewer", "status": "low_memory", "at": ago(1 + i * 0.5), "free_mb_before": free + i} for i in range(bad)]
    rows += [{"agent_id": "g6_content_reviewer", "status": "ok", "at": ago(1 + i * 0.5), "free_mb_before": free + 400} for i in range(good)]
    put(root, "data/ai_usage.jsonl", "\n".join(json.dumps(r) for r in rows) + "\n")


@with_root
def inc_03(root: Path) -> dict:
    """The AI memory floor was 4x too high: 25 of 27 jobs skipped for 'low memory' against a 1500 MB floor."""
    checks = json.loads((sv.REPO / "data" / "supervisor" / "checks.json").read_text(encoding="utf-8"))["checks"]
    mine = [c for c in checks if c["id"] in ("ai-skip-rate", "ai-floor-vs-observed")]

    def run() -> list[str]:
        return sorted(c["id"] for c in mine if sv.run_one(root, c, NOW)[0] == "fail")
    put(root, "data/ai_config.json", {"min_free_mb": 1500})
    _usage(root, bad=25, good=2, free=380)
    caught = run()
    put(root, "data/ai_config.json", {"min_free_mb": 750})
    _usage(root, bad=1, good=26, free=900)
    return {"expected": ["ai-floor-vs-observed", "ai-skip-rate"], "caught": caught, "false_alarms": run()}


@with_root
def inc_08(root: Path) -> dict:
    """KDP's 'your book is live' link was hidden in a redirect: a parser that does not unwrap it finds no ASIN."""
    check = {"id": "kdp-link-unwrap", "kind": "replay_yields", "params": {"replay": "amazon_redirect"}}
    broken = sv.run_one(root, check, NOW, impl=lambda url: url)[0]          # the parser as it was on 12 Nov
    healthy = sv.run_one(root, check, NOW)[0]                               # the parser as it is now
    return {"expected": ["kdp-link-unwrap"], "caught": ["kdp-link-unwrap"] if broken == "fail" else [],
            "false_alarms": ["kdp-link-unwrap"] if healthy != "pass" else []}


@with_root
def inc_10(root: Path) -> dict:
    """Built but never triggered: an agent no scheduled task leads to, and a task that was set up and never ran."""
    reg, cache = fleet(root, task(root, last_result=kdp_tasks.NEVER_RAN, last_run=None, registered=ago(60)), extra_agent=True)
    put(root, "data/state/g6_runner.json", {"last_run": None})
    caught = fired(fleet_checks(root, reg, cache))
    shutil.rmtree(root / "data")
    shutil.rmtree(root / "tools")
    reg, cache = fleet(root, task(root))
    return {"expected": ["never-ran", "wiring"], "caught": caught, "false_alarms": fired(fleet_checks(root, reg, cache))}


@with_root
def inc_11(root: Path) -> dict:
    """A task that should exist is not in Task Scheduler at all (its installer was never run)."""
    reg, cache = fleet(root, {"name": "KDP Marketing coordinator", "exists": False, "error": "last result: ERROR: The system cannot find the file specified.",
                              "read_at": ago(0)})
    caught = fired(sv.check_tasks(root, reg, cache, {}, NOW))
    reg, cache = fleet(root, task(root))
    return {"expected": ["task-settings"], "caught": caught, "false_alarms": fired(fleet_checks(root, reg, cache))}


def _posts(root: Path, events: list[tuple[str, str, float, dict]], text: str = "A cosy page to colour tonight.") -> None:
    """events: (post_id, event, hours ago, extra). Each post also gets copy and the book its facts."""
    import g0_supervisor_posts  # noqa: F401
    put(root, "out/cottage-kitchen/concept.json", {"title": "Cottage Kitchen", "subtitle": "A cosy cottage kitchen coloring book for adults",
                                                    "niche_keyword": "cottage kitchen coloring book", "theme": "cottage kitchen",
                                                    "description": "Fifty cosy cottage kitchen scenes to colour.",
                                                    "keywords": ["herb garden coloring book"]})
    posts, rows = [], []
    for pid, event, h, extra in events:
        _, platform, day, _ = pid.split(":")
        posts.append({"post_id": pid, "platform": platform, "date": day, "text": text, "title": None, "asset_path": "pins\\pin_01.jpg"})
        rows.append({"post_id": pid, "event": "planned", "at": ago(h + 1), "text": text, "title": None})
        rows.append({"post_id": pid, "event": event, "at": ago(h), **extra})
    put(root, "out/cottage-kitchen/marketing/posts/posts.json", {"posts": posts})
    put(root, "data/g6/post_ledger.jsonl", "\n".join(json.dumps(r) for r in rows) + "\n")
    put(root, ".env", "G6_SITE_BASE_URL=https://www.example.test\n")


def _post_checks(root: Path, fetch) -> list[str]:
    import g0_supervisor_posts as pm
    return fired(pm.run_checks(root, {}, NOW, fetch=fetch))


@with_root
def inc_04(root: Path) -> dict:
    """Post media was never published: the file answers 404, and a failed post was recorded as final and left.
    AK-226: the 404 post is one already handed to Buffer. A post still only planned has its media deployed and
    confirmed by the coordinator just before sending (AK-114), so the media check no longer looks at it."""
    _posts(root, [("cottage-kitchen:pinterest:2026-11-14:01", "scheduled", 5, {"remote_id": "b1"}),
                  ("cottage-kitchen:instagram:2026-11-13:02", "failed", 6, {"kind": "media", "why": "media URL returned 404"})])
    put(root, "data/g6/outcomes.json", {"checked_at": ago(1), "ok": True})
    caught = _post_checks(root, lambda url: 404)
    _posts(root, [("cottage-kitchen:pinterest:2026-11-14:01", "scheduled", 5, {"remote_id": "b1"})])
    put(root, "data/g6/outcomes.json", {"checked_at": ago(1), "ok": True})
    return {"expected": ["post-failed", "post-media"], "caught": caught, "false_alarms": _post_checks(root, lambda url: 200)}


@with_root
def inc_05(root: Path) -> dict:
    """Wrong book facts reached approved posts: a post about to go out calls the book a herb garden book."""
    ev = [("cottage-kitchen:pinterest:2026-11-14:01", "scheduled", 5, {})]
    _posts(root, ev, text="Cottage Kitchen is a herb garden coloring book for slow evenings.")
    put(root, "data/g6/outcomes.json", {"checked_at": ago(1), "ok": True})
    caught = _post_checks(root, lambda url: 200)
    _posts(root, ev, text="Cottage Kitchen is a cottage kitchen coloring book for slow evenings.")
    put(root, "data/g6/outcomes.json", {"checked_at": ago(1), "ok": True})
    return {"expected": ["post-facts"], "caught": caught, "false_alarms": _post_checks(root, lambda url: 200)}


@with_root
def inc_06(root: Path) -> dict:
    """Buffer outcomes never synced back: posts handed over days ago, still 'scheduled', and nobody asked Buffer."""
    _posts(root, [("cottage-kitchen:instagram:2026-11-11:01", "scheduled", 50, {"remote_id": "x"})])
    caught = _post_checks(root, lambda url: 200)
    _posts(root, [("cottage-kitchen:instagram:2026-11-11:01", "sent", 40, {"note": "confirmed by Buffer"}),
                  ("cottage-kitchen:instagram:2026-11-14:02", "scheduled", 3, {"remote_id": "y"})])
    put(root, "data/g6/outcomes.json", {"checked_at": ago(1), "ok": True})
    return {"expected": ["post-outcome"], "caught": caught, "false_alarms": _post_checks(root, lambda url: 200)}


@with_root
def inc_07(root: Path) -> dict:
    """The backup was authorised on a wrong Google account instead of the business one."""
    import g0_supervisor_posts as pm
    bad = fired(pm.check_identity(root, {"Nightly backup (Google Drive)": lambda r: ("someone.personal@gmail.com", None)}))
    good = fired(pm.check_identity(root, {"Nightly backup (Google Drive)": lambda r: (pm.BUSINESS_EMAIL, None)}))
    return {"expected": ["identity"], "caught": bad, "false_alarms": good}


@with_root
def inc_15(root: Path) -> dict:
    """A night restart stopped every task: they were set to run only when the owner is signed in."""
    reg, cache = fleet(root, task(root, logon_type="InteractiveToken", priority=7))
    caught = fired(sv.check_tasks(root, reg, cache, {}, NOW))
    reg, cache = fleet(root, task(root))
    return {"expected": ["task-logon"], "caught": caught, "false_alarms": fired(fleet_checks(root, reg, cache))}


@with_root
def inc_16(root: Path) -> dict:
    """AK-192, 9 Dec: no KDP task could wake the PC; while it slept nothing ran and posts expired."""
    reg, cache = fleet(root, task(root, wake_to_run=False))
    caught = fired(sv.check_tasks(root, reg, cache, {}, NOW))
    reg, cache = fleet(root, task(root))
    return {"expected": ["task-logon"], "caught": caught, "false_alarms": fired(fleet_checks(root, reg, cache))}


REPLAYS = {"INC-16": inc_16, "INC-15": inc_15, "INC-04": inc_04, "INC-05": inc_05, "INC-06": inc_06, "INC-07": inc_07, "INC-11": inc_11, "INC-01": inc_01, "INC-02": inc_02, "INC-03": inc_03, "INC-08": inc_08, "INC-10": inc_10}
