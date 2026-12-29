"""G0 CEO agent (AK-71): the chief of staff that does rounds "in the gap of the owner".

Research and design: docs/research/g0_ceo.md. Her rules: docs/owner-operating-principles.md.
Not an AI boss. Three parts:

  rounds  (code, daily 08:20)  reads the evidence other agents leave on disk, runs a fixed checklist,
                               puts every action it wants through the rules gate (g0_ceo_policy:
                               never, then ask, then alone), does the allowed ones, turns "ask" into
                               Needs-you cards, logs every decision with its evidence, writes a short note.
  judge   (AI, nightly)        one read-only job through ai_runtime. It gets the evidence pack and
                               the owner's principles, and asks her questions of it. Its proposals go
                               through the same gate; it can only cause tickets, dashboard requests and
                               cards. It also predicts her answer to each open card.
  score                        compares those predictions with what she really answered.

    python tools/agents/g0_ceo.py rounds [--dry-run] [--offline] [--root R] [--tasks mock.json] [--log F]
    python tools/agents/g0_ceo.py judge  [--dry-run] [--root R]
    python tools/agents/g0_ceo.py score  [--root R]
    python tools/agents/g0_ceo.py status [--root R]

Writes only its own files: data/state/g0_ceo.json, data/needs/g0_ceo.json, data/ceo/*.
It never spends, never touches KDP, never edits another agent's files, never prints a secret, and only
looks at scheduled tasks named KDP* (never PRV-*, never port 8765). A check that cannot run is
"unknown", never "pass". Stdlib only.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import g0_ceo_policy as policy_mod  # noqa: E402
import defaults as defaults_mod  # noqa: E402  (AK-108: only money depends on the owner)

AGENT_ID = "g0_ceo"
NAME = "Chief of Staff"
TICKET = "AK-71"
TZ = ZoneInfo("America/Toronto")
REPO = Path(__file__).resolve().parents[2]

OK_RESULTS = {0, 267009}            # 0 = success, 267009 = running right now
NEVER_RAN = 267011
NO_PAUSE = ("KDP Truth Auditor", "KDP Dashboard", "KDP Drive backup", "KDP Desk Lead", "KDP CEO",
            # AK-114 (lead, 18 Nov): books and posts depend on these. On 17 Nov three unrelated per-book failures in a
            # row (page art, a duplicate post title, a refused concept) switched the whole factory off for a day. A
            # failing core job now raises a fix ticket and a card instead of stopping.
            "KDP Book factory", "KDP Marketing coordinator", "KDP AI night window", "KDP Email agent",
            # AK-132 (22 Nov): the weekly rank sampler was found switched off again. A book with no sales yet has no
            # rank, the sampler exited 1 ("PARTIAL"), and three of those looked like a broken job. Books, posts and
            # sales tracking depend on every task below, so a failing one gets a fix ticket, never a pause.
            "KDP weekly rank sampler", "KDP G7 sales daily", "KDP Performance Reader", "KDP post outcomes",
            "KDP Research to Concept", "KDP Backlog Builder", "KDP Creative Intel", "KDP Trend Watcher",
            "KDP Keyword Scout", "KDP Supervisor", "KDP Spend Tracker", "KDP Dashboard watchdog")
AUTH_WORDS = re.compile(r"(?i)\b(401|403|unauthori[sz]ed|invalid_grant|token (?:has )?expired|expired token|re-?authenti)")
# the owner's Claude plan (Pro) has usage limits shared with her own sessions. When a model call is refused for
# that reason it is a KNOWN, quiet class: the AI step is skipped, every code check still runs, and nobody is
# asked anything unless it keeps happening (the Supervisor raises one card after 3 nights running).
# One definition of "that reason" and one breaker for all agents live in ai_runtime (AK-80); nothing is copied here.
QUIET_AI = ("ok", "usage_limit", "skipped_no_change", "deferred")   # outcomes of an AI step that are not a failure
# "deferred" (AK-86, the usage governor): the job was postponed to the next usage window. Like usage_limit, it is quiet.
PLAN_HELD = ("usage_limit", "deferred")                   # the plan's usage held the AI step back


def is_usage_limit(text) -> bool:
    """Is this the Claude plan's usage limit? Asks ai_runtime, the one place that defines it (AK-80)."""
    try:
        import ai_runtime
        return bool(ai_runtime.is_usage_limit(text))
    except Exception:
        return False


def effective_model(root: Path, agent_id: str) -> str | None:
    """The model ai_runtime will use for this agent, read the same way the runtime reads it."""
    try:
        import ai_runtime
        cfg, _ = ai_runtime.config(str(root))
        return (cfg.get("models") or {}).get(agent_id) or cfg.get("model")
    except Exception:
        return None


def recent_usage_limit(root: Path, now: dt.datetime) -> str | None:
    """If the runtime's breaker says the plan's limit is in force, say until when: no job should start."""
    try:
        import ai_runtime
        rec = ai_runtime.usage_limit_until(str(root), now)
    except Exception:
        return None
    if not rec:
        return None
    until = parse_time(rec.get("until"))
    return clean(f"the Claude plan's usage limit is in force until {until.astimezone(TZ):%a %H:%M}" if until else rec.get("why"), 160)


def pack_fingerprint(pack: dict) -> str:
    """What the review would actually look at, without the parts that change every day by themselves."""
    core = {"checklist": sorted((c.get("check"), c.get("status"), re.sub(r"\d+", "#", str(c.get("what")))) for c in pack.get("checklist") or []
                                if c.get("check") != "self"),            # the review must not count its own last run as news
            "agents": {k: (v.get("status"), re.sub(r"\d+", "#", str(v.get("reason"))), v.get("last_result")) for k, v in (pack.get("agents") or {}).items()
                       if k not in (AGENT_ID, "g0_supervisor", "g0_truth_auditor")},   # the watchers' own status lines change every run
            "truth": sorted((f.get("subject"), f.get("severity")) for f in ((pack.get("truth") or {}).get("findings") or [])),
            "cards": sorted(str(c.get("need_id")) for c in pack.get("open_cards") or []),
            "questions": [q.get("question") for q in pack.get("chat_questions") or []]}
    return hashlib.sha1(json.dumps(core, sort_keys=True, default=str).encode()).hexdigest()[:16]


JUDGE_MAY = ("open_ticket", "request_dashboard", "note")      # what an AI proposal may cause without the owner
# AK-201 (the owner's yes, 11 Dec 2026, outside review): the CEO agent RECOMMENDS; it never acts on the machine. Its own
# rounds and judge may raise tickets, dashboard requests, cards and default proposals, and write its note. They may
# never switch a scheduled task on or off, run one, or change config. Anything else they decide is written to
# data/ceo/recommendations.jsonl and the daily note as a recommendation. Scheduled-task health belongs to the
# Supervisor (source "supervisor"), which keeps its own powers. Checked here in code, whatever policy.json says.
CEO_SOURCES = ("rounds", "judge")
CEO_MAY = ("note", "request_dashboard", "open_ticket", "update_ticket", "write_brief", "add_block", "pick_option",
           "recommend_slot")
TASK_KINDS = ("rerun_task", "pause_agent", "fix_task_settings", "clear_stale_lock", "run_preflight")
MAX_AI_CARDS = 2

# ------------------------------------------------------------------ small helpers


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")



def _rolled_renewal(it: dict, now: dt.datetime) -> str | None:
    """AK-243: the next renewal ON OR AFTER today, rolled forward the way the Spend Tracker does (hledger style).
    The ledger keeps the date it was given; Canopy's said 1 Dec, so from 1 Dec on every check read it as
    'renews in 0 days' and raised an URGENT money card that could never go away."""
    raw = it.get("next_renewal")
    if not raw:
        return None
    if it.get("period") in ("monthly", "yearly"):
        try:
            import g0_spend_tracker as st
            return st.effective_renewal(it, now.astimezone(TZ).date())[0].isoformat()
        except Exception:  # noqa: BLE001 - a bad date is shown as it is, never hidden
            pass
    return str(raw)

def parse_time(s) -> dt.datetime | None:
    if not isinstance(s, str) or not s.strip():
        return None
    try:
        t = dt.datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", s.strip().replace("Z", "+00:00")))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def hours_since(s, now: dt.datetime) -> float | None:
    t = parse_time(s)
    return None if t is None else (now - t).total_seconds() / 3600.0


def read_json(p: Path):
    """(data, error). Never raises."""
    try:
        return json.loads(Path(p).read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError) as ex:
        return None, f"unreadable ({type(ex).__name__})"


def read_jsonl(p: Path) -> list[dict]:
    rows = []
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if isinstance(o, dict):
                    rows.append(o)
    except OSError:
        pass
    return rows


def write_atomic(p: Path, data) -> None:
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    text = data if isinstance(data, str) else json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)


def append_jsonl(p: Path, row: dict) -> None:
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def fid(*parts) -> str:
    return hashlib.sha1("|".join(str(x) for x in parts).encode()).hexdigest()[:10]


def clean(text, limit: int = 300) -> str:
    return policy_mod.redact(re.sub(r"\s+", " ", str(text))).strip()[:limit]


# ------------------------------------------------------------------ evidence


def read_tasks(mock: Path | None, root: Path | None = None):
    """(tasks, error) for scheduled tasks named KDP* only. Reuses the Truth Auditor's read-only reader."""
    try:
        if mock is None and root is not None:                 # fast path: the Supervisor's by-name cache (AK-77)
            import kdp_tasks
            tasks, err = kdp_tasks.from_cache(root)
            if tasks is not None:
                return tasks, None
        import g0_truth_auditor as ta
        tasks, err = ta.read_tasks(mock)
        if isinstance(tasks, list):                           # belt and braces: nothing but KDP* ever gets through
            tasks = [t for t in tasks if isinstance(t, dict) and str(t.get("name", "")).startswith("KDP")]
        return tasks, err
    except Exception as ex:                                   # the auditor module itself is broken
        return None, f"task reader unavailable ({type(ex).__name__})"


def collect(root: Path, now: dt.datetime, tasks_mock: Path | None = None) -> dict:
    """Everything the checklist looks at. Each source carries its own error; nothing here raises."""
    ev: dict = {"at": iso(now), "errors": {}}

    agents = {}
    for p in sorted((root / "data" / "state").glob("*.json")):
        d, err = read_json(p)
        if err or not isinstance(d, dict):
            agents[p.stem] = {"unreadable": err or "not an object"}
            continue
        agents[p.stem] = {k: d.get(k) for k in ("name", "status", "reason", "last_run", "last_result", "kind", "ticket")}
        agents[p.stem]["quality"] = (d.get("quality") or {}).get("verdict") if isinstance(d.get("quality"), dict) else None
        agents[p.stem]["metrics"] = d.get("metrics") if isinstance(d.get("metrics"), dict) else {}
    ev["agents"] = agents
    ev["root"] = str(root)                                      # AK-132: for the un-pause note

    truth, err = read_json(root / "data" / "truth" / "report.json")
    if err or not isinstance(truth, dict):
        ev["errors"]["truth"] = err or "not an object"
        truth = None
    ev["truth"] = truth

    tasks, err = read_tasks(tasks_mock, root)
    if err:
        ev["errors"]["tasks"] = err
    ev["tasks"] = tasks

    spend, err = read_json(root / "data" / "spend" / "ledger.json")
    if err:
        ev["errors"]["spend"] = err
    ev["spend"] = (spend or {}).get("items") if isinstance(spend, dict) else None

    needs, err = read_json(root / "data" / "desk_lead" / "needs.json")
    if err:
        ev["errors"]["needs"] = err
    ev["cards"] = [c for c in ((needs or {}).get("open") or []) if isinstance(c, dict)] if isinstance(needs, dict) else None

    ev["questions"] = read_jsonl(root / "data" / "ceo" / "questions.jsonl")
    ev["expiries"], _ = read_json(root / "data" / "ceo" / "expiries.json")
    ev["judge"], _ = read_json(root / "data" / "ceo" / "judge.json")
    ev["daily_summary_today"] = (root / "data" / "daily" / f"{now.astimezone(TZ):%Y-%m-%d}.md").exists()
    return ev


# ------------------------------------------------------------------ the checklist


def finding(check: int, name: str, status: str, what: str, severity: str = "medium", evidence=None,
            action: dict | None = None, key: str | None = None, urgent: bool = False) -> dict:
    return {"id": f"c{check}-{fid(name, key or what)}", "check": check, "name": name, "status": status,
            "severity": severity, "what": clean(what, 400), "evidence": list(evidence or []), "action": action,
            "urgent": urgent}


def run_checks(ev: dict, mem: dict, now: dt.datetime) -> list[dict]:
    """The fixed checklist (docs/research/g0_ceo.md section 4.1). Returns pass, fail and unknown findings."""
    out: list[dict] = []
    agents = ev.get("agents") or {}

    # 1. Did every scheduled task run and exit clean?
    tasks = ev.get("tasks")
    if tasks is None:
        out.append(finding(1, "tasks", "unknown", f"Could not read Task Scheduler ({ev['errors'].get('tasks')})", "high"))
    else:
        bad = 0
        streaks = mem.setdefault("task_failures", {})
        for t in tasks:
            name, res = str(t.get("name")), t.get("last_result")
            if str(t.get("state", "")).lower() != "disabled" and name in (mem.get("paused") or {}):
                mem["paused"].pop(name)                      # AK-114: switched back on since: no longer paused
                note_unpause(ev.get("root"), name, (mem.get("pause_notes") or {}).pop(name, None))
            if str(t.get("state", "")).lower() == "disabled":
                out.append(finding(1, "tasks", "fail", f"'{name}' is switched off, so it will not run", "medium",
                                   ["Task Scheduler"], key=name + "disabled"))
                bad += 1
                continue
            if res == NEVER_RAN:
                out.append(finding(1, "tasks", "fail", f"'{name}' has never run since it was set up", "medium",
                                   ["Task Scheduler"], {"type": "note", "text": f"{name} has never run"}, key=name + "never"))
                bad += 1
                continue
            s = streaks.get(name) or {"n": 0, "last_run": None}
            if res in OK_RESULTS:
                streaks[name] = {"n": 0, "last_run": t.get("last_run")}
                continue
            if s.get("last_run") != t.get("last_run"):         # count each failed run once
                s = {"n": int(s.get("n", 0)) + 1, "last_run": t.get("last_run")}
            streaks[name] = s
            bad += 1
            if s["n"] >= 3 and name.startswith(NO_PAUSE):      # too important to switch off: her call
                act = {"type": "ask_owner", "title": f"'{name}' has failed {s['n']} runs in a row and needs a fix session",
                       "text": "The business cannot run without this one, so it was not paused."}
            elif s["n"] >= 3:
                act = {"type": "pause_agent", "agent": name, "task": name, "text": f"{name} failed {s['n']} runs in a row"}
            else:
                act = {"type": "rerun_task", "task": name}
            out.append(finding(1, "tasks", "fail", f"'{name}' failed its last run (code {res}); {s['n']} in a row",
                               "high" if s["n"] >= 2 else "medium", ["Task Scheduler"], act, key=name + "failed"))
        if not bad:
            out.append(finding(1, "tasks", "pass", f"All {len(tasks)} scheduled tasks ran clean", "info"))

    # 2 + 3. Truth Auditor: is it running, what does it say, is anything old?
    truth = ev.get("truth")
    if not truth:
        out.append(finding(3, "truth", "unknown", f"No Truth Auditor report ({ev['errors'].get('truth')})", "high"))
        out.append(finding(2, "wiring", "unknown", "Agent wiring could not be checked without the auditor's report", "medium"))
    else:
        age = hours_since(truth.get("generated_at"), now)
        trust = truth.get("trust") or {}
        if age is None or age > 0.75:
            out.append(finding(3, "truth", "fail", "The Truth Auditor has not reported in the last 45 minutes "
                               f"(last: {truth.get('generated_at')})", "high", ["data/truth/report.json"],
                               {"type": "rerun_task", "task": "KDP Truth Auditor"}, key="stale"))
        score = trust.get("score")
        problems = [f for f in truth.get("findings") or [] if isinstance(f, dict) and f.get("severity") in ("critical", "high", "medium")]
        if isinstance(score, (int, float)) and score >= 80 and not problems:
            out.append(finding(3, "truth", "pass", f"Trust score {score}/100", "info"))
        else:
            out.append(finding(3, "truth", "fail", f"Trust score {score}/100 with {len(problems)} finding(s) to fix",
                               "high", ["data/truth/report.json"], key="score"))
        for f in problems:
            old = hours_since(f.get("first_seen"), now)
            if old is not None and old >= 48:
                out.append(finding(3, "truth", "fail", f"Open for {int(old // 24)} days: {f.get('subject')}: {f.get('real')}",
                                   f.get("severity", "medium"), ["data/truth/report.json"],
                                   {"type": "open_ticket", "title": f"Truth Auditor finding open {int(old // 24)} days: {f.get('subject')}",
                                    "text": f"Claim: {f.get('claim')}\nReality: {f.get('real')}\nSuggested fix ({f.get('fix_owner')}): {f.get('fix')}"},
                                   key=str(f.get("id"))))
        unknown = trust.get("unknown_checks") or []
        wiring = [f for f in truth.get("findings") or [] if isinstance(f, dict) and f.get("check") == "wiring"
                  and f.get("severity") in ("critical", "high", "medium")]
        if "wiring" in unknown or truth.get("wiring") is None:
            out.append(finding(2, "wiring", "unknown", "The auditor could not read what triggers each agent this run", "medium"))
        elif wiring:
            for f in wiring:
                out.append(finding(2, "wiring", "fail", f"Nothing triggers {f.get('subject')}: {f.get('real')}", "high",
                                   ["data/truth/report.json"],
                                   {"type": "open_ticket", "title": f"Nothing triggers {f.get('subject')}", "text": str(f.get("fix"))},
                                   key=str(f.get("subject"))))
        else:
            out.append(finding(2, "wiring", "pass", "Every live agent has something that triggers it", "info"))

    # 4 + 5. Agents: failed runs, unreadable state, work stuck in one place
    stuck = mem.setdefault("stuck", {})
    bad = 0
    qfail: list[str] = []
    for aid, a in agents.items():
        if aid == AGENT_ID:
            continue
        if a.get("unreadable"):
            out.append(finding(4, "agents", "unknown", f"{aid}: state file {a['unreadable']}", "high", [f"data/state/{aid}.json"]))
            bad += 1
            continue
        label = a.get("name") or aid
        if a.get("last_result") == "FAILED":
            bad += 1
            out.append(finding(4, "agents", "fail", f"{label} failed its last run: {a.get('reason')}", "high",
                               [f"data/state/{aid}.json"],
                               {"type": "open_ticket", "title": f"{label} failed its last run", "text": clean(a.get("reason"))},
                               key=aid + "failed"))
        if a.get("quality") == "FAIL":
            qfail.append(label)
        if AUTH_WORDS.search(str(a.get("reason") or "")):
            bad += 1
            out.append(finding(8, "logins", "fail", f"{label} reports a login or token problem: {a.get('reason')}", "high",
                               [f"data/state/{aid}.json"],
                               {"type": "ask_owner", "title": f"A login has stopped working for {label}",
                                "text": clean(a.get("reason"))}, key=aid + "auth", urgent=True))
        # stuck: the same waiting reason for days (book pipeline: 2 days; others: 7)
        if a.get("status") in ("WAITING", "BEING BUILT", "PARTLY BUILT") and a.get("reason"):
            sig = fid(aid, a.get("status"), a.get("reason"))
            first = (stuck.get(aid) or {}).get("since") if (stuck.get(aid) or {}).get("sig") == sig else None
            if not first:
                stuck[aid] = {"sig": sig, "since": iso(now)}
            else:
                days = (hours_since(first, now) or 0) / 24
                limit = 2 if aid in ("g0_book_factory", "g4_art_generator", "g3_cover_generator") else 7
                if days >= limit:
                    bad += 1
                    out.append(finding(5, "pipeline", "fail", f"{label} has said the same thing for {int(days)} days: {a.get('reason')}",
                                       "medium", [f"data/state/{aid}.json"],
                                       {"type": "open_ticket", "title": f"{label} stuck for {int(days)} days",
                                        "text": clean(a.get("reason"))}, key=aid + "stuck"))
        else:
            stuck.pop(aid, None)
    if qfail:                                                  # one line, not one per agent
        bad += 1
        out.append(finding(4, "agents", "fail", f"The Verifier fails {len(qfail)} agent(s) on its contract check: "
                           + ", ".join(qfail[:6]) + (" and more" if len(qfail) > 6 else ""), "low",
                           ["data/state/g0_verifier.json"], key="quality"))
    if not agents:
        out.append(finding(4, "agents", "unknown", "No agent state files found", "high"))
    elif not bad:
        out.append(finding(4, "agents", "pass", f"{len(agents)} agents: none failed, none stuck", "info"))
    if not ev.get("daily_summary_today") and now.astimezone(TZ).hour >= 9:
        out.append(finding(5, "pipeline", "fail", "The Desk Lead has not written today's summary", "medium", ["data/daily/"],
                           {"type": "rerun_task", "task": "KDP Desk Lead daily"}, key="desklead"))

    # 6. Money
    spend = ev.get("spend")
    if spend is None:
        out.append(finding(6, "money", "unknown", f"Spend ledger {ev['errors'].get('spend')}", "medium"))
    else:
        flagged = 0
        for it in spend:
            if not isinstance(it, dict) or it.get("status") == "cancelled":
                continue
            nxt = _rolled_renewal(it, now)
            t = parse_time(nxt + "T00:00:00+00:00") if nxt else None
            days = None if t is None else (t - now).total_seconds() / 86400
            if days is not None and days <= 7:
                flagged += 1
                out.append(finding(6, "money", "fail", f"{it.get('name')} renews in {max(0, int(days))} days "
                                   f"({it.get('amount')} {it.get('currency')})", "high", ["data/spend/ledger.json"],
                                   {"type": "money_decision", "title": f"Keep or cancel {it.get('name')} before it renews?",
                                    "text": f"Renews {nxt} for {it.get('amount')} {it.get('currency')}. Why we have it: {it.get('reason')}"},
                                   key=str(it.get("id")) + "renew", urgent=True))
        tracker = agents.get("g0_spend_tracker") or {}
        age = hours_since(tracker.get("last_run"), now)
        if age is None or age > 26:
            flagged += 1
            out.append(finding(6, "money", "fail", "The Spend Tracker has not run in the last day", "medium",
                               ["data/state/g0_spend_tracker.json"], {"type": "rerun_task", "task": "KDP Spend Tracker"}, key="tracker"))
        if not flagged:
            out.append(finding(6, "money", "pass", f"{len(spend)} paid item(s) tracked; nothing renews this week", "info"))

    # 7. Cards waiting on the owner
    cards = ev.get("cards")
    if cards is None:
        out.append(finding(7, "cards", "unknown", f"The merged card list {ev['errors'].get('needs')}", "medium"))
    else:
        seen = mem.setdefault("cards_seen", {})
        live = {str(c.get("id")) for c in cards}
        for k in [k for k in seen if k not in live]:
            seen.pop(k)
        old, dup, texts = [], 0, {}
        for c in cards:
            cid = str(c.get("id"))
            seen.setdefault(cid, iso(now))
            days = (hours_since(c.get("raised_at") or seen[cid], now) or 0) / 24
            if days >= 7:
                old.append((int(days), clean(c.get("what"), 90)))
            norm = re.sub(r"[^a-z0-9]+", " ", str(c.get("what", "")).lower()).strip()
            if norm and norm in texts:
                dup += 1
            texts[norm] = cid
        if old:
            worst = max(old)
            out.append(finding(7, "cards", "fail", f"{len(old)} card(s) have waited over a week; oldest {worst[0]} days: {worst[1]}",
                               "medium", ["data/desk_lead/needs.json"], {"type": "note", "text": "old cards"}, key="old"))
        if dup:
            out.append(finding(7, "cards", "fail", f"{dup} card(s) ask for the same thing twice", "low",
                               ["data/desk_lead/needs.json"],
                               {"type": "open_ticket", "title": "Duplicate Needs-you cards", "text": "Merge them with same_as."}, key="dup"))
        if not old and not dup:
            out.append(finding(7, "cards", "pass", f"{len(cards)} card(s) open, none older than a week, no duplicates", "info"))

    # 8. Logins and tokens: the expiry register
    exp = ev.get("expiries")
    rows = exp.get("items") if isinstance(exp, dict) else None
    if not isinstance(rows, list):
        out.append(finding(8, "logins", "unknown", "No login-expiry register yet (data/ceo/expiries.json)", "medium"))
    else:
        soon = unknown = 0
        for r in rows:
            if not isinstance(r, dict):
                continue
            if not r.get("expires"):
                unknown += 1
                continue
            t = parse_time(str(r["expires"]) + "T00:00:00+00:00")
            days = None if t is None else (t - now).total_seconds() / 86400
            if days is not None and days <= 14:
                soon += 1
                out.append(finding(8, "logins", "fail", f"{r.get('name')} expires in {max(0, int(days))} days", "high",
                                   ["data/ceo/expiries.json"],
                                   {"type": "ask_owner", "title": f"Renew {r.get('name')} before {r.get('expires')}",
                                    "text": str(r.get("how") or "")}, key=str(r.get("name")), urgent=days <= 7))
        if unknown:
            out.append(finding(8, "logins", "unknown", f"{unknown} login(s) have no known expiry date yet", "low",
                               ["data/ceo/expiries.json"]))
        elif not soon:
            out.append(finding(8, "logins", "pass", f"{len(rows)} login(s) tracked; none expires within two weeks", "info"))

    # 9. Backup
    b = agents.get("g0_drive_backup")
    if not b or b.get("unreadable"):
        out.append(finding(9, "backup", "unknown", "No readable backup state", "high"))
    else:
        age = hours_since(b.get("last_run"), now)
        if b.get("last_result") == "OK" and age is not None and age <= 26:
            mem["backup_bad_days"] = 0
            out.append(finding(9, "backup", "pass", f"Last backup OK, {int(age)} h ago", "info"))
        else:
            day = f"{now.astimezone(TZ):%Y-%m-%d}"
            if mem.get("backup_bad_day") != day:
                mem["backup_bad_days"] = int(mem.get("backup_bad_days", 0)) + 1
                mem["backup_bad_day"] = day
            n = mem["backup_bad_days"]
            out.append(finding(9, "backup", "fail", f"No good backup in the last 26 h (last result {b.get('last_result')}, "
                               f"{'never' if age is None else str(int(age)) + ' h ago'}); day {n}",
                               "high", ["data/state/g0_drive_backup.json"], {"type": "rerun_task", "task": "KDP Drive backup"},
                               key="backup", urgent=n >= 2))

    # 11. Questions she had to ask in chat that the dashboard still can't answer
    open_q = [q for q in ev.get("questions") or []
              if not str(q.get("answered_where") or "").strip()
              or str(q.get("answered_where")).strip().lower().startswith(("chat", "none", "not ", "no ", "nowhere"))]
    if open_q:
        for q in open_q[:5]:
            out.append(finding(11, "questions", "fail", f"She had to ask in chat: {q.get('question')}", "medium",
                               ["data/ceo/questions.jsonl"],
                               {"type": "request_dashboard", "title": clean(q.get("question"), 120),
                                "text": "Asked in chat on " + str(q.get("at"))}, key=str(q.get("question"))))
    elif (ev.get("questions") or []):
        out.append(finding(11, "questions", "pass", "Every question she asked in chat has a place on the dashboard", "info"))
    else:
        out.append(finding(11, "questions", "unknown", "No chat questions have been logged yet (data/ceo/questions.jsonl)", "low"))

    # 12. Is the judgement job itself running? (check 10, her quality questions, is that job's work)
    j = ev.get("judge")
    age = hours_since((j or {}).get("at"), now) if isinstance(j, dict) else None
    if age is None:
        out.append(finding(12, "self", "unknown", "The nightly judgement job has not run yet", "low"))
    elif age <= 30 and j.get("status") == "usage_limit":
        out.append(finding(12, "self", "pass", "Last night's AI review was skipped: the Claude plan's usage limit was reached. "
                           "Every code check still ran", "info"))
    elif age <= 30 and j.get("status") == "deferred":
        out.append(finding(12, "self", "pass", "Last night's AI review was postponed to the next usage window. "
                           "Every code check still ran", "info"))
    elif age <= 30 and j.get("status") == "skipped_no_change":
        out.append(finding(12, "self", "pass", "Last night's AI review was not needed: nothing had changed since the last one", "info"))
    elif age > 30 or j.get("status") != "ok":
        out.append(finding(12, "self", "fail", f"The nightly judgement job did not finish ({j.get('status')}: {j.get('why')})",
                           "medium", ["data/ceo/judge.json"], key="judge"))
    else:
        out.append(finding(12, "self", "pass", f"Nightly judgement ran {int(age)} h ago", "info"))
    return out


# ------------------------------------------------------------------ acting


def day_facts(root: Path, now: dt.datetime, mem: dict) -> dict:
    """What the code observed today. The gate uses these, never an action's own claims."""
    day = f"{now.astimezone(TZ):%Y-%m-%d}"
    reruns, tickets, pauses = {}, 0, 0
    for r in read_jsonl(root / "data" / "ceo" / "decisions.jsonl"):
        if r.get("day") != day or r.get("done") != "executed":
            continue
        kind = (r.get("action") or {}).get("type")
        if kind == "rerun_task":
            t = str((r.get("action") or {}).get("task"))
            reruns[t] = reruns.get(t, 0) + 1
        elif kind == "open_ticket":
            tickets += 1
        elif kind == "pause_agent":
            pauses += 1
    reg, _ = read_json(root / "data" / "supervisor" / "registry.json")
    classes = {k: str(v.get("rerun")) for k, v in ((reg or {}).get("tasks") or {}).items() if isinstance(v, dict)}         if isinstance(reg, dict) else {}
    return {"reruns_today": reruns, "tickets_today": tickets, "pauses_today": pauses, "rerun_class": classes,
            "failures": {k: int(v.get("n", 0)) for k, v in (mem.get("task_failures") or {}).items()},
            "owner_holds": []}


def env_values(root: Path, names: tuple[str, ...]) -> dict:
    """Only the named keys, only for a request header. Never logged, never returned to a caller that prints."""
    vals = {}
    try:
        for line in (root / ".env").read_text(encoding="utf-8").splitlines():
            k, sep, v = line.partition("=")
            if sep and k.strip() in names:
                vals[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return vals


def jira_create(root: Path, title: str, text: str, opener=urllib.request.urlopen) -> tuple[str | None, str | None]:
    """(ticket key, error). Creates one Task in project AK through Jira's official REST API."""
    v = env_values(root, ("JIRA_EMAIL", "JIRA_API_TOKEN", "JIRA_SITE"))
    if not (v.get("JIRA_EMAIL") and v.get("JIRA_API_TOKEN")):
        return None, "Jira login not in .env"
    site = v.get("JIRA_SITE") or "https://example.atlassian.net"
    site = site if site.startswith("http") else "https://" + site
    body = {"fields": {"project": {"key": "AK"}, "issuetype": {"name": "Task"}, "summary": clean(title, 200),
                       "labels": ["ceo-agent"],
                       "description": {"type": "doc", "version": 1, "content": [
                           {"type": "paragraph", "content": [{"type": "text", "text": clean(text, 3000) or "(no detail)"}]}]}}}
    req = urllib.request.Request(f"{site.rstrip('/')}/rest/api/3/issue", data=json.dumps(body).encode(), method="POST", headers={
        "Accept": "application/json", "Content-Type": "application/json",
        "Authorization": "Basic " + base64.b64encode(f"{v['JIRA_EMAIL']}:{v['JIRA_API_TOKEN']}".encode()).decode()})
    try:
        with opener(req, timeout=15) as r:
            return json.loads(r.read().decode()).get("key"), None
    except urllib.error.HTTPError as ex:
        return None, f"Jira HTTP {ex.code}"
    except Exception as ex:
        return None, f"Jira unreachable ({type(ex).__name__})"


def schtasks(args: list[str]) -> tuple[bool, str]:
    """Run schtasks.exe on a KDP* task. The caller has already been through the gate."""
    if os.name != "nt":
        return False, "not Windows"
    try:
        r = subprocess.run(["schtasks", *args], capture_output=True, text=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.returncode == 0, (r.stdout or r.stderr).strip()[:160]
    except Exception as ex:
        return False, f"{type(ex).__name__}"


def execute(root: Path, action: dict, mem: dict, *, dry: bool, offline: bool, source: str,
            jira=jira_create, sched=schtasks) -> tuple[str, str]:
    """Carry out one action the gate marked 'alone'. Returns (done, result) where done is
    executed | queued | logged | dry."""
    kind = action.get("type")
    if dry:
        return "dry", "dry run: nothing done"
    if source == "judge" and kind not in JUDGE_MAY:
        return "logged", "proposed by the AI job; left for the daily rounds, which act on observed facts only"
    if source in CEO_SOURCES and kind not in CEO_MAY:
        return recommend(root, action, source)
    if kind == "note":
        return "executed", "in today's note"
    if kind == "request_dashboard":
        append_jsonl(root / "data" / "ceo" / "requests.jsonl",
                     {"at": iso(now_utc()), "for": "dashboard", "title": clean(action.get("title"), 200),
                      "text": clean(action.get("text"), 600), "status": "open"})
        return "executed", "added to data/ceo/requests.jsonl for the dashboard session"
    if kind == "open_ticket":
        if offline:
            return "queued", "offline: the ticket will be opened on the next run"
        key, err = jira(root, action.get("title") or "CEO agent finding", action.get("text") or "")
        if err:
            return "queued", f"{err}; will retry on the next run"
        return "executed", key or "created"
    if kind == "rerun_task":
        task = str(action.get("task"))
        if not task.startswith("KDP"):
            return "logged", "refused: not a KDP task"
        ok, msg = sched(["/Run", "/TN", task])
        return ("executed", "started again") if ok else ("queued", f"could not start it: {msg}")
    if kind == "pause_agent":
        task = str(action.get("task") or "")
        if not task.startswith("KDP") or task.startswith(NO_PAUSE):
            return "logged", "not paused: this task is one the business cannot run without; raised to the owner instead"
        ok, msg = sched(["/Change", "/TN", task, "/DISABLE"])
        if ok:
            mem.setdefault("paused", {})[task] = iso(now_utc())
            nid = note_pause(root, task, str(action.get("text") or "it kept failing"), source)
            if nid:
                mem.setdefault("pause_notes", {})[task] = nid
        return ("executed", "paused (switched off in Task Scheduler; switch it back on to undo)") if ok else ("queued", msg)
    return "logged", "decided; nothing carries this action out automatically yet, so it is in the note"


def recommend(root: Path, action: dict, source: str) -> tuple[str, str]:
    """AK-201: record what the CEO agent would do, without doing it. Task actions are the Supervisor's job;
    anything else waits for the lead or the owner (a ticket or card raised the usual way)."""
    kind = str(action.get("type"))
    who = ("the Supervisor, which owns scheduled tasks" if kind in TASK_KINDS
           else "the lead session or the owner")
    append_jsonl(root / "data" / "ceo" / "recommendations.jsonl",
                 {"at": iso(now_utc()), "source": source, "type": kind,
                  "task": clean(action.get("task"), 120) if action.get("task") else None,
                  "text": clean(action.get("text") or action.get("title"), 300), "for": who, "status": "open"})
    return "recommended", f"recommend-only (AK-201): not done by the CEO agent; left to {who}"


def note_unpause(root, task: str, note_id: str | None) -> None:
    """AK-132: the pause's Work & fixes note turns 'done' once the task is switched back on, so the feed never
    shows a stale 'switched off'. Never raises."""
    if not root:
        return
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import worklog
        worklog.add(Path(root), what=f"'{task}' is switched back on", status="done", note_id=note_id,
                    why="it was paused after repeated failures; it runs on its schedule again", area="agents",
                    ticket="AK-132", who=AGENT_ID, commit=None)
    except Exception:  # noqa: BLE001
        pass


def note_pause(root: Path, task: str, why: str, source: str) -> str | None:
    """AK-114: every pause shows on the dashboard's Work & fixes feed (and the Supervisor reads data/ceo/memory.json
    "paused"). Never raises: the pause itself is already done and logged in decisions.jsonl."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import worklog
        return worklog.add(root, what=f"'{task}' was switched off after repeated failures", status="waiting",
                    why=f"{clean(why, 150)}. Paused by the {'Supervisor' if source == 'supervisor' else 'Chief of Staff'}; "
                        "it stays off until it is fixed and switched back on", area="agents", ticket="AK-114",
                    who=AGENT_ID if source != "supervisor" else "g0_supervisor", commit=None).get("id")
    except Exception:  # noqa: BLE001
        return None


def process(root: Path, pol: dict, proposals: list[tuple[dict, dict]], mem: dict, now: dt.datetime, *,
            source: str, dry: bool, offline: bool, jira=jira_create, sched=schtasks, executor=None,
            extra_facts: dict | None = None) -> tuple[list[dict], list[dict]]:
    """Gate, act and log. proposals: [(finding, action)]. Returns (decision rows, cards for the owner)."""
    day = f"{now.astimezone(TZ):%Y-%m-%d}"
    handled = mem.setdefault("handled", {})
    rows, cards = [], []
    for f, action in proposals:
        key = f"{f['id']}:{action.get('type')}"
        prev = handled.get(key)
        # act on a finding once; only a re-run may repeat, on a later day (the gate limits it to one a day)
        if prev and not (action.get("type") == "rerun_task" and prev.get("day") != day):
            if prev.get("done") != "queued":
                continue
        facts = day_facts(root, now, mem)
        facts.update(extra_facts or {})
        v = policy_mod.decide(pol, action, facts)
        done, result = "refused", v["why"]
        if v["verdict"] == "alone":
            done, result = (executor or execute)(root, action, mem, dry=dry, offline=offline, source=source, jira=jira, sched=sched)
        elif v["verdict"] == "ask" and action.get("type") == "open_ticket":
            done, result = ("dry" if dry else "queued"), "daily ticket limit reached; it will be opened on a later run"
        elif v["verdict"] == "ask":
            done, result = ("dry" if dry else "card"), "raised to the owner as a card"
            cards.append({"finding": f, "action": action, "why": v["why"]})
        row = {"at": iso(now), "day": day, "source": source, "finding": f["id"], "what": f["what"],
               "evidence": f.get("evidence") or [], "action": json.loads(policy_mod.redact(json.dumps(action, ensure_ascii=False))),
               "verdict": v["verdict"], "rule": v["rule"], "why": v["why"], "done": done, "result": clean(result)}
        rows.append(row)
        if not dry:
            # A ticket still waiting (daily limit, Jira down) is logged once, not on every 10-minute run.
            if not (prev and prev.get("done") == "queued" and done == "queued" and prev.get("verdict") == v["verdict"]):
                append_jsonl(root / "data" / "ceo" / "decisions.jsonl", row)
            handled[key] = {"day": day, "done": done, "verdict": v["verdict"]}
    return rows, cards


# ------------------------------------------------------------------ cards, note, state

QUESTION_CARDS = [
    {"id": "g0_ceo-laptop-stays-home", "kind": "decision", "effort": "1 min",
     "what": "When you travel, does this laptop stay at home, switched on? Reply: stays home / comes with me",
     "where": "reply on this card",
     "why": "Every agent runs on this laptop. If it travels closed in a bag, the business stops, and we'd need a small always-on machine instead",
     "when": "before planning any time away"},
    {"id": "g0_ceo-away-budget", "kind": "decision", "effort": "1 min",
     "what": "How much a month (in CAD) is 'it keeps running while I'm away' worth to you? Reply: $0 / up to $10 / up to $25 / a one-time buy is fine",
     "where": "reply on this card",
     "why": "Free: the laptop stays home and awake. About $10 a month: a small cloud computer. About $280-420 once: a small always-on box at home. Nothing is bought without your yes",
     "when": "before planning any time away"},
    {"id": "g0_ceo-away-updates", "kind": "decision", "effort": "1 min",
     "what": "While you're away, how do you want to hear from the business? Reply: weekly summary / only if urgent / both",
     "where": "reply on this card",
     "why": "Urgent means: an account warning, a payment due within 7 days, backups failing two nights running, everything silent for a day, or a platform rejection",
     "when": "before planning any time away"},
    {"id": "g0_ceo-digest-email", "kind": "approval", "effort": "1 min",
     "what": "May the business email that summary to your own email address, from the Kettle & Crayon inbox? Reply: yes / no, dashboard only",
     "where": "reply on this card",
     "why": "On a trip you won't have the dashboard. The email goes only to you, never to anyone else",
     "when": "before planning any time away"},
    {"id": "g0_ceo-review-principles", "kind": "info", "effort": "10 min",
     "what": "Read the list of your rules I wrote down from our chats and tell me what's wrong or missing",
     "where": "docs/owner-operating-principles.md (open it from the Chief of Staff agent page)",
     "why": "The Chief of Staff acts on these rules when you're not there. Much of our chat was voice-to-text, so I may have misheard",
     "when": "this week"},
]


OPS_CHECKS = (1, 3)                       # a scheduled task failing, the Truth Auditor silent: engineering work
ACCOUNT_TYPES = ("new_account",)           # accounts stay hers (CLAUDE.md); never a default
LOGIN_RE = re.compile(r"(?i)^(A login has stopped working|Renew )")


def ask_route(f: dict, act: dict) -> str:
    """AK-108 (the owner, 16 Nov 2026: only money depends on her). Where an 'ask' from the gate goes:
    money    a money card, as before
    account  a plain ask only she can do (signing in again, renewing a login, a new account)
    ops      a job that keeps failing: a fix ticket for a session, no card at all
    default  any other decision: 'We'll <X> on <date> unless you say no'."""
    kind = act.get("type")
    if kind == "money_decision":
        return "money"
    if kind in ACCOUNT_TYPES or LOGIN_RE.match(str(act.get("title") or "")):
        return "account"
    if f.get("check") in OPS_CHECKS or kind in ("rerun_task", "pause_agent") \
            or "needs a fix session" in str(act.get("title") or ""):
        return "ops"
    return "default"


def fix_ticket_action(what: str, act: dict) -> dict:
    return {"type": "open_ticket", "title": clean(f"Fix: {what}", 160),
            "text": clean(f"{what}\n\n{act.get('text') or ''}\n\nRaised by the Chief of Staff (AK-108): a failing job is a "
                          "fix for a session, not a question for the owner. Fix it, then note it with tools/worklog.py.", 1500)}


def default_will(act: dict) -> str:
    """What the default card says will happen. AK-132: act["default"] is often missing (only the nightly review
    writes one), and clean(None) is the text "None", so the card read "We'll None on ..."."""
    title = clean(act.get("title") or "", 120).rstrip("?.")
    fallback = (f"have a session settle '{title}' the way that needs nothing from you (a ticket opens that day)"
                if title else "take the option that does not need you, and open a ticket so a session carries it out")
    return defaults_mod.real_will(act.get("default"), fallback)[:200]


def ask_card(a: dict, now: dt.datetime, prev: list) -> dict:
    """One gate 'ask' -> the card the owner sees (a default unless it is money or an account step)."""
    f, act = a["finding"], a["action"]
    cid = f"{AGENT_ID}-{f['id']}"
    route = ask_route(f, act)
    if route == "default":
        return defaults_mod.card(AGENT_ID, cid, default_will(act), action="open_ticket",
                                 why=clean(f"{act.get('title') or f['what']}. {f['what']} ({a['why']})", 300),
                                 ticket=TICKET, now=now, prev=prev, decision=clean(act.get("title") or f["what"], 160),
                                 detail=clean(act.get("text"), 800))
    item = {"id": cid, "kind": "money" if route == "money" else "account",
            "what": clean(act.get("title") or f["what"], 160), "where": "reply on this card",
            "why": clean((act.get("text") or f["what"]) + " (" + a["why"] + ")", 300),
            "when": "now" if f.get("urgent") else "this week", "effort": "2 min", "blocks": [AGENT_ID],
            "ticket": "AK-8" if route == "money" else TICKET, "check": {"manual": True}, "raised_at": iso(now)}
    if route == "account":
        item["why"] = clean(item["why"] + " Only you can do this: passwords, keys and accounts stay with you.", 400)
    if f.get("urgent"):
        item["due"] = f"{now.astimezone(TZ):%Y-%m-%d}"
    return item


def _cid(item) -> tuple[str, int] | None:
    m = re.match(rf"^{AGENT_ID}-(c(\d+)-\w+)$", str((item or {}).get("id") or "")) if isinstance(item, dict) else None
    return (m.group(1), int(m.group(2))) if m else None


def migrate_card(old: dict, now: dt.datetime, prev: list) -> dict | None:
    """AK-108: a card raised before the rule changed. A task-failure card (c1/c3) goes (legacy_ops opens a fix
    ticket instead); any other non-money decision becomes a default. Money, account and default cards are kept."""
    if old.get("kind") in ("money", "account") or defaults_mod.is_default(old) or old.get("task") == "away-mode":
        return old
    c = _cid(old)
    if not c:
        return old
    if c[1] in OPS_CHECKS:
        return None
    return defaults_mod.card(AGENT_ID, old["id"], default_will({}), action="open_ticket",
                             why=clean(f"{old.get('what')}. {old.get('why') or ''}", 300), ticket=TICKET, now=now,
                             prev=prev, decision=clean(old.get("what"), 160), detail=clean(old.get("why"), 800))


def legacy_ops(prev) -> list[tuple[dict, dict]]:
    """Fix-ticket proposals for c1/c3 cards still open from before AK-108 (their findings were already handled)."""
    out = []
    for old in prev if isinstance(prev, list) else []:
        c = _cid(old)
        if c and c[1] in OPS_CHECKS and old.get("kind") not in ("money", "account"):
            f = {"id": c[0], "check": c[1], "what": clean(old.get("what"), 300), "evidence": ["data/needs/g0_ceo.json"]}
            out.append((f, fix_ticket_action(f["what"], {"text": old.get("why")})))
    return out


def build_needs(root: Path, asks: list[dict], now: dt.datetime, act_default=None) -> tuple[list, dict]:
    items = []
    for c in QUESTION_CARDS:
        items.append(dict(c, blocks=[AGENT_ID], ticket=TICKET, task="away-mode", check={"manual": True}))
    prev, _ = read_json(root / "data" / "needs" / f"{AGENT_ID}.json")
    prev = prev if isinstance(prev, list) else []
    for a in asks:
        items.append(ask_card(a, now, prev))
    summary = {}
    try:
        import owner_answers as fa
        keep_ids = {i["id"] for i in items}
        for old in prev:                                           # an ask stays until she answers it
            if isinstance(old, dict) and old.get("id") not in keep_ids and old.get("raised_at"):
                items.append(migrate_card(old, now, prev))
        items = [i for i in items if i is not None]
        if act_default is not None:                                # AK-108: due defaults are carried out here
            items, _rows, d_acted = defaults_mod.run(root, AGENT_ID, items, act_default, now)
            fa.record(root, d_acted)
        items, acted = fa.settle(root, AGENT_ID, items)
        fa.record(root, acted)
        summary = fa.summary(root, AGENT_ID)
    except Exception as ex:                                       # answers loop broken: keep every card
        summary = {"error": f"{type(ex).__name__}"}
    return items, summary


def write_note(root: Path, findings: list[dict], rows: list[dict], cards_open: int, now: dt.datetime, ev: dict) -> str:
    local = now.astimezone(TZ)
    by = {s: [f for f in findings if f["status"] == s] for s in ("pass", "fail", "unknown")}
    checks = {}
    for f in findings:
        rank = {"fail": 2, "unknown": 1, "pass": 0}[f["status"]]
        checks[f["name"]] = max(checks.get(f["name"], 0), rank)
    n_ok = sum(1 for v in checks.values() if v == 0)
    n_bad = sum(1 for v in checks.values() if v == 2)
    n_unk = sum(1 for v in checks.values() if v == 1)
    trust = ((ev.get("truth") or {}).get("trust") or {}).get("score")
    lines = [f"# Chief of Staff note, {local:%a %d %b %Y}", "",
             f"**Health:** {n_ok} of {len(checks)} checks pass, {n_bad} fail, {n_unk} could not be checked. "
             f"Dashboard trust score: {trust if trust is not None else 'unknown'}/100."]
    did = [r for r in rows if r["done"] == "executed" and r["action"].get("type") != "note"]
    if did:
        lines.append("**Decided and done:** " + "; ".join(
            f"{r['action'].get('type').replace('_', ' ')}: {clean(r['action'].get('title') or r['action'].get('task') or r['what'], 80)}"
            f" ({r['result']})" for r in did[:4]) + ("." if len(did) <= 4 else f"; and {len(did) - 4} more."))
    asked = [r for r in rows if r["done"] == "card"]
    lines.append(f"**Waiting on you:** {cards_open} card(s) in Needs you"
                 + (f", {len(asked)} new today: " + "; ".join(clean(r['action'].get('title') or r['what'], 70) for r in asked[:3]) if asked else "") + ".")
    risks = sorted(by["fail"], key=lambda f: ({"critical": 0, "high": 1, "medium": 2, "low": 3}.get(f["severity"], 4), not f["urgent"]))
    if risks:
        lines.append("**At risk:** " + " | ".join(("URGENT " if f["urgent"] else "") + f["what"][:140] for f in risks[:3])
                     + (f" | and {len(risks) - 3} more in the decision log." if len(risks) > 3 else ""))
    else:
        lines.append("**At risk:** nothing found today.")
    if by["unknown"]:
        lines.append("**Could not check:** " + "; ".join(f["what"][:90] for f in by["unknown"][:3]) + ".")
    recs = [r for r in rows if r["done"] == "recommended"]
    if recs:
        lines.append("**Recommended (the CEO agent only recommends; AK-201):** " + "; ".join(
            f"{r['action'].get('type', '').replace('_', ' ')}: {clean(r['action'].get('task') or r['action'].get('title') or r['what'], 70)}"
            for r in recs[:4]) + ("." if len(recs) <= 4 else f"; and {len(recs) - 4} more in data/ceo/recommendations.jsonl."))
    queued = [r for r in rows if r["done"] in ("queued", "logged")]
    if queued:
        lines.append("**Decided, not yet carried out:** " + "; ".join(
            f"{clean(r['action'].get('title') or r['action'].get('task') or r['what'], 70)} ({r['result'][:70]})" for r in queued[:3]) + ".")
    refused = [r for r in rows if r["verdict"] == "never"]
    if refused:
        lines.append(f"**Refused by the rules:** {len(refused)} ({', '.join(sorted({r['rule'] for r in refused}))}).")
    j = ev.get("judge")
    if isinstance(j, dict) and j.get("status") == "ok" and j.get("summary"):
        lines.append("**Last night's review:** " + clean(j["summary"], 260))
    lines += ["", "Evidence: `data/ceo/decisions.jsonl` (every decision, its rule and its proof), `data/truth/report.json`, Task Scheduler (KDP* tasks)."]
    text = "\n".join(lines) + "\n"
    write_atomic(root / "data" / "ceo" / "notes" / f"{local:%Y-%m-%d}.md", text)
    return text


def write_state(root: Path, now: dt.datetime, findings: list[dict], rows: list[dict], needs: list, answers: dict,
                pol_err: str | None, note_path: str, agreement: dict | None) -> dict:
    fails = [f for f in findings if f["status"] == "fail"]
    unk = [f for f in findings if f["status"] == "unknown"]
    if pol_err:
        status, reason = "PARTLY BUILT", f"Rules file problem ({pol_err}): nothing is decided alone until it is fixed"
    else:
        status = "LIVE"
        top = max(fails, key=lambda f: {"critical": 4, "high": 3, "medium": 2, "low": 1}.get(f["severity"], 0), default=None)
        reason = (f"{len(fails)} thing(s) at risk, {len(unk)} could not be checked. Top: {top['what'][:110]}" if top
                  else f"Rounds done: nothing at risk, {len(unk)} thing(s) could not be checked")
    state = {
        "agent_id": AGENT_ID, "name": NAME, "group": "G0", "kind": "AI", "status": status, "reason": reason,
        "ticket": TICKET, "last_run": iso(now), "last_result": "OK",
        "inputs": ["data/state/*.json", "data/truth/report.json", "data/spend/ledger.json", "data/desk_lead/needs.json",
                   "data/ceo/policy.json", "docs/owner-operating-principles.md"],
        "outputs": [{"label": "Today's note", "path": note_path, "kind": "md"},
                    {"label": "Every decision, with its rule and proof", "path": "data/ceo/decisions.jsonl", "kind": "jsonl"},
                    {"label": "The rules it works under", "path": "data/ceo/policy.json", "kind": "json"},
                    {"label": "the owner's operating principles", "path": "docs/owner-operating-principles.md", "kind": "md"}],
        "metrics": {"checks_failed": len(fails), "checks_unknown": len(unk),
                    "decided_alone_today": sum(1 for r in rows if r["verdict"] == "alone"),
                    "asked_owner_today": sum(1 for r in rows if r["verdict"] == "ask"),
                    "refused_today": sum(1 for r in rows if r["verdict"] == "never"),
                    "cards_open": len(needs),
                    "agreement_pct": (agreement or {}).get("pct"), "agreement_n": (agreement or {}).get("n", 0)},
        "quality": {"checked_by": "g0_truth_auditor", "score": None, "note": "not yet checked"},
        "honesty": "live", "answers": answers,
    }
    write_atomic(root / "data" / "state" / f"{AGENT_ID}.json", state)
    return state


def cmd_rounds(root: Path, *, dry: bool, offline: bool, tasks_mock: Path | None, now: dt.datetime | None = None,
               jira=jira_create, sched=schtasks) -> dict:
    now = now or now_utc()
    pol, pol_err = policy_mod.load(root)
    mem, _ = read_json(root / "data" / "ceo" / "memory.json")
    mem = mem if isinstance(mem, dict) else {}
    ev = collect(root, now, tasks_mock)
    findings = run_checks(ev, mem, now)
    if pol_err:
        findings.append(finding(12, "self", "fail", f"The rules file has a problem: {pol_err}", "critical", ["data/ceo/policy.json"]))
    proposals = [(f, f["action"]) for f in findings if f["status"] == "fail" and f.get("action")]
    rows, asks = process(root, pol, proposals, mem, now, source="rounds", dry=dry, offline=offline, jira=jira, sched=sched)
    # AK-108: a failing job is a fix ticket for a session, not a question for the owner.
    ops = [(a["finding"], fix_ticket_action(a["finding"]["what"], a["action"])) for a in asks
           if ask_route(a["finding"], a["action"]) == "ops"]
    prev_needs, _ = read_json(root / "data" / "needs" / f"{AGENT_ID}.json")
    ops += legacy_ops(prev_needs)
    asks = [a for a in asks if ask_route(a["finding"], a["action"]) != "ops"]
    if ops:
        more, _ = process(root, pol, ops, mem, now, source="rounds", dry=dry, offline=offline, jira=jira, sched=sched)
        rows += more
    agreement = score(root)
    if dry:
        return {"findings": findings, "decisions": rows, "asks": len(asks), "policy_error": pol_err, "dry": True}

    def act_default(item: dict) -> tuple[bool, str]:
        """A default whose window passed: open a ticket (through the gate) so a session carries out the decision."""
        d = item["default"]
        f = {"id": item["id"].removeprefix(f"{AGENT_ID}-") + "-default", "check": 13,
             "what": clean(item.get("decision") or item["what"], 300), "evidence": ["data/defaults/log.jsonl"]}
        act = {"type": "open_ticket", "title": clean(f"Default taken: {item.get('decision') or item['what']}", 160),
               "text": clean(f"the owner did not say no by {d.get('due_at')}, so we go ahead: we'll {d.get('will')}.\n\n"
                             f"{item.get('detail') or item.get('why') or ''}\n\nAK-108 rule: only money depends on the owner. "
                             "Carry this out, then note it with tools/worklog.py.", 2500)}
        r, _ = process(root, pol, [(f, act)], mem, now, source="rounds", dry=False, offline=offline, jira=jira, sched=sched)
        if not r:
            return True, "the ticket was already opened on an earlier run"
        return r[-1]["done"] == "executed", f"ticket: {r[-1]['result']}"

    needs, answers = build_needs(root, asks, now, act_default)
    write_atomic(root / "data" / "needs" / f"{AGENT_ID}.json", needs)
    (root / "data" / "ceo").mkdir(parents=True, exist_ok=True)
    (root / "data" / "ceo" / "decisions.jsonl").touch()            # the log exists even on a day with no decisions
    cards_open = len(ev.get("cards") or []) if ev.get("cards") is not None else len(needs)
    note = write_note(root, findings, rows, max(cards_open, len(needs)), now, ev)
    mem["last_rounds"] = iso(now)
    write_atomic(root / "data" / "ceo" / "memory.json", mem)
    state = write_state(root, now, findings, rows, needs, answers, pol_err,
                        f"data/ceo/notes/{now.astimezone(TZ):%Y-%m-%d}.md", agreement)
    return {"findings": findings, "decisions": rows, "asks": len(asks), "policy_error": pol_err, "note": note, "state": state}


# ------------------------------------------------------------------ the nightly judgement job (AI)

JUDGE_SCHEMA = {
    "type": "object", "required": ["summary", "findings", "predictions"], "additionalProperties": False,
    "properties": {
        "summary": {"type": "string", "maxLength": 400},
        "findings": {"type": "array", "maxItems": 5, "items": {
            "type": "object", "required": ["what", "owner_would_ask", "evidence", "principle", "action"],
            "additionalProperties": False,
            "properties": {
                "what": {"type": "string", "maxLength": 300},
                "owner_would_ask": {"type": "string", "maxLength": 200},
                "evidence": {"type": "string", "maxLength": 200},
                "principle": {"type": "string", "maxLength": 12},
                "default": {"type": "string", "maxLength": 200},
                "action": {"type": "object", "required": ["type", "title", "text"], "additionalProperties": False,
                           "properties": {"type": {"type": "string"}, "title": {"type": "string", "maxLength": 160},
                                          "text": {"type": "string", "maxLength": 800}}}}}},
        "predictions": {"type": "array", "maxItems": 20, "items": {
            "type": "object", "required": ["need_id", "predicted", "principle"], "additionalProperties": False,
            "properties": {"need_id": {"type": "string"}, "predicted": {"type": "string", "enum": ["done", "no", "change", "unsure"]},
                           "principle": {"type": "string", "maxLength": 12}}}},
    },
}


def build_pack(root: Path, now: dt.datetime, tasks_mock: Path | None = None) -> dict:
    """The evidence the AI job may see: compact, redacted, no secrets, no .env."""
    ev = collect(root, now, tasks_mock)
    mem, _ = read_json(root / "data" / "ceo" / "memory.json")
    findings = run_checks(ev, dict(mem) if isinstance(mem, dict) else {}, now)
    truth = ev.get("truth") or {}
    pack = {
        "generated_at": iso(now),
        "checklist": [{"check": f["name"], "status": f["status"], "what": f["what"]} for f in findings],
        "agents": {aid: {"status": a.get("status"), "reason": clean(a.get("reason"), 220), "last_run": a.get("last_run"),
                         "last_result": a.get("last_result"), "kind": a.get("kind"), "metrics": a.get("metrics")}
                   for aid, a in (ev.get("agents") or {}).items() if not a.get("unreadable")},
        "truth": {"trust": truth.get("trust"), "findings": [
            {k: clean(f.get(k), 200) for k in ("severity", "subject", "claim", "real", "first_seen")}
            for f in (truth.get("findings") or []) if isinstance(f, dict) and f.get("severity") in ("critical", "high", "medium")]},
        "open_cards": [{"need_id": c.get("id"), "what": clean(c.get("what"), 200), "kind": c.get("kind"),
                        "why": clean(c.get("why"), 200)} for c in (ev.get("cards") or [])
                       if not str(c.get("id", "")).startswith(AGENT_ID)],
        "chat_questions": [{"at": q.get("at"), "question": clean(q.get("question"), 200),
                            "answered_where": q.get("answered_where")} for q in (ev.get("questions") or [])[-15:]],
        "recent_decisions": [{k: r.get(k) for k in ("day", "what", "verdict", "rule", "done")}
                             for r in read_jsonl(root / "data" / "ceo" / "decisions.jsonl")[-20:]],
    }
    return json.loads(policy_mod.redact(json.dumps(pack, ensure_ascii=False)))


JUDGE_TASK = """Do tonight's review. Read evidence.json (what the business looks like right now),
principles.md (the owner's rules, with ids like A1, C3, E3) and policy.json (what you may propose).
1. Find up to 5 things the owner would challenge if she looked tonight, that the checklist in evidence.json
   has NOT already caught. For each: say what, the question she would ask, where in evidence.json you saw it,
   the principle id it rests on, and ONE proposed action whose type is from policy.json.
   the owner's rule (16 Nov 2026): only money depends on her. So for anything that is not money, also say in
   "default" what the business will do on its own if she does not say no within two days (a short phrase that
   reads after "We'll", e.g. "use free real-hand stock footage instead of asking you to film"). Prefer the
   option that does not need her. A default may never spend, accept terms, create or change an account,
   or touch KDP.
   If nothing qualifies, return an empty list. Do not pad. Do not repeat anything in recent_decisions.
2. For every card in open_cards, predict how she will answer: done, no, change or unsure, with the principle id.
   Say unsure when no principle clearly applies.
3. Write a summary of at most two plain sentences for her note.
Answer with JSON only."""


def judge_check(answer) -> list[str]:
    problems = []
    for f in (answer or {}).get("findings") or []:
        if not re.fullmatch(r"[A-G]\d{1,2}", str(f.get("principle", ""))):
            problems.append(f"principle id '{f.get('principle')}' is not one from principles.md")
    return problems


def cmd_judge(root: Path, *, dry: bool, now: dt.datetime | None = None, run_job=None, tasks_mock: Path | None = None,
              jira=jira_create, sched=schtasks) -> dict:
    now = now or now_utc()
    pol, pol_err = policy_mod.load(root)
    pack = build_pack(root, now, tasks_mock)
    ceo = root / "data" / "ceo"
    write_atomic(ceo / "pack.json", pack)
    if dry:
        return {"status": "dry", "pack_bytes": len(json.dumps(pack))}
    prev, _ = read_json(ceo / "judge.json")
    prev = prev if isinstance(prev, dict) else {}
    fp = pack_fingerprint(pack)
    quiet = {"at": iso(now), "model": None, "cost_usd": 0.0, "summary": prev.get("summary", ""), "findings": 0, "cards": 0,
             "fingerprint": prev.get("fingerprint"), "reviewed_at": prev.get("reviewed_at")}
    # 1. Nothing changed since the last real review (and it was under a week ago): spend no usage at all.
    if fp == prev.get("fingerprint") and (hours_since(prev.get("reviewed_at"), now) or 999) < 7 * 24:
        rec = {**quiet, "status": "skipped_no_change", "why": "nothing has changed since the last review"}
        write_atomic(ceo / "judge.json", rec)
        return rec
    # 2. the owner's ceiling (14 Nov 2026): never above Opus 5.5, never Fable. A config that names one is refused.
    ok, why = policy_mod.model_allowed(effective_model(root, AGENT_ID))
    if not ok:
        rec = {**quiet, "status": "refused_model", "why": f"not started: {why}", "summary": ""}
        write_atomic(ceo / "judge.json", rec)
        return rec
    # 3. The plan's usage limit was hit a moment ago by another job: don't start one more.
    hit = recent_usage_limit(root, now)
    if hit:
        rec = {**quiet, "status": "usage_limit", "why": f"not started: {hit}", "summary": ""}
        write_atomic(ceo / "judge.json", rec)
        return rec
    if run_job is None:
        import ai_runtime
        run_job = ai_runtime.run_job
    res = run_job(str(root), AGENT_ID, f"judge-{now.astimezone(TZ):%Y-%m-%d}", str(root / "docs" / "agents" / f"{AGENT_ID}.md"),
                  JUDGE_TASK, JUDGE_SCHEMA,
                  files={"evidence.json": str(ceo / "pack.json"), "policy.json": str(ceo / "policy.json"),
                         "principles.md": str(root / "docs" / "owner-operating-principles.md")},
                  check=judge_check)
    record = {"at": iso(now), "status": res.get("status"), "why": clean(res.get("why"), 200), "model": res.get("model"),
              "cost_usd": res.get("cost_usd"), "summary": "", "findings": 0, "cards": 0}
    record.update(fingerprint=prev.get("fingerprint"), reviewed_at=prev.get("reviewed_at"))
    if not res.get("ok") or not isinstance(res.get("answer"), dict):
        if is_usage_limit(res.get("why")):
            record["status"] = "usage_limit"                        # a known, quiet class: see USAGE_LIMIT
        write_atomic(ceo / "judge.json", record)                    # never invent a verdict
        return record
    record.update(fingerprint=fp, reviewed_at=iso(now))
    ans = res["answer"]
    mem, _ = read_json(ceo / "memory.json")
    mem = mem if isinstance(mem, dict) else {}
    proposals = []
    for f in ans.get("findings") or []:
        act = dict(f.get("action") or {})
        if str(f.get("default") or "").strip():
            act["default"] = clean(f.get("default"), 200)
        act["text"] = f"{act.get('text', '')}\n\nOwner would ask: {f.get('owner_would_ask')}\nSeen in: {f.get('evidence')}\nPrinciple: {f.get('principle')}\nRaised by the Chief of Staff's nightly review (an AI job; verify before acting)."
        proposals.append((finding(10, "judgement", "fail", f.get("what", ""), "medium", ["data/ceo/pack.json"], act,
                                  key=str(f.get("what"))), act))
    rows, asks = process(root, pol, proposals, mem, now, source="judge", dry=False, offline=False, jira=jira, sched=sched)
    asks = asks[:MAX_AI_CARDS]                                      # an AI job may not flood her with cards
    if asks:
        prev, _ = read_json(root / "data" / "needs" / f"{AGENT_ID}.json")
        prev = prev if isinstance(prev, list) else []
        have = {i.get("id") for i in prev if isinstance(i, dict)}
        for a in asks:
            cid = f"{AGENT_ID}-{a['finding']['id']}"
            if cid not in have:
                if ask_route(a["finding"], a["action"]) == "ops":   # AK-108: a broken job is a fix ticket, not a question
                    process(root, pol, [(a["finding"], fix_ticket_action(a["finding"]["what"], a["action"]))], mem,
                            now, source="rounds", dry=False, offline=False, jira=jira, sched=sched)
                    continue
                prev.append(ask_card(a, now, prev))
        write_atomic(root / "data" / "needs" / f"{AGENT_ID}.json", prev)
    known = {c["need_id"] for c in pack.get("open_cards") or []}
    for p in ans.get("predictions") or []:
        if p.get("need_id") in known:
            append_jsonl(ceo / "predictions.jsonl", {"at": iso(now), "need_id": p["need_id"], "predicted": p.get("predicted"),
                                                     "principle": p.get("principle")})
    write_atomic(ceo / "memory.json", mem)
    record.update(summary=clean(ans.get("summary"), 400), findings=len(proposals), cards=len(asks),
                  refused=sum(1 for r in rows if r["verdict"] == "never"))
    write_atomic(ceo / "judge.json", record)
    return record


def score(root: Path) -> dict:
    """How often the AI job's prediction matched what the owner really answered. Only predictions made
    BEFORE her answer count; 'unsure' is not a guess and is reported separately."""
    try:
        import owner_answers as fa
    except Exception:
        return {"n": 0, "pct": None, "unsure": 0}
    first = {}
    for p in read_jsonl(root / "data" / "ceo" / "predictions.jsonl"):
        first.setdefault(p.get("need_id"), p)
    replies = {}
    for r in read_jsonl(root / "data" / "inbox" / "replies.jsonl"):
        if r.get("by") == "needs_checks":
            continue
        replies[r.get("need_id")] = r                                # her latest word on each card
    n = hit = unsure = 0
    for nid, p in first.items():
        r = replies.get(nid)
        if not r or (parse_time(r.get("at")) or now_utc()) <= (parse_time(p.get("at")) or now_utc()):
            continue
        real = fa.verdict(r)
        if real not in ("done", "no", "change"):
            continue
        if p.get("predicted") == "unsure":
            unsure += 1
            continue
        n += 1
        hit += int(p.get("predicted") == real)
    return {"n": n, "pct": round(100 * hit / n) if n else None, "unsure": unsure}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G0 CEO agent (Chief of Staff)")
    ap.add_argument("cmd", nargs="?", default="rounds", choices=["rounds", "judge", "score", "status"])
    ap.add_argument("--root", default=str(REPO))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--offline", action="store_true", help="no Jira calls; tickets wait for the next run")
    ap.add_argument("--tasks", help="read scheduled tasks from this JSON file instead of Task Scheduler (tests)")
    ap.add_argument("--log", help="append one line per run to this file")
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    line, code = "", 0
    try:
        if a.cmd == "rounds":
            r = cmd_rounds(root, dry=a.dry_run, offline=a.offline, tasks_mock=Path(a.tasks) if a.tasks else None)
            f = r["findings"]
            line = (f"rounds{' (dry)' if a.dry_run else ''}: {sum(x['status'] == 'pass' for x in f)} pass, "
                    f"{sum(x['status'] == 'fail' for x in f)} fail, {sum(x['status'] == 'unknown' for x in f)} unknown; "
                    f"{len(r['decisions'])} decisions, {r['asks']} for the owner")
            if a.dry_run:
                for x in f:
                    if x["status"] != "pass":
                        print(f"  [{x['status']:7}] {x['name']:9} {x['what'][:150]}")
                for d in r["decisions"]:
                    print(f"  -> {d['verdict']:5} {d['action'].get('type'):17} {d['rule']:18} {d['what'][:90]}")
            elif r.get("note"):
                print(r["note"])
        elif a.cmd == "judge":
            r = cmd_judge(root, dry=a.dry_run, tasks_mock=Path(a.tasks) if a.tasks else None)
            line = f"judge: {r.get('status')} {r.get('why', '')} findings={r.get('findings', 0)} pack={r.get('pack_bytes', '')}"
        elif a.cmd == "score":
            line = "agreement: " + json.dumps(score(root))
        else:
            s, err = read_json(root / "data" / "state" / f"{AGENT_ID}.json")
            line = f"{(s or {}).get('status', 'NOT RUN YET')}: {(s or {}).get('reason', err)}"
    except Exception as ex:                                           # a crash must be visible, never silent
        line, code = f"{a.cmd} CRASHED: {type(ex).__name__}: {policy_mod.redact(ex)}"[:300], 1
        if a.cmd == "rounds" and not a.dry_run:
            try:
                s, _ = read_json(root / "data" / "state" / f"{AGENT_ID}.json")
                s = s if isinstance(s, dict) else {"agent_id": AGENT_ID, "name": NAME, "group": "G0", "kind": "AI",
                                                   "ticket": TICKET, "inputs": [], "outputs": [], "metrics": {},
                                                   "quality": {"checked_by": "g0_truth_auditor", "score": None,
                                                               "note": "not yet checked"}}
                s.update(status="PARTLY BUILT", reason=line[:200], last_run=iso(now_utc()), last_result="FAILED", honesty="live")
                write_atomic(root / "data" / "state" / f"{AGENT_ID}.json", s)
            except Exception:
                pass
    print(line)
    if a.log:
        try:
            append_line = f"{iso(now_utc())} {line}\n"
            Path(a.log).parent.mkdir(parents=True, exist_ok=True)
            with open(a.log, "a", encoding="utf-8") as fh:
                fh.write(append_line)
        except OSError:
            pass
    return code


if __name__ == "__main__":
    sys.exit(main())
