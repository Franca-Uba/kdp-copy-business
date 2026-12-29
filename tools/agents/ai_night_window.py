#!/usr/bin/env python3
"""AI night window (AK-70): run the AI jobs while the laptop is quiet, 03:30-07:00.

In the daytime this 7.8 GB laptop rarely has the memory for a headless `claude -p` job (Claude
desktop, Chrome, ChatGPT and the private system are open), so the AI Content Reviewer skipped
almost every post. This runs after the 03:00 Drive backup and finishes before the 07:30 marketing
run, which needs the reviewer's verdicts:

  0. AK-131: Writer: rewrite what the reviewer sent back (its current verdicts; one round per post),
     every run, night or catch-up, so a round takes an hour, not a day.
  1. Reviewer: judge every post due in the next 48 h that has no AI verdict yet. Verdicts go to the
     reviewer's own cache (data/g6/ai_reviews.jsonl). Nothing else is written (write=False): the
     07:30 run builds the veto queue from them as usual, and no deadline moves.
  2. AK-60 writer pilot, once (examples/ai_writer_pilot): it records its own outcome, report and
     Jira comment. Retried on later nights if memory or the cap stopped it (at most 3 tries).
  3. If the pilot rewrote posts, one more reviewer pass judges the new words.

Every job still goes through ai_runtime.run_job: one claude at a time (lock), the daily caps
(40 runs / $2 list-price), the memory guard and the kill-guard on our own process only. Skipped
work is retried within the window: while memory is short it waits (checks every minute), and a
pass that is short of memory is repeated. It stops at 07:00 whatever happens.

Catch-up (AK-92). The same task also fires when the laptop wakes from sleep (System event
Power-Troubleshooter 1) and every hour. Outside 03:30-07:00 a run is a short catch-up: reviewer
passes only (the pilot stays a night job), at most CATCHUP_MIN minutes, and it starts only while
memory is above the floor. If memory is short it probes a few times and then leaves the posts for the
next wake or hourly run, without starting a job, so a skip costs nothing and is not logged as a
failed check. That is how posts the night missed (laptop asleep at 03:30, or low memory) are
judged later the same day instead of waiting for the owner's OK.

State: data/state/ai_night_window.json (also summarised on the Cost page via ai_usage_summary.json).

  python tools/agents/ai_night_window.py run [--force] [--root R]   # --force: ignore the clock
  (AK-180: `run` does the work in a child process and kills it, with everything it started, past
   hard_limit_s: CATCHUP_MIN+10 min for a catch-up, the 07:00 deadline+10 for the night.)
  python tools/agents/ai_night_window.py status [--root R]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import time
import traceback

AGENTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(AGENTS_DIR))
for _p in (AGENTS_DIR, os.path.join(REPO, "tools"), os.path.join(REPO, "examples", "ai_writer_pilot")):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import ai_runtime as AI  # noqa: E402

AGENT_ID = "ai_night_window"
TICKET = "AK-70"
START = dt.time(3, 30)
DEADLINE = dt.time(7, 0)
HORIZON_H = 48
POLL_S = 60                 # memory check while waiting
RETRY_S = 120               # pause before repeating a pass that could not finish
PILOT_TRIES = 3
TASK_NAME = "KDP AI night window"
REWRITE_BUDGET_S = 900     # AK-131: the writer's share of one run (the reviewer pass after it needs time too)
CATCHUP_MIN = 40            # a catch-up run stops after this long (the next one starts within the hour)
CATCHUP_MEM_CHECKS = 3      # memory probes (POLL_S apart) before a catch-up leaves it to the next run
# AK-180: a hard wall clock on the whole run. 7 Dec: the 19:48 catch-up sat inside one ffmpeg until past
# 23:40, and every hourly rerun was refused (0x800710E0, "already running"). `run` now does the work in a
# child process and, past this limit, kills that child and everything it started, then records a failure.
HARD_GRACE_MIN = 10         # catch-up: CATCHUP_MIN + this; night: the 07:00 deadline + this
STOP_STATUSES = ("capped", "off", "deferred")   # waiting on these: another pass won't help (the plan's
                                                # usage limit is caught at the top of the loop, with its reset)


def state_path(root: str) -> str:
    return os.path.join(root, "data", "state", f"{AGENT_ID}.json")


def _local(t: dt.datetime) -> dt.datetime:
    return t.astimezone(AI.TZ)


def next_window(now: dt.datetime) -> str:
    """ISO start of the next 03:30 window that hasn't started yet (local time)."""
    loc = _local(now)
    start = loc.replace(hour=START.hour, minute=START.minute, second=0, microsecond=0)
    if loc >= start:
        start += dt.timedelta(days=1)
    return start.isoformat()


def deadline_of(now: dt.datetime) -> dt.datetime:
    loc = _local(now)
    return loc.replace(hour=DEADLINE.hour, minute=DEADLINE.minute, second=0, microsecond=0)


def in_window(now: dt.datetime) -> bool:
    t = _local(now).time()
    return START <= t < DEADLINE


# ----------------------------------------------------------------- jobs ----
def due_posts(records: dict, now: dt.datetime) -> list[dict]:
    """Records of posts due within the next 48 h (by their local post date) that the AI should judge.
    Posts a hard rule already rejected, or with AI off, don't need the AI."""
    last_day = (_local(now) + dt.timedelta(hours=HORIZON_H)).date().isoformat()
    out = []
    for r in records.values():
        d = str(r.get("date") or "")
        st = (r.get("ai") or {}).get("status")
        if r.get("ai_wanted") is False:      # AK-107: book not live / rewrite coming / bad date
            continue
        if d and d <= last_day and st not in ("skipped", "off"):
            out.append(r)
    return out


def coverage(records: dict, now: dt.datetime) -> dict:
    due = due_posts(records, now)
    judged = [r["post_id"] for r in due if (r.get("ai") or {}).get("status") in ("ok", "cached")]
    # AK-180: `goes_out` = released on the code checks after the veto window if still unjudged (the owner-OK
    # gate is off); False only while the AI editor is required (calibration breaker on, or book not live)
    waiting = [{"post_id": r["post_id"], "status": (r.get("ai") or {}).get("status"),
                "why": str((r.get("ai") or {}).get("why") or "")[:160],
                "goes_out": not r.get("ai_required", True) or bool(r.get("released_without_ai"))}
               for r in due if r["post_id"] not in judged]
    return {"due_48h": len(due), "judged": len(judged), "waiting": waiting}


def waiting_words(waiting: list[dict]) -> str:
    """AK-180: what happens to the posts the AI editor has not judged yet. Never "wait for your OK": no post
    waits for the owner (owner-OK gate off); unjudged posts stay in the editor's queue and, if still unjudged at
    their slot, go out on the code checks after the veto window."""
    if not waiting:
        return ""
    out = [w for w in waiting if w.get("goes_out", True)]
    held = [w for w in waiting if not w.get("goes_out", True)]
    first = waiting[0]
    why = first.get("why") or first.get("status") or ""
    parts = []
    if out:
        parts.append(f"{len(out)} not judged yet stay in the AI editor's queue and go out on the code checks "
                     "after the veto window if still unjudged at their slot")
    if held:
        parts.append(f"{len(held)} wait for the AI editor (its check is required while the calibration breaker "
                     "is on or the book is not live yet)")
    return "; " + "; ".join(parts) + (f" ({why})" if why else "")


def default_review(root: str, now: dt.datetime) -> dict:
    """One reviewer pass: AI verdicts into the cache only. -> coverage of the next 48 h."""
    import owner_answers as fa
    import g6_content_reviewer as R
    rows = fa.load(root)["rows"]
    out = R.review(root, R.load_books(root, rows), rows, now, write=False, ai_mode="live")
    return coverage(out["records"], now)


def default_rewrite(root: str, now: dt.datetime) -> dict:
    """AK-131: the AI writer's rewrite pass (one round per post), on the reviewer's current verdicts.
    It used to run only inside the 07:30 marketing run, BEFORE that run's reviewer, so each round of
    "sent back -> rewritten -> judged" took a day and posts expired waiting. -> {"written", ...}"""
    import owner_answers as fa
    import g6_content_writer_ai as WAI
    rows = fa.load(root)["rows"]
    out = WAI.run(root, WAI.load_books(root), rows, now, deadline=time.monotonic() + REWRITE_BUDGET_S)
    st = out.get("stats") or {}
    return {"written": int(st.get("written") or 0), "skipped": out.get("skipped"),
            "deferred": sum(1 for r in out.get("results") or [] if r.get("status") == "deferred")}


def default_pilot(root: str, now: dt.datetime) -> dict:
    """The AK-60 writer pilot, as its one-shot 05:30 task would have run it (without its 1500 MB wait
    or its task self-delete). -> {"status": ok|blocked|failed, "detail", "changed": bool}"""
    s = AI.summary(root, now)                    # the pilot gets only what is left of today's live caps
    left_usd = max(0.0, s["cap"]["cost_usd"] - s["today"]["cost_usd"])
    if s["cap"]["runs_left"] <= 0 or left_usd <= 0:
        return {"status": "blocked", "detail": "daily AI cap already used up", "changed": False}
    import tempfile
    import scheduled_pilot as SP
    import run_pilot
    SP.ROOT = root
    work = os.path.join(tempfile.gettempdir(), "kdp_ai_writer_pilot")
    os.environ["AI_LOCK_PATH"] = os.path.join(root, "data", "ai_runtime.lock")   # one claude at a time
    try:
        out = run_pilot.main(["--src", root, "--work", work, "--publish-to", root, "--ram-wait", "300",
                              "--cap-runs", str(s["cap"]["runs_left"]), "--cap-usd", f"{left_usd:.4f}",
                              "--out-dir", os.path.join(root, "examples", "ai_pilot")])
    finally:
        os.environ.pop("AI_LOCK_PATH", None)
    md = SP.report_md(out)
    os.makedirs(os.path.join(root, "examples", "ai_pilot"), exist_ok=True)
    with open(os.path.join(root, "examples", "ai_pilot", "writer_pilot_report.md"), "w", encoding="utf-8") as f:
        f.write(md + "\n")
    st = out["usage"]["statuses"]
    status = "ok" if st.get("ok") else "blocked"
    detail = f"{len(out['posts'])} posts; AI calls by status {st}"
    SP.outcome(status, detail, {"usage": out["usage"]["by_role"], "peak_mb_max": out["usage"]["peak_mb_max"],
                                "via": "AK-70 night window"})
    try:
        SP.log(SP.post_jira(md))
    except Exception as e:                       # the report is on disk either way
        SP.log(f"Jira post failed: {e}")
    return {"status": status, "detail": detail, "changed": bool((out.get("published") or {}).get("revisions"))}


# ------------------------------------------------------------------ run ----
def _write_state(root: str, st: dict, now: dt.datetime) -> None:
    cov = st.get("coverage") or {}
    pilot = st.get("writer_pilot") or {}
    st.update({
        "agent_id": AGENT_ID, "name": "AI night window", "group": "G0", "kind": "code",
        "ticket": TICKET, "ai": False, "ai_what": "code (scheduler): runs the AI agents' jobs at night",
        "window": f"{START:%H:%M}-{DEADLINE:%H:%M} local, plus catch-ups on wake and hourly",
        "next_window": next_window(now),
        "inputs": ["out/*/marketing/posts/posts.json", "data/ai_config.json"],
        "outputs": [{"label": "AI reviewer verdicts", "path": "data/g6/ai_reviews.jsonl", "kind": "jsonl"},
                    {"label": "AI usage (all agents)", "path": "data/ai_usage_summary.json", "kind": "json"},
                    {"label": "Writer pilot report", "path": "examples/ai_pilot/writer_pilot_report.md",
                     "kind": "md"}],
        "metrics": {"due_48h": cov.get("due_48h"), "judged_48h": cov.get("judged"),
                    "waiting_48h": len(cov.get("waiting") or []), "passes": st.get("passes"),
                    "memory_waits": st.get("memory_waits"), "writer_pilot_tries": pilot.get("tries", 0),
                    "mode": st.get("mode")},
        "quality": {"checked_by": "g0_truth_auditor", "score": None, "note": "coverage of posts due in 48 h"},
        "honesty": "live",
    })
    AI._write(state_path(root), st)
    try:
        AI.write_summary(root, now)          # the Cost page reads the night window from here
    except Exception:
        pass


def run(root: str, now_fn=None, sleep=time.sleep, probe=None, review_fn=None, pilot_fn=None,
        force: bool = False, rewrite_fn=None) -> dict:
    now_fn = now_fn or AI._now
    review_fn = review_fn or default_review
    rewrite_fn = rewrite_fn or default_rewrite
    pilot_fn = pilot_fn or default_pilot
    now = now_fn()
    prev = AI._read(state_path(root), {})
    prev = prev if isinstance(prev, dict) else {}
    today = _local(now).date().isoformat()
    pilot = dict(prev.get("writer_pilot") or {"done": False, "tries": 0})
    night = force or in_window(now)
    mode = "night" if night else "catchup"
    st = {"day": today, "last_run": AI._iso(now), "mode": mode, "passes": 0, "memory_waits": 0,
          "coverage": None, "writer_pilot": pilot, "log": []}
    if isinstance(prev.get("last_night"), dict):
        st["last_night"] = prev["last_night"]       # the night's own result survives the day's catch-ups

    def note(msg: str):
        st["log"].append(f"{_local(now_fn()):%H:%M} {msg}")

    cfg, _ = AI.config(root)
    if (night and not force and prev.get("day") == today and prev.get("last_result") == "OK"
            and prev.get("mode", "night") == "night"):
        return prev                                # tonight's work is already done
    if not cfg["enabled"]:
        st.update(last_result="SKIPPED", status="LIVE", reason="AI is switched off (data/ai_config.json)")
        _write_state(root, st, now)
        return st

    if force:
        end = _local(now) + dt.timedelta(hours=3)
    elif night:
        end = deadline_of(now)
    else:
        end = _local(now) + dt.timedelta(minutes=CATCHUP_MIN)
    errors: list[str] = []
    steps = ["review"] + (["pilot"] if night and not pilot.get("done")
                          and pilot.get("tries", 0) < PILOT_TRIES else [])
    last_why = ""
    mem_short = False
    # AK-131: first, once per run, the writer rewrites what the reviewer sent back (its own model calls
    # carry the memory guard and the caps); the reviewer pass below then judges the new words.
    if not AI.usage_limit_until(root, now_fn()) and not AI.summary(root, now_fn())["cap"]["reached_p1"]:
        try:
            r = rewrite_fn(root, now_fn())
            r = r if isinstance(r, dict) else {}
            st["rewrite"] = {"at": AI._iso(now_fn()), **{k: r.get(k) for k in ("written", "deferred", "skipped")}}
            note(f"writer: {r.get('written', 0)} post(s) rewritten" + (f" ({r['skipped']})" if r.get("skipped") else ""))
        except Exception as e:  # noqa: BLE001 - the reviewer pass must still run
            errors.append(f"rewrite: {type(e).__name__}: {e}"[:300])
            note(f"rewrite failed: {type(e).__name__}")
    while steps and _local(now_fn()) < end:
        lim = AI.usage_limit_until(root, now_fn())
        if lim:                                    # AK-80: the plan refused a call; every later one would be too
            st["usage_limit"] = {k: lim.get(k) for k in ("at", "until", "resets_at", "agent_id")}
            note(f"Claude plan usage limit reached ({lim.get('agent_id')}); rest of tonight's AI work skipped")
            errors.append("Claude plan usage limit reached; the rest of tonight's AI work was skipped")
            break
        ok, why, _m = AI.mem_ok(cfg, probe)
        if not ok:                                 # wait for memory; never start blind
            st["memory_waits"] += 1
            if why != last_why:
                note(f"waiting: {why}")
                last_why = why
            if not night and st["memory_waits"] >= CATCHUP_MEM_CHECKS:
                mem_short = True                   # catch-up: leave it to the next wake / hourly run
                note("memory still short; left for the next catch-up (no AI job started)")
                break
            sleep(POLL_S)
            continue
        if AI.summary(root, now_fn())["cap"]["reached_p1"]:   # AK-180: the reviewer is P1: it may use the reserve
            note("daily AI cap reached; stopping")
            errors.append("daily AI cap reached before the work was done")
            break
        step = steps[0]
        try:
            if step == "review":
                st["passes"] += 1
                before = (st["coverage"] or {}).get("judged", 0)
                cov = review_fn(root, now_fn())
                if not (isinstance(cov, dict) and isinstance(cov.get("due_48h"), int)
                        and isinstance(cov.get("judged"), int) and isinstance(cov.get("waiting"), list)
                        and all(isinstance(w, dict) for w in cov["waiting"])):
                    raise ValueError(f"reviewer returned no usable coverage ({type(cov).__name__})")
                st["coverage"] = cov
                note(f"reviewer pass {st['passes']}: {cov['judged']}/{cov['due_48h']} posts due in 48 h judged")
                if not cov["waiting"]:
                    steps.pop(0)
                elif all(w["status"] in STOP_STATUSES for w in cov["waiting"]):
                    kinds = {w["status"] for w in cov["waiting"]}
                    errors.append("usage governor deferred the AI editor (keeping plan headroom)"
                                  if kinds <= {"deferred"} else
                                  "daily AI cap reached before every post was judged")
                    break
                elif cov["judged"] <= before:      # no progress (memory or the model): pause, retry
                    sleep(RETRY_S)
            else:
                pilot["tries"] = pilot.get("tries", 0) + 1
                r = pilot_fn(root, now_fn())
                pilot.update(at=AI._iso(now_fn()), status=r.get("status"), detail=r.get("detail"))
                if r.get("status") != "ok" and AI.usage_limit_until(root, now_fn()):
                    pilot["tries"] -= 1            # the plan's limit, not the pilot: doesn't use up a try
                    pilot["status"] = "usage_limit"
                note(f"writer pilot try {pilot['tries']}: {r.get('status')} ({r.get('detail')})")
                steps.pop(0)
                if r.get("status") == "ok":
                    pilot["done"] = True
                    if r.get("changed"):
                        steps.append("review")     # judge the rewritten posts too
        except Exception as e:
            errors.append(f"{step}: {type(e).__name__}: {e}"[:300])
            note(f"{step} failed: {traceback.format_exc().strip().splitlines()[-1][:200]}")
            if step == "pilot":
                pilot.update(at=AI._iso(now_fn()), status="failed", detail=str(e)[:200])
            steps.pop(0)                           # don't loop on a crash
    now2 = now_fn()
    cov = st["coverage"] or {}
    waiting = cov.get("waiting") or []
    if steps and _local(now2) >= end and not errors:
        errors.append((f"window ended at {DEADLINE:%H:%M}" if night else f"catch-up stopped after {CATCHUP_MIN} min")
                      + f" with work left: {', '.join(steps)}" + (f" ({last_why})" if last_why else ""))
    done_all = not steps and not errors and not waiting
    if mem_short and not cov:
        st["last_result"] = "WAITING"              # nothing started: not a failure, retried within the hour
    else:
        st["last_result"] = "OK" if done_all else ("FAILED" if cov.get("judged", 0) == 0 and waiting else "PARTLY")
    st["errors"] = errors
    st["status"] = "LIVE"
    if cov:
        st["reason"] = (f"Tonight: AI judged {cov.get('judged', 0)} of {cov.get('due_48h', 0)} posts due in 48 h"
                        + waiting_words(waiting) + ".")
    else:
        st["reason"] = "Tonight: no AI job could start" + (f" ({last_why})" if last_why else "") + "."
    if not night:
        st["reason"] = st["reason"].replace("Tonight:", f"Catch-up {_local(now2):%H:%M}:")
        if mem_short:
            st["reason"] += " Tried again when the laptop wakes or within the hour."
    if pilot.get("status"):
        st["reason"] += f" Writer pilot: {pilot['status']}."
    if st.get("usage_limit"):
        u = st["usage_limit"]
        when = u.get("resets_at") or u.get("until")
        try:
            when = _local(dt.datetime.fromisoformat(str(when).replace("Z", "+00:00"))).strftime("%a %H:%M")
        except ValueError:
            pass
        st["reason"] = (f"Stopped: the Claude plan's usage limit was reached "
                        f"({'resets' if u.get('resets_at') else 'paused until'} {when}). " + st["reason"])
    if night:
        st["last_night"] = {k: st.get(k) for k in ("day", "last_run", "last_result", "reason")}
    _write_state(root, st, now2)
    return st


def hard_limit_s(now: dt.datetime, force: bool = False) -> int:
    """AK-180: the longest a run may take, whatever it is stuck in."""
    if force:
        return (3 * 60 + HARD_GRACE_MIN) * 60
    if in_window(now):
        return max(60, int((deadline_of(now) - _local(now)).total_seconds()) + HARD_GRACE_MIN * 60)
    return (CATCHUP_MIN + HARD_GRACE_MIN) * 60


def _kill_tree(pid: int) -> None:
    """Kill our own child and everything it started (ffmpeg, claude), never anything else."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, timeout=60)
    else:
        try:
            os.killpg(pid, 9)
        except OSError:
            pass


def supervise(root: str, force: bool = False, now_fn=None, popen=subprocess.Popen, kill=_kill_tree,
              limit_s: int | None = None) -> dict:
    """AK-180: run the work in a child process with a hard limit. Past it: kill the child's whole tree and
    write FAILED to the state, so the task ends and the next hourly run can start."""
    now_fn = now_fn or AI._now
    now = now_fn()
    limit = int(limit_s if limit_s is not None else hard_limit_s(now, force))
    cmd = [sys.executable, os.path.abspath(__file__), "work", "--root", root] + (["--force"] if force else [])
    kw = {"stdin": subprocess.DEVNULL, "cwd": root}
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    proc = popen(cmd, **kw)
    try:
        rc = proc.wait(timeout=limit)
    except subprocess.TimeoutExpired:
        kill(proc.pid)
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            pass
        end = now_fn()
        st = AI._read(state_path(root), {})
        st = st if isinstance(st, dict) else {}
        why = (f"hard time limit: the run was still going after {limit // 60} min (stuck in a child process, "
               "e.g. ffmpeg or claude); it and everything it started were stopped so the next run can start")
        st.update(day=_local(now).date().isoformat(), last_run=AI._iso(now), mode="night" if (force or in_window(now))
                  else "catchup", last_result="FAILED", status="LIVE", killed_at=AI._iso(end), hard_limit_min=limit // 60,
                  errors=list(st.get("errors") or [])[-3:] + [why], reason=f"Stopped at {_local(end):%H:%M}: {why}.")
        st.setdefault("log", []).append(f"{_local(end):%H:%M} {why}")
        _write_state(root, st, end)
        return st
    st = AI._read(state_path(root), {})
    st = st if isinstance(st, dict) else {}
    if rc and st.get("last_run", "") < AI._iso(now):   # crashed before writing its state
        st.update(day=_local(now).date().isoformat(), last_run=AI._iso(now), last_result="FAILED", status="LIVE",
                  reason=f"the run crashed (exit {rc}) before it wrote its result")
        _write_state(root, st, now_fn())
    return st


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run", "work", "status"],
                    help="run: the work in a child process with a hard time limit (the scheduled task); "
                         "work: the work itself, in this process")
    ap.add_argument("--root", default=REPO)
    ap.add_argument("--force", action="store_true", help="run now, ignoring the 03:30-07:00 window")
    a = ap.parse_args(argv)
    if a.cmd == "status":
        print(json.dumps(AI._read(state_path(a.root), {}), indent=2))
        return 0
    if a.cmd == "run":
        st = supervise(a.root, force=a.force)
        print(st.get("last_result"), "-", st.get("reason"))
        return 1 if st.get("killed_at") and st.get("last_result") == "FAILED" else 0
    st = run(a.root, force=a.force)
    print(st.get("last_result"), "-", st.get("reason"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
