#!/usr/bin/env python3
"""G6 daily live canary (AK-180): did yesterday's posts really go out, with none expired?

A black-box check on the result, not on any one part (the SRE "canary": test what the customer sees).
Each morning ("KDP Posting canary" task, S4U, priority 4) it reads the post ledger for YESTERDAY (local
day) and asks four plain questions:
  sent      did at least one post with a slot yesterday reach a platform?
  expired   did any post with a slot yesterday expire unsent?
  ran       did the marketing coordinator run yesterday at all (the PC can be off or asleep)?
  media     can the website serve the pictures and videos of the posts due next (data/g6/media_check.json)?

Pass = sent >= 1 and expired == 0. AK-196: an expired post is a FAIL, whatever the fallback did afterwards (the
fallback can only protect the days ahead; 7-9 Dec were marked "fixed" with 2, 3 and 4 posts expired, so nobody
was told). Such a day always raises the card and the Jira ticket. On a fail it applies the fallback itself, never waiting for anyone:
  1. redeploy the website and re-check every due file (g6_golive.ensure_media, with the AK-180 size guard);
  2. the loop owner fills each of the next days that would be empty (g6_loop_owner.fill: pull an approved pin
     forward, or draft a fresh pin, or render one more clip).
Only when the fallback ALSO fails does it raise a card (data/needs/g6_canary.json) and open one Jira ticket
(at most one a day). Every day's result is one line in data/g6/canary.jsonl and the latest in
data/state/g6_canary.json, which the dashboard and the Truth Auditor read ("done means proven on the next
real run").

  python tools/agents/g6_canary.py run   [--root R] [--dry-run] [--now ISO] [--log out/canary.log]
  python tools/agents/g6_canary.py check [--root R]                 # read only, prints the verdict
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys

AGENTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(AGENTS_DIR))
if AGENTS_DIR not in sys.path:
    sys.path.insert(0, AGENTS_DIR)

AGENT_ID = "g6_canary"
TICKET = "AK-180"
TASK = "KDP Posting canary"
SENT_EVENTS = ("sent",)   # only a confirmed send counts; "scheduled"/"released" are still on their way (AK-213 follow-up)
PENDING_EVENTS = ("scheduled", "released")
HISTORY = os.path.join("data", "g6", "canary.jsonl")
NEED_ID = f"{AGENT_ID}-fallback-failed"


def _now_iso(now: dt.datetime) -> str:
    return now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _local_day(iso, tz) -> dt.date | None:
    try:
        return dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).astimezone(tz).date()
    except (TypeError, ValueError):
        return None


def day_outcome(root: str, day: dt.date) -> dict:
    """What happened to the posts whose slot was on `day`. Walks every ledger event in order, so a post
    that expired on its slot and was re-planned later still counts as expired for that day."""
    import g6_coordinator as C
    path = os.path.join(root, "data", "g6", "post_ledger.jsonl")
    due: dict = {}
    sent, expired, damaged = set(), set(), 0
    try:
        fh = open(path, encoding="utf-8")
    except OSError:
        return {"date": day.isoformat(), "sent": 0, "expired": 0, "planned": 0, "scheduled_unconfirmed": 0,
                "ledger": "missing",
                "sent_ids": [], "expired_ids": []}
    planned_for_day, pending = set(), set()
    with fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except ValueError:
                damaged += 1
                continue
            if not isinstance(r, dict):          # AK-206: a valid-JSON line that isn't a row ([1,2]) is damage, not a crash
                damaged += 1
                continue
            pid, ev = r.get("post_id"), r.get("event")
            if r.get("due_at"):
                due[pid] = r["due_at"]
            d = _local_day(due.get(pid), C.TZ)
            if d != day:
                continue
            if ev == "planned":
                planned_for_day.add(pid)
            elif ev in SENT_EVENTS:
                sent.add(pid)
            elif ev in PENDING_EVENTS:
                pending.add(pid)
            elif ev == "expired":
                expired.add(pid)
    expired -= sent           # expired once, then sent later on the same day's slot: it went out
    pending -= sent           # handed to Buffer/the feed but never confirmed sent: not counted as sent
    return {"date": day.isoformat(), "sent": len(sent), "expired": len(expired), "planned": len(planned_for_day),
            "scheduled_unconfirmed": len(pending),
            "sent_ids": sorted(sent)[:20], "expired_ids": sorted(expired)[:20], "damaged_lines": damaged}


def coordinator_ran(root: str, day: dt.date) -> bool | None:
    """Did a 'daily' run start on `day` (local)? None when there is no log to tell."""
    import g6_coordinator as C
    log = os.path.join(root, "out", "marketing.log")
    if not os.path.isfile(log):
        return None
    pat = re.compile(r"^--- (\S+) daily")
    try:
        size = os.path.getsize(log)
        with open(log, encoding="utf-8", errors="replace") as fh:
            fh.seek(max(0, size - 2_000_000))
            for line in fh:
                m = pat.match(line)
                if m and _local_day(m.group(1), C.TZ) == day:
                    return True
    except OSError:
        return None
    return False


def check(root: str, now: dt.datetime) -> dict:
    """The verdict on yesterday. Read only."""
    import g6_coordinator as C
    yesterday = now.astimezone(C.TZ).date() - dt.timedelta(days=1)
    out = day_outcome(root, yesterday)
    out["coordinator_ran"] = coordinator_ran(root, yesterday)
    media = _read(os.path.join(root, "data", "g6", "media_check.json"), {}) or {}
    out["media_ok"] = media.get("ok")
    out["media_missing"] = len(media.get("missing") or [])
    out["media_deploy"] = media.get("deployed")
    problems = []
    if out["sent"] < 1:
        problems.append("nothing went out")
    if out["expired"]:
        problems.append(f"{out['expired']} post(s) expired unsent")
    if out["coordinator_ran"] is False:
        problems.append("the marketing coordinator did not run (PC off or asleep, or the task failed)")
    if media.get("ok") is False:
        problems.append(f"{out['media_missing']} due picture(s)/video(s) not on the website"
                        + (f" (last deploy: {media.get('deployed')})" if media.get("deployed") else ""))
    out["problems"] = problems
    out["pass"] = out["sent"] >= 1 and out["expired"] == 0
    return out


def apply_fallback(root: str, now: dt.datetime, dry_run: bool = False, publishers=None, owner_fill=None,
                   media_fn=None) -> dict:
    """Redeploy the website and re-check media, then fill the empty days ahead. Never raises."""
    res = {"media": None, "fill": None}
    try:
        import g6_golive as G
        import g6_publishers as P
        if publishers is None:
            env = P.load_env(os.path.join(root, ".env"))
            P.CHANNELS_FILE = os.path.join(root, "data", "g6", "buffer_channels.json")
            publishers = P.Publishers(env)
        res["media"] = (media_fn or G.ensure_media)(root, publishers, now, dry_run=dry_run)
    except Exception as e:  # noqa: BLE001
        res["media"] = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
    try:
        import g6_loop_owner as LO
        res["fill"] = (owner_fill or LO.fill)(root, now, dry_run=dry_run)
    except Exception as e:  # noqa: BLE001
        res["fill"] = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
    res["ok"] = bool((res["media"] or {}).get("ok", False)) and bool((res["fill"] or {}).get("ok", False))
    return res


def _history_write(root: str, rec: dict) -> None:
    path = os.path.join(root, HISTORY)
    rows = []
    try:
        with open(path, encoding="utf-8") as fh:
            rows = [json.loads(x) for x in fh if x.strip()]
    except (OSError, ValueError):
        rows = []
    rows = [r for r in rows if r.get("date") != rec["date"]] + [rec]
    rows.sort(key=lambda r: str(r.get("date")))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for r in rows[-400:]:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def history(root: str, n: int = 14) -> list[dict]:
    try:
        with open(os.path.join(root, HISTORY), encoding="utf-8") as fh:
            return [json.loads(x) for x in fh if x.strip()][-n:]
    except (OSError, ValueError):
        return []


def run(root: str, now: dt.datetime, dry_run: bool = False, jira=None, **kw) -> dict:
    """Check yesterday; on a fail apply the fallback; escalate only if the fallback failed too."""
    import g6_publishers as P
    rec = check(root, now)
    rec["checked_at"] = _now_iso(now)
    rec["fallback"] = None
    rec["escalated"] = None
    if not rec["pass"] or rec.get("media_ok") is False:
        fb = apply_fallback(root, now, dry_run=dry_run, **kw)
        rec["fallback"] = {"ok": fb["ok"],
                           "media": {k: (fb["media"] or {}).get(k) for k in ("ok", "deployed", "error")}
                           | {"missing": len((fb["media"] or {}).get("missing") or [])},
                           "filled": len((fb["fill"] or {}).get("filled") or []),
                           "unfilled": (fb["fill"] or {}).get("unfilled"),
                           "fill_error": (fb["fill"] or {}).get("error")}
        if (not fb["ok"] or rec["expired"]) and not dry_run:
            rec["escalated"] = escalate(root, rec, now, jira)
    # AK-196: "fixed" only when the fallback repaired something that had not yet cost a post (media, an empty day
    # ahead). A post that expired is lost: the day failed.
    rec["verdict"] = ("pass" if rec["pass"] else "fail" if rec["expired"]
                      else "fixed" if (rec["fallback"] or {}).get("ok") else "fail")
    if not dry_run:
        _history_write(root, {k: rec[k] for k in ("date", "verdict", "sent", "expired", "planned", "coordinator_ran",
                                                  "media_ok", "problems", "fallback", "escalated", "checked_at")})
        write_state(root, rec, now)
        P.atomic_write_json(os.path.join(root, "data", "needs", f"{AGENT_ID}.json"), needs(rec, now))
    return rec


def escalate(root: str, rec: dict, now: dt.datetime, jira=None) -> dict:
    """One Jira ticket a day at most, only when the fallback failed too."""
    prev = _read(os.path.join(root, "data", "state", f"{AGENT_ID}.json"), {}) or {}
    last = (prev.get("escalation") or {})
    if last.get("date") == rec["date"] and last.get("ticket"):
        return last
    title = (f"Posting canary: {rec['expired']} post(s) expired unsent on {rec['date']}" if rec.get("expired")
             else f"Posting canary: posts did not go out on {rec['date']} and the fallback failed")
    text = (f"Problems: {'; '.join(rec['problems']) or 'none recorded'}. Fallback: {json.dumps(rec['fallback'])[:1500]}. "
            f"Raised automatically by {TASK} (AK-180). Details: data/g6/canary.jsonl.")
    key, err = None, None
    try:
        if jira is None:
            from pathlib import Path
            import g0_ceo
            key, err = g0_ceo.jira_create(Path(root), title, text)
        else:
            key, err = jira(title, text)
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}"
    return {"date": rec["date"], "ticket": key, "error": err, "at": _now_iso(now)}


def needs(rec: dict, now: dt.datetime) -> list[dict]:
    """A card only when the fallback failed: nothing for the owner to do then either, except know."""
    if rec["verdict"] != "fail" or not rec.get("fallback"):
        return []
    esc = rec.get("escalated") or {}
    return [{
        "id": NEED_ID,
        "what": (f"{rec['expired']} post(s) expired unsent on {rec['date']}" if rec.get("expired")
                 else f"Posts did not go out on {rec['date']}, and the automatic fallback could not fix it"),
        "where": "Nothing for you to do: the lead session picks up Jira " + (esc.get("ticket") or "AK-180"),
        "why": ("; ".join(rec["problems"]) or "no post went out")[:400],
        "when": "today", "effort": "0 min for you", "blocks": ["g6_coordinator"], "ticket": esc.get("ticket") or TICKET,
        "kind": "info", "task": "marketing", "raised_at": rec["checked_at"],
        "check": {"json": {"file": f"data/state/{AGENT_ID}.json", "path": "metrics.yesterday_ok", "equals": 1}},
    }]


def write_state(root: str, rec: dict, now: dt.datetime) -> None:
    import g6_publishers as P
    hist = history(root, 14) or [rec]
    days = len(hist)
    good = sum(1 for h in hist if h.get("verdict") in ("pass", "fixed"))
    reason = {"pass": f"Yesterday ({rec['date']}) {rec['sent']} post(s) went out, none expired.",
              "fixed": f"Yesterday ({rec['date']}) failed ({'; '.join(rec['problems'])}); the fallback fixed what is due next.",
              "fail": f"Yesterday ({rec['date']}) failed ({'; '.join(rec['problems'])})"
                      + (": an expired post is lost, so the day counts as failed." if rec.get("expired")
                         else " and the fallback did not fix it.")}[rec["verdict"]]
    prev = _read(os.path.join(root, "data", "state", f"{AGENT_ID}.json"), {}) or {}
    st = {
        "agent_id": AGENT_ID, "name": "Posting canary", "group": "G6", "kind": "code",
        "status": "LIVE", "reason": reason, "ticket": TICKET, "last_run": _now_iso(now),
        "last_result": "OK" if rec["verdict"] != "fail" else "FAILED",
        "inputs": ["data/g6/post_ledger.jsonl", "out/marketing.log", "data/g6/media_check.json"],
        "outputs": [{"label": "Canary result per day", "path": HISTORY, "kind": "jsonl"},
                    {"label": "Loop owner: fallbacks applied", "path": "data/g6/loop_owner.json", "kind": "json"}],
        "metrics": {"yesterday_ok": 1 if rec["verdict"] != "fail" else 0, "yesterday_sent": rec["sent"],
                    "yesterday_expired": rec["expired"], "days_checked": days, "days_ok": good,
                    "days_passed_clean": sum(1 for h in hist if h.get("verdict") == "pass")},
        "yesterday": {k: rec.get(k) for k in ("date", "verdict", "sent", "expired", "planned", "coordinator_ran",
                                               "media_ok", "problems", "fallback")},
        "history": [{k: h.get(k) for k in ("date", "verdict", "sent", "expired")} for h in hist],
        "escalation": rec.get("escalated") or prev.get("escalation"),
        "honesty": "live",
    }
    P.atomic_write_json(os.path.join(root, "data", "state", f"{AGENT_ID}.json"), st)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "check"])
    ap.add_argument("--root", default=REPO)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--now")
    ap.add_argument("--log")
    a = ap.parse_args(argv)
    if a.log:     # pythonw has no console: the scheduled task writes here
        os.makedirs(os.path.dirname(os.path.abspath(a.log)), exist_ok=True)
        sys.stdout = sys.stderr = open(a.log, "a", encoding="utf-8")
    now = dt.datetime.fromisoformat(a.now.replace("Z", "+00:00")) if a.now else dt.datetime.now(dt.timezone.utc)
    rec = check(a.root, now) if a.cmd == "check" else run(a.root, now, dry_run=a.dry_run)
    print(f"--- {_now_iso(now)} {a.cmd}: " + json.dumps(rec, ensure_ascii=False)[:2000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
