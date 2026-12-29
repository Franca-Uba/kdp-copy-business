#!/usr/bin/env python3
"""G7 Growth Lead (AK-88): owns one question every day: "what is stopping sales, and what changes next?"

Why it exists. The Destroyer review (AK-88) found that every agent watched its own step and nobody
watched the path a buyer takes: a book is live -> posts go out -> people see them -> some click
-> some buy -> some review. the owner was the one spotting "we over-use hand videos", "posts are stuck",
"can anyone even click through?". This agent checks that path end to end from the files the other
agents already write, names the ONE narrowest point, and keeps a dated history so the business can see
whether last week's change moved anything. Code only: no AI, no network, no Canopy, nothing posted.

    python tools/agents/g7_growth_lead.py [--root DIR] [--state F] [--needs F] [--today YYYY-MM-DD]

Run by tools/g7_daily.py (the "KDP G7 sales daily" task, 09:15). Reads only; writes only its own files:
data/state/g7_growth_lead.json, data/needs/g7_growth_lead.json, data/growth/review.json,
data/growth/history.jsonl. The benchmarks and their sources: docs/research/g7_growth_lead.md.
A file that is missing or damaged makes that check "unknown", never "ok".
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import glob
import json
import os
import statistics
import sys
import tempfile

AGENTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(AGENTS_DIR))
if AGENTS_DIR not in sys.path:
    sys.path.insert(0, AGENTS_DIR)

AGENT_ID = "g7_growth_lead"
NAME = "Growth Lead"
TICKET = "AK-88"
PLATFORMS = ("pinterest", "tiktok", "instagram", "youtube_shorts")
STAGES = ("books", "posting", "views", "clicks", "sales", "reviews")     # the buyer's path, in order

# Benchmarks (docs/research/g7_growth_lead.md). data/growth/playbook.json may override any key.
PLAYBOOK = {
    "posts_per_week": {"pinterest": [5, 14], "tiktok": [2, 5], "instagram": [2, 5], "youtube_shorts": [2, 5]},
    "max_format_share": 0.35,          # no single format above this share of the coming plan
    "min_formats": 4,
    "realistic_ai_formats": ["video_ai_hands", "video_ai"],      # looks real but is synthetic: the owner's rule says no
    "max_realistic_ai_share": 0.0,
    "held_posts_bad": 10,              # posts waiting on the owner's OK
    "ai_editor_ok_rate_bad": 0.6,
    "measured_posts_min": 10,          # fewer measured posts than this = too early to judge views
    "views_per_post_low": 200,
    "slots_per_week": 2,
    "sales_report_max_age_days": 8,
    "season_lead_days": 45,
}
SEASONS = [("New-year new hobby", "01-01"), ("Valentine's Day", "02-14"), ("Mother's Day", "05-09"),
           ("Summer holidays", "07-01"), ("Cosy autumn", "09-22"), ("Halloween", "10-31"),
           ("Christmas gifting", "12-25")]


# ------------------------------------------------------------------ small ------
def _read(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _rows(path: str) -> tuple[list[dict], int]:
    """JSONL -> (dict rows, bad line count). Missing file = ([], -1)."""
    if not os.path.isfile(path):
        return [], -1
    out, bad = [], 0
    with open(path, encoding="utf-8", errors="replace") as f:
        for ln in f:
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
            except ValueError:
                bad += 1
                continue
            if isinstance(r, dict):
                out.append(r)
            else:
                bad += 1
    return out, bad


def _when(s) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except (ValueError, TypeError):
        return None


def _write(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def _num(v, default=0.0) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and v >= 0 else default


def playbook(root: str) -> tuple[dict, list[str]]:
    pb, notes = json.loads(json.dumps(PLAYBOOK)), []
    path = os.path.join(root, "data", "growth", "playbook.json")
    if not os.path.exists(path):
        return pb, notes
    raw = _read(path)
    if not isinstance(raw, dict):
        return pb, ["data/growth/playbook.json is unreadable; built-in benchmarks used"]
    for k, v in raw.items():
        if k in pb and type(v) is type(pb[k]) and not isinstance(v, bool):
            pb[k] = v
        else:
            notes.append(f"playbook key {k!r} ignored")
    return pb, notes


def finding(stage: str, key: str, status: str, headline: str, evidence: str, action: str = "", owner: str = "system"):
    return {"stage": stage, "id": key, "status": status, "headline": headline, "evidence": evidence,
            "action": action, "owner": owner}


def platform_of(post_id: str) -> str | None:
    parts = str(post_id or "").split(":")
    return parts[1] if len(parts) >= 3 and parts[1] in PLATFORMS else None


def format_of(post: dict) -> str | None:
    parts = str(post.get("asset_variant_id") or "").split(":")
    return parts[1] if len(parts) >= 2 and parts[1] else (post.get("asset_type") or None)


# ----------------------------------------------------------------- checks ------
def check_books(root: str, now: dt.datetime, pb: dict) -> tuple[list[dict], dict]:
    live = [d for d in (_read(p) for p in glob.glob(os.path.join(root, "out", "*", "live.json")))
            if isinstance(d, dict) and d.get("asin")]
    rows, bad = _rows(os.path.join(root, "data", "slot_ledger.jsonl"))
    voided = {r.get("ref") for r in rows if r.get("kind") == "void"}
    used = [r for r in rows if r.get("kind") in ("publish", "submit") and r.get("id") not in voided
            and (_when(r.get("at")) or now) >= now - dt.timedelta(days=14)]
    possible = 2 * int(pb["slots_per_week"])
    nums = {"books_live": len(live), "slots_used_14d": len(used), "slots_possible_14d": possible}
    out = []
    if bad == -1:
        out.append(finding("books", "slots", "unknown", "Can't see the publishing record",
                           "data/slot_ledger.jsonl is missing"))
    elif len(used) < possible:
        out.append(finding("books", "slots", "bad" if len(used) <= possible // 4 else "warn",
                           f"{possible - len(used)} of the last {possible} publishing slots went unused",
                           f"KDP allows {pb['slots_per_week']} new books a week and unused slots are gone for good. "
                           f"{len(used)} used in 14 days; {len(live)} book(s) live.",
                           "Keep at least 2 finished books waiting so a slot is never empty"))
    else:
        out.append(finding("books", "slots", "ok", "Every publishing slot was used", f"{len(used)} of {possible}"))
    if not live:
        out.append(finding("books", "live", "bad", "No book is live yet", "no out/*/live.json with an ASIN"))
    return out, nums


def check_posting(root: str, now: dt.datetime, pb: dict) -> tuple[list[dict], dict]:
    out, nums = [], {}
    rows, bad = _rows(os.path.join(root, "data", "g6", "post_ledger.jsonl"))
    if bad == -1:
        out.append(finding("posting", "cadence", "unknown", "Can't see what was posted",
                           "data/g6/post_ledger.jsonl is missing"))
    else:
        sent = {}
        for r in rows:
            if r.get("event") == "sent" and platform_of(r.get("post_id")):
                t = _when(r.get("sent_at")) or _when(r.get("at"))
                if t and t >= now - dt.timedelta(days=7):
                    sent[r["post_id"]] = platform_of(r["post_id"])
        per = collections.Counter(sent.values())
        nums["posts_sent_7d"] = sum(per.values())
        low = [f"{p.replace('_', ' ')} {per[p]} (aim {pb['posts_per_week'][p][0]}-{pb['posts_per_week'][p][1]})"
               for p in PLATFORMS if per[p] < pb["posts_per_week"][p][0]]
        high = [p for p in PLATFORMS if per[p] > pb["posts_per_week"][p][1]]
        for p in PLATFORMS:
            nums[f"sent_7d_{p}"] = per[p]
        if low:
            out.append(finding("posting", "cadence", "bad" if len(low) >= 3 else "warn",
                               f"Posting too little on {len(low)} of {len(PLATFORMS)} platforms this week",
                               "Sent in the last 7 days: " + "; ".join(low),
                               "Unblock approvals (below) before making more posts"))
        elif high:
            out.append(finding("posting", "cadence", "warn", "Posting more than the evidence supports",
                               ", ".join(high) + ": extra posts add little; put the effort into better ones"))
        else:
            out.append(finding("posting", "cadence", "ok", "Posting pace is inside the target range",
                               ", ".join(f"{p} {per[p]}" for p in PLATFORMS)))

    # the coming plan: variety and the owner's "realistic must not look AI" rule
    today = now.date().isoformat()
    plan = []
    for p in glob.glob(os.path.join(root, "out", "*", "marketing", "posts", "posts.final.json")):
        d = _read(p)
        ps = d.get("posts") if isinstance(d, dict) else d
        plan += [x for x in (ps or []) if isinstance(x, dict) and str(x.get("date") or "9999") >= today]
    fm = collections.Counter(f for f in (format_of(x) for x in plan) if f)
    total = sum(fm.values())
    nums["planned_posts"], nums["formats_in_plan"] = total, len(fm)
    if not total:
        out.append(finding("posting", "mix", "unknown", "No upcoming posts to judge for variety",
                           "no dated posts in out/*/marketing/posts/posts.final.json"))
    else:
        top, n = fm.most_common(1)[0]
        nums["top_format_share_pct"] = round(100 * n / total)
        ai_n = sum(fm[f] for f in pb["realistic_ai_formats"])
        nums["realistic_ai_share_pct"] = round(100 * ai_n / total)
        if ai_n / total > pb["max_realistic_ai_share"]:
            out.append(finding("posting", "looks-ai", "bad",
                               f"{round(100 * ai_n / total)}% of planned posts are realistic-looking AI video",
                               f"{ai_n} of {total} upcoming posts are AI-made hand videos. Your rule: "
                               "realistic content must not look AI. Viewers hunt for glitches and stop trusting the brand.",
                               "Replace with real hand footage or clearly animated, polished clips"))
        if n / total > pb["max_format_share"] or len(fm) < pb["min_formats"]:
            out.append(finding("posting", "mix", "warn",
                               f"One format is {round(100 * n / total)}% of the plan ({top.replace('_', ' ')})",
                               "Plan: " + ", ".join(f"{k} {v}" for k, v in fm.most_common()),
                               f"Cap any one format at {round(100 * pb['max_format_share'])}% of a week"))
        elif not any(f["id"] == "looks-ai" for f in out):
            out.append(finding("posting", "mix", "ok", f"{len(fm)} formats, none dominant", f"top: {top}"))

    # approvals: is the owner the queue?
    rv = _read(os.path.join(root, "data", "state", "g6_content_reviewer.json"))
    held = _num(((rv or {}).get("metrics") or {}).get("escalated"), -1) if isinstance(rv, dict) else -1
    ai_rows, _ = _rows(os.path.join(root, "data", "ai_usage.jsonl"))
    recent = [r for r in ai_rows if r.get("agent_id") == "g6_content_reviewer"
              and (_when(r.get("at")) or now - dt.timedelta(days=99)) >= now - dt.timedelta(days=3)]
    ok_rate = (sum(1 for r in recent if r.get("status") == "ok") / len(recent)) if recent else None
    nums["posts_waiting_for_owner"] = int(held) if held >= 0 else None
    nums["ai_editor_ok_pct_3d"] = round(100 * ok_rate) if ok_rate is not None else None
    if held < 0:
        out.append(finding("posting", "approvals", "unknown", "Can't see how many posts wait for approval",
                           "data/state/g6_content_reviewer.json is missing or damaged"))
    elif held >= pb["held_posts_bad"]:
        why = (f" The AI editor finished only {round(100 * ok_rate)}% of its checks in 3 days "
               "(mostly low laptop memory), and a post it can't check waits for you."
               if ok_rate is not None and ok_rate < pb["ai_editor_ok_rate_bad"] else "")
        out.append(finding("posting", "approvals", "bad", f"{int(held)} posts are waiting for your OK",
                           "You are the queue: posts can't go out until you approve each one." + why,
                           "Approve the batch once on the dashboard; the AI editor needs free memory at 03:30",
                           owner="owner"))
    else:
        out.append(finding("posting", "approvals", "ok", "Approvals are not holding posts up", f"{int(held)} waiting"))
    return out, nums


LINK_TEST_MIN_IMPRESSIONS = 1000     # per arm, before the pin link test is read at all
LINK_TEST_MIN_CLICKS = 20            # in both arms together


def link_test(latest: dict) -> dict:
    """AK-131 pin link test: Pinterest pins by destination (g6_publishers.pin_link: "site" = our book
    page, "amazon" = straight to Amazon, "none" = no link, "dropped" = refused with a link, sent without;
    "unknown" = sent before the test). Pinterest's own counts: impressions and link clicks."""
    arms: dict = {}
    for r in latest.values():
        if not isinstance(r, dict) or r.get("platform") != "pinterest":
            continue
        raw = r.get("raw") if isinstance(r.get("raw"), dict) else {}
        arm = r.get("link_variant") if r.get("link_variant") in ("site", "amazon", "none", "dropped", "given", "site_after_refusal") else "unknown"
        a = arms.setdefault(arm, {"pins": 0, "impressions": 0, "clicks": 0})
        a["pins"] += 1
        a["impressions"] += int(max(0.0, _num(r.get("impressions"))))
        a["clicks"] += int(max(0.0, _num(raw.get("clicks"))))
    for a in arms.values():
        a["clicks_per_1000"] = round(1000 * a["clicks"] / a["impressions"], 1) if a["impressions"] else None
    # never call a winner on noise: on 22 Nov 20 pins had 2 impressions between them
    s, m = arms.get("site") or {}, arms.get("amazon") or {}
    low = min(s.get("impressions", 0), m.get("impressions", 0))
    if low < LINK_TEST_MIN_IMPRESSIONS:
        verdict = f"too early: each arm needs {LINK_TEST_MIN_IMPRESSIONS} pin impressions (fewest so far: {low})"
    elif (s.get("clicks", 0) + m.get("clicks", 0)) < LINK_TEST_MIN_CLICKS:
        verdict = f"too early: {s.get('clicks', 0) + m.get('clicks', 0)} clicks in all; need {LINK_TEST_MIN_CLICKS}"
    else:
        a, b = s["clicks_per_1000"] or 0.0, m["clicks_per_1000"] or 0.0
        verdict = ("no clear difference" if max(a, b) < 1.5 * max(min(a, b), 0.1)
                   else f"{'Amazon' if b > a else 'our book page'} gets more clicks ({max(a, b)} vs {min(a, b)} per 1000)")
    return {"arms": arms, "verdict": verdict}


def check_views_clicks(root: str, now: dt.datetime, pb: dict) -> tuple[list[dict], dict]:
    rows, bad = _rows(os.path.join(root, "data", "performance", "post_metrics.jsonl"))
    if bad == -1:
        return [finding("views", "views", "unknown", "No view numbers yet", "data/performance/post_metrics.jsonl is missing"),
                finding("clicks", "clicks", "unknown", "No click numbers yet", "no measurements")], {}
    latest = {}
    for r in rows:
        if r.get("post_id") and (_when(r.get("posted_at")) or now) <= now:       # ignore posts not out yet
            latest[r["post_id"]] = r
    measured = [r for r in latest.values() if _num(r.get("impressions")) > 0]
    views = [_num(r.get("impressions")) for r in measured]
    clicks = sum(_num((r.get("raw") or {}).get("clicks")) for r in latest.values() if isinstance(r.get("raw"), dict))
    nums = {"posts_with_numbers": len(measured), "views_total": int(sum(views)),
            "views_median": int(statistics.median(views)) if views else 0, "clicks_total": int(clicks),
            "link_test": link_test(latest)}
    out = []
    if len(measured) < pb["measured_posts_min"]:
        out.append(finding("views", "views", "warn", f"Too early to judge reach: {len(measured)} posts have numbers",
                           f"{int(sum(views))} views in total. Need {pb['measured_posts_min']} measured posts for a fair read."))
    elif nums["views_median"] < pb["views_per_post_low"]:
        out.append(finding("views", "views", "bad", f"A typical post gets {nums['views_median']} views",
                           f"Median of {len(measured)} measured posts; under {pb['views_per_post_low']} means the content "
                           "isn't being passed on", "Change the content, not the amount: test real-hand clips first"))
    else:
        out.append(finding("views", "views", "ok", f"A typical post gets {nums['views_median']} views", f"{len(measured)} posts"))
    if not measured:
        out.append(finding("clicks", "clicks", "unknown", "No clicks to count yet", "nothing measured"))
    elif clicks <= 0:
        out.append(finding("clicks", "clicks", "bad", "Nobody has clicked through to the book yet",
                           f"0 link clicks recorded on {len(latest)} posts. Only Pinterest pins carry a tappable link; "
                           "on TikTok, Reels and Shorts the only way to the book is the link on the profile.",
                           "Put the book link on all three profiles; point every pin at the book", owner="owner"))
    else:
        out.append(finding("clicks", "clicks", "ok", f"{int(clicks)} link clicks so far", f"on {len(latest)} posts"))
    return out, nums


def check_sales_reviews(root: str, now: dt.datetime, pb: dict, books_live: int) -> tuple[list[dict], dict]:
    files = glob.glob(os.path.join(root, "data", "kdp_reports", "imported", "*"))
    newest = max((os.path.getmtime(f) for f in files), default=None)
    age = (now.timestamp() - newest) / 86400 if newest else None
    nums = {"sales_report_age_days": round(age, 1) if age is not None else None}
    out = []
    if not books_live:
        out.append(finding("sales", "sales", "unknown", "Nothing on sale yet", "no live book"))
    elif age is None or age > pb["sales_report_max_age_days"]:
        out.append(finding("sales", "sales", "bad", "The business can't see its own sales",
                           "No KDP sales report has been imported" + ("" if age is None else f" for {int(age)} days") +
                           ". Without it nothing can learn which book or post worked.",
                           "Download the KDP report once a week and drop it on the desktop icon", owner="owner"))
    else:
        out.append(finding("sales", "sales", "ok", "Sales data is fresh", f"report imported {age:.0f} day(s) ago"))
    if books_live:
        out.append(finding("reviews", "reviews", "warn", "A new book with no reviews rarely converts",
                           "Reviews can't be read from here (no scraping). Shoppers compare against books with thousands.",
                           "Get the first 5 honest reviews: copies to colourists who film flip-throughs", owner="owner"))
    return out, nums


def seasons(now: dt.datetime, pb: dict) -> list[dict]:
    out, today = [], now.date()
    for name, md in SEASONS:
        m, d = map(int, md.split("-"))
        day = dt.date(today.year, m, d)
        if day < today:
            day = dt.date(today.year + 1, m, d)
        left = (day - today).days
        out.append({"season": name, "date": day.isoformat(), "days_left": left,
                    "post_now": left <= pb["season_lead_days"], "start_by": (day - dt.timedelta(days=pb["season_lead_days"])).isoformat()})
    return sorted(out, key=lambda s: s["days_left"])


# ----------------------------------------------------------------- needs -------
def my_needs(findings: list[dict], nums: dict) -> list[dict]:
    bad = {f["id"] for f in findings if f["status"] in ("bad", "warn")}
    items = []
    # AK-88, 16 Nov: the owner's rule is that only money may depend on her. The old "will you film real
    # clips?" card is gone: AK-102 builds an animated marker format that needs nothing from her.
    # 24 Nov: always listed until she marks it done. It used to show only while clicks were 0, so the first
    # Pinterest click (pins carry their own link) hid it, though video viewers still had no path to the book.
    if nums.get("books_live"):
        items.append({"id": f"{AGENT_ID}-profile-links",
                      "what": "Put the book's link on the Instagram and YouTube profiles (and TikTok when it allows it)",
                      "where": "Each app > Edit profile > Website/Link: https://www.kettleandcrayon.com/books (TikTok shows "
                               "a profile link only on a verified Business account with 1,000+ followers; skip it until then)",
                      "why": "Videos can't carry a tappable link. The profile link is the only path from a video to the "
                             "book; the few clicks so far came from Pinterest pins. Nothing here can do this for you: "
                             "none of the three offers a way to set a profile link from outside the app, and changing "
                             "your accounts stays with you (agents may not change account settings).",
                      "when": "today", "effort": "5 min", "blocks": [AGENT_ID], "ticket": TICKET, "kind": "account",
                      "check": {"manual": True}})
    if "reviews" in bad and nums.get("books_live"):
        items.append({"id": f"{AGENT_ID}-review-copies",
                      "what": "Decide: order about 5 author copies to send to colourists who post flip-through videos",
                      "where": "Dashboard > Needs you: answer yes or no (you would order them yourself in KDP > Order author copies)",
                      "why": "A book with no reviews rarely sells, and paying for reviews is not allowed. Free copies with no "
                             "strings attached are allowed, and a colourist's video is also real-hand content. "
                             "Cost is print price plus postage, roughly US$4-8 a copy.",
                      "when": "this week", "effort": "1 min to decide", "blocks": [AGENT_ID], "ticket": TICKET,
                      "kind": "money", "check": {"manual": True}})
    return items


REQUIRED_ASK = ("id", "what", "where", "why", "effort", "kind")


def standing_asks(root: str) -> tuple[list[dict], list[str]]:
    """Cards the review's owner files by hand in data/growth/asks.json: things only the owner can do that no
    daily check can detect (AK-88: "nothing for me lives only in chat"). Each must be a complete card with
    this agent's id prefix; anything else is refused with a note, never shown half-formed."""
    path = os.path.join(root, "data", "growth", "asks.json")
    if not os.path.exists(path):
        return [], []
    raw = _read(path)
    if not isinstance(raw, list):
        return [], ["data/growth/asks.json is unreadable; no standing cards shown"]
    out, notes, seen = [], [], set()
    for i, it in enumerate(raw):
        if not isinstance(it, dict):
            notes.append(f"asks.json item {i} is not a card; skipped")
            continue
        missing = [k for k in REQUIRED_ASK if not isinstance(it.get(k), str) or not it[k].strip()]
        iid = it.get("id") if isinstance(it.get("id"), str) else ""
        if missing or not iid.startswith(AGENT_ID + "-") or iid in seen:
            notes.append(f"asks.json item {i} refused ({'missing ' + ', '.join(missing) if missing else 'bad or repeated id'})")
            continue
        if it["kind"] not in ("account", "decision", "money", "approval", "info"):
            notes.append(f"asks.json item {i} refused (unknown kind)")
            continue
        seen.add(iid)
        card = {k: v for k, v in it.items() if isinstance(k, str)}
        card.setdefault("when", "this week")
        card.setdefault("blocks", [AGENT_ID])
        card.setdefault("ticket", TICKET)
        if not isinstance(card.get("check"), dict):
            card["check"] = {"manual": True}
        out.append(card)
    return out, notes


# ------------------------------------------------------------------- run -------
def review(root: str, now: dt.datetime) -> dict:
    pb, notes = playbook(root)
    findings, nums = [], {}
    for fn in (check_books, check_posting, check_views_clicks):
        f, n = fn(root, now, pb)
        findings += f
        nums.update(n)
    f, n = check_sales_reviews(root, now, pb, int(nums.get("books_live") or 0))
    findings += f
    nums.update(n)
    rank = {"bad": 0, "warn": 1, "unknown": 2, "ok": 3}
    order = sorted((x for x in findings if x["status"] in ("bad", "warn")),
                   key=lambda x: (rank[x["status"]], STAGES.index(x["stage"])))
    stage_status = {s: min((x["status"] for x in findings if x["stage"] == s), key=lambda v: rank[v], default="unknown")
                    for s in STAGES}
    return {"schema": "g7.growth_review/v1", "at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "bottleneck": order[0] if order else None,
            "next_actions": [{"action": x["action"], "owner": x["owner"], "because": x["headline"]} for x in order if x["action"]][:3],
            "stages": stage_status, "findings": findings, "numbers": nums, "seasons": seasons(now, pb),
            "playbook": pb, "notes": notes}


def run(root: str, now: dt.datetime | None = None, state_path: str | None = None, needs_path: str | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    state_path = state_path or os.path.join(root, "data", "state", f"{AGENT_ID}.json")
    needs_path = needs_path or os.path.join(root, "data", "needs", f"{AGENT_ID}.json")
    try:
        rev, err = review(root, now), None
    except Exception as e:                       # a failed run still writes last_run / FAILED (contract)
        rev, err = None, f"{type(e).__name__}: {e}"
    items, answers = [], None
    if rev:
        items = my_needs(rev["findings"], rev["numbers"])
        extra, ask_notes = standing_asks(root)
        have = {i["id"] for i in items}
        items += [c for c in extra if c["id"] not in have]
        rev["notes"] += ask_notes
        try:
            import owner_answers as fa
            items, acted = fa.settle(root, AGENT_ID, items)
            fa.record(root, acted)
            answers = fa.summary(root, AGENT_ID)
        except Exception as e:                   # her answers unreadable: keep asking rather than drop a card
            rev["notes"].append(f"could not read the owner's answers ({type(e).__name__}); cards kept")
        _write(os.path.join(root, "data", "growth", "review.json"), rev)
        with open(os.path.join(root, "data", "growth", "history.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": rev["at"], "bottleneck": (rev["bottleneck"] or {}).get("id"),
                                "stages": rev["stages"], **rev["numbers"]}) + "\n")
    b = (rev or {}).get("bottleneck")
    post_now = [s["season"] for s in (rev or {}).get("seasons", []) if s["post_now"]]
    state = {"agent_id": AGENT_ID, "name": NAME, "group": "G7", "kind": "code",
             "status": "LIVE" if rev else "PARTLY BUILT",
             "reason": (f"Growth check failed: {err}" if err else
                        (f"Biggest thing in the way of sales: {b['headline']}" if b else "Nothing is blocking the path to a sale")
                        + (f". In season now: {', '.join(post_now)}" if post_now else "")),
             "ticket": TICKET, "last_run": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "last_result": "FAILED" if err else "OK",
             "inputs": ["out/*/live.json", "data/slot_ledger.jsonl", "data/g6/post_ledger.jsonl",
                        "out/*/marketing/posts/posts.final.json", "data/performance/post_metrics.jsonl",
                        "data/state/g6_content_reviewer.json", "data/ai_usage.jsonl", "data/kdp_reports/imported/"],
             "outputs": [{"label": "Growth review: the buyer's path, the bottleneck, next 3 actions",
                          "path": "data/growth/review.json", "kind": "json"},
                         {"label": "Day-by-day history (did last week's change move anything?)",
                          "path": "data/growth/history.jsonl", "kind": "jsonl"},
                         {"label": "Benchmarks and sources", "path": "docs/research/g7_growth_lead.md", "kind": "md"}],
             "metrics": {k: v for k, v in ((rev or {}).get("numbers") or {}).items() if isinstance(v, (int, float))},
             "stages": (rev or {}).get("stages"), "bottleneck": b, "next_actions": (rev or {}).get("next_actions"),
             "quality": {"checked_by": "g0_verifier", "score": None, "note": "not yet checked"}, "honesty": "live"}
    if answers is not None:
        state["answers"] = answers
    _write(state_path, state)
    _write(needs_path, items)
    return state


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G7 Growth Lead (AK-88)")
    ap.add_argument("--root", default=REPO)
    ap.add_argument("--state")
    ap.add_argument("--needs")
    ap.add_argument("--db", help="accepted and ignored (tools/g7_daily.py passes it to every G7 agent)")
    ap.add_argument("--today", help="YYYY-MM-DD, for tests")
    a = ap.parse_args(argv)
    now = None
    if a.today:
        try:
            now = dt.datetime.fromisoformat(a.today).replace(tzinfo=dt.timezone.utc, hour=14)
        except ValueError:
            print(f"--today {a.today!r} is not a date")
            return 2
    root = a.root
    if a.state:                              # g7_daily passes --state under its own --root: follow it
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(a.state))))
    s = run(root, now, a.state, a.needs)
    print(f"{s['last_result']}: {s['reason']}")
    return 0 if s["last_result"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
