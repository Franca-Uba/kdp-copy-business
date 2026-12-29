#!/usr/bin/env python3
"""
G1 Trend Watcher (AK-28): seasonal moments and rising themes, scored against
real engagement. See docs/research/g1_trend_watcher.md.

Signals, all from legitimate sources, none scraped:

  calendar   Code. Seasonal moments planned backwards from their peak, the
             way Pinterest sellers plan: publish 8 weeks before peak (Pinterest
             search lead), start the book 2 weeks before that (build time).
  pinterest  Pinterest Trends API v5 (top growing keywords, US). Dormant until
             PINTEREST_ACCESS_TOKEN exists; then it calls the official API.
  manual     Optional lines the owner adds to data/trends/manual.jsonl after
             looking at trends.pinterest.com or Google Trends herself.
  amazon     Interim check, free: does Amazon's autocomplete (cached by the
             Keyword Scout and Gate 1) or a Gate 1 verdict confirm the theme?

The AI step: rising Pinterest keywords that match no theme in our vocabulary
go to data/trends/unmapped.json. A Claude session maps each to a colourable
theme (or null) in data/trends/theme_map.json. The code then scores it.

Honesty (AK-13). Every theme handed to the Keyword Scout is logged as a
prediction (data/trends/predictions.jsonl, append-only). When its window
closes it is scored (data/trends/scores.jsonl): engagement = saves per 1,000
impressions on that theme's pins vs the account median in the same window,
from data/trends/engagement.jsonl (written by the marketing publishers once
they exist). Amazon confirmation is recorded separately and never mixed into
the engagement score.

    python tools/agents/g1_trend_watcher.py
    python tools/agents/g1_trend_watcher.py --today 2027-01-10   # what-if
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sqlite3
import statistics
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Callable

TOOLS = Path(__file__).resolve().parent.parent
ROOT = TOOLS.parent
AGENT_ID = "g1_trend_watcher"
TICKET = "AK-28"
PINTEREST_URL = "https://api.pinterest.com/v5/trends/keywords/{region}/top/{trend_type}?limit=50"

PINTEREST_LEAD = dt.timedelta(weeks=8)   # publish this long before peak (research: 4-12 weeks)
BUILD_LEAD = dt.timedelta(weeks=2)       # make the book this long before publishing
WATCH_LEAD = dt.timedelta(weeks=6)       # start showing a moment this long before its start date
PREDICTION_WINDOW = dt.timedelta(weeks=8)  # window for non-calendar signals
MANUAL_DAYS = 30
FEED_SCOUT_MIN = 0.5
MIN_THEME_PINS, MIN_ACCOUNT_PINS, MIN_SCORED = 3, 5, 5


# ------------------------------------------------------------- calendar ---

def easter(y: int) -> dt.date:
    """Anonymous Gregorian algorithm."""
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month = (h + l_ - 7 * m + 114) // 31
    day = (h + l_ - 7 * m + 114) % 31 + 1
    return dt.date(y, month, day)


def nth_weekday(y: int, month: int, weekday: int, n: int) -> dt.date:
    d = dt.date(y, month, 1)
    d += dt.timedelta(days=(weekday - d.weekday()) % 7)
    return d + dt.timedelta(weeks=n - 1)


# (moment, peak(year) -> date, colourable themes). US market.
MOMENTS: list[tuple[str, Callable[[int], dt.date], list[str]]] = [
    ("Valentine's Day", lambda y: dt.date(y, 2, 14), ["valentine", "hearts"]),
    ("St Patrick's Day", lambda y: dt.date(y, 3, 17), ["st patrick's day"]),
    ("Easter", easter, ["easter", "bunny"]),
    ("Spring", lambda y: dt.date(y, 3, 20), ["spring", "flowers"]),
    ("Mother's Day", lambda y: nth_weekday(y, 5, 6, 2), ["mother's day", "flowers"]),
    ("Father's Day", lambda y: nth_weekday(y, 6, 6, 3), ["father's day"]),
    ("Summer", lambda y: dt.date(y, 6, 21), ["summer", "beach", "ocean"]),
    ("Back to school", lambda y: dt.date(y, 8, 20), ["back to school"]),
    ("Autumn", lambda y: dt.date(y, 9, 22), ["autumn", "fall", "cozy"]),
    ("Halloween", lambda y: dt.date(y, 10, 31), ["halloween", "spooky", "witchy"]),
    ("Thanksgiving", lambda y: nth_weekday(y, 11, 3, 4), ["thanksgiving"]),
    ("Christmas", lambda y: dt.date(y, 12, 25), ["christmas"]),
    ("Winter", lambda y: dt.date(y, 12, 21), ["winter", "snow"]),
]

# Words that make a rising Pinterest keyword a colouring-book theme without AI help.
THEME_VOCAB = sorted({t for _, _, ts in MOMENTS for t in ts} | set("""
cottagecore mushroom botanical cat cats dog dogs frog bird birds butterfly butterflies garden
floral flower ocean forest witch fairy fairies cottage kawaii mandala owl fox bear bunny
dinosaur unicorn mermaid dragon farmhouse vintage bookish cozy whimsical gnome gnomes
tea teapot bakery cafe kitchen axolotl capybara sloth hedgehog bee bees strawberry
""".split()), key=len, reverse=True)


def calendar_signals(today: dt.date) -> list[dict]:
    out = []
    for name, peak_fn, themes in MOMENTS:
        peak = next(p for p in (peak_fn(today.year), peak_fn(today.year + 1)) if p >= today)
        publish_by = peak - PINTEREST_LEAD
        start_by = publish_by - BUILD_LEAD
        watch_from = start_by - WATCH_LEAD
        if today > publish_by:
            status, weight = "past publish-by", 0.0
        elif today >= start_by:
            status, weight = "act now", 1.0
        elif today >= watch_from:
            status, weight = "coming up", 0.6
        else:
            status, weight = "later", 0.1
        for th in themes:
            out.append({"theme": th, "source": "calendar", "weight": weight, "status": status,
                        "moment": name, "peak": peak.isoformat(), "start_by": start_by.isoformat(),
                        "publish_by": publish_by.isoformat(), "window_end": peak.isoformat()})
    return out


# ------------------------------------------------------------ pinterest ---

def pinterest_fetch(token: str, trend_type: str = "growing", region: str = "US", timeout: int = 60) -> dict:
    req = urllib.request.Request(PINTEREST_URL.format(region=region, trend_type=trend_type),
                                 headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def parse_pinterest(d) -> list[dict] | None:
    """Valid trend rows per the documented schema, or None if the response is unusable."""
    if not isinstance(d, dict) or not isinstance(d.get("trends"), list):
        return None
    rows = []
    for t in d["trends"]:
        if not isinstance(t, dict) or not isinstance(t.get("keyword"), str) or not t["keyword"].strip():
            continue
        mom = t.get("pct_growth_mom")
        rows.append({"keyword": norm(t["keyword"]),
                     "pct_growth_mom": mom if isinstance(mom, int) and not isinstance(mom, bool) else None,
                     "pct_growth_wow": t.get("pct_growth_wow") if isinstance(t.get("pct_growth_wow"), int) else None})
    return rows


def map_keyword(kw: str, theme_map: dict) -> tuple[str | None, bool]:
    """(theme, known). known=False means nobody has judged this keyword yet."""
    if kw in theme_map:
        v = theme_map[kw]
        return (norm(v) if isinstance(v, str) and v.strip() else None), True
    for w in THEME_VOCAB:
        if re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", kw):
            return w, True
    return None, False


# --------------------------------------------------------------- helpers --

def norm(s: str) -> str:
    return re.sub(r"\s+", " ", str(s).strip().lower())


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def read_jsonl(path: Path) -> tuple[list[dict], int]:
    """(good rows, count of bad lines). A bad line is skipped, never fatal."""
    rows, bad = [], 0
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return [], 0
    for line in lines:
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(r, dict):
            rows.append(r)
        else:
            bad += 1
    return rows, bad


def append_jsonl(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def write_json_atomic(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def parse_date(s) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def rel(p: Path) -> str:
    try:
        return p.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(p)


# --------------------------------------------------------- amazon check ---

def amazon_confirms(db: Path, theme: str) -> bool | None:
    """True if Amazon suggests a colouring book for this theme or Gate 1 passed one.
    None if we have no Amazon data at all (not the same as False)."""
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            pat = r"(?<![a-z])" + re.escape(theme) + r"(?![a-z])"
            seen = False
            for (raw,) in con.execute("SELECT suggestions FROM autocomplete"):
                seen = True
                try:
                    sugg = json.loads(raw)
                except ValueError:
                    continue
                if any(isinstance(s, str) and re.search(pat, s) and re.search("colou?ring", s) for s in sugg):
                    return True
            for kw, v in con.execute("SELECT keyword, verdict FROM gate1_results"):
                seen = True
                if v == "PASS" and re.search(pat, kw):
                    return True
            return False if seen else None
        finally:
            con.close()
    except sqlite3.Error:
        return None


# --------------------------------------------------------------- scoring --

def score_engagement(rows: list[dict], theme: str, start: dt.date, end: dt.date) -> dict:
    """Saves per 1,000 impressions on this theme's pins vs the account median, same window."""
    pins = []
    for r in rows:
        d = parse_date(r.get("at"))
        imp, saves = r.get("impressions"), r.get("saves")
        if d is None or not (start <= d <= end):
            continue
        if not isinstance(imp, (int, float)) or not isinstance(saves, (int, float)) or imp <= 0 or saves < 0:
            continue
        pins.append((norm(r.get("theme", "")), 1000.0 * saves / imp))
    mine = [x for t, x in pins if t == theme]
    if len(mine) < MIN_THEME_PINS or len(pins) < MIN_ACCOUNT_PINS:
        return {"result": "not yet checked", "theme_pins": len(mine), "account_pins": len(pins)}
    m, acct = statistics.median(mine), statistics.median(x for _, x in pins)
    return {"result": "beat" if m > acct else "missed", "theme_saves_per_1k": round(m, 2),
            "account_saves_per_1k": round(acct, 2), "theme_pins": len(mine), "account_pins": len(pins)}


# ------------------------------------------------------------------- run --

def run(trends_dir: Path, state_dir: Path, needs_dir: Path, db: Path, today: dt.date,
        token: str | None = None, fetch: Callable[[str], dict] | None = None, write: bool = True) -> dict:
    fetch = fetch or (lambda tt: pinterest_fetch(token, tt))
    notes: list[str] = []
    signals = calendar_signals(today)

    # ---- pinterest ----------------------------------------------------------
    theme_map = read_json(trends_dir / "theme_map.json", {})
    if not isinstance(theme_map, dict):
        notes.append("theme_map.json is not an object; ignored")
        theme_map = {}
    theme_map = {norm(k): v for k, v in theme_map.items()}
    unmapped: list[dict] = []
    pinterest_state = "no token"
    if token:
        try:
            rows = parse_pinterest(fetch("growing"))
        except Exception as e:
            rows = None
            notes.append(f"pinterest: {type(e).__name__}: {str(e)[:120]}")
        if rows is None:
            pinterest_state = "failed"
            notes.append("pinterest: unusable response; no Pinterest signal this run")
        else:
            pinterest_state = "ok"
            for r in rows:
                theme, known = map_keyword(r["keyword"], theme_map)
                if theme:
                    mom = max(0, min(r["pct_growth_mom"] or 0, 300))
                    signals.append({"theme": theme, "source": "pinterest", "weight": round(0.3 + 0.7 * mom / 300, 3),
                                    "status": "rising", "keyword": r["keyword"],
                                    "pct_growth_mom": r["pct_growth_mom"]})
                elif not known:
                    unmapped.append(r)

    # ---- manual -------------------------------------------------------------
    manual, bad_manual = read_jsonl(trends_dir / "manual.jsonl")
    for m in manual:
        d, th = parse_date(m.get("observed_at")), m.get("theme")
        if d is None or not isinstance(th, str) or not th.strip() or d > today:
            bad_manual += 1
            continue
        if (today - d).days <= MANUAL_DAYS:
            signals.append({"theme": norm(th), "source": "manual", "weight": 0.4, "status": "seen by the owner",
                            "note": str(m.get("note", ""))[:200]})
    if bad_manual:
        notes.append(f"manual.jsonl: {bad_manual} unusable line(s) skipped")

    # ---- combine ------------------------------------------------------------
    themes: dict[str, dict] = {}
    for s in signals:
        t = themes.setdefault(s["theme"], {"theme": s["theme"], "score": 0.0, "signals": []})
        t["signals"].append(s)
    for t in themes.values():
        cal = [s for s in t["signals"] if s["source"] == "calendar"]
        other = [s for s in t["signals"] if s["source"] != "calendar"]
        t["score"] = round(max([s["weight"] for s in cal] or [0]) + sum(s["weight"] for s in other), 3)
        best_cal = max(cal, key=lambda s: s["weight"]) if cal else None
        if best_cal and best_cal["weight"] >= 0.6:
            t["status"], t["window_end"] = best_cal["status"], best_cal["window_end"]
            t["moment"] = best_cal["moment"]
            t["start_by"], t["publish_by"] = best_cal["start_by"], best_cal["publish_by"]
        elif other:
            t["status"] = other[0]["status"]
            t["window_end"] = (today + PREDICTION_WINDOW).isoformat()
        else:
            t["status"] = best_cal["status"] if best_cal else "unknown"
            t["window_end"] = best_cal["window_end"] if best_cal else None
            if best_cal:
                t["publish_by"] = best_cal["publish_by"]
        t["feed_scout"] = t["score"] >= FEED_SCOUT_MIN and t["status"] != "past publish-by"
    ranked = sorted(themes.values(), key=lambda t: (not t["feed_scout"], -t["score"], t["theme"]))

    # ---- predictions and scoring -------------------------------------------
    pred_path, score_path = trends_dir / "predictions.jsonl", trends_dir / "scores.jsonl"
    preds, bad_preds = read_jsonl(pred_path)
    scores, _ = read_jsonl(score_path)
    if bad_preds:
        notes.append(f"predictions.jsonl: {bad_preds} unusable line(s) skipped")
    known_ids = {p.get("id") for p in preds}
    new_preds = []
    for t in ranked:
        if not t["feed_scout"] or not t.get("window_end"):
            continue
        pid = f"{t['theme']}|{t['window_end']}"
        if pid in known_ids:
            continue
        new_preds.append({"id": pid, "made_at": today.isoformat(), "theme": t["theme"],
                          "window_start": today.isoformat(), "window_end": t["window_end"],
                          "score": t["score"], "sources": sorted({s["source"] for s in t["signals"]})})
        known_ids.add(pid)
    engagement, bad_eng = read_jsonl(trends_dir / "engagement.jsonl")
    if bad_eng:
        notes.append(f"engagement.jsonl: {bad_eng} unusable line(s) skipped")
    scored_ids = {s.get("id") for s in scores if s.get("engagement", {}).get("result") in ("beat", "missed")}
    new_scores = []
    for p in preds + new_preds:
        start, end = parse_date(p.get("window_start")), parse_date(p.get("window_end"))
        if not start or not end or end >= today or p.get("id") in scored_ids:
            continue
        eng = score_engagement(engagement, norm(p.get("theme", "")), start, end)
        if eng["result"] == "not yet checked" and any(s.get("id") == p["id"] for s in scores):
            continue  # already recorded as unscorable; re-check only once data arrives
        new_scores.append({"id": p["id"], "scored_at": today.isoformat(), "engagement": eng,
                           "amazon_confirmed": amazon_confirms(db, norm(p.get("theme", "")))})
    all_scores = scores + new_scores
    latest = {}
    for s in all_scores:
        latest[s.get("id")] = s
    decided = [s for s in latest.values() if s.get("engagement", {}).get("result") in ("beat", "missed")]
    hit_rate = (round(sum(s["engagement"]["result"] == "beat" for s in decided) / len(decided), 2)
                if len(decided) >= MIN_SCORED else None)

    for t in ranked:
        t["amazon_confirmed"] = amazon_confirms(db, t["theme"]) if t["feed_scout"] else None

    output = {
        "generated_at": today.isoformat(),
        "method": "Seasonal moments planned backwards from peak (publish 8 weeks before, start 2 weeks "
                  "before that) + Pinterest Trends API growing keywords when a token exists + the owner's "
                  "manual notes. Score = best calendar weight + other signals. Not a volume.",
        "pinterest": pinterest_state,
        "themes": ranked,
        "unmapped_rising_keywords": [u["keyword"] for u in unmapped],
        "notes": notes,
    }
    if not write:
        return output

    write_json_atomic(trends_dir / "themes.json", output)
    write_json_atomic(trends_dir / "unmapped.json", {"generated_at": today.isoformat(),
                      "how_to_resolve": "Add each keyword to theme_map.json as a colourable theme, or null.",
                      "keywords": unmapped})
    append_jsonl(pred_path, new_preds)
    append_jsonl(score_path, new_scores)

    # AK-52: the owner's answers to this agent's asks
    import owner_answers as fa
    root = trends_dir.parent.parent
    acct = fa.latest_acted(root, f"{AGENT_ID}-pinterest-api")
    acct_ok = bool(acct and acct.get("verdict") in ("done", "confirmed")) or         fa.verdict(fa.load(root)["latest"].get(f"{AGENT_ID}-pinterest-api")) == "done"
    feeding = [t["theme"] for t in ranked if t["feed_scout"]]
    act_now = [t for t in ranked if t["status"] == "act now"]
    if pinterest_state == "ok":
        status, kind_reason = "LIVE", "calendar and Pinterest Trends live"
    else:
        status = "PARTLY BUILT"
        kind_reason = (("seasonal calendar live; the Pinterest account exists (the owner), Trends still needs a "
                        "Pinterest API app token" if acct_ok else
                        "seasonal calendar live; Pinterest Trends waits on the account and API token")
                       if pinterest_state == "no token" else "seasonal calendar live; Pinterest call failed")
    nxt = next((t for t in ranked if t["status"] in ("act now", "coming up")), None)
    reason = kind_reason + (f". Next window: {nxt['moment']}, start by {nxt['start_by']}" if nxt else "")
    state = {
        "agent_id": AGENT_ID, "name": "Trend Watcher", "group": "G1", "kind": "AI", "ai": False, "ai_what": "code (rules): trend maths, no AI model",
        "status": status, "reason": reason, "ticket": TICKET,
        "last_run": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "last_result": "OK" if ranked else "FAILED",
        "inputs": ["calendar (code)", "Pinterest Trends API v5" + (" (no token)" if not token else ""),
                   rel(trends_dir / "manual.jsonl"), rel(trends_dir / "theme_map.json"),
                   rel(trends_dir / "engagement.jsonl"), "data/archive.db (autocomplete, gate1_results)"],
        "outputs": [{"label": "Themes for the Keyword Scout", "path": rel(trends_dir / "themes.json"), "kind": "json"},
                    {"label": "Predictions log", "path": rel(pred_path), "kind": "jsonl"},
                    {"label": "Prediction scores", "path": rel(score_path), "kind": "jsonl"}],
        "metrics": {
            "themes": len(ranked), "feeding_scout": len(feeding), "act_now": len(act_now),
            "pinterest_keywords_mapped": sum(1 for t in ranked for s in t["signals"] if s["source"] == "pinterest"),
            "unmapped_keywords": len(unmapped),
            "predictions_total": len(preds) + len(new_preds),
            "predictions_scored": len(decided),
            "predictions_beat": sum(s["engagement"]["result"] == "beat" for s in decided),
            "amazon_confirmed_themes": sum(1 for t in ranked if t.get("amazon_confirmed")),
        },
        "quality": {
            "checked_by": "engagement",
            "score": hit_rate,
            "note": (f"{sum(s['engagement']['result'] == 'beat' for s in decided)} of {len(decided)} "
                     "scored predictions beat the account median on saves per 1,000 impressions"
                     if hit_rate is not None else
                     f"not yet checked: {len(decided)} predictions scored against engagement "
                     f"(need {MIN_SCORED}); no pins are live yet"),
        },
        "honesty": "live" if pinterest_state == "ok" else "simulated" if not ranked else "live",
    }
    write_json_atomic(state_dir / f"{AGENT_ID}.json", state)

    needs = []
    if not token:
        needs.append({
            "id": f"{AGENT_ID}-pinterest-api",
            "what": "Create the Pinterest business account, then tell Claude so it can set up the API app",
            "where": "pinterest.com/business/create (desktop)",
            "why": "Rising-theme data comes from Pinterest's Trends API, which needs the account and an app token",
            "when": "with the other brand accounts (marketing setup)",
            "effort": "10 min",
            "blocks": [AGENT_ID],
            "ticket": TICKET,
            "kind": "account",
        })
    needs.append({
        "id": f"{AGENT_ID}-google-trends-alpha",
        "what": "Yes or no: apply for Google's free Trends API test access? Claude writes the form text",
        "where": "developers.google.com/search/apis/trends (signed in with the business Google account)",
        "why": "Google Trends shows 5 years of seasonal search interest; the API is by application only",
        "when": "any time; nothing waits on it",
        "effort": "5 min",
        "blocks": [],
        "ticket": TICKET,
        "kind": "decision",
    })
    needs, acted = fa.settle(root, AGENT_ID, needs)
    fa.record(root, acted)
    state["answers"] = fa.summary(root, AGENT_ID)
    write_json_atomic(state_dir / f"{AGENT_ID}.json", state)
    write_json_atomic(needs_dir / f"{AGENT_ID}.json", needs)
    output["state"] = state
    return output


def main() -> int:
    ap = argparse.ArgumentParser(description="G1 Trend Watcher")
    ap.add_argument("--today", help="YYYY-MM-DD, for a what-if run (default: today, UTC)")
    ap.add_argument("--root", type=Path, default=ROOT, help="repo folder whose data/ to use (default: this one)")
    ap.add_argument("--db", type=Path)
    ap.add_argument("--dry-run", action="store_true", help="print, write nothing")
    ap.add_argument("--log", type=Path, help="append all output here (used by the scheduler)")
    a = ap.parse_args()
    if a.log:
        a.log.parent.mkdir(parents=True, exist_ok=True)
        fh = open(a.log, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = fh
        print(f"--- {dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} ---")
    today = dt.datetime.now(dt.timezone.utc).date()
    if a.today:
        today = parse_date(a.today)
        if today is None:
            print("--today must be YYYY-MM-DD")
            return 2
    token = (os.environ.get("PINTEREST_ACCESS_TOKEN") or "").strip() or None
    R = a.root.resolve()
    out = run(R / "data" / "trends", R / "data" / "state", R / "data" / "needs", a.db or R / "data" / "archive.db",
              today, token=token, write=not a.dry_run)
    print(f"Pinterest: {out['pinterest']}")
    for t in out["themes"][:12]:
        when = f" start by {t['start_by']}, publish by {t['publish_by']}" if t.get("start_by") else ""
        flag = ">" if t["feed_scout"] else " "
        print(f" {flag} {t['score']:<5} {t['theme']:<18} {t['status']}{when}")
    for n in out["notes"]:
        print(f"  note: {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
