#!/usr/bin/env python3
"""G6 Creative Intelligence (AK-55): what's working now, and will this post work?

Two jobs, both run every time content is made (book factory G6 stage) and
daily (`daily`):

refresh   Builds data/intel/<niche>.json (schema g6.creative_intel/v1) for one
          book's niche from LEGITIMATE sources only. Each source reports its own
          status: live | stale | dormant | failed | cold | prior.
            niche     the book's concept (title, keyword, page subjects): code.
            own       our own posts' engagement from the Performance Reader
                      (Buffer + YouTube Analytics): by hook type and by template.
            youtube   YouTube Data API v3, top recent short videos for the niche
                      (API key only). Developer Policies: stats are kept at most
                      30 days and used only to inform our own brief, never as a
                      stored competitor archive. Dormant without YOUTUBE_API_KEY.
            calendar  moments whose peak falls in the posting window (G1 MOMENTS).
            manual    the owner's optional notes in data/trends/manual.jsonl.
            prior     cited platform best practice (docs/research/g6_creative_intel.md).
          TikTok and Instagram have no free legitimate trend API for us (TikTok's
          Research API is academic-only; Instagram hashtag search needs App
          Review). We say so in the file and use YouTube Shorts + our own numbers
          as the proxy. Nothing is scraped.

score     Scores every drafted post (g6.post_copy/v1) 0-100 on its likely
          performance: hook strength, thumbnail legibility at feed size, format
          fit for the platform, novelty against our recent posts, trend match,
          and (once measured) what our own audience rewarded. Writes
          scores.json + scores.md beside posts.json, and logs each prediction to
          data/intel/score_log.jsonl so it can be checked against what happened.
          Missing asset or a duplicate-looking post = BLOCKED.

learn     Joins the score log to the Performance Reader's measurements. Per
          platform, once >= MIN_LEARN posts are measured, each component's
          weight is moved by its rank correlation with real engagement rate.
          Until then the weights are the research prior and every output says
          "cold start". No number is ever invented.

Usage:
  python tools/agents/g6_creative_intel.py refresh --concept out/<book>/concept.json
  python tools/agents/g6_creative_intel.py score --posts out/<book>/marketing/posts/posts.json
        --manifest out/<book>/marketing/manifest.json [--intel data/intel/<niche>.json]
  python tools/agents/g6_creative_intel.py learn
  python tools/agents/g6_creative_intel.py daily      # learn + refresh + rescore every book
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# numpy/PIL live in the Store Python's user site-packages; the scheduled task runs the regular
# pythonw (see tools/install_book_factory.ps1), so add that folder when it exists.
_SITE = os.path.expandvars(r"%LOCALAPPDATA%\Packages\PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0"
                           r"\LocalCache\local-packages\Python313\site-packages")
if os.path.isdir(_SITE) and _SITE not in sys.path:
    sys.path.append(_SITE)
import g6_copy_common as C  # noqa: E402

AGENT_ID = "g6_creative_intel"
TICKET = "AK-55"
INTEL_SCHEMA = "g6.creative_intel/v1"
SCORES_SCHEMA = "g6.post_scores/v1"
YT_SEARCH = "https://www.googleapis.com/youtube/v3/search"
YT_VIDEOS = "https://www.googleapis.com/youtube/v3/videos"
YT_KEEP_DAYS = 30            # YouTube API Services Developer Policies III.E.4
YT_MAX_QUERIES = 3           # search.list has its own 100 calls/day bucket
SHORT_MAX_S = 180            # Shorts can run to 3 minutes; no official Shorts flag
MIN_IMPRESSIONS = 1000       # per platform before our own numbers count (same as the Director)
MIN_LEARN = 12               # measured posts per platform before weights move
POSTING_WINDOW = dt.timedelta(days=60)   # moments whose peak is this close shape copy now
RECENT_DAYS = 30             # novelty compares against posts this recent

# Research prior (docs/research/g6_creative_intel.md). Hook first, as every
# short-form playbook and Opus Clip's score do; legibility and format are
# platform-documented; novelty protects reach (Pinterest/Meta originality rules).
PRIOR_WEIGHTS = {"hook": 0.30, "legibility": 0.15, "format": 0.20, "novelty": 0.20,
                 "trend": 0.15}
LEARNED_WEIGHT = 0.25        # weight of "what our audience rewarded" once measured

# Format fit per platform and asset type: research prior, 0..1.
# AK-13/AK-15: hands colouring is the best-evidenced seller; 9:16 video for short
# video; 2:3 static pins are Pinterest's core format, video pins also work.
# video_bloom (AK-91): a clearly animated colour reveal; prior set just under real-looking close-ups [inferred].
# video_calm (AK-144): the slow colour-along; same prior as the marker [inferred].
# video_marker (AK-130): the brand-look marker stroke video; same prior as bloom until outcomes exist [inferred].
FORMAT_FIT = {
    "pinterest": {"pinterest_pin": 0.85, "video_bloom": 0.75, "video_marker": 0.75, "video_calm": 0.75, "video_ai_hands": 0.8, "video_closeup": 0.8, "video_hands": 0.8, "video_timelapse": 0.7,
                  "video_flipthrough": 0.65, "video_kenburns": 0.5},
    "tiktok": {"video_bloom": 0.8, "video_marker": 0.8, "video_calm": 0.8, "video_ai_hands": 0.9, "video_closeup": 0.9, "video_hands": 0.9, "video_timelapse": 0.7, "video_flipthrough": 0.6,
               "video_kenburns": 0.4},
    "instagram": {"video_bloom": 0.8, "video_marker": 0.8, "video_calm": 0.8, "video_ai_hands": 0.9, "video_closeup": 0.9, "video_hands": 0.9, "video_timelapse": 0.7, "video_flipthrough": 0.65,
                  "video_kenburns": 0.45},
    "youtube_shorts": {"video_bloom": 0.8, "video_marker": 0.8, "video_calm": 0.8, "video_ai_hands": 0.85, "video_closeup": 0.85, "video_hands": 0.85, "video_timelapse": 0.75, "video_flipthrough": 0.55,
                       "video_kenburns": 0.4},
}
ASPECT = {"pinterest_pin": 2 / 3, "video": 9 / 16}
FEED_WIDTH = {"pinterest": 236, "tiktok": 180, "instagram": 180, "youtube_shorts": 180}

GENERIC_OPENERS = ("here's", "here is", "check out", "introducing", "new ", "this is ",
                   "look at", "presenting")
HYPE = ("amazing", "beautiful", "perfect", "best", "must-have", "must have", "incredible",
        "stunning", "awesome", "ultimate")
FORMAT_WORDS = {
    "hands / colour with me": r"colou?r(ing)? with me|hands?",
    "time-lapse": r"time ?lapse|timelapse|speed",
    "asmr / sound": r"\basmr\b|sounds?",
    "satisfying": r"satisfying",
    "real time / relax": r"real ?time|relax",
    "flip-through": r"flip ?through|look inside|haul",
    "before / after": r"before (and|&) after",
}
STOP = set("""a an and the of to in on for with by at from is are be this that it its your
you my our we i me as or but so if not no all one two book books colouring coloring color colour
page pages adult adults for grown ups up easy bold cozy cosy scene scenes""".split())


# What a moment means in copy (G1's themes are book themes; posts use these words too).
MOMENT_WORDS = {
    "Christmas": ["christmas", "gift", "gifts", "stocking", "festive", "holiday", "holidays"],
    "Thanksgiving": ["thanksgiving", "harvest", "pie", "gratitude"],
    "Winter": ["winter", "snow", "snowy", "frost"],
    "Autumn": ["autumn", "fall", "harvest", "apple", "pumpkin"],
    "Halloween": ["halloween", "spooky", "pumpkin"],
    "Valentine's Day": ["valentine", "valentines", "love", "hearts"],
    "Mother's Day": ["mother's day", "mum", "mom", "gift"],
    "Father's Day": ["father's day", "dad", "gift"],
    "Spring": ["spring", "blossom", "flowers"],
    "Summer": ["summer", "sunny", "picnic"],
    "Easter": ["easter", "bunny", "eggs"],
}


# ------------------------------------------------------------- helpers ---
def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=dt.timezone.utc)
    except ValueError:
        try:
            return dt.datetime.combine(dt.date.fromisoformat(str(s)[:10]), dt.time(),
                                       dt.timezone.utc)
        except ValueError:
            return None


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-") or "unknown"


def tokens(s: str) -> list[str]:
    return re.findall(r"[a-z][a-z']+", str(s).lower())


def read_jsonl(path: str) -> tuple[list[dict], int]:
    rows, bad = [], 0
    if not path or not os.path.exists(path):
        return rows, bad
    with open(path, encoding="utf-8") as f:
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


def env_value(root: str, name: str) -> str | None:
    """From the process env, else from <root>/.env. The value is never printed."""
    if os.environ.get(name):
        return os.environ[name]
    try:
        with open(os.path.join(root, ".env"), encoding="utf-8") as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k.strip() == name and v.strip():
                    return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return None


# --------------------------------------------------------- niche profile --
TAIL_WORDS = set("a an the of on in by with and to at from for beside under over near its".split())


def short_subject(s: str, n: int = 8) -> str:
    """'Rubber boots and a trug of radishes by the door' -> 'Rubber boots and a trug of radishes'."""
    s = re.split(r"[,;:(]| - ", s)[0].strip()
    w = s.split()[:n]
    while len(w) > 2 and w[-1].lower() in TAIL_WORDS:
        w.pop()
    return " ".join(w)
def niche_profile(concept: dict) -> dict:
    """Everything niche-specific the Director and the scorer need, from the concept.

    This is what makes the agents work for any book: nothing here is
    hard-coded to cottagecore kitchens.
    """
    title = str(concept.get("title") or concept.get("theme") or "this book")
    theme = str(concept.get("theme") or title)
    nk = str(concept.get("niche_keyword") or f"{theme} coloring book for adults").lower()
    aesthetic = re.sub(r"\b(colou?ring|book|books|pages?|for|adults?|seniors?|grown[- ]?ups?|"
                       r"women|men|teens?|kids|easy|bold|and|large print)\b", " ", nk)
    aesthetic = re.sub(r"\s+", " ", aesthetic).strip() or theme.lower()
    words = tokens(theme)
    place = words[-1] if words else "page"
    subjects = []
    for p in concept.get("page_plan") or []:
        s = str(p.get("subject", "")) if isinstance(p, dict) else str(p)
        s = re.sub(r"\s+", " ", s).strip().rstrip(".")
        if s:
            subjects.append(short_subject(s))
    counts: dict = {}
    for s in subjects + [str(concept.get("world", ""))]:
        for t in tokens(s):
            if t not in STOP and len(t) > 3:
                counts[t] = counts.get(t, 0) + 1
    ranked = [t for t, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    nouns = ranked[:15]
    kws = [str(k).lower() for k in (concept.get("keywords") or [])]
    pin_keywords = [nk] + [k for k in kws if "color" in k or "colour" in k][:4]
    tag_a = re.sub(r"[^a-z0-9]", "", aesthetic)
    tag_t = re.sub(r"[^a-z0-9]", "", theme.lower())
    hashtags = [t for t in dict.fromkeys([tag_a, tag_t]) if 3 <= len(t) <= 30]
    base = re.sub(r"\s+for (adults|seniors|grown.*)$", "", nk)
    queries = list(dict.fromkeys([base, f"{aesthetic} coloring", "adult coloring with me"]))
    return {"title": title, "theme": theme, "niche_keyword": nk, "aesthetic": aesthetic,
            "place": place, "subjects": subjects[:60], "nouns": nouns,
            "vocab": sorted(set(ranked[:300]) | {t for t in words if t not in STOP}),
            "pin_keywords": list(dict.fromkeys(pin_keywords)), "hashtags": hashtags,
            "queries": queries[:YT_MAX_QUERIES], "slug": slugify(aesthetic)}


# ------------------------------------------------------------- sources ----
def _get_json(url: str, timeout: int = 20) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "kdp-creative-intel/1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def youtube_fetch(key: str, queries: list[str], now: dt.datetime, get=_get_json) -> list[dict]:
    """Top recent short videos per query. Raises on any HTTP/network error."""
    after = iso(now - dt.timedelta(days=30))
    ids, query_of = [], {}
    for q in queries[:YT_MAX_QUERIES]:
        p = {"part": "snippet", "q": q, "type": "video", "videoDuration": "short",
             "order": "viewCount", "publishedAfter": after, "maxResults": 25,
             "relevanceLanguage": "en", "key": key}
        d = get(YT_SEARCH + "?" + urllib.parse.urlencode(p))
        for it in d.get("items", []):
            vid = (it.get("id") or {}).get("videoId")
            if vid and vid not in query_of:
                ids.append(vid)
                query_of[vid] = q
    rows = []
    for i in range(0, len(ids), 50):
        p = {"part": "snippet,statistics,contentDetails", "id": ",".join(ids[i:i + 50]),
             "key": key}
        d = get(YT_VIDEOS + "?" + urllib.parse.urlencode(p))
        for it in d.get("items", []):
            secs = iso8601_seconds((it.get("contentDetails") or {}).get("duration", ""))
            if secs is None or secs > SHORT_MAX_S:
                continue
            st, sn = it.get("statistics") or {}, it.get("snippet") or {}
            rows.append({"id": it.get("id"), "query": query_of.get(it.get("id")),
                         "title": sn.get("title", ""), "published": sn.get("publishedAt"),
                         "seconds": secs, "views": int(st.get("viewCount", 0) or 0),
                         "likes": int(st.get("likeCount", 0) or 0),
                         "comments": int(st.get("commentCount", 0) or 0),
                         "fetched_at": iso(now)})
    return rows


def iso8601_seconds(s: str) -> int | None:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", s or "")
    if not m or not s or s == "P":
        return None
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + se


def youtube_source(root: str, profile: dict, now: dt.datetime, get=_get_json) -> dict:
    """Live call when a key exists; a cache younger than 30 days covers an outage.

    Rows older than YT_KEEP_DAYS are deleted on every run (Developer Policies).
    """
    cache_path = os.path.join(root, "data", "intel", f"youtube_{profile['slug']}.json")
    cache = {}
    if os.path.exists(cache_path):
        try:
            with open(cache_path, encoding="utf-8") as f:
                cache = json.load(f)
        except (OSError, ValueError):
            cache = {}
    cutoff = now - dt.timedelta(days=YT_KEEP_DAYS)
    rows = [r for r in cache.get("rows", []) if (parse_iso(r.get("fetched_at")) or cutoff) > cutoff]
    key = env_value(root, "YOUTUBE_API_KEY")
    if not key:
        status, note = "dormant", "no YOUTUBE_API_KEY yet (see Needs you)"
        rows = []          # never use another niche's or an expired sample
    else:
        try:
            fresh = youtube_fetch(key, profile["queries"], now, get)
            rows, status, note = fresh, "live", f"{len(fresh)} short videos from {len(profile['queries'])} searches"
        except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
            msg = re.sub(r"key=[^&\s]+", "key=[REDACTED]", str(e))[:160]
            status = "stale" if rows else "failed"
            note = f"YouTube API call failed ({msg})" + (
                f"; using {len(rows)} cached rows under {YT_KEEP_DAYS} days old" if rows else "")
    if rows or os.path.exists(cache_path):
        C.atomic_write_json(cache_path, {"note": "YouTube API data, deleted after 30 days",
                                         "rows": rows})
    return {"status": status, "note": note, "rows": rows}


def youtube_summary(rows: list[dict], profile: dict) -> dict:
    """What the top niche Shorts have in common, recomputed each run (never archived)."""
    if not rows:
        return {}
    top = sorted(rows, key=lambda r: -r["views"])[:30]
    fmt = {k: sum(1 for r in top if re.search(p, r["title"], re.I)) for k, p in FORMAT_WORDS.items()}
    hooks = {}
    for r in top:
        hooks[hook_type(r["title"])] = hooks.get(hook_type(r["title"]), 0) + 1
    tc: dict = {}
    for r in top:
        for t in set(tokens(r["title"])):
            if t not in STOP and len(t) > 3:
                tc[t] = tc.get(t, 0) + 1
    terms = [t for t, n in sorted(tc.items(), key=lambda kv: -kv[1]) if n >= 2][:20]
    return {"videos": len(rows), "top_titles": [r["title"][:90] for r in top[:8]],
            "formats_in_top": {k: v for k, v in fmt.items() if v},
            "hook_types_in_top": hooks, "recurring_terms": terms,
            "expires_at": iso(min(parse_iso(r["fetched_at"]) for r in rows)
                              + dt.timedelta(days=YT_KEEP_DAYS))}


def calendar_source(today: dt.date) -> dict:
    try:
        import g1_trend_watcher as G1
    except Exception as e:  # noqa: BLE001 - a broken sibling must not stop content
        return {"status": "failed", "note": f"G1 calendar unavailable: {e}", "moments": []}
    out = []
    for name, peak_fn, themes in G1.MOMENTS:
        peak = next(p for p in (peak_fn(today.year), peak_fn(today.year + 1)) if p >= today)
        if peak - today <= POSTING_WINDOW:
            out.append({"moment": name, "peak": peak.isoformat(),
                        "days_to_peak": (peak - today).days,
                        "themes": sorted(set(themes) | set(MOMENT_WORDS.get(name, [])))})
    out.sort(key=lambda m: m["days_to_peak"])
    return {"status": "live", "note": f"{len(out)} moments peak within {POSTING_WINDOW.days} days",
            "moments": out}


def manual_source(root: str, today: dt.date) -> dict:
    rows, bad = read_jsonl(os.path.join(root, "data", "trends", "manual.jsonl"))
    cutoff = today - dt.timedelta(days=30)
    keep = []
    for r in rows:
        d = parse_iso(r.get("date") or r.get("at"))
        if r.get("theme") and d and d.date() >= cutoff:
            keep.append(str(r["theme"]).lower())
    if not rows:
        return {"status": "cold", "note": "no notes from the owner (optional)", "terms": []}
    return {"status": "live" if keep else "stale",
            "note": f"{len(keep)} notes from the last 30 days" + (f", {bad} bad lines" if bad else ""),
            "terms": keep}


def latest_metrics(path: str) -> dict:
    """post_id -> latest g6.post_metrics/v1 row (bad rows skipped)."""
    rows, _ = read_jsonl(path)
    latest: dict = {}
    for r in rows:
        try:
            if r.get("schema") != C.METRICS_SCHEMA:
                continue
            imp, eng = int(r["impressions"]), int(r["engagements"])
            if imp < 0 or eng < 0 or eng > imp:
                continue
            pid, at = r["post_id"], str(r.get("measured_at", ""))
        except (KeyError, ValueError, TypeError):
            continue
        if pid not in latest or at >= latest[pid]["measured_at"]:
            latest[pid] = {"platform": r.get("platform"), "impressions": imp,
                           "engagements": eng, "measured_at": at,
                           "hook_type": r.get("hook_type"), "angle": r.get("angle"),
                           "trend": r.get("trend") if isinstance(r.get("trend"), str) else None,
                           "sound_recipe": r.get("sound_recipe")}
    return latest


def own_source(root: str) -> dict:
    """Our own audience: engagement by platform x hook type and x template."""
    latest = latest_metrics(os.path.join(root, "data", "performance", "post_metrics.jsonl"))
    feats = score_log_latest(root)
    plat: dict = {}
    for pid, m in latest.items():
        p = plat.setdefault(m["platform"], {"impressions": 0, "engagements": 0, "posts": 0,
                                            "by_hook_type": {}, "by_asset_type": {}, "by_trend": {},
                                            "by_sound": {}})
        p["impressions"] += m["impressions"]
        p["engagements"] += m["engagements"]
        p["posts"] += 1
        f = feats.get(pid, {})
        followed = "followed a trend" if (m.get("trend") or f.get("trend")) else "no trend"   # AK-100
        for key, val in (("by_hook_type", m.get("hook_type") or f.get("hook_type")),
                         ("by_asset_type", f.get("asset_type")), ("by_trend", followed),
                         ("by_sound", m.get("sound_recipe") or f.get("sound_recipe"))):   # AK-109
            if val:
                s = p[key].setdefault(val, [0, 0])
                s[0] += m["impressions"]
                s[1] += m["engagements"]
    for p in plat.values():
        p["cold"] = p["impressions"] < MIN_IMPRESSIONS
        p["rate"] = round((1 + p["engagements"]) / (2 + p["impressions"]), 5)
        for key in ("by_hook_type", "by_asset_type", "by_trend", "by_sound"):
            p[key] = {k: {"impressions": i, "engagements": e,
                          "rate": round((1 + e) / (2 + i), 5)} for k, (i, e) in p[key].items()}
    total = sum(p["impressions"] for p in plat.values())
    status = "cold" if all(p["cold"] for p in plat.values()) or not plat else "live"
    note = ("no measured posts yet: cold start" if not plat else
            f"{sum(p['posts'] for p in plat.values())} measured posts, {total} impressions")
    return {"status": status, "note": note, "platforms": plat}


PROXY_NOTE = ("TikTok and Instagram: no free legitimate trend API for a small brand "
              "(TikTok Research API is academic-only; Instagram hashtag search needs App "
              "Review, 30 hashtags/week). Proxy: YouTube Shorts in our niche + our own "
              "Buffer numbers. the owner may browse TikTok Creative Center by hand.")


def refresh(root: str, concept: dict, now: dt.datetime, get=_get_json) -> dict:
    profile = niche_profile(concept)
    yt = youtube_source(root, profile, now, get)
    cal = calendar_source(now.date())
    man = manual_source(root, now.date())
    own = own_source(root)
    scout_terms = []
    try:   # AK-100: this week's plain lead phrases from the Trend Scout (allow-listed words only)
        import g6_trend_scout as TS
        sc = TS.load_digest(root, now)
        scout_terms = [p["phrase"] for p in (sc or {}).get("phrases", []) if p.get("usable")][:8]
    except Exception:  # noqa: BLE001 - a broken scout file only means no scout terms
        pass
    trend_terms = sorted({t for m in cal["moments"] for t in m["themes"]}
                         | set(man["terms"]) | set(scout_terms) | set(youtube_summary(yt["rows"], profile)
                                                                     .get("recurring_terms", [])))
    live_trend = any(s["status"] in ("live", "stale") and (s is not cal or cal["moments"])
                     for s in (yt, cal, man))
    return {
        "schema": INTEL_SCHEMA, "generated_at": iso(now), "niche": profile,
        "sources": {"youtube": {k: v for k, v in yt.items() if k != "rows"},
                    "calendar": {k: v for k, v in cal.items() if k != "moments"},
                    "manual": {k: v for k, v in man.items() if k != "terms"},
                    "own": {k: v for k, v in own.items() if k != "platforms"},
                    "pinterest_trends": {"status": "dormant",
                                         "note": "Pinterest Trends API is limited to partners; "
                                                 "trends.pinterest.com by hand only"},
                    "tiktok_instagram": {"status": "no legitimate free route", "note": PROXY_NOTE}},
        "youtube": youtube_summary(yt["rows"], profile),
        "moments": cal["moments"],
        "manual_terms": man["terms"],
        "trend_terms": trend_terms,
        "trend_live": bool(live_trend and trend_terms),
        "own": own["platforms"],
        "weights": load_weights(root),
        "honesty": ("live" if yt["status"] == "live" or own["status"] == "live"
                    else "cold start: research prior + calendar, no audience data yet"),
    }


# -------------------------------------------------------------- scoring ---
def hook_type(text: str) -> str:
    t = str(text).strip().lower()
    if t.startswith("pov"):
        return "pov"
    if t.endswith("?") or re.match(r"(what|which|who|why|how|would|do|does|is|are|can)\b", t):
        return "question"
    if re.match(r"(wait|watch|guess|you won't|the secret|nobody)", t):
        return "curiosity"
    if re.search(r"\b\d+\b|:", t) and len(t.split()) <= 10:
        return "list"
    return "statement"


def hook_score(hook: str, profile: dict, platform: str = "", on_screen: str | None = None
               ) -> tuple[float, list[str]]:
    """0..1 plus the reasons. Rules are cited in docs/research/g6_creative_intel.md."""
    h = str(hook or "").strip()
    notes, s = [], 0.6
    if not h:
        return 0.0, ["no hook"]
    n = len(h.split())
    if n < 3:
        s -= 0.2
        notes.append(f"hook only {n} words: too thin to stop a scroll")
    elif n <= 10:
        s += 0.1
    elif n <= 14:
        s -= 0.1
        notes.append(f"hook {n} words: cut to 10 or fewer (overlay guide)")
    else:
        s -= 0.3
        notes.append(f"hook {n} words: far too long to read in the first 3 seconds")
    low = h.lower()
    if low.startswith(GENERIC_OPENERS):
        s -= 0.25
        notes.append("opens with a generic 'here's / check out' phrase")
    hype = [w for w in HYPE if re.search(rf"\b{re.escape(w)}\b", low)]
    if hype:
        s -= min(0.3, 0.15 * len(hype))
        notes.append(f"empty hype words {hype}: say what's on the page instead")
    vocab = set(profile.get("vocab") or profile.get("nouns", [])) | set(tokens(profile.get("aesthetic", ""))) | \
        set(tokens(profile.get("place", "")))
    if vocab & set(tokens(h)):
        s += 0.1
    else:
        s -= 0.1
        notes.append("nothing specific to this book's niche in the hook")
    ht = hook_type(h)
    if ht in ("question", "pov", "curiosity"):
        s += 0.1
    if re.search(r"\byou\b|\byour\b|^pov", low):
        s += 0.05
    if platform == "tiktok" and on_screen and len(on_screen) > 60:
        s -= 0.1
        notes.append("on-screen text over 60 chars")
    return max(0.0, min(1.0, s)), notes


def legibility(path: str | None, asset_type: str, platform: str) -> tuple[float | None, list[str]]:
    """Feed-size check: contrast and detail that survive the thumbnail, plus aspect.

    Thresholds are a heuristic until `learn` calibrates them against engagement.
    """
    if not path or not os.path.exists(path):
        return None, []
    try:
        from PIL import Image
        import numpy as np
    except ImportError:
        return None, []                     # can't measure here: excluded, never guessed
    try:
        im = Image.open(path).convert("L")
    except Exception as e:  # noqa: BLE001
        return 0.0, [f"thumbnail unreadable: {e}"]
    w, h = im.size
    want = ASPECT["pinterest_pin"] if asset_type == "pinterest_pin" else ASPECT["video"]
    notes = []
    fw = FEED_WIDTH.get(platform, 200)
    small = im.resize((fw, max(1, round(fw * h / w))), Image.LANCZOS)
    a = np.asarray(small, dtype=np.float32)
    contrast = float(a.std())
    gy, gx = np.gradient(a)
    edges = float((np.hypot(gx, gy) > 30).mean())
    s = 0.5 * min(1.0, contrast / 55.0) + 0.5 * min(1.0, edges / 0.08)
    if contrast < 30:
        notes.append(f"low contrast at feed size (std {contrast:.0f})")
    if edges < 0.03:
        notes.append("detail disappears at feed size")
    if abs(w / h - want) > 0.03:
        s *= 0.5
        notes.append(f"aspect {w}x{h} is not {'2:3' if want < 0.7 else '9:16'}")
    return round(s, 3), notes


def cover_for(asset: dict, base: str) -> str | None:
    p = asset.get("cover") or asset.get("path")
    if not p:
        return None
    full = p if os.path.isabs(p) else os.path.join(base, p)
    if full.lower().endswith(".mp4"):
        full = full[:-4] + "_cover.jpg"
    return full


def words(s: str) -> set:
    return set(re.findall(r"[a-z']+", str(s).lower()))


def jaccard(a: str, b: str) -> float:
    A, B = words(a), words(b)
    return len(A & B) / len(A | B) if A | B else 0.0


def novelty(post: dict, history: list[dict]) -> tuple[float, list[str], bool]:
    """1 = new to our feed. history: earlier posts (this batch + recent ledger)."""
    plat, hook = post["platform"], str(post.get("hook", "")).strip().lower()
    text = (post.get("copy") or {}).get("text", "")
    worst, notes, dup = 0.0, [], False
    for o in history:
        if o.get("post_id") == post.get("post_id"):
            continue
        same_plat = o.get("platform") == plat
        if same_plat and hook and hook == str(o.get("hook", "")).strip().lower():
            dup = True
            notes.append(f"same hook as {o.get('post_id')}")
        if same_plat and o.get("asset_variant_id") == post.get("asset_variant_id"):
            dup = True
            notes.append(f"same asset already used on {plat} by {o.get('post_id')}")
        j = jaccard(text, (o.get("copy") or {}).get("text", o.get("text", "")))
        if same_plat:
            worst = max(worst, j)
            if j >= 0.8:
                dup = True
                notes.append(f"text {j:.2f} similar to {o.get('post_id')}")
        if o.get("hook_id") and o.get("hook_id") == post.get("hook_id") and same_plat:
            worst = max(worst, 0.6)
    if 0.5 <= worst < 0.8:
        notes.append(f"text overlaps {worst:.2f} with an earlier post")
    return round(max(0.0, 1.0 - worst), 3), notes, dup


def trend_match(post: dict, intel: dict) -> tuple[float | None, list[str]]:
    if not intel.get("trend_live"):
        return None, []
    c = post.get("copy") or {}
    blob = " ".join([str(post.get("hook", "")), str(c.get("title") or ""), str(c.get("text", "")),
                     " ".join(c.get("hashtags") or [])]).lower()
    hits = [t for t in intel.get("trend_terms", []) if re.search(rf"\b{re.escape(t)}", blob)]
    fmt = intel.get("youtube", {}).get("formats_in_top", {})
    s = min(1.0, 0.3 + 0.35 * len(hits))
    notes = [f"matches live trends {hits[:4]}"] if hits else ["no current trend or moment in the copy"]
    if fmt and post.get("_asset_type") in ("video_hands", "video_closeup", "video_ai_hands") and fmt.get("hands / colour with me"):
        s = min(1.0, s + 0.2)
        notes.append("format matches top niche Shorts (colour-with-me / hands)")
    return round(s, 3), notes


def learned_component(post: dict, intel: dict) -> tuple[float | None, str]:
    p = (intel.get("own") or {}).get(post["platform"])
    if not p or p.get("cold"):
        return None, ""
    base = p["rate"] or 1e-6
    parts = []
    for key, val in (("by_hook_type", post.get("hook_type")), ("by_asset_type", post.get("_asset_type")),
                     ("by_sound", post.get("_sound_recipe"))):                       # AK-109
        s = (p.get(key) or {}).get(val)
        if s and s["impressions"] >= 300:
            parts.append(s["rate"] / base)
    if not parts:
        return None, ""
    ratio = sum(parts) / len(parts)
    return round(max(0.0, min(1.0, ratio / 2)), 3), f"our {post['platform']} audience: {ratio:.2f}x average"


def load_weights(root: str) -> dict:
    p = os.path.join(root, "data", "intel", "weights.json")
    try:
        with open(p, encoding="utf-8") as f:
            w = json.load(f)
        if isinstance(w, dict) and isinstance(w.get("platforms"), dict):
            return w
    except (OSError, ValueError):
        pass
    return {"source": "research prior (cold start)", "platforms": {}}


def weights_for(intel: dict, platform: str) -> tuple[dict, str]:
    pw = (intel.get("weights") or {}).get("platforms", {}).get(platform)
    if pw and isinstance(pw.get("weights"), dict):
        return dict(pw["weights"]), f"learned from {pw.get('n')} measured {platform} posts"
    return dict(PRIOR_WEIGHTS), "research prior (cold start: not yet checked against our engagement)"


SUGGEST = {
    "hook": "rewrite the hook: 4-10 words, name something on the page, ask or promise a reveal",
    "legibility": "use a bolder thumbnail: higher contrast, bigger subject, check it at 236 px wide",
    "format": "this format is a weak fit here: prefer the hands-colouring or time-lapse video",
    "novelty": "too close to a recent post: swap the hook, angle or asset",
    "trend": "tie the copy to a current moment or trend term from the intel file",
}


def score_post(post: dict, asset: dict | None, base: str, intel: dict,
               history: list[dict]) -> dict:
    plat = post["platform"]
    atype = (asset or {}).get("type") or post.get("asset_type") or "unknown"
    snd = (asset or {}).get("sound") if isinstance((asset or {}).get("sound"), dict) else {}
    post = dict(post, _asset_type=atype, _sound_recipe=snd.get("recipe"))
    comps, reasons, excluded = {}, [], {}
    blocked = []
    apath = None
    if asset and asset.get("path"):
        apath = asset["path"] if os.path.isabs(asset["path"]) else os.path.join(base, asset["path"])
    if not asset or not apath or not os.path.exists(apath):
        blocked.append("asset missing: " + (C.rel(apath) if apath else str(post.get("asset_variant_id"))))
    c = post.get("copy") or {}
    comps["hook"], n = hook_score(post.get("hook", ""), intel.get("niche", {}), plat,
                                  c.get("on_screen_text"))
    reasons += n
    leg, n = legibility(cover_for(asset or {}, base) if asset else None, atype, plat)
    if leg is None:
        excluded["legibility"] = "no thumbnail to check (or no image library on this machine)"
    else:
        comps["legibility"] = leg
        reasons += n
    fit = FORMAT_FIT.get(plat, {}).get(atype)
    if fit is None:
        fit = 0.0 if plat != "pinterest" and atype == "pinterest_pin" else 0.5
        if fit == 0.0:
            blocked.append(f"a still pin can't be posted as {plat} video")
    comps["format"] = fit
    comps["novelty"], n, dup = novelty(post, history)
    reasons += n
    if dup:
        blocked.append("duplicate-looking post: " + "; ".join(n[:2]))
    tm, n = trend_match(post, intel)
    if tm is None:
        excluded["trend"] = "no live trend data for this niche (weight moved to the other checks)"
    else:
        comps["trend"] = tm
        reasons += n
    w, wsrc = weights_for(intel, plat)
    lc, lnote = learned_component(post, intel)
    if lc is not None:
        comps["audience"] = lc
        w["audience"] = LEARNED_WEIGHT
        reasons.append(lnote)
    else:
        excluded["audience"] = f"cold start: no measured {plat} posts with this hook/format/sound yet"
    total_w = sum(w[k] for k in comps if k in w) or 1.0
    score = round(100 * sum(comps[k] * w.get(k, 0) for k in comps) / total_w)
    verdict = "BLOCKED" if blocked else ("strong" if score >= 70 else "ok" if score >= 50 else "weak")
    weak = sorted((k for k in comps if k in SUGGEST and comps[k] < 0.5), key=lambda k: comps[k])
    return {"post_id": post["post_id"], "platform": plat, "date": post.get("date"),
            "asset_type": atype, "sound_recipe": post.get("_sound_recipe"),
            "hook": post.get("hook"), "hook_type": post.get("hook_type"),
            "angle": post.get("angle"), "trend": post.get("trend") if isinstance(post.get("trend"), str) else None,
            "score": score, "verdict": verdict,
            "blocked": blocked, "components": comps, "weights": {k: round(w.get(k, 0), 3) for k in comps},
            "weights_source": wsrc, "excluded": excluded, "reasons": reasons,
            "suggestions": [SUGGEST[k] for k in weak]}


def ledger_history(root: str, now: dt.datetime) -> list[dict]:
    """Recent posts already queued or posted (Coordinator ledger), for novelty."""
    rows, _ = read_jsonl(os.path.join(root, "data", "g6", "post_ledger.jsonl"))
    cut = now - dt.timedelta(days=RECENT_DAYS)
    out = {}
    for r in rows:
        t = parse_iso(r.get("at") or r.get("date") or r.get("scheduled_for"))
        if r.get("post_id") and (t is None or t >= cut):
            out[r["post_id"]] = r
    return list(out.values())


def current_words(posts_doc, revisions_path: str):
    """AK-131: score what would actually go out. A withdrawn draft never reaches any feed, so it is
    neither scored nor a "duplicate" of its own replacement; a post the AI writer (or the owner's
    "Change:") rewrote is scored on its current words (revisions.json, the same overlay go-live
    applies), so a rewrite can clear a duplicate-looking block. A damaged revisions file changes
    nothing (the draft's own words are scored)."""
    posts = posts_doc.get("posts") if isinstance(posts_doc, dict) else posts_doc
    if not isinstance(posts, list):
        return posts_doc
    try:
        with open(revisions_path, encoding="utf-8") as f:
            revs = json.load(f)
    except (OSError, ValueError):
        revs = {}
    revs = revs if isinstance(revs, dict) else {}
    out = []
    for p in posts:
        if not isinstance(p, dict) or p.get("status") == "withdrawn":
            continue
        r = revs.get(p.get("post_id"))
        if isinstance(r, dict):
            p = json.loads(json.dumps(p))
            cp = p.get("copy") if isinstance(p.get("copy"), dict) else {}
            for k in ("title", "text", "hashtags"):
                if k in r:
                    p[k] = r[k]
                    cp[k] = r[k]
            if isinstance(r.get("hook"), str) and r["hook"].strip():
                p["hook"] = r["hook"]
            p["copy"] = cp
        out.append(p)
    return {**posts_doc, "posts": out} if isinstance(posts_doc, dict) else out


def score_batch(root: str, posts_doc, manifest: dict, base: str, intel: dict,
                now: dt.datetime) -> dict:
    posts = posts_doc.get("posts") if isinstance(posts_doc, dict) else posts_doc
    if not isinstance(posts, list):
        raise ValueError("posts file has no list of posts")
    assets = {a.get("variant_id"): a for a in manifest.get("assets", []) if isinstance(a, dict)}
    history = ledger_history(root, now)
    batch_ids = {p.get("post_id") for p in posts}
    history = [h for h in history if h.get("post_id") not in batch_ids]
    out = []
    for p in sorted(posts, key=lambda p: (str(p.get("date")), str(p.get("post_id")))):
        if not isinstance(p, dict) or "platform" not in p or "post_id" not in p:
            continue
        r = score_post(p, assets.get(p.get("asset_variant_id")), base, intel, history)
        out.append(r)
        history.append(p)          # later posts in the batch are compared with earlier ones
    counts = {}
    for r in out:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    return {"schema": SCORES_SCHEMA, "generated_at": iso(now),
            "intel_generated_at": intel.get("generated_at"),
            "honesty": intel.get("honesty"), "counts": counts, "posts": out}


def scores_md(doc: dict, title: str) -> str:
    L = [f"# {title}: how likely each draft is to perform", "",
         f"{len(doc['posts'])} drafts scored. " + ", ".join(f"{v} {k}" for k, v in doc["counts"].items())
         + f". Data: **{doc.get('honesty')}**.", "",
         "Score 0-100 = weighted hook, thumbnail at feed size, format fit, novelty, trend match"
         " (and our own audience once measured). It is a prediction, logged and checked later.", ""]
    for r in doc["posts"]:
        L.append(f"## {r['score']:>3} {r['verdict'].upper()} · {r['date']} · {r['platform']} · {r['asset_type']}")
        L.append(f"`{r['post_id']}` hook: _{r['hook']}_")
        L.append("components: " + ", ".join(f"{k} {v:.2f}" for k, v in r["components"].items())
                 + f" ({r['weights_source']})")
        for b in r["blocked"]:
            L.append(f"- BLOCKED: {b}")
        for n in r["reasons"]:
            L.append(f"- {n}")
        for s in r["suggestions"]:
            L.append(f"- fix: {s}")
        L.append("")
    return "\n".join(L)


# -------------------------------------------------------------- learning --
def score_log_path(root: str) -> str:
    return os.path.join(root, "data", "intel", "score_log.jsonl")


def score_log_latest(root: str) -> dict:
    rows, _ = read_jsonl(score_log_path(root))
    out = {}
    for r in rows:
        if r.get("post_id"):
            out[r["post_id"]] = r
    return out


def log_scores(root: str, doc: dict) -> int:
    """Append predictions whose numbers changed (append-only, so it can be audited)."""
    have = score_log_latest(root)
    new = []
    for r in doc["posts"]:
        row = {"post_id": r["post_id"], "platform": r["platform"], "at": doc["generated_at"],
               "score": r["score"], "verdict": r["verdict"], "components": r["components"],
               "hook_type": r.get("hook_type"), "asset_type": r["asset_type"],
               "weights_source": r["weights_source"], "trend": r.get("trend"),
               "sound_recipe": r.get("sound_recipe")}
        old = have.get(r["post_id"])
        if not old or any(old.get(k) != row[k] for k in ("score", "components", "verdict")):
            new.append(row)
    if new:
        p = score_log_path(root)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            for row in new:
                f.write(json.dumps(row) + "\n")
    return len(new)


def spearman(x: list[float], y: list[float]) -> float | None:
    def ranks(v):
        order = sorted(range(len(v)), key=lambda i: v[i])
        r = [0.0] * len(v)
        i = 0
        while i < len(v):
            j = i
            while j + 1 < len(v) and v[order[j + 1]] == v[order[i]]:
                j += 1
            for k in range(i, j + 1):
                r[order[k]] = (i + j) / 2
            i = j + 1
        return r
    if len(x) < 3:
        return None
    rx, ry = ranks(x), ranks(y)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    sx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    sy = math.sqrt(sum((b - my) ** 2 for b in ry))
    if sx == 0 or sy == 0:
        return None
    return sum((a - mx) * (b - my) for a, b in zip(rx, ry)) / (sx * sy)


def learn(root: str, now: dt.datetime) -> dict:
    """Move component weights toward what predicted real engagement, per platform."""
    latest = latest_metrics(os.path.join(root, "data", "performance", "post_metrics.jsonl"))
    preds = score_log_latest(root)
    out = {"source": "learned where n >= %d, else research prior" % MIN_LEARN,
           "updated_at": iso(now), "platforms": {}, "checks": {}}
    by_plat: dict = {}
    for pid, m in latest.items():
        if pid in preds and m["impressions"] >= 100:
            by_plat.setdefault(m["platform"], []).append((preds[pid], m))
    for plat, pairs in sorted(by_plat.items()):
        rates = [m["engagements"] / m["impressions"] for _, m in pairs]
        totals = [p["score"] for p, _ in pairs]
        rho_total = spearman(totals, rates)
        check = {"n": len(pairs), "score_vs_engagement_rho": None if rho_total is None else round(rho_total, 3)}
        out["checks"][plat] = check
        if len(pairs) < MIN_LEARN:
            check["note"] = f"{len(pairs)} measured posts < {MIN_LEARN}: weights stay at the prior"
            continue
        w, rhos = {}, {}
        for k, base in PRIOR_WEIGHTS.items():
            xs = [p["components"].get(k) for p, _ in pairs]
            idx = [i for i, v in enumerate(xs) if v is not None]
            rho = spearman([xs[i] for i in idx], [rates[i] for i in idx]) if len(idx) >= MIN_LEARN else None
            rhos[k] = None if rho is None else round(rho, 3)
            w[k] = base * (max(0.3, min(2.0, 1 + 1.5 * rho)) if rho is not None else 1.0)
        s = sum(w.values())
        out["platforms"][plat] = {"n": len(pairs), "rho": rhos,
                                  "weights": {k: round(v / s, 4) for k, v in w.items()}}
    C.atomic_write_json(os.path.join(root, "data", "intel", "weights.json"), out)
    return out


# ------------------------------------------------------------ state/needs --
NEEDS = [{
    "id": "g6_creative_intel-youtube-api-key",
    "what": "Optional: create a free YouTube API key, only for trend research. "
            "YouTube posting does NOT need it (2 min)",
    "where": "console.cloud.google.com, signed in as the brand account",
    "steps": [
        "1. Do the 'Set up the Google Cloud project for YouTube uploads' card first (same project, 'kdp-youtube').",
        "2. APIs & Services > Credentials > Create credentials > API key.",
        "3. Click the new key > API restrictions > Restrict key > tick only 'YouTube Data API v3' > Save.",
        "4. Paste it into .env as YOUTUBE_API_KEY=<paste>. No billing is needed; it's free.",
    ],
    "why": "Your YouTube videos are already posting without this. The key only lets the content "
           "agents see which colouring Shorts in our niche are getting views right now (titles, "
           "formats, hooks) before writing posts. Without it they use the calendar, our own numbers "
           "and research rules only.",
    "when": "whenever convenient; nothing is waiting on it", "effort": "2 min",
    "blocks": ["g6_creative_intel"], "ticket": TICKET, "kind": "account",
    "task": "google-cloud", "check": {"env": ["YOUTUBE_API_KEY"]},
}]


def write_needs(root: str) -> list:
    items = [dict(n) for n in NEEDS]
    acted = []
    try:
        import owner_answers as fa
        items, acted = fa.settle(root, AGENT_ID, items)
        fa.record(root, acted)
    except Exception:  # noqa: BLE001 - answers helper missing must not stop content
        pass
    C.write_needs(os.path.join(root, "data", "needs"), AGENT_ID, items)
    return items


def write_state(root: str, result: str, reason: str, outputs: list, metrics: dict,
                honesty: str, inputs: list) -> None:
    state = {"agent_id": AGENT_ID, "name": "Creative Intelligence", "group": "G6", "kind": "code",
             "status": "LIVE" if result == "OK" else "PARTLY BUILT", "reason": reason,
             "ticket": TICKET, "last_run": C.now_iso(), "last_result": result,
             "inputs": inputs, "outputs": outputs, "metrics": metrics,
             "quality": {"checked_by": "g6_performance_reader", "score": None,
                         "note": "predictions are logged and checked once posts are measured"},
             "honesty": honesty}
    try:
        import owner_answers as fa
        state["answers"] = fa.summary(root, AGENT_ID)
    except Exception:  # noqa: BLE001
        pass
    C.write_state(os.path.join(root, "data", "state"), AGENT_ID, state)


def intel_path(root: str, profile: dict) -> str:
    return os.path.join(root, "data", "intel", f"{profile['slug']}.json")


# ------------------------------------------------------------------ CLI ---
def cmd_refresh(root: str, concept_path: str, out: str | None, now: dt.datetime) -> tuple[int, dict | None]:
    concept, err = C.load_json(concept_path, "concept")
    if err or not isinstance(concept, dict):
        return 2, None
    intel = refresh(root, concept, now)
    path = out or intel_path(root, intel["niche"])
    C.atomic_write_json(path, intel)
    src = intel["sources"]
    print(f"intel: {C.rel(path)}  youtube={src['youtube']['status']} own={src['own']['status']} "
          f"calendar={len(intel['moments'])} moments  trend_live={intel['trend_live']}")
    return 0, intel


def cmd_score(root: str, posts_path: str, manifest_path: str, intel_file: str | None,
              concept_path: str | None, now: dt.datetime) -> tuple[int, dict | None, str]:
    posts, err = C.load_json(posts_path, "posts")
    if err:
        return 2, None, err
    posts = current_words(posts, os.path.join(os.path.dirname(os.path.abspath(posts_path)), "revisions.json"))
    manifest, err = C.load_json(manifest_path, "manifest")
    if err or not isinstance(manifest, dict):
        return 2, None, err or "manifest is not an object"
    intel = None
    if intel_file and os.path.exists(intel_file):
        intel, err = C.load_json(intel_file, "intel")
        if err or not isinstance(intel, dict) or intel.get("schema") != INTEL_SCHEMA:
            intel = None
    if intel is None:
        concept = {}
        if concept_path:
            concept, _ = C.load_json(concept_path, "concept")
        if not isinstance(concept, dict) or not concept:
            concept = {"title": (manifest.get("book") or {}).get("title", "")}
        intel = refresh(root, concept, now)
    base = os.path.dirname(os.path.abspath(manifest_path))
    try:
        doc = score_batch(root, posts, manifest, base, intel, now)
    except ValueError as e:
        return 2, None, str(e)
    out_dir = os.path.dirname(os.path.abspath(posts_path))
    C.atomic_write_json(os.path.join(out_dir, "scores.json"), doc)
    title = (manifest.get("book") or {}).get("title") or "Posts"
    tmp = os.path.join(out_dir, "scores.md.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(scores_md(doc, title))
    os.replace(tmp, os.path.join(out_dir, "scores.md"))
    logged = log_scores(root, doc)
    print(f"scores: {len(doc['posts'])} posts {doc['counts']} -> {C.rel(os.path.join(out_dir, 'scores.md'))}"
          f" ({logged} predictions logged)")
    return 0, doc, ""


def books(root: str) -> list[str]:
    return sorted(d for d in glob.glob(os.path.join(root, "out", "*"))
                  if os.path.exists(os.path.join(d, "marketing", "posts", "posts.json")))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=C.REPO)
    ap.add_argument("--now", default=None, help="what-if time, YYYY-MM-DDTHH:MM:SS")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("refresh")
    r.add_argument("--concept", required=True)
    r.add_argument("--out", default=None)
    s = sub.add_parser("score")
    s.add_argument("--posts", required=True)
    s.add_argument("--manifest", required=True)
    s.add_argument("--intel", default=None)
    s.add_argument("--concept", default=None)
    sub.add_parser("learn")
    sub.add_parser("daily")
    a = ap.parse_args(argv)
    root = os.path.abspath(a.root)
    now = parse_iso(a.now) if a.now else now_utc()
    write_needs(root)
    inputs = ["data/performance/post_metrics.jsonl", "data/g6/post_ledger.jsonl",
              "data/trends/manual.jsonl"]

    if a.cmd == "refresh":
        rc, intel = cmd_refresh(root, a.concept, a.out, now)
        if rc:
            write_state(root, "FAILED", f"could not read concept {C.rel(a.concept)}", [], {},
                        "not yet checked", inputs)
            print("FAILED: bad concept")
            return rc
        p = a.out or intel_path(root, intel["niche"])
        write_state(root, "OK", refresh_reason(intel), [{"label": f"Intel: {intel['niche']['aesthetic']}",
                    "path": C.rel(p), "kind": "json"}], intel_metrics(intel), intel["honesty"], inputs)
        return 0
    if a.cmd == "score":
        rc, doc, err = cmd_score(root, a.posts, a.manifest, a.intel, a.concept, now)
        if rc:
            write_state(root, "FAILED", f"scoring failed: {err}", [], {}, "not yet checked", inputs)
            print("FAILED:", err)
            return rc
        out = os.path.join(os.path.dirname(os.path.abspath(a.posts)), "scores.md")
        write_state(root, "OK", score_reason(doc), [{"label": "Post scores", "path": C.rel(out),
                    "kind": "md"}], score_metrics(doc), doc.get("honesty") or "simulated", inputs)
        return 0 if not doc["counts"].get("BLOCKED") else 3
    if a.cmd == "daily":   # AK-100: the Trend Scout pulls once a week inside this daily task
        try:
            import g6_trend_scout as TS
            ts = TS.run(root, now)
            print(f"trend scout: {ts['last_result']}: {ts['reason']}")
        except Exception as e:  # noqa: BLE001 - the scout must never stop scoring
            print(f"trend scout crashed: {type(e).__name__}: {str(e)[:120]}")
    if a.cmd in ("learn", "daily"):
        w = learn(root, now)
        print("learn:", json.dumps(w["checks"]) if w["checks"] else "no measured posts yet: cold start")
        if a.cmd == "learn":
            return 0
        outputs, docs, fails = [], [], []
        for d in books(root):
            concept = os.path.join(d, "concept.json")
            if not os.path.exists(concept):
                continue
            rc, intel = cmd_refresh(root, concept, None, now)
            if rc:
                fails.append(os.path.basename(d))
                continue
            ip = intel_path(root, intel["niche"])
            rc, doc, err = cmd_score(root, os.path.join(d, "marketing", "posts", "posts.json"),
                                     os.path.join(d, "marketing", "manifest.json"), ip, concept, now)
            if rc:
                fails.append(f"{os.path.basename(d)}: {err}")
                continue
            docs.append(doc)
            outputs.append({"label": f"Post scores: {os.path.basename(d)}",
                            "path": C.rel(os.path.join(d, "marketing", "posts", "scores.md")), "kind": "md"})
        merged = {"posts": [p for d in docs for p in d["posts"]], "counts": {}}
        for p in merged["posts"]:
            merged["counts"][p["verdict"]] = merged["counts"].get(p["verdict"], 0) + 1
        reason = (score_reason(merged) if docs else "no drafted posts to score yet") + (
            f"; failed: {fails}" if fails else "")
        write_state(root, "FAILED" if fails and not docs else "OK", reason, outputs,
                    score_metrics(merged), docs[0]["honesty"] if docs else "not yet checked", inputs)
        return 0 if not fails else 2
    return 1


def refresh_reason(intel: dict) -> str:
    s = intel["sources"]
    live = [k for k, v in s.items() if v["status"] in ("live", "stale")]
    return (f"{intel['niche']['aesthetic']}: live sources {live or 'none'}; "
            f"{len(intel['trend_terms'])} trend terms; YouTube {s['youtube']['status']}; "
            f"own numbers {s['own']['status']}")


def intel_metrics(intel: dict) -> dict:
    return {"trend_terms": len(intel["trend_terms"]), "moments_in_window": len(intel["moments"]),
            "youtube_videos": intel.get("youtube", {}).get("videos", 0),
            "platforms_measured": sum(1 for p in intel["own"].values() if not p.get("cold"))}


def score_reason(doc: dict) -> str:
    c = doc["counts"]
    cold = any("cold start" in p["weights_source"] for p in doc["posts"])
    return (f"{len(doc['posts'])} drafts scored: {c.get('strong', 0)} strong, {c.get('ok', 0)} ok, "
            f"{c.get('weak', 0)} weak, {c.get('BLOCKED', 0)} blocked"
            + ("; cold start (research-prior weights)" if cold else "; weights learned from our posts"))


def score_metrics(doc: dict) -> dict:
    ps = doc["posts"]
    return {"posts_scored": len(ps), "strong": doc["counts"].get("strong", 0),
            "ok": doc["counts"].get("ok", 0), "weak": doc["counts"].get("weak", 0),
            "blocked": doc["counts"].get("BLOCKED", 0),
            "mean_score": round(sum(p["score"] for p in ps) / len(ps), 1) if ps else None}


if __name__ == "__main__":
    sys.exit(main())
