#!/usr/bin/env python3
"""G6 Trend Scout (AK-100): what short colouring videos are working outside the business, weekly.

Runs inside the "KDP Creative Intel daily" task (g6_creative_intel.py daily calls run()); it pulls
only when this week's file is due, so the daily call is cheap.

pull     Official YouTube Data API v3 only (API key, read-only). For each plain search phrase people
         type (BASE_PHRASES plus each live book's own theme words) two searches of short videos:
           top     most viewed, published in the last GIANT_DAYS
           rising  most viewed, published in the last RISER_DAYS, ranked by views per day
         then videos.list (views, length, title, description) and channels.list (the channel's usual
         views per video, for an outlier score like vidIQ's). Cost per run is counted and stored.
         Stored per video in data/intel/trend_scout_raw.json: title, channel, views, views per day,
         length, title words, hashtags, a format guess and the calls to action seen. Rows are
         deleted after 30 days (YouTube API Services Developer Policies). A quota or network error
         leaves last week's files exactly as they were and says so in the state.

digest   data/intel/trend_scout.json (g6.trend_scout/v1), rebuilt every run from the raw rows and the
         drop box: lead phrases ranked, formats rising, hook patterns (our own words, never a copied
         title), length bands, calls to action, seasonal moments rising (matched to the G1 calendar).
         Every item carries its source video ids and the pull date. Phrases and hashtags are built
         ONLY from an allow-list of plain words (colouring words, G1 theme and moment words, the live
         books' own words), so a brand, character or creator name can never come out; every item is
         also checked against the medical-claim guard and the owner's rules (no real person on camera, no
         realistic AI human, nobody else's brand). An item that fails is kept with usable=false and why.

drop box TikTok, Instagram and Pinterest may not be read automatically (their terms). Anyone may add a
         line to data/trends/manual.jsonl: {"date", "platform", "link", "note"} (or the older {"date",
         "theme"}). Links are never fetched; notes give phrases through the same allow-list. Optional,
         never a dependency, never a card.

The Creative Director calls trend_for_slot() for each planned post. With no fresh digest it returns
None and the Director plans exactly as before.

Usage:
  python tools/agents/g6_trend_scout.py run [--force]       # what the daily task does
  python tools/agents/g6_trend_scout.py show                 # print this week's digest summary
  python tools/agents/g6_trend_scout.py drop --platform tiktok --link URL --note "cozy coloring asmr"
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import math
import os
import re
import statistics
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import g6_copy_common as C  # noqa: E402

AGENT_ID = "g6_trend_scout"
TICKET = "AK-100"
SCHEMA = "g6.trend_scout/v1"
RAW_SCHEMA = "g6.trend_scout_raw/v1"
YT = "https://www.googleapis.com/youtube/v3/"
BASE_PHRASES = ["coloring videos", "color with me", "coloring asmr", "satisfying coloring",
                "cozy coloring", "coloring book"]
MAX_THEME_PHRASES = 3
GIANT_DAYS = 180                 # "most viewed" among videos from the last six months
RISER_DAYS = 14                  # new risers: published in the last two weeks
PER_SEARCH = 50                  # results per search.list call (cost is 100 units either way)
SHORT_MAX_S = 180
KEEP_DAYS = 30                   # Developer Policies III.E.4: API data kept at most 30 days
PULL_EVERY = dt.timedelta(days=6, hours=12)
RETRY_AFTER = dt.timedelta(hours=20)
FRESH_DAYS = 14                  # the Director only follows a digest at most this old
UNITS = {"search": 100, "videos": 1, "channels": 1}
DAILY_QUOTA = 10000
MANUAL_DAYS = 30


def raw_path(root: str) -> str:
    return os.path.join(root, "data", "intel", "trend_scout_raw.json")


def digest_path(root: str) -> str:
    return os.path.join(root, "data", "intel", "trend_scout.json")


def manual_path(root: str) -> str:
    return os.path.join(root, "data", "trends", "manual.jsonl")


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s) -> dt.datetime | None:
    if not isinstance(s, str) or not s:
        return None
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        try:
            t = dt.datetime.combine(dt.date.fromisoformat(s[:10]), dt.time())
        except ValueError:
            return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def redact(s: str) -> str:
    return re.sub(r"key=[^&\s\"']+", "key=[REDACTED]", str(s))


# ---------------------------------------------------------------- words ----
# Plain words a phrase may be made of. Anything else (a brand, a character, a creator, another
# language) simply cannot appear in a phrase or hashtag we publish.
CORE = set("""
coloring colouring color colour colors colours colored coloured asmr satisfying cozy cosy relaxing
relax calm quiet slow book books page pages marker markers pencil pencils crayon crayons pens art
aesthetic bold easy simple cute adult adults fill filling time lapse timelapse evening vibes video videos
""".split())
GLUE = set("with me and for the a of in my your this to on".split())
COLOUR_WORDS = {"coloring", "colouring", "color", "colour", "colors", "colours", "colored", "coloured",
                "asmr", "markers", "marker", "pencils", "crayons"}
BRANDS = set("""
ohuhu posca copic crayola prismacolor arteza sharpie stabilo faber castell bobbie goods coco wyo
disney bluey stitch pokemon pikachu barbie sanrio kitty kuromi mickey minnie elsa frozen marvel
spiderman swift squishmallow labubu stanley tiktok youtube amazon temu shein etsy procreate ipad
apple samsung kindle lego minecraft roblox grinch snoopy peanuts garfield
""".split())
# Never ours to copy: a real person on camera, or a realistic person.
PERSON = re.compile(r"\b(grandma|grandpa|granny|babe|my (mom|mum|dad|wife|husband|boyfriend|girlfriend|"
                    r"sister|brother|son|daughter)|reaction|prank|skit|face ?reveal|vlog|day in my life)\b", re.I)
KIDS = re.compile(r"\b(kids?|toddlers?|nursery|preschool|baby|children|learn colou?rs)\b", re.I)
ON_TOPIC = re.compile(r"colou?r(ing|ed|s)?\b|\bmarkers?\b|\bcrayons?\b|\bcolou?r ?with ?me\b", re.I)

FORMATS = [   # (key, pattern, usable for us, why) - first match wins
    ("person_on_camera", PERSON, False, "needs a real person on camera"),
    ("review_haul", re.compile(r"\b(review|haul|unboxing?|shopping|testing|worth it|vs\.?)\b", re.I), False,
     "about someone else's product or brand"),
    ("digital", re.compile(r"\b(ipad|procreate|digital|app|tablet)\b", re.I), True,
     "our colour-bloom videos are a clearly animated digital fill"),
    ("challenge", re.compile(r"\b(challenge|only \d+ colou?rs?|\d+ colou?rs? only|just \d+ (markers?|colou?rs?))\b", re.I),
     True, "a rule we can set on our own pages"),
    ("product_gift", re.compile(r"\b(gifts?|present|stocking|link in (my )?(bio|profile)|comment \w+ for|for sale|my shop)\b",
                                re.I), True, "our own book as the gift or product"),
    ("asmr_color_along", re.compile(r"\b(asmr|colou?r(ing)? with me|satisfying|relax(ing)?|colou?ring (videos?|asmr)|markers?)\b",
                                    re.I), True, "close-up marker-style fills on our own pages"),
]

HOOKS = [     # (key, pattern on winning titles, hook type, OUR words) - the title itself is never kept
    ("only_n_colours", re.compile(r"\bonly \d+ colou?rs?\b|\b\d+ colou?rs? only\b|\bjust \d+ (markers?|colou?rs?)\b", re.I),
     "challenge", "Only three colours on this page. Did it work?"),
    ("which_is_best", re.compile(r"\bwhich\b.*\?|\bmost satisfying\b", re.I), "question",
     "Which colour would you start with on this page?"),
    ("reframe", re.compile(r"\byou don'?t hate\b|\bnot\b.+\bit'?s\b|\bstop\b.+\bif\b", re.I), "statement",
     "It isn't colouring that's hard. It's tiny fiddly pages. This one is bold."),
    ("pov", re.compile(r"(^|\W)pov\b", re.I), "pov", "POV: one page, one evening, phone in the drawer"),
    ("screen_free", re.compile(r"screen[- ]?free|no phone|phone down|digital detox|unplug", re.I), "statement",
     "A screen-free half hour, one page at a time"),
    ("colour_with_me", re.compile(r"colou?r(ing)? with me", re.I), "invitation", "Colour this page with me"),
    ("satisfying_fill", re.compile(r"satisfying|asmr", re.I), "statement",
     "The most satisfying part is the first big fill"),
    ("question", re.compile(r"\?\s*(#.*)?$"), "question", "Would you colour this one?"),
]

CTAS = [      # (key, pattern on title + description, our words or None when we can't honour it)
    ("link_in_profile", re.compile(r"link in (my )?(bio|profile)|linked in (my )?(bio|profile)", re.I), "Link in profile"),
    ("comment_keyword", re.compile(r"\bcomment\s+[\"'“]?[a-z]+[\"'”]?\s+(for|and|to|if)\b", re.I), None),
    ("follow", re.compile(r"\bfollow (for|me)\b", re.I), "Follow for a new page every week"),
    ("save", re.compile(r"\bsave (this|it) (for|to)\b", re.I), "Save this for a quiet evening"),
    ("shop", re.compile(r"\b(on|in) my (shop|store)\b|\bshop now\b", re.I), "The book is linked in our profile"),
]
CTA_WHY = {"comment_keyword": "needs someone to reply to every comment with the link; not used until that is automated"}

BANDS = [("under 20 s", 0, 20), ("20-40 s", 20, 40), ("40-60 s", 40, 60), ("60 s and over", 60, 10 ** 6)]

# How the Director's angles, video templates and hook types are backed by a trend (AK-100).
ANGLE_BACKERS = {
    "gift_idea": [("moment", "Christmas"), ("format", "product_gift")],
    "cosy_season": [("moment", None), ("phrase", "cozy coloring"), ("hook", "satisfying_fill")],
    "screen_free_evening": [("hook", "screen_free"), ("phrase", "coloring asmr")],
    "satisfying_reveal": [("phrase", "satisfying coloring"), ("hook", "satisfying_fill")],
    "colour_with_me": [("phrase", "color with me"), ("hook", "colour_with_me")],
    "bold_easy": [("hook", "reframe")],
    "palette_choice": [("hook", "only_n_colours"), ("hook", "which_is_best")],
    "colour_curiosity": [("hook", "which_is_best")],
    "cottagecore_aesthetic": [("phrase", "@theme")],
    "page_story": [("phrase", "@theme")],
}
TEMPLATE_BACKERS = {
    "paper_closeup": [("format", "asmr_color_along")], "hands_colouring": [("format", "asmr_color_along")],
    "timelapse": [("format", "asmr_color_along")],
    "colour_bloom": [("format", "asmr_color_along"), ("format", "digital")],
}
HOOKTYPE_BACKERS = {"pov": [("hook", "pov")], "question": [("hook", "which_is_best"), ("hook", "question")]}
SEARCH_PLATFORMS = {"pinterest", "youtube_shorts"}


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9' ]+", " ", str(s or "").lower())).strip()


def words_of(s: str) -> list[str]:
    return re.findall(r"[a-z][a-z']*", str(s or "").lower())


def hashtags_of(s: str) -> list[str]:
    return list(dict.fromkeys(t.lower() for t in re.findall(r"#([A-Za-z][A-Za-z0-9_]{1,40})", str(s or ""))))


def safe_text(s: str) -> list[str]:
    """Reasons a phrase may not be used in our copy ([] = safe)."""
    why = []
    if set(words_of(s)) & BRANDS:
        why.append("names a brand, character or platform")
    try:
        if C.medical_claims(s):
            why.append("medical claim")
    except Exception:  # noqa: BLE001 - guard unavailable: refuse rather than risk it
        why.append("medical-claim guard unavailable")
    return why


def vocabulary(theme_words: list[str]) -> set:
    v = set(CORE) | GLUE
    try:
        import g1_trend_watcher as G1
        for name, _fn, themes in G1.MOMENTS:
            v |= set(words_of(" ".join(themes)))
        v |= set(w for t in G1.THEME_VOCAB for w in words_of(t))
    except Exception:  # noqa: BLE001 - a broken sibling only narrows the vocabulary
        pass
    v |= {w for w in theme_words if len(w) > 2}
    return v - BRANDS


# ---------------------------------------------------------------- books ----
def live_books(root: str) -> list[dict]:
    """Books with drafted posts: their slug and their own theme words (from the concept)."""
    out = []
    for d in sorted(glob.glob(os.path.join(root, "out", "*"))):
        cp = os.path.join(d, "concept.json")
        if not os.path.exists(os.path.join(d, "marketing", "posts", "posts.json")) or not os.path.exists(cp):
            continue
        concept, err = C.load_json(cp, "concept")
        if err or not isinstance(concept, dict):
            continue
        nk = str(concept.get("niche_keyword") or concept.get("theme") or "").lower()
        aest = re.sub(r"\b(colou?ring|book|books|pages?|for|adults?|seniors?|women|men|teens?|kids|easy|bold|and|"
                      r"large|print|the|a|of)\b", " ", nk)
        aest = re.sub(r"\s+", " ", aest).strip()
        theme = [w for w in words_of(aest + " " + str(concept.get("theme") or "")) if len(w) > 2]
        out.append({"slug": os.path.basename(d), "aesthetic": aest, "words": list(dict.fromkeys(theme))})
    return out


def phrases_for(books: list[dict]) -> list[str]:
    extra = [f"{b['aesthetic']} coloring" for b in books if b["aesthetic"] and not safe_text(b["aesthetic"])]
    return list(dict.fromkeys(BASE_PHRASES + extra[:MAX_THEME_PHRASES]))


# ---------------------------------------------------------------- fetch ----
class PullError(Exception):
    pass


def _get_json(url: str, timeout: int = 45) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "kdp-trend-scout/1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _call(get, kind: str, params: dict, spent: dict) -> dict:
    spent["units"] += UNITS[kind]
    spent["calls"][kind] = spent["calls"].get(kind, 0) + 1
    url = YT + kind + "?" + urllib.parse.urlencode(params)
    try:
        try:
            d = get(url)
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, OSError, TimeoutError):   # one retry for a slow network, never for quota
            spent["units"] += UNITS[kind]                         # count it: a timed-out call may still be billed
            d = get(url)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:400]
        except Exception:  # noqa: BLE001
            pass
        quota = "quota" in body.lower() or "ratelimit" in body.lower()
        raise PullError(("YouTube quota used up" if quota else f"YouTube API HTTP {e.code}")
                        + f" on {kind}") from None
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        raise PullError(f"network error on {kind}: {redact(e)[:120]}") from None
    except ValueError:
        raise PullError(f"YouTube sent something that is not JSON on {kind}") from None
    if not isinstance(d, dict):
        raise PullError(f"YouTube sent an unexpected answer on {kind}")
    if "error" in d:
        msg = json.dumps(d["error"])[:300].lower()
        raise PullError(("YouTube quota used up" if "quota" in msg else "YouTube API error") + f" on {kind}")
    return d


def iso8601_seconds(s) -> int | None:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", s or "") if isinstance(s, str) else None
    if not m or s in ("P", "PT"):
        return None
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + se


def _int(v) -> int | None:
    try:
        n = int(v)
        return n if n >= 0 else None
    except (TypeError, ValueError):
        return None


def describe(title: str, desc: str) -> dict:
    """Format guess, hashtags, title words and calls to action, from the title and description."""
    blob = f"{title}\n{desc}"
    tags = hashtags_of(blob)
    head = f"{title} " + " ".join(tags)          # the title plus its hashtags: what the video says it is
    fmt, usable, why = "other", True, "no clear format"
    for key, pat, ok, w in FORMATS:
        if pat.search(blob if key in ("product_gift", "person_on_camera") else head):
            fmt, usable, why = key, ok, w
            break
    ctas = [k for k, p, _ in CTAS if p.search(blob)]
    hooks = [k for k, p, _t, _w in HOOKS if p.search(title)]
    return {"format": fmt, "format_usable": usable, "format_why": why, "hashtags": tags[:15],
            "title_words": [w for w in words_of(title) if len(w) > 1][:25], "ctas": ctas, "hooks": hooks}


def pull(key: str, phrases: list[str], now: dt.datetime, get=_get_json) -> tuple[list[dict], dict]:
    """All rows for this week. Raises PullError on any API, quota or network failure."""
    spent = {"units": 0, "calls": {}}
    found: dict = {}
    for q in phrases:
        for pool, days in (("top", GIANT_DAYS), ("rising", RISER_DAYS)):
            p = {"part": "snippet", "q": q, "type": "video", "videoDuration": "short", "order": "viewCount",
                 "publishedAfter": iso(now - dt.timedelta(days=days)), "maxResults": PER_SEARCH,
                 "relevanceLanguage": "en", "safeSearch": "strict", "key": key}
            d = _call(get, "search", p, spent)
            for it in d.get("items") or []:
                vid = (it.get("id") or {}).get("videoId") if isinstance(it, dict) else None
                if not isinstance(vid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{6,20}", vid):
                    continue
                f = found.setdefault(vid, {"phrases": [], "pools": []})
                if q not in f["phrases"]:
                    f["phrases"].append(q)
                if pool not in f["pools"]:
                    f["pools"].append(pool)
    rows, channels = [], {}
    ids = list(found)
    for i in range(0, len(ids), 50):
        d = _call(get, "videos", {"part": "snippet,statistics,contentDetails", "id": ",".join(ids[i:i + 50]),
                                  "key": key}, spent)
        for it in d.get("items") or []:
            if not isinstance(it, dict) or it.get("id") not in found:
                continue
            sn, st = it.get("snippet") or {}, it.get("statistics") or {}
            secs = iso8601_seconds((it.get("contentDetails") or {}).get("duration"))
            views = _int(st.get("viewCount"))
            pub = parse_iso(sn.get("publishedAt"))
            title = str(sn.get("title") or "")[:200]
            if secs is None or secs > SHORT_MAX_S or views is None or pub is None or not title.strip():
                continue                       # missing fields: not counted, never guessed
            age = max(1.0, (now - pub).total_seconds() / 86400)
            desc = str(sn.get("description") or "")[:2000]
            row = {"id": it["id"], "title": title, "channel": str(sn.get("channelTitle") or "")[:80],
                   "channel_id": sn.get("channelId") if isinstance(sn.get("channelId"), str) else None,
                   "published": iso(pub), "views": views, "views_per_day": round(views / age, 1),
                   "seconds": secs, **found[it["id"]], **describe(title, desc),
                   "on_topic": bool(ON_TOPIC.search(f"{title} {desc[:300]}")) and not KIDS.search(title),
                   "fetched_at": iso(now)}
            rows.append(row)
            if row["channel_id"]:
                channels.setdefault(row["channel_id"], None)
    cids = list(channels)
    for i in range(0, len(cids), 50):
        d = _call(get, "channels", {"part": "statistics", "id": ",".join(cids[i:i + 50]), "key": key}, spent)
        for it in d.get("items") or []:
            st = (it or {}).get("statistics") or {}
            v, n = _int(st.get("viewCount")), _int(st.get("videoCount"))
            if v and n:
                channels[it.get("id")] = v / n
    for r in rows:
        avg = channels.get(r["channel_id"])
        r["outlier"] = round(r["views"] / avg, 1) if avg else None
    return rows, spent


# --------------------------------------------------------------- digest ----
def load_raw(root: str, now: dt.datetime) -> tuple[dict | None, str | None]:
    d, err = C.load_json(raw_path(root), "raw trend file")
    if err:
        return None, (None if "not found" in err else "the saved trend file was unreadable")
    if not isinstance(d, dict) or d.get("schema") != RAW_SCHEMA or not isinstance(d.get("rows"), list):
        return None, "the saved trend file was not in the expected shape"
    cutoff = now - dt.timedelta(days=KEEP_DAYS)
    rows = [r for r in d["rows"] if isinstance(r, dict) and (parse_iso(r.get("fetched_at")) or cutoff) > cutoff
            and isinstance(r.get("id"), str) and isinstance(r.get("views_per_day"), (int, float))]
    d["rows"] = rows
    return d, None


def read_drop_box(root: str, now: dt.datetime, vocab: set) -> dict:
    path = manual_path(root)
    out = {"rows": 0, "used": 0, "ignored": 0, "items": [], "note": "optional: nobody has to fill this"}
    if not os.path.exists(path):
        return out
    cutoff = now - dt.timedelta(days=MANUAL_DAYS)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()[-2000:]
    except OSError:
        out["note"] = "drop box unreadable; ignored"
        return out
    for line in lines:
        if not line.strip():
            continue
        out["rows"] += 1
        try:
            r = json.loads(line)
        except ValueError:
            out["ignored"] += 1
            continue
        if not isinstance(r, dict):
            out["ignored"] += 1
            continue
        when = parse_iso(r.get("date") or r.get("at"))
        if not when or when < cutoff or when > now + dt.timedelta(days=1):
            out["ignored"] += 1
            continue
        text = " ".join(str(r.get(k) or "")[:500] for k in ("note", "theme") if isinstance(r.get(k), str))
        link = r.get("link") if isinstance(r.get("link"), str) else ""
        host = urllib.parse.urlparse(link).hostname or "" if link.startswith(("http://", "https://")) else ""
        host_ok = bool(re.search(r"(^|\.)(tiktok\.com|instagram\.com|pinterest\.[a-z.]+|pin\.it|youtube\.com|youtu\.be)$",
                                 host))
        phrases = ngrams(text, vocab)
        if not phrases and not host_ok:
            out["ignored"] += 1
            continue
        plat = str(r.get("platform") or "").lower()
        out["used"] += 1
        out["items"].append({"date": when.date().isoformat(),
                             "platform": plat if plat in ("tiktok", "instagram", "pinterest", "youtube") else "other",
                             "link_host": host if host_ok else None, "phrases": phrases[:6]})
    return out


def ngrams(text: str, vocab: set) -> list[str]:
    """2-3 word phrases made only of allowed words, with a colouring or theme word in them."""
    toks = words_of(text)
    out = []
    for n in (2, 3):
        for i in range(len(toks) - n + 1):
            g = toks[i:i + n]
            if any(w not in vocab for w in g) or g[0] in GLUE or (g[-1] in GLUE and g[-1] != "me"):
                continue
            if not any(w not in GLUE for w in g):
                continue
            if not (set(g) & COLOUR_WORDS):
                continue
            p = " ".join(g)
            if not safe_text(p) and p not in out:
                out.append(p)
    return out


def _ids(rows: list[dict], n: int = 5) -> list[str]:
    return [r["id"] for r in sorted(rows, key=lambda r: -r["views_per_day"])[:n]]


def build_digest(raw: dict | None, drop: dict, books: list[dict], now: dt.datetime, note: str = "") -> dict:
    rows = (raw or {}).get("rows") or []
    pulled_at = (raw or {}).get("pulled_at")
    date = (pulled_at or iso(now))[:10]
    theme_words = sorted({w for b in books for w in b["words"]})
    vocab = vocabulary(theme_words)
    good = [r for r in rows if r.get("on_topic")]
    # the two searches overlap, so "rising" is decided by upload date: new videos vs the older ones
    cut = parse_iso(pulled_at) or now
    young = lambda r: (cut - (parse_iso(r.get("published")) or cut)).days <= RISER_DAYS  # noqa: E731
    rising = [r for r in good if young(r)]
    top = [r for r in good if not young(r)]

    # phrases: in how many winning titles/hashtags, weighted by views per day
    cands: dict = {}
    for p in BASE_PHRASES + [f"{b['aesthetic']} coloring" for b in books if b["aesthetic"]]:
        cands.setdefault(p, "search phrase")
    for r in good:
        for g in ngrams(re.sub(r"#\w+", " ", r["title"]), vocab):
            cands.setdefault(g, "winning titles")
    for it in drop.get("items", []):
        for g in it["phrases"]:
            cands.setdefault(g, "drop box")
    phrases = []
    for p, origin in cands.items():
        why = safe_text(p)
        if any(w not in vocab for w in words_of(p)):
            why.append("contains a word outside the plain-word list")
        tag = p.replace(" ", "")
        m = [r for r in good if p in (r.get("phrases") or []) or re.search(rf"\b{re.escape(p)}\b", norm(r["title"]))
             or tag in (r.get("hashtags") or [])]
        chans = {r.get("channel_id") or r.get("channel") for r in m}
        drops = [it for it in drop.get("items", []) if p in it["phrases"]]
        if (len(m) < 3 or len(chans) < 2) and not drops:
            continue
        score = round(sum(math.log10(1 + r["views_per_day"]) for r in m) + 2 * len(drops), 2)
        theme = bool(set(words_of(p)) & set(theme_words))
        phrases.append({"phrase": p, "score": score, "videos": len(m), "channels": len(chans),
                        "median_views_per_day": round(statistics.median([r["views_per_day"] for r in m])) if m else None,
                        "theme": theme, "origin": origin, "drop_box": len(drops),
                        "usable": not why, "why_not": why, "video_ids": _ids(m), "date": date,
                        "source": "youtube" if m else "drop box"})
    phrases.sort(key=lambda x: (-x["usable"], -x["score"], x["phrase"]))
    for i, p in enumerate(phrases):
        p["rank"] = i + 1

    # formats: share among risers vs among the most viewed
    formats = []
    for key, _p, ok, why in FORMATS + [("other", None, True, "no clear format")]:
        t = [r for r in top if r.get("format") == key]
        s = [r for r in rising if r.get("format") == key]
        if not t and not s:
            continue
        ts = len(t) / len(top) if top else 0
        rs = len(s) / len(rising) if rising else 0
        formats.append({"format": key, "share_top": round(ts, 3), "share_rising": round(rs, 3),
                        "rising": rs > ts and len(s) >= 3, "videos": len(set(r["id"] for r in t + s)),
                        "usable": ok and key != "other", "why": why, "video_ids": _ids(s or t), "date": date})
    formats.sort(key=lambda f: (-f["rising"], -f["share_rising"]))

    # hook patterns: counted on winning titles, published only in our own words
    hooks = []
    winners = sorted(good, key=lambda r: -r["views_per_day"])[:max(30, len(good) // 3)]
    for key, _p, htype, ours in HOOKS:
        m = [r for r in winners if key in (r.get("hooks") or []) and r.get("format_usable", True)]
        if len(m) < 2:
            continue
        why = safe_text(ours)
        hooks.append({"pattern": key, "hook_type": htype, "our_words": ours, "videos": len(m),
                      "usable": not why, "why_not": why, "video_ids": _ids(m), "date": date})
    hooks.sort(key=lambda h: -h["videos"])

    # length bands
    bands = {}
    for name, lo, hi in BANDS:
        m = [r for r in winners if lo <= r["seconds"] < hi]
        bands[name] = {"videos": len(m), "median_views_per_day": round(statistics.median(
            [r["views_per_day"] for r in m])) if m else None, "video_ids": _ids(m, 3)}
    best = max((b for b in bands.items() if b[1]["videos"] >= 3),
               key=lambda kv: kv[1]["median_views_per_day"] or 0, default=(None, None))[0]

    ctas = []
    for key, _p, ours in CTAS:
        m = [r for r in winners if key in (r.get("ctas") or [])]
        if m:
            ctas.append({"cta": key, "videos": len(m), "our_words": ours, "usable": ours is not None,
                         "why_not": CTA_WHY.get(key, ""), "video_ids": _ids(m), "date": date})
    ctas.sort(key=lambda c: -c["videos"])

    moments = []
    try:
        import g1_trend_watcher as G1
        today = now.date()
        for name, peak_fn, themes in G1.MOMENTS:
            ws = {norm(t) for t in themes} | ({"xmas", "holiday", "festive"} if name == "Christmas" else set())
            ws -= {"fall", "cozy", "flowers", "ocean", "beach"}   # too general to say a moment is rising
            pats = [re.compile(r"\b" + re.escape(w) + r"\b") for w in ws if w]

            def hit(r, pats=pats):   # whole words or phrases, in the title or a hashtag
                text = norm(r.get("title")) + " " + " ".join(r.get("hashtags") or [])
                return any(p.search(text) for p in pats) or any(w.replace(" ", "") in (r.get("hashtags") or [])
                                                                  for w in ws)
            s, t = [r for r in rising if hit(r)], [r for r in top if hit(r)]
            sr = len(s) / len(rising) if rising else 0
            st = len(t) / len(top) if top else 0
            if len(s) < 2 or sr <= st:          # rising = a bigger share of new videos than of older ones
                continue
            peak = next(p for p in (peak_fn(today.year), peak_fn(today.year + 1)) if p >= today)
            moments.append({"moment": name, "peak": peak.isoformat(), "days_to_peak": (peak - today).days,
                            "rising_videos": len(s), "share_rising": round(sr, 3),
                            "share_top": round(st, 3), "usable": True,
                            "video_ids": _ids(s), "date": date})
    except Exception as e:  # noqa: BLE001 - calendar broken: no moments, never a crash
        note = (note + "; " if note else "") + f"calendar unavailable ({type(e).__name__})"
    moments.sort(key=lambda m: m["days_to_peak"])

    expires = (parse_iso(pulled_at) + dt.timedelta(days=KEEP_DAYS)) if pulled_at else None
    status = "live" if good else ("drop box only" if drop.get("used") else "no data")
    return {
        "schema": SCHEMA, "generated_at": iso(now), "pulled_at": pulled_at,
        "expires_at": iso(expires) if expires else None, "status": status, "note": note,
        "quota_units_last_pull": (raw or {}).get("quota_units"),
        "phrases_searched": (raw or {}).get("phrases") or [],
        "counts": {"videos": len(rows), "on_topic": len(good), "top": len(top), "rising": len(rising),
                   "off_topic_or_kids": len(rows) - len(good)},
        "phrases": phrases[:25], "formats": formats, "hooks": hooks,
        "length_bands": {"bands": bands, "best": best}, "ctas": ctas, "moments": moments,
        "drop_box": {k: v for k, v in drop.items()},
        "rules": "Phrases come only from plain allowed words, so no title, brand, character or creator "
                 "name is ever published. Formats needing a real person on camera or about someone else's "
                 "product are marked unusable. Hooks are our own words; titles are never kept here.",
    }


# ------------------------------------------------------------- director ----
def load_digest(root: str, now: dt.datetime | None = None) -> dict | None:
    """This week's digest for the Director, or None (absent, corrupt, stale or empty)."""
    now = now or now_utc()
    d, err = C.load_json(digest_path(root), "trend digest")
    if err or not isinstance(d, dict) or d.get("schema") != SCHEMA:
        return None
    gen = parse_iso(d.get("generated_at"))
    exp = parse_iso(d.get("expires_at"))
    if not gen or now - gen > dt.timedelta(days=FRESH_DAYS) or (exp and exp < now):
        return None
    if not any(isinstance(d.get(k), list) and d[k] for k in ("phrases", "formats", "hooks", "moments")):
        return None
    return d


def _backed(scout: dict, kind: str, key, theme_words: set | None = None) -> dict | None:
    if kind == "phrase":
        for p in scout.get("phrases") or []:
            if not isinstance(p, dict) or not p.get("usable") or p.get("rank", 99) > 8:
                continue
            if (key == "@theme" and p.get("theme")) or p.get("phrase") == key:
                return {"key": p["phrase"], "video_ids": p.get("video_ids") or [], "source": p.get("source", "youtube")}
    elif kind == "format":
        for f in scout.get("formats") or []:
            if isinstance(f, dict) and f.get("format") == key and f.get("usable") and (
                    f.get("rising") or f.get("share_top", 0) >= 0.25):
                return {"key": key, "video_ids": f.get("video_ids") or [], "source": "youtube"}
    elif kind == "hook":
        for h in scout.get("hooks") or []:
            if isinstance(h, dict) and h.get("pattern") == key and h.get("usable"):
                return {"key": key, "video_ids": h.get("video_ids") or [], "source": "youtube"}
    elif kind == "moment":
        for m in scout.get("moments") or []:
            if isinstance(m, dict) and m.get("usable") and (key is None or m.get("moment") == key) \
                    and m.get("days_to_peak", 999) <= 60:
                return {"key": m["moment"], "video_ids": m.get("video_ids") or [], "source": "youtube"}
    return None


def trend_for_slot(scout: dict | None, angle: str, hook_type: str | None, template: str | None,
                   platform: str | None = None) -> dict | None:
    """The trend that backs this planned post's angle, format or hook, or None.

    Only usable items count (the owner's rules were checked when the digest was built). Order: what backs
    the angle, then the video format, then the hook type, then a plain search phrase on a search platform.
    """
    if not scout:
        return None
    tries = (ANGLE_BACKERS.get(angle, []) + TEMPLATE_BACKERS.get(template or "", [])
             + HOOKTYPE_BACKERS.get(hook_type or "", []))
    for kind, key in tries:
        b = _backed(scout, kind, key)
        if b:
            break
    else:
        b, kind = None, None
        if platform in SEARCH_PLATFORMS:
            p = lead_phrase(scout)
            if p:
                b, kind = {"key": p["phrase"], "video_ids": p.get("video_ids") or [], "source": p.get("source")}, "phrase"
    if not b:
        return None
    src = b["source"] or "youtube"
    return {"label": f"{src.replace(' ', '')}:{kind}:{b['key']}", "kind": kind, "key": b["key"],
            "source": src, "video_ids": b["video_ids"][:5],
            "date": (scout.get("pulled_at") or scout.get("generated_at") or "")[:10],
            "file": "data/intel/trend_scout.json"}


CONTROL_EVERY = 4    # every 4th post per platform follows no trend: the baseline for "did trends help?"


def trend_hashtags(tr: dict | None) -> list[str]:
    """A phrase trend adds its plain hashtag ('coloring asmr' -> 'coloringasmr'); nothing else does."""
    if not tr or tr.get("kind") != "phrase":
        return []
    tag = re.sub(r"[^a-z0-9]", "", str(tr.get("key") or "").lower())
    return [tag] if 6 <= len(tag) <= 30 and not safe_text(tr.get("key") or "") else []


def ranked_phrases(scout: dict | None, top: int = 6) -> list[str]:
    """This week's usable plain colouring phrases, best first (the writer leads titles with one)."""
    return [p["phrase"] for p in (scout or {}).get("phrases") or [] if isinstance(p, dict) and p.get("usable")
            and isinstance(p.get("phrase"), str) and set(words_of(p["phrase"])) & COLOUR_WORDS][:top]


def lead_phrase(scout: dict | None, k: int = 0, top: int = 3) -> dict | None:
    """The k-th (rotating) of the top plain search phrases to lead a title with."""
    ps = [p for p in (scout or {}).get("phrases") or [] if isinstance(p, dict) and p.get("usable")
          and set(words_of(p.get("phrase", ""))) & COLOUR_WORDS][:top]
    return ps[k % len(ps)] if ps else None


# ------------------------------------------------------------------ run ----
def env_value(root: str, name: str) -> str | None:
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


def _prev_state(root: str) -> dict:
    d, _ = C.load_json(os.path.join(root, "data", "state", f"{AGENT_ID}.json"), "state")
    return d if isinstance(d, dict) else {}


def run(root: str, now: dt.datetime | None = None, get=_get_json, force: bool = False) -> dict:
    """Pull when due, rebuild the digest, write state and (empty) needs. Never raises."""
    now = now or now_utc()
    prev = _prev_state(root)
    books = live_books(root)
    raw, raw_err = load_raw(root, now)
    last_ok = parse_iso((raw or {}).get("pulled_at"))
    last_try = parse_iso((prev.get("pull") or {}).get("tried_at"))
    last_failed = (prev.get("pull") or {}).get("result") == "FAILED"
    due = force or not last_ok or now - last_ok >= PULL_EVERY
    if due and not force and last_failed and last_try and now - last_try < RETRY_AFTER:
        due = False
    key = env_value(root, "YOUTUBE_API_KEY")
    pull_info = dict(prev.get("pull") or {})
    result, reason, note = "OK", "", ""
    if raw_err:
        note = raw_err
    phrases = phrases_for(books)
    if due and not key:
        result, reason = "SKIPPED", "no YOUTUBE_API_KEY in .env, so no YouTube pull; drop box and last data only"
    elif due:
        pull_info = {"tried_at": iso(now), "phrases": phrases}
        try:
            rows, spent = pull(key, phrases, now, get)
            if not rows:
                raise PullError("YouTube returned no usable videos")
            raw = {"schema": RAW_SCHEMA, "note": "YouTube API data; deleted after 30 days (Developer Policies)",
                   "pulled_at": iso(now), "phrases": phrases, "quota_units": spent["units"],
                   "calls": spent["calls"], "rows": rows}
            C.atomic_write_json(raw_path(root), raw)
            pull_info.update(result="OK", units=spent["units"], videos=len(rows))
            reason = (f"pulled {len(rows)} short videos for {len(phrases)} phrases, "
                      f"{spent['units']} of {DAILY_QUOTA} daily quota units")
        except PullError as e:
            msg = redact(e)[:200]
            pull_info.update(result="FAILED", error=msg, units=None)
            result = "FAILED"
            kept = (raw or {}).get("pulled_at")
            reason = f"pull failed ({msg}); " + (f"kept last week's file from {kept[:10]}" if kept
                                                  else "no earlier file to keep")
    else:
        nxt = (last_ok + PULL_EVERY) if last_ok else now
        reason = f"this week's pull is from {last_ok.date() if last_ok else '?'}; next pull from {nxt.date()}"
        if last_failed and last_try and not last_ok:
            reason = "last pull failed; retrying after " + (last_try + RETRY_AFTER).strftime("%d %b %H:%M")

    vocab = vocabulary(sorted({w for b in books for w in b["words"]}))
    drop = read_drop_box(root, now, vocab)
    digest = None
    if result != "FAILED" or (raw is None and os.path.exists(digest_path(root)) and raw_err):
        digest = build_digest(raw, drop, books, now, note)
        C.atomic_write_json(digest_path(root), digest)
    elif raw is None and not os.path.exists(digest_path(root)):
        digest = build_digest(None, drop, books, now, note)
        C.atomic_write_json(digest_path(root), digest)
    if raw is not None and raw_err is None:
        # purge rows past 30 days on disk too (policy), without touching a failed week's file otherwise
        on_disk, _ = C.load_json(raw_path(root), "raw")
        if isinstance(on_disk, dict) and len(on_disk.get("rows") or []) != len(raw["rows"]):
            C.atomic_write_json(raw_path(root), raw)
    shown = digest or load_digest(root, now) or {}
    metrics = {"videos": (shown.get("counts") or {}).get("videos", 0),
               "on_topic": (shown.get("counts") or {}).get("on_topic", 0),
               "phrases_ranked": len(shown.get("phrases") or []),
               "formats_rising": sum(1 for f in shown.get("formats") or [] if f.get("rising")),
               "hook_patterns": len(shown.get("hooks") or []),
               "moments_rising": len(shown.get("moments") or []),
               "drop_box_used": (shown.get("drop_box") or {}).get("used", 0),
               "quota_units_last_pull": (raw or {}).get("quota_units")}
    if note:
        reason += f"; {note}"
    state = {"agent_id": AGENT_ID, "name": "Trend Scout", "group": "G6", "kind": "code",
             "status": "LIVE" if result in ("OK",) or (raw and raw_err is None) else "PARTLY BUILT",
             "reason": reason, "ticket": TICKET, "last_run": iso(now), "last_result": result,
             "trigger": "KDP Creative Intel daily (08:45) runs it every day; it pulls once a week",
             "inputs": ["YouTube Data API v3 (official, key only)", "data/trends/manual.jsonl", "out/*/concept.json"],
             "outputs": [{"label": "What is working out there (this week)", "path": "data/intel/trend_scout.json",
                          "kind": "json"}],
             "metrics": metrics, "pull": pull_info,
             "quality": {"checked_by": "g6_performance_reader", "score": None,
                         "note": "posts that followed a trend are compared with those that did not once measured"},
             "honesty": "live" if raw and raw.get("rows") else "not yet checked"}
    C.write_state(os.path.join(root, "data", "state"), AGENT_ID, state)
    C.write_needs(os.path.join(root, "data", "needs"), AGENT_ID, [])
    return state


def drop(root: str, platform: str, link: str, note: str, now: dt.datetime | None = None) -> dict:
    now = now or now_utc()
    row = {"date": iso(now), "platform": platform.lower()[:20], "link": link[:500], "note": note[:500]}
    os.makedirs(os.path.dirname(manual_path(root)), exist_ok=True)
    with open(manual_path(root), "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    return row


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=C.REPO)
    ap.add_argument("--now", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--force", action="store_true")
    sub.add_parser("show")
    d = sub.add_parser("drop")
    d.add_argument("--platform", default="other")
    d.add_argument("--link", default="")
    d.add_argument("--note", default="")
    a = ap.parse_args(argv)
    root = os.path.abspath(a.root)
    now = parse_iso(a.now) if a.now else now_utc()
    if a.cmd == "run":
        st = run(root, now, force=a.force)
        print(f"{st['last_result']}: {st['reason']}")
        return 0 if st["last_result"] != "FAILED" else 2
    if a.cmd == "drop":
        print("added:", json.dumps(drop(root, a.platform, a.link, a.note, now)))
        return 0
    dg = load_digest(root, now)
    if not dg:
        print("no fresh trend digest")
        return 1
    print(f"pulled {dg.get('pulled_at')}  status {dg['status']}  videos {dg['counts']}")
    print("phrases:", [(p["phrase"], p["score"]) for p in dg["phrases"][:10] if p["usable"]])
    print("formats rising:", [f["format"] for f in dg["formats"] if f["rising"]])
    print("hooks:", [(h["pattern"], h["videos"]) for h in dg["hooks"]])
    print("length:", dg["length_bands"]["best"], " ctas:", [(c["cta"], c["videos"]) for c in dg["ctas"]])
    print("moments:", [(m["moment"], m["rising_videos"]) for m in dg["moments"]])
    return 0


if __name__ == "__main__":
    sys.exit(main())
