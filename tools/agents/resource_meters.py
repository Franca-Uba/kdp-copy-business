#!/usr/bin/env python3
"""Resource meters (AK-86 slice 2): every limited resource the business runs on, in one panel.

the owner (14 Nov 2026): run the business like a company with a fixed amount of resources each week or
month, planning its work to fit. This module only MEASURES; each rule that defers work already lives
with the agent that owns the resource, and it stays there (nothing is re-implemented here):

  resource                    period   meter read from                         rule that defers work (owner)
  Claude 5-hour / week        5h/wk    usage_governor (plan's rate_limit_event) usage_governor.decide in ai_runtime
  Claude AI jobs today        day      ai_runtime.summary (data/ai_usage.jsonl) ai_runtime daily cap
  Cloudflare neurons (art)    day      out/factory-quota.json                   book_factory daily_calls; resumes 00:00 UTC
  Canopy lookups              month    canopy_ledger (data/archive.db)          canopy_ledger caps per purpose
  Buffer queue                now      g6_coordinator state, BUFFER_QUEUE_CAP   g6_coordinator sends ahead only into free slots
  fal.ai video credit         once     g6_ai_video ledger (ai_video_spend.jsonl) g6_ai_video.budget ceiling
  Google Drive space          now      g0_drive_backup state                    g0_drive_backup
  Laptop memory               now      ai_runtime.mem_status                    ai_runtime RAM guard
  YouTube Data API quota      day      not metered yet                          g6_publishers stops on quotaExceeded
  Laptop awake time           -        not metered yet                          tasks run on wake (missed-start rule)

Each meter: {id, name, serves, period, used, limit, unit, left_pct, label, as_of, next_refill, rule,
used_by, status}. label is one of measured | estimate | not metered yet | not yet checked, and the
dashboard shows it, so nothing is made to look more certain than it is. A meter whose source is
missing or broken shows "not yet checked", never a crash and never full.

Overall mode: "normal", or "low-resource mode" when a meter that keeps posting or books moving is
used up or nearly so (posting and books first, research last).

  python tools/agents/resource_meters.py [--root R] [--json]   # writes data/state/resource_meters.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys

AGENTS_DIR = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.dirname(AGENTS_DIR)
REPO = os.path.dirname(TOOLS)
for _p in (AGENTS_DIR, TOOLS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

AGENT_ID = "resource_meters"
TICKET = "AK-86"
SERVES_ORDER = {"posting": 0, "books": 1, "everything": 2, "safety": 3, "research": 4}
LOW_PCT = 10.0                         # a posting/books meter with less than this left -> low-resource mode


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso(t: dt.datetime | None) -> str | None:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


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


def meter(mid, name, serves, period, used=None, limit=None, unit="", label="measured", as_of=None,
          next_refill=None, rule="", used_by=None, note=None) -> dict:
    left = None
    try:
        if used is not None and limit:
            left = round(max(0.0, min(100.0, 100 - float(used) / float(limit) * 100)), 1)
    except (TypeError, ValueError, ZeroDivisionError):
        left = None
    if label in ("not metered yet", "not yet checked"):
        status = "unknown"
    elif left is None:
        status = "unknown"
    else:
        status = "empty" if left <= 0 else "low" if left < LOW_PCT else "ok"
    return {"id": mid, "name": name, "serves": serves, "period": period, "used": used, "limit": limit,
            "unit": unit, "left_pct": left, "label": label, "as_of": as_of, "next_refill": next_refill,
            "rule": rule, "used_by": used_by or {}, "note": note, "status": status}


def broken(mid, name, serves, period, rule, e) -> dict:
    return meter(mid, name, serves, period, label="not yet checked", rule=rule,
                 note=f"meter unreadable ({type(e).__name__}); work follows its own rule meanwhile")


# --------------------------------------------------------------- meters ----
def claude_meters(root: str, now: dt.datetime) -> list[dict]:
    rule5 = "AI jobs start by priority: posting-critical below 90%, daily work below 70%, can-wait below 50%"
    try:
        import usage_governor as UG
        v = UG.view(root, now)
        b = UG.building(root, now)
    except Exception as e:  # noqa: BLE001
        return [broken("claude_5h", "Claude: this 5-hour window", "everything", "5 hours", rule5, e)]
    out = []
    for key, mid, name, period in (("five_hour", "claude_5h", "Claude: this 5-hour window", "5 hours"),
                                   ("seven_day", "claude_week", "Claude: this week", "week")):
        w = v[key]
        lbl = ("not yet checked" if w["label"] == "unknown" else
               "measured" if w["label"] == "measured" else "estimate")
        m = meter(mid, name, "everything", period, w["used_pct"], 100, "%", lbl, w["as_of"], w["resets_at"],
                  rule5 if key == "five_hour" else "can-wait AI jobs also hold back while the week runs ahead of pace",
                  note=None if lbl == "measured" else w["label"])
        # same numbers the gate decides on (usage_governor.view), shown with their age; old = greyed, never "?"
        m["age_text"], m["stale"] = w.get("age_text"), bool(w.get("stale"))
        if w["used_pct"] is not None:
            m["display"] = f"{w['used_pct']:.0f}% used" + (f" · {w['age_text']}" if w.get("age_text") else "")
        bw = b.get(key) or {}
        m["split"] = {"reserved_for_business_pct": bw.get("reserved_for_business_pct"),
                      "available_for_building_pct": bw.get("available_for_building_pct"),
                      "building_per_day_pct": bw.get("building_per_day_pct")}
        m["scope"] = "whole account: business AI agents, build sessions, the owner's chats and phone, the private project"
        out.append(m)
    out[0]["building_verdict"] = {"verdict": b.get("verdict"), "why": b.get("why")}
    return out


def ai_jobs_meter(root: str, now: dt.datetime) -> dict:
    rule = "daily cap on the business's own AI jobs; deferred jobs wait for headroom, posts wait for the owner's OK"
    try:
        import ai_runtime as AI
        s = AI.summary(root, now)
        used_by = {a: {"runs": v.get("runs", 0), "deferred": v.get("deferred", 0)}
                   for a, v in (s.get("by_agent_today") or {}).items()}
        return meter("ai_jobs_today", "Claude: business AI jobs today", "posting", "day", s["today"]["runs"],
                     s["cap"]["runs"], "jobs", "measured", s["updated"], None, rule, used_by,
                     note=(f"{s['today'].get('deferred', 0)} deferred, ${s['today']['cost_usd']:.2f} list-price; the "
                           "account meter cannot split agents from sessions and private, so this is the agents' own count"))
    except Exception as e:  # noqa: BLE001
        return broken("ai_jobs_today", "Claude: business AI jobs today", "posting", "day", rule, e)


def cloudflare_meter(root: str, now: dt.datetime) -> dict:
    rule = "the book factory stops art at its daily call cap or Cloudflare's quota message and resumes after 00:00 UTC"
    name = "Cloudflare art (free neurons)"
    try:
        cap = 55
        try:
            import book_factory
            cap = int(book_factory.DEFAULTS.get("daily_calls", cap))
        except Exception:  # noqa: BLE001
            pass
        q = _read(os.path.join(root, "out", "factory-quota.json"), None)
        refill = _iso(dt.datetime.combine(now.date() + dt.timedelta(days=1), dt.time(0), dt.timezone.utc))
        if not isinstance(q, dict):
            return meter("cloudflare_neurons", name, "books", "day", 0, cap, "images", "estimate", None, refill,
                         rule, note="no art made yet today (no factory quota file)")
        day = q.get(now.astimezone(dt.timezone.utc).date().isoformat()) or {"calls": 0, "exhausted": False}
        used = cap if day.get("exhausted") else int(day.get("calls") or 0)
        return meter("cloudflare_neurons", name, "books", "day", used, cap, "images", "measured", _iso(now), refill,
                     rule, {"book factory": int(day.get("calls") or 0)},
                     note="Cloudflare said the 10,000 free neurons are used up" if day.get("exhausted") else
                     "10,000 neurons a day; about 310 per page")
    except Exception as e:  # noqa: BLE001
        return broken("cloudflare_neurons", name, "books", "day", rule, e)


def canopy_meter(root: str, now: dt.datetime) -> dict:
    rule = ("100 free lookups a month, then US$0.01 each, hard cap US$5 (600 in all; AK-97); each purpose has its "
            "own cap (sampler 60, Gate 1 410, Scout 90, Keywords 40)")
    name = "Canopy lookups"
    try:
        import canopy_ledger as CL
        db = os.path.join(root, "data", "archive.db")
        month = now.strftime("%Y-%m")
        nxt = (now.replace(day=1) + dt.timedelta(days=32)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if not os.path.exists(db):
            return meter("canopy", name, "research", "month", 0, CL.TOTAL_CAP, "lookups", "estimate", None,
                         _iso(nxt), rule, note="no lookup ledger yet")
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)          # read-only: never creates or changes it
        try:
            used = CL.used(con, None, month)
            by = {p: CL.used(con, p, month) for p in CL.CAPS}
        finally:
            con.close()
        paid = max(0, used - CL.FREE_PER_MONTH)
        return meter("canopy", name, "research", "month", used, CL.TOTAL_CAP, "lookups", "measured", _iso(now),
                     _iso(nxt), rule, by, note=f"{paid} paid this month, about US${paid * CL.PRICE_USD:.2f} "
                                               f"of the US${CL.HARD_CAP_USD:.0f} cap")
    except Exception as e:  # noqa: BLE001
        return broken("canopy", name, "research", "month", rule, e)


def buffer_meter(root: str, now: dt.datetime) -> dict:
    rule = "the coordinator sends posts to Buffer only into free queue slots; the rest wait in our own ledger"
    name = "Buffer queue (free plan)"
    try:
        cap = 10
        try:
            import g6_coordinator as C
            cap = int(getattr(C, "BUFFER_QUEUE_CAP", cap))
        except Exception:  # noqa: BLE001
            pass
        st = _read(os.path.join(root, "data", "state", "g6_coordinator.json"), {})
        m = (st or {}).get("metrics") or {}
        if "posts_scheduled" not in m:
            return meter("buffer_queue", name, "posting", "now", None, cap, "posts", "not yet checked", rule=rule)
        return meter("buffer_queue", name, "posting", "now", int(m["posts_scheduled"]), cap, "posts", "estimate",
                     st.get("last_run"), "as each post goes out", rule,
                     note="scheduled posts on all channels together; Buffer's cap is 10 per channel, so this is a ceiling")
    except Exception as e:  # noqa: BLE001
        return broken("buffer_queue", name, "posting", "now", rule, e)


def fal_meter(root: str, now: dt.datetime) -> dict:
    rule = "the video tool refuses any job that would pass the owner's one-time ceiling (CAD 25); fal is prepaid"
    name = "fal.ai video credit"
    try:
        import g6_ai_video as V
        spent, bad = V.spent_usd(root)
        ceiling = round(V.CEILING_CAD / V.USD_TO_CAD, 2)
        # the credit actually loaded, from the spend tracker's ledger (AK-65): fal is prepaid, so that is the real limit
        led = _read(os.path.join(root, "data", "spend", "ledger.json"), [])
        items = led if isinstance(led, list) else (led or {}).get("items") or []
        loaded = sum(float(i.get("amount") or 0) for i in items if isinstance(i, dict)
                     and str(i.get("vendor", "")).lower() == "fal.ai" and str(i.get("currency", "")).upper() == "USD")
        limit = min(loaded, ceiling) if loaded > 0 else ceiling
        return meter("fal_credit", name, "posting", "one-time", round(spent, 2), round(limit, 2), "USD", "measured",
                     _iso(now), "only if the owner loads more (her ceiling: CAD 25 in all)", rule,
                     note=(f"US${max(0.0, limit - spent):.2f} left of US${limit:.2f} loaded (spend tracker), by our own "
                           "spend ledger; fal's dashboard is the final word"
                           if loaded > 0 else "no fal top-up in the spend tracker; shown against the owner's ceiling")
                     + (f"; {bad} unreadable ledger line(s) counted as spent" if bad else ""))
    except Exception as e:  # noqa: BLE001
        return broken("fal_credit", name, "posting", "one-time", rule, e)


def drive_meter(root: str, now: dt.datetime) -> dict:
    rule = "the nightly backup reports space; a full Drive makes it fail loudly, never silently"
    name = "Google Drive space (business account)"
    try:
        st = _read(os.path.join(root, "data", "state", "g0_drive_backup.json"), {})
        m = (st or {}).get("metrics") or {}
        free, total = m.get("drive_free_bytes"), m.get("drive_total_bytes")
        if not total:
            return meter("drive_space", name, "safety", "now", None, None, "GB", "not yet checked", rule=rule)
        gb = 2 ** 30
        return meter("drive_space", name, "safety", "now", round((total - free) / gb, 2), round(total / gb, 2), "GB",
                     "measured", st.get("last_run"), "only by deleting or upgrading", rule,
                     {"backup": round((m.get("backup_bytes") or 0) / gb, 2)})
    except Exception as e:  # noqa: BLE001
        return broken("drive_space", name, "safety", "now", rule, e)


def ram_meter(root: str, now: dt.datetime, probe=None) -> dict:
    rule = "an AI job starts only with 750 MB free and is stopped below 200 MB; it waits for the night window"
    name = "Laptop memory (7.8 GB)"
    try:
        import ai_runtime as AI
        m = (probe or AI.mem_status)()
        if not m:
            return meter("ram", name, "everything", "now", None, None, "MB", "not yet checked", rule=rule)
        total = 7.8 * 1024
        return meter("ram", name, "everything", "now", round(total - m["avail_mb"]), round(total), "MB", "measured",
                     _iso(now), "when other programs close", rule,
                     note=f"{m['avail_mb']} MB free now; an AI job needs about 750 MB")
    except Exception as e:  # noqa: BLE001
        return broken("ram", name, "everything", "now", rule, e)


def youtube_meter() -> dict:
    return meter("youtube_quota", "YouTube API quota", "posting", "day", None, 10000, "units", "not metered yet",
                 next_refill="midnight Pacific time",
                 rule="publishing stops on YouTube's quotaExceeded answer and retries the next day",
                 note="Google's default is 10,000 units a day; an upload costs about 1,600. Not counted here yet")


def awake_meter() -> dict:
    return meter("awake", "Laptop awake time", "everything", "day", None, None, "", "not metered yet",
                 rule="scheduled tasks run on wake if the laptop slept through their time",
                 note="not counted yet; missed runs show as late on the dashboard")


# ---------------------------------------------------------------- panel ----
def collect(root: str, now: dt.datetime | None = None, probe=None) -> dict:
    now = now or _now()
    meters = (claude_meters(root, now) + [ai_jobs_meter(root, now), buffer_meter(root, now),
              fal_meter(root, now), youtube_meter(), cloudflare_meter(root, now), ram_meter(root, now, probe),
              drive_meter(root, now), awake_meter(), canopy_meter(root, now)])
    meters.sort(key=lambda m: SERVES_ORDER.get(m["serves"], 9))
    short = [m for m in meters if m["serves"] in ("posting", "books", "everything") and m["status"] in ("low", "empty")]
    deferred = []
    try:
        import usage_governor as UG
        deferred = UG._deferred_today(root, now)
    except Exception:  # noqa: BLE001
        pass
    mode = "low-resource mode" if short else "normal"
    why = ("; ".join(f"{m['name']}: {'used up' if m['status'] == 'empty' else f'{m['left_pct']:.0f}% left'}"
                     + (f" (refills {m['next_refill']})" if m.get("next_refill") else "") for m in short)
           if short else "every resource that keeps posting and books moving has room")
    return {"schema": "resources.panel/v1", "updated": _iso(now), "ticket": TICKET, "mode": mode, "why": why,
            "meters": meters, "deferred_today": deferred[-20:]}


def write_state(root: str, now: dt.datetime | None = None, probe=None) -> dict:
    now = now or _now()
    p = collect(root, now, probe)
    unknown = sum(m["status"] == "unknown" for m in p["meters"])
    st = {"agent_id": AGENT_ID, "name": "Resource Meters", "group": "G0", "kind": "code",
          "status": "LIVE", "reason": f"Business running in {p['mode']}: {p['why']}", "ticket": TICKET,
          "last_run": _iso(now), "last_result": "OK",
          "inputs": ["data/state/usage_governor.json", "out/factory-quota.json", "data/archive.db",
                     "data/state/g6_coordinator.json", "data/g6/ai_video_spend.jsonl", "data/state/g0_drive_backup.json"],
          "outputs": [], "metrics": {"meters": len(p["meters"]), "meters_low": sum(m["status"] in ("low", "empty") for m in p["meters"]),
                                     "meters_unknown": unknown},
          "panel": p, "honesty": "live" if not unknown else "delayed",
          "quality": {"checked_by": None, "score": None, "note": "each meter carries its own label"},
          "ai": False, "ai_what": "code (rules): reads existing counters, no AI model"}
    _write(os.path.join(root, "data", "state", f"{AGENT_ID}.json"), st)
    return st


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=REPO)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    st = write_state(a.root)
    if a.json:
        print(json.dumps(st["panel"], indent=2))
    else:
        print(st["reason"])
        for m in st["panel"]["meters"]:
            left = "?" if m["left_pct"] is None else f"{m['left_pct']:.0f}% left"
            print(f"  [{m['serves']:<10}] {m['name']:<40} {left:<10} {m['label']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
