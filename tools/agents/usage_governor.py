#!/usr/bin/env python3
"""Usage governor (AK-86): AI work paces itself against the owner's Claude plan limits.

Her plan (Pro) has a rolling 5-hour limit and a weekly limit, shared by everything on her account:
build sessions, claude.ai, her phone, and the private project on this laptop. When a limit is hit,
every Claude call is refused until it resets. This module makes sure the business's own AI jobs
never push her into that wall, and that the important jobs get the room that is left.

How it knows (measured, not guessed):
  - Every headless `claude -p --output-format stream-json` run prints a `rate_limit_event` with the
    ACCOUNT-WIDE 5-hour and 7-day utilization and their reset times (Agent SDK: SDKRateLimitEvent).
    ai_runtime passes each job's output here, so every real AI job refreshes the reading for free.
  - A session can add a reading by hand from the app's usage card / get_usage:
        python tools/agents/usage_governor.py record --five 27 --five-resets 2026-11-14T15:50:00Z \
            --week 32 --week-resets 2026-11-20T17:00:00Z --source desktop_app
  - Claude Code's status line gets the same numbers (rate_limits.five_hour / seven_day):
        python tools/agents/usage_governor.py statusline      (reads the status-line JSON on stdin)
  - AK-114: a scheduled reading that costs NO plan usage at all: the account's own usage endpoint (the one
    Claude Code's /usage screen reads) with Claude Code's saved sign-in. No model call, no tokens. The
    Supervisor takes one every READ_EVERY_MIN (it already runs every 10 min, S4U, priority 4):
        python tools/agents/usage_governor.py read
    The sign-in token is read from ~/.claude/.credentials.json, sent only to api.anthropic.com, never
    printed, logged or refreshed here (refreshing would rotate Claude Code's own login). An expired token
    just means no reading until Claude Code next runs; the reading then counts as stale.
  Between readings the numbers can only have gone UP (or the window reset), so a reading is a floor.
  The dashboard shows its age; nothing here pretends to know usage it has not seen.

What it decides (ai_runtime.run_job asks before every model call):
  - Each AI job has a priority class. P1 = posting-critical (the content reviewer), P2 = daily work
    (writer, Chief of Staff, email), P3 = can wait (supervisor analyst, pilots).
  - A class may start only while the 5-hour and weekly use are under its line, so the last part of
    each window stays free for the owner and for posting-critical work:
        P1: 5 h < 90 %, week < 95 %    P2: 5 h < 70 %, week < 80 %    P3: 5 h < 50 %, week < 60 %
    and P3 also waits while the week is being used faster than it passes (pace).
  - Otherwise the job is DEFERRED: not started, with the plain reason and the next window (the reset
    time). Callers already treat a job that did not run as "no AI verdict": the post waits for
    the owner's OK, the writer keeps the draft. No check is ever skipped and no model is downgraded
    (a cheaper model would lower quality, which the owner ruled out).
  - If the governor itself fails, the job is allowed (fail open) and the failure is logged: the plan's
    own refusal is still caught by ai_runtime's usage-limit breaker (AK-80).

State for the dashboard: data/state/usage_governor.json ("Claude usage" tile).

  python tools/agents/usage_governor.py status [--root R]
  python tools/agents/usage_governor.py check <agent_id> [--priority N]   # would this job run now?
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys

AGENTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(AGENTS_DIR))
AGENT_ID = "usage_governor"
TICKET = "AK-86"
WEEK = dt.timedelta(days=7)
FIVE_H = dt.timedelta(hours=5)

# Priority of each AI job, by agent. A caller may pass its own (e.g. a post due within hours -> 1).
PRIORITY = {
    "g6_content_reviewer": 1,     # judges posts before they go out: posting-critical
    # AK-97 (lead, 2026-11-16): only the book factory's START check (book_factory.refill). Starting a book uses no
    # Claude (files + Cloudflare art); each AI step inside a book asks under its own agent id and priority.
    "g0_book_factory": 1,
    "g6_content_writer": 2,       # AK-180: a rewrite for a post due within 2 days passes priority=1 (P1)
    "g8_email_agent": 2,
    "g0_ceo": 2,
    "g0_supervisor": 3,
    "g0_supervisor_probe": 3,
}
DEFAULT_PRIORITY = 2
# class -> (max 5-hour %, max weekly %) at which a job of that class may still START
LIMITS = {1: (90.0, 95.0), 2: (70.0, 80.0), 3: (50.0, 60.0)}
PACE_MARGIN = 10.0                # P3 waits while week% > elapsed-week% + this
STALE_MIN = 90                    # a reading older than this is stale: labelled so, and gated with a margin
READ_EVERY_MIN = 25               # AK-114: the Supervisor takes a fresh reading when the last is older than this
# AK-114: a stale (or missing) reading is never treated as "allowed": P3 waits for a fresh one, and P1/P2 are
# judged as if use had grown by this much since (5-hour, week), so a 20-hour-old "9%" can't wave jobs through.
STALE_MARGIN = (25.0, 6.0)
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLASS_NAME = {1: "posting-critical", 2: "daily work", 3: "can wait"}
# Build sessions (the owner, 14 Nov): the business comes first. Building may use each window only up to this
# line; everything above it is reserved for the agents' essential AI work (P1/P2 lines sit above it) and
# for the owner's own chats. One meter for agents, the lead and the pacing skill.
BUILD_LINE = (60.0, 70.0)         # (5-hour %, weekly %)


def build_line(root: str) -> tuple[float, float]:
    cfg = _read(os.path.join(root, "data", "ai_config.json"), {})
    v = ((cfg.get("usage_governor") or {}).get("build") if isinstance(cfg, dict) else None)
    try:
        a, b = float(v[0]), float(v[1])
        if 0 <= a <= 100 and 0 <= b <= 100:
            return a, b
    except (TypeError, ValueError, IndexError):
        pass
    return BUILD_LINE


def plan_factor(root: str) -> float | None:
    """the owner (14 Nov): Max this month only, "work as if we are on Pro from now on". A Max plan's
    percentages are of a 5x or 20x bigger allowance, so building is paced on used% x this factor.
    From data/ai_config.json {"usage_governor": {"plan_factor": 5}}; None = not set (on Pro, or tier unknown)."""
    cfg = _read(os.path.join(root, "data", "ai_config.json"), {})
    v = ((cfg.get("usage_governor") or {}).get("plan_factor") if isinstance(cfg, dict) else None)
    try:
        f = float(v)
        return f if 1 < f <= 50 else None
    except (TypeError, ValueError):
        return None


def building(root: str, now: dt.datetime | None = None) -> dict:
    """How much a build session may still use without cutting into the business's reserve.
    -> {"verdict": go|slow down|stop|unknown, "why", "five_hour": {...}, "seven_day": {...}}
    With a plan_factor (on Max, planning as if on Pro) the verdict uses the Pro-equivalent figures; the
    agents' own gate (decide) keeps using the real ones, so the business never waits for a wall that
    is not there."""
    now = now or _now()
    v = view(root, now)
    f = plan_factor(root)
    if f:
        v = {k: (w | {"used_pct": min(100.0, round(w["used_pct"] * f, 1)), "real_used_pct": w["used_pct"]}
                 if w["used_pct"] is not None else w) for k, w in v.items()}
    l5, lw = build_line(root)
    five, week = v["five_hour"], v["seven_day"]
    out = {"line": {"five_hour": l5, "seven_day": lw},
           "pro_equivalent": ({"factor": f, "note": f"planning as if on Pro: real use x {f:g}"} if f else None)}
    for key, w, line in (("five_hour", five, l5), ("seven_day", week, lw)):
        used = w["used_pct"]
        out[key] = {"used_pct": used, "real_used_pct": w.get("real_used_pct", used),
                    "reserved_for_business_pct": round(100 - line, 1),
                    "available_for_building_pct": None if used is None else round(max(0.0, line - used), 1),
                    "resets_at": w["resets_at"], "label": w["label"]}
    if week["used_pct"] is not None and week["resets_at"]:
        r = _parse_t(week["resets_at"])
        days_left = max((r - now).total_seconds() / 86400, 0.25) if r else None
        if days_left:
            out["seven_day"]["building_per_day_pct"] = round(out["seven_day"]["available_for_building_pct"] / days_left, 1)
    if five["used_pct"] is None and week["used_pct"] is None:
        out |= {"verdict": "unknown", "why": "no usage reading yet: check get_usage and record it"}
        return out
    a5 = out["five_hour"]["available_for_building_pct"]
    aw = out["seven_day"]["available_for_building_pct"]
    el = week_elapsed_pct(week, now) if week["used_pct"] is not None else None
    if (a5 is not None and a5 <= 0) or (aw is not None and aw <= 0):
        which = "this 5-hour window" if a5 is not None and a5 <= 0 else "this week"
        nxt = five["resets_at"] if which.startswith("this 5") else week["resets_at"]
        out |= {"verdict": "stop", "why": f"building has used its share of {which}; the rest is reserved for the "
                                          f"business and the owner. Resume after {nxt or 'the reset'}", "next_window": nxt}
    elif (a5 is not None and a5 < 15) or (el is not None and week["used_pct"] > el + PACE_MARGIN):
        why = (f"only {a5:.0f}% of this 5-hour window left for building" if a5 is not None and a5 < 15 else
               f"the week is {week['used_pct']:.0f}% used with {el:.0f}% of it gone: building is ahead of pace")
        out |= {"verdict": "slow down", "why": why + "; finish the current slice, start nothing new, Sonnet only"}
    else:
        out |= {"verdict": "go", "why": "building is within its share; the business's reserve is intact"}
    return out


# ---------------------------------------------------------------- basics ----
def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso(t: dt.datetime | None) -> str | None:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


def _parse_t(v) -> dt.datetime | None:
    """ISO string or epoch seconds -> aware UTC datetime; anything else -> None."""
    if v is None or isinstance(v, bool):
        return None
    try:
        if isinstance(v, (int, float)):
            return dt.datetime.fromtimestamp(float(v), dt.timezone.utc)
        s = str(v).strip()
        if s.replace(".", "", 1).isdigit():
            return dt.datetime.fromtimestamp(float(s), dt.timezone.utc)
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _pct(v, fraction: bool) -> float | None:
    """A utilization figure -> percent 0-100. fraction=True for the SDK event (0-1)."""
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if x != x or x < 0:                     # NaN or negative: not a reading
        return None
    x = x * 100 if fraction else x
    return min(x, 100.0)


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


def reading_path(root: str) -> str:
    return os.path.join(root, "data", "claude_usage.json")


def state_path(root: str) -> str:
    return os.path.join(root, "data", "state", f"{AGENT_ID}.json")


def limits(root: str) -> dict[int, tuple[float, float]]:
    """LIMITS, optionally overridden in data/ai_config.json: {"usage_governor": {"P2": [70, 80]}}."""
    out = dict(LIMITS)
    cfg = _read(os.path.join(root, "data", "ai_config.json"), {})
    over = cfg.get("usage_governor") if isinstance(cfg, dict) else None
    if isinstance(over, dict):
        for k, v in over.items():
            try:
                c = int(str(k).lstrip("Pp"))
                a, b = float(v[0]), float(v[1])
            except (TypeError, ValueError, IndexError):
                continue
            if c in out and 0 <= a <= 100 and 0 <= b <= 100:
                out[c] = (a, b)
    return out


# --------------------------------------------------------------- readings ----
def _window(used, resets, status=None) -> dict | None:
    if used is None:
        return None
    w = {"used_pct": round(used, 1), "resets_at": _iso(resets)}
    if status:
        w["status"] = str(status)
    return w


def record(root: str, five: dict | None, week: dict | None, source: str, now: dt.datetime | None = None,
           status: str | None = None) -> dict | None:
    """Store a reading. five/week: {"used_pct", "resets_at"} or None. A window missing from this
    reading keeps its previous value (it is still the latest thing known about it)."""
    now = now or _now()
    if not five and not week:
        return None
    cur = _read(reading_path(root), {})
    cur = cur if isinstance(cur, dict) else {}
    for key, w in (("five_hour", five), ("seven_day", week)):
        if w:
            cur[key] = w | {"at": _iso(now), "source": source}
    cur.update({"schema": "claude.usage/v1", "updated": _iso(now), "ticket": TICKET})
    if status:
        cur["last_status"] = {"status": status, "at": _iso(now), "source": source}
    _write(reading_path(root), cur)
    try:
        write_state(root, now)
    except Exception:  # noqa: BLE001  the reading is saved; the state file is refreshed next time
        pass
    return cur


def from_event(ev: dict) -> tuple[dict | None, dict | None, str | None]:
    """An SDK rate_limit_event -> (five_hour window, seven_day window, status)."""
    info = ev.get("rate_limit_info") if isinstance(ev, dict) else None
    if not isinstance(info, dict):
        return None, None, None
    uw = info.get("unifiedWindows") if isinstance(info.get("unifiedWindows"), dict) else {}
    out = {}
    for key in ("five_hour", "seven_day"):
        w = uw.get(key) if isinstance(uw.get(key), dict) else None
        if w:
            out[key] = _window(_pct(w.get("utilization"), True), _parse_t(w.get("resetsAt")), w.get("status"))
        elif info.get("rateLimitType") == key:      # older shape: one window, top level
            out[key] = _window(_pct(info.get("utilization"), True), _parse_t(info.get("resetsAt")),
                               info.get("status"))
    return out.get("five_hour"), out.get("seven_day"), info.get("status")


def events_in(stdout: str) -> list[dict]:
    """rate_limit_event lines in a stream-json transcript."""
    out = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{") or "rate_limit_event" not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("type") == "rate_limit_event":
            out.append(d)
    return out


def record_stream(root: str, stdout: str, source: str = "ai_runtime", now: dt.datetime | None = None) -> dict | None:
    """Store the last rate_limit_event found in a claude -p stream-json output. Never raises."""
    try:
        evs = events_in(stdout)
        if not evs:
            return None
        five, week, status = from_event(evs[-1])
        return record(root, five, week, source, now, status)
    except Exception:  # noqa: BLE001
        return None


class ReadError(Exception):
    pass


def credentials_path() -> str:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return os.path.join(base, ".credentials.json")


def from_usage_api(d: dict) -> tuple[dict | None, dict | None]:
    """The account usage endpoint's answer (utilization 0-100, resets_at ISO) -> windows."""
    if not isinstance(d, dict):
        return None, None
    out = []
    for key in ("five_hour", "seven_day"):
        w = d.get(key) if isinstance(d.get(key), dict) else {}
        out.append(_window(_pct(w.get("utilization"), False), _parse_t(w.get("resets_at"))))
    # AK-200: with no use in the last 5 hours the endpoint has no open 5-hour window (five_hour null, or no
    # utilization). That IS a measurement: 0% used. Before, the 28 Nov figure was kept for 13 days and shown as
    # "13 days ago", which read as a broken governor.
    if out[0] is None and out[1] is not None and "five_hour" in d:
        out[0] = _window(0.0, None)
    return out[0], out[1]


def fetch_usage(opener=None, cred_path: str | None = None, now: dt.datetime | None = None,
                timeout: float = 15) -> tuple[dict | None, dict | None]:
    """One reading from the account usage endpoint. No model call: costs no plan usage. Raises ReadError
    with a plain reason (never the token)."""
    import urllib.error
    import urllib.request
    if cred_path is None:      # public copy: never reads a saved sign-in by itself
        raise ReadError("the account reading is switched off in this copy")
    now = now or _now()
    opener = opener or urllib.request.urlopen
    try:
        with open(cred_path or credentials_path(), encoding="utf-8") as f:
            oauth = (json.load(f) or {}).get("claudeAiOauth") or {}
    except (OSError, ValueError, AttributeError) as e:
        raise ReadError(f"Claude Code's sign-in file could not be read ({type(e).__name__})") from None
    tok = oauth.get("accessToken") if isinstance(oauth, dict) else None
    if not isinstance(tok, str) or not tok.strip():
        raise ReadError("Claude Code is not signed in on this laptop (no saved sign-in)")
    exp = oauth.get("expiresAt")
    if isinstance(exp, (int, float)) and exp / 1000 < now.timestamp():
        raise ReadError("Claude Code's saved sign-in has expired; it renews the next time Claude Code runs")
    req = urllib.request.Request(USAGE_URL, method="GET", headers={
        "Authorization": "Bearer " + tok, "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": "kdp-usage-governor", "Accept": "application/json"})
    try:
        with opener(req, timeout=timeout) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        raise ReadError(f"the usage endpoint answered HTTP {e.code}") from None
    except Exception as e:  # noqa: BLE001  network down, DNS, timeout
        raise ReadError(f"the usage endpoint could not be reached ({type(e).__name__})") from None
    try:
        d = json.loads(body)
    except (ValueError, TypeError):
        raise ReadError("the usage endpoint's answer was not JSON") from None
    five, week = from_usage_api(d)
    if not five and not week:
        raise ReadError("the usage endpoint's answer had no 5-hour or weekly figure (format changed?)")
    return five, week


def _note_read(root: str, ok: bool, why: str, now: dt.datetime) -> None:
    cur = _read(reading_path(root), {})
    cur = cur if isinstance(cur, dict) else {}
    cur["last_read"] = {"ok": ok, "why": why, "at": _iso(now)}
    _write(reading_path(root), cur)


def read_now(root: str, now: dt.datetime | None = None, opener=None, cred_path: str | None = None) -> dict:
    """Take a reading, store it, refresh the state file. -> {"ok", "why", "view"}. Never raises."""
    now = now or _now()
    try:
        five, week = fetch_usage(opener, cred_path, now)
        record(root, five, week, "usage_endpoint", now)
        ok, why = True, "measured"
    except ReadError as e:
        ok, why = False, str(e)
    except Exception as e:  # noqa: BLE001
        ok, why = False, f"reading failed ({type(e).__name__})"
    try:
        _note_read(root, ok, why, now)
        write_state(root, now)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": ok, "why": why, "view": view(root, now)}


def read_if_due(root: str, now: dt.datetime | None = None, every_min: int = READ_EVERY_MIN, **kw) -> dict | None:
    """For the Supervisor's 10-minute run: a reading when the newest is older than every_min. None = not due."""
    now = now or _now()
    v = view(root, now)
    ages = [w["age_min"] for w in (v["five_hour"], v["seven_day"]) if w.get("age_min") is not None]
    if len(ages) == 2 and max(ages) < every_min:
        return None
    return read_now(root, now, **kw)


def from_statusline(d: dict) -> tuple[dict | None, dict | None]:
    """Claude Code status-line JSON (rate_limits.five_hour/seven_day: used_percentage 0-100,
    resets_at epoch seconds) -> windows."""
    rl = d.get("rate_limits") if isinstance(d, dict) else None
    if not isinstance(rl, dict):
        return None, None
    out = []
    for key in ("five_hour", "seven_day"):
        w = rl.get(key) if isinstance(rl.get(key), dict) else {}
        out.append(_window(_pct(w.get("used_percentage"), False), _parse_t(w.get("resets_at"))))
    return out[0], out[1]


# ------------------------------------------------------------------- view ----
def view(root: str, now: dt.datetime | None = None) -> dict:
    """What is known now. For each window: used_pct (a floor: it can only have grown since the
    reading, unless the window reset), resets_at, as_of, age_min, label."""
    now = now or _now()
    cur = _read(reading_path(root), {})
    cur = cur if isinstance(cur, dict) else {}
    # The reading file is git-ignored live data, so a fresh checkout (or a lost file) has none. The last
    # known reading also lives in our state file: use it rather than forget what was measured. Only a
    # real measurement is taken from there, never a derived "reset" view of one.
    st = _read(state_path(root), {})
    st_usage = (st.get("usage") or {}) if isinstance(st, dict) else {}
    out = {}
    for key, span in (("five_hour", FIVE_H), ("seven_day", WEEK)):
        w = cur.get(key) if isinstance(cur.get(key), dict) else None
        if not w or _pct(w.get("used_pct"), False) is None or _parse_t(w.get("at")) is None:
            s = st_usage.get(key) if isinstance(st_usage, dict) else None
            if isinstance(s, dict) and str(s.get("label") or "").startswith("measured"):
                w = {"used_pct": s.get("used_pct"), "at": s.get("as_of"), "resets_at": s.get("resets_at"),
                     "source": s.get("source"), "status": s.get("status")}
        used = _pct(w.get("used_pct"), False) if w else None
        at = _parse_t(w.get("at")) if w else None
        resets = _parse_t(w.get("resets_at")) if w else None
        if used is None or at is None or at > now + dt.timedelta(minutes=5):
            out[key] = {"used_pct": None, "resets_at": None, "as_of": None, "age_min": None, "age_text": None,
                        "stale": False, "label": "unknown", "source": None}
            continue
        age = int((now - at).total_seconds() // 60)
        if resets and now >= resets:
            # the window has reset since the reading: its use is unknown but started again from 0
            nxt = resets
            while nxt <= now:
                nxt += span
            out[key] = {"used_pct": 0.0, "resets_at": _iso(nxt) if key == "seven_day" else None,
                        "as_of": _iso(at), "age_min": age, "age_text": age_text(age), "stale": True,
                        "label": "reset since last reading", "source": w.get("source")}
            continue
        stale = age > STALE_MIN
        label = f"measured {age_text(age)} (may be higher now)" if stale else "measured"
        out[key] = {"used_pct": round(used, 1), "resets_at": _iso(resets), "as_of": _iso(at), "age_min": age,
                    "age_text": age_text(age), "stale": stale,
                    "label": label, "source": w.get("source"), "status": w.get("status")}
    return out


def age_text(age_min: int | None) -> str | None:
    """12 -> "12 min ago", 185 -> "3 h ago", 3000 -> "2 days ago"."""
    if age_min is None:
        return None
    if age_min < 60:
        return "just now" if age_min < 2 else f"{age_min} min ago"
    if age_min < 48 * 60:
        return f"{age_min // 60} h ago"
    return f"{age_min // 1440} days ago"


def week_elapsed_pct(seven: dict, now: dt.datetime) -> float | None:
    r = _parse_t(seven.get("resets_at"))
    if not r:
        return None
    start = r - WEEK
    return max(0.0, min(100.0, (now - start) / WEEK * 100))


# ---------------------------------------------------------------- decide ----
def priority_of(agent_id: str, priority: int | None = None) -> int:
    if priority in (1, 2, 3):
        return int(priority)
    return PRIORITY.get(agent_id, DEFAULT_PRIORITY)


def decide(root: str, agent_id: str, priority: int | None = None, now: dt.datetime | None = None) -> dict:
    """Should this AI job start now? -> {"allow", "priority", "class", "why", "next_window", "usage"}."""
    now = now or _now()
    p = priority_of(agent_id, priority)
    v = view(root, now)
    five, week = v["five_hour"], v["seven_day"]
    max5, maxw = limits(root)[p]
    # AK-114: a reading is "fresh" only when both windows were measured within STALE_MIN (a window that has
    # reset since counts as fresh: its use started again from 0). Otherwise the gate says so and adds a margin.
    def fresh(w):
        return w["used_pct"] is not None and (not w["stale"] or w["label"] == "reset since last reading")
    is_fresh = fresh(five) and fresh(week)
    base = {"priority": p, "class": CLASS_NAME[p], "usage": v, "limits": {"five_hour": max5, "seven_day": maxw},
            "fresh": is_fresh}
    blocks = []
    if not is_fresh and p == 3:
        blocks.append(("stale", "no fresh usage reading (the last one is "
                                + (week["age_text"] or five["age_text"] or "missing")
                                + "); jobs that can wait hold back until one is taken", None))

    def judged(w, margin):
        if w["used_pct"] is None:
            return None, ""
        if fresh(w):
            return w["used_pct"], ""
        return min(100.0, w["used_pct"] + margin), f" (reading {w['age_text']}, counted +{margin:.0f} for safety)"
    u5, n5 = judged(five, STALE_MARGIN[0])
    uw, nw = judged(week, STALE_MARGIN[1])
    if u5 is not None and u5 >= max5:
        blocks.append(("five_hour", f"this 5-hour window is {u5:.0f}% used{n5} "
                                    f"(P{p} {CLASS_NAME[p]} jobs start only below {max5:.0f}%)", five["resets_at"]))
    if uw is not None and uw >= maxw:
        blocks.append(("seven_day", f"this week is {uw:.0f}% used{nw} "
                                    f"(P{p} {CLASS_NAME[p]} jobs start only below {maxw:.0f}%)", week["resets_at"]))
    if p == 3 and not blocks and week["used_pct"] is not None:
        el = week_elapsed_pct(week, now)
        if el is not None and week["used_pct"] > el + PACE_MARGIN:
            # ahead of pace: wait until time catches up with use (or the 5-hour window turns over)
            r = _parse_t(week["resets_at"])
            catch_up = r - WEEK + WEEK * ((week["used_pct"] - PACE_MARGIN) / 100) if r else None
            blocks.append(("pace", f"this week is {week['used_pct']:.0f}% used with only {el:.0f}% of the week "
                                   f"gone; jobs that can wait hold back", _iso(catch_up)))
    if not blocks:
        known = ("unknown so far" if five["used_pct"] is None and week["used_pct"] is None
                 else "within limits" if is_fresh else "within limits on a stale reading (margin added)")
        return base | {"allow": True, "why": f"usage {known}", "next_window": None}
    # the job may start again when every blocking window has turned over: the latest of their resets
    times = [_parse_t(t) for _, _, t in blocks]
    nxt = max((t for t in times if t), default=None)
    why = "; ".join(b[1] for b in blocks)
    return base | {"allow": False, "why": f"deferred to keep headroom: {why}",
                   "next_window": _iso(nxt), "blocked_by": [b[0] for b in blocks]}


# ----------------------------------------------------------------- state ----
def _deferred_today(root: str, now: dt.datetime) -> list[dict]:
    try:
        import ai_runtime as AI
    except Exception:  # noqa: BLE001
        return []
    rows, _ = AI.read_usage(root)
    today = AI.local_day(now)
    return [{"at": r.get("at"), "agent_id": r.get("agent_id"), "job_id": r.get("job_id"),
             "priority": r.get("priority"), "why": r.get("why"), "next_window": r.get("next_window")}
            for r in rows if r.get("status") == "deferred" and r.get("day") == today]


def write_state(root: str, now: dt.datetime | None = None) -> dict:
    now = now or _now()
    v = view(root, now)
    five, week = v["five_hour"], v["seven_day"]
    deferred = _deferred_today(root, now)
    lim = limits(root)
    classes = {}
    for p in (1, 2, 3):
        d = decide(root, f"_class{p}", p, now)
        classes[f"P{p}"] = {"name": CLASS_NAME[p], "can_start": d["allow"],
                            "starts_below": {"five_hour": lim[p][0], "seven_day": lim[p][1]},
                            "why": d["why"], "next_window": d["next_window"]}

    def left(w):
        return None if w["used_pct"] is None else round(100 - w["used_pct"], 1)

    if five["used_pct"] is None and week["used_pct"] is None:
        status, reason, honesty = "WAITING", "No usage reading yet: the next AI job records one", "not yet checked"
    else:
        status = "LIVE"
        bits = []
        if five["used_pct"] is not None:
            bits.append(f"{left(five):.0f}% of this 5-hour window left")
        if week["used_pct"] is not None:
            bits.append(f"{left(week):.0f}% of the week left")
        held = [k for k, c in classes.items() if not c["can_start"]]
        reason = ", ".join(bits) + (f"; holding {', '.join(held)} jobs" if held else "; all AI jobs may run")
        stale = any((w["age_min"] or 0) > STALE_MIN for w in (five, week) if w["used_pct"] is not None)
        honesty = "delayed" if stale else "live"
    last = deferred[-1] if deferred else None
    st = {
        "agent_id": AGENT_ID, "name": "Usage Governor", "group": "G0", "kind": "code",
        "status": status, "reason": reason, "ticket": TICKET,
        "last_run": _iso(now), "last_result": "OK",
        "inputs": ["data/claude_usage.json", "data/ai_usage.jsonl"],
        "outputs": [{"label": "Latest plan usage reading", "path": "data/claude_usage.json", "kind": "json"}],
        "metrics": {"five_hour_used_pct": five["used_pct"], "seven_day_used_pct": week["used_pct"],
                    "five_hour_left_pct": left(five), "seven_day_left_pct": left(week),
                    "deferred_today": len(deferred)},
        "usage": {"five_hour": five, "seven_day": week,
                  "week_elapsed_pct": week_elapsed_pct(week, now) if week["used_pct"] is not None else None,
                  "scope": "whole Claude account: build sessions, claude.ai, phone, private project, these agents"},
        "classes": classes,
        "building": building(root, now),
        "deferred_today": deferred[-20:],
        "next_window": (last or {}).get("next_window"),
        "quality": {"checked_by": None, "score": None, "note": "deferral never skips a check; posts wait for the owner"},
        "honesty": honesty,
        "ai": False, "ai_what": "code (rules): reads the plan's own usage figures, no AI model",
    }
    _write(state_path(root), st)
    return st


# ------------------------------------------------------------------- CLI ----
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["status", "check", "record", "statusline", "build", "read"])
    ap.add_argument("agent", nargs="?")
    ap.add_argument("--root", default=REPO)
    ap.add_argument("--priority", type=int)
    ap.add_argument("--five", type=float, help="5-hour window, percent used")
    ap.add_argument("--five-resets", help="ISO time or epoch seconds")
    ap.add_argument("--week", type=float, help="weekly (all models) window, percent used")
    ap.add_argument("--week-resets", help="ISO time or epoch seconds")
    ap.add_argument("--source", default="manual")
    a = ap.parse_args(argv)
    if a.cmd == "read":                     # AK-114: zero-cost reading from the account usage endpoint
        r = read_now(a.root)
        print(json.dumps({"ok": r["ok"], "why": r["why"],
                          **{k: {x: r["view"][k].get(x) for x in ("used_pct", "resets_at", "age_text", "label")}
                             for k in ("five_hour", "seven_day")}}, indent=2))
        return 0 if r["ok"] else 2
    if a.cmd == "record":
        five = _window(_pct(a.five, False), _parse_t(a.five_resets)) if a.five is not None else None
        week = _window(_pct(a.week, False), _parse_t(a.week_resets)) if a.week is not None else None
        if not five and not week:
            print("nothing recorded: give --five and/or --week (percent used, 0-100)")
            return 2
        record(a.root, five, week, a.source)
        print(json.dumps(view(a.root), indent=2))
        return 0
    if a.cmd == "statusline":
        try:
            d = json.loads(sys.stdin.read() or "{}")
        except ValueError:
            d = {}
        five, week = from_statusline(d)
        if five or week:
            try:
                record(a.root, five, week, "statusline")
            except Exception:  # noqa: BLE001  a status line must never fail
                pass
        f = f"5h {five['used_pct']:.0f}%" if five else "5h ?"
        w = f"week {week['used_pct']:.0f}%" if week else "week ?"
        print(f"{f} · {w}")
        return 0
    if a.cmd == "build":                    # for the lead and build sessions: may I keep building?
        b = building(a.root)
        write_state(a.root)
        print(json.dumps(b, indent=2))
        return {"go": 0, "slow down": 0, "unknown": 0}.get(b["verdict"], 3)
    if a.cmd == "check":
        print(json.dumps(decide(a.root, a.agent or "?", a.priority), indent=2))
        return 0
    st = write_state(a.root)
    print(json.dumps({k: st[k] for k in ("status", "reason", "usage", "classes", "deferred_today")}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
