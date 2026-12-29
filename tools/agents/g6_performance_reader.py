#!/usr/bin/env python3
"""G6 Performance Reader (AK-38): reads each platform's analytics back in and scores angles.

Official analytics APIs only:
  Buffer      Post.metrics for Pinterest, TikTok and Instagram posts (personal API key,
              refreshed by Buffer about once a day; the free plan keeps 30 days of history,
              so we store every reading locally)
  YouTube     Data API videos.list (statistics + status, 1 quota unit per 50 videos) and,
              if granted, the YouTube Analytics API (engagedViews, shares)
Pinterest's own API is not called: posts go out through Buffer, which already returns
Pinterest's numbers, and our own Pinterest app would need the review AK-15 avoided.
Pins sent by the RSS route are therefore NOT measured per pin (stated in state/needs).

Writes
  data/performance/post_metrics.jsonl   g6.post_metrics/v1, one cumulative row per change
                                        (read by AK-36's Creative Director)
  data/performance/post_status.json     posted / not posted / failed, per post (dashboard)
  data/performance/angle_scores.json    per platform: angle, hook and trend scores
  data/state/g6_performance_reader.json, data/needs/g6_performance_reader.json

Attribution is by timing only. Nothing here says a post caused a sale.

  python tools/agents/g6_performance_reader.py run [--mock] [--now ISO]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import sys
import urllib.parse

AGENTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(AGENTS_DIR))
if AGENTS_DIR not in sys.path:
    sys.path.insert(0, AGENTS_DIR)
import g6_coordinator as C  # noqa: E402
import g6_publishers as P  # noqa: E402

AGENT_ID = "g6_performance_reader"
TICKET = "AK-38"
METRICS_SCHEMA = "g6.post_metrics/v1"     # shared with AK-36 (g6_copy_common.METRICS_SCHEMA)
YT_ANALYTICS = "https://youtubeanalytics.googleapis.com/v2/reports"
ATTRIBUTION_NOTE = ("Timing only. These are platform numbers for our own posts. A change in "
                    "book rank around the same time is a correlation, not proof a post sold a book.")
MIN_IMPRESSIONS = 300          # below this an angle shows "too early to tell"
PRIOR = (1.0, 49.0)            # Beta prior: ~2% engagement rate, worth 50 impressions

# Buffer's normalised PostMetricType values [V developers.buffer.com/guides/post-metrics].
# Impressions-family: the first one present is the denominator. Missing means "not reported",
# never zero.
IMPRESSION_KEYS = ("impressions", "views", "reach")
ENGAGEMENT_KEYS = ("reactions", "comments", "shares", "reposts", "saves", "clicks",
                   "pinClicks", "outboundClicks", "follows", "quotes", "likes")


# --------------------------------------------------------------- Buffer --
POSTS_METRICS = """query PostsMetrics($org: OrganizationId!, $ch: [ChannelId!], $after: String) {
  posts(first: 50, after: $after, input: { organizationId: $org,
        filter: { channelIds: $ch, status: [sent, error, scheduled] } }) {
    edges { node { id status dueAt channelId metrics { type value unit } metricsUpdatedAt } }
    pageInfo { hasNextPage endCursor }
  }
}"""


def buffer_readings(client, org_id: str, channel_ids: list, max_pages: int = 10) -> dict:
    """remote_id -> {"status", "metrics": {type: value}, "updated_at"}."""
    out, after = {}, None
    for _ in range(max_pages):
        d = client.gql(POSTS_METRICS, {"org": org_id, "ch": channel_ids, "after": after})
        conn = d.get("posts") or {}
        for e in conn.get("edges") or []:
            n = (e or {}).get("node") or {}
            if not n.get("id"):
                continue
            m = {}
            for x in n.get("metrics") or []:
                try:
                    if x.get("unit", "count") == "count":
                        m[str(x["type"])] = float(x["value"])
                except (KeyError, TypeError, ValueError):
                    continue
            out[n["id"]] = {"status": n.get("status"), "metrics": m, "updated_at": n.get("metricsUpdatedAt")}
        pi = conn.get("pageInfo") or {}
        if not pi.get("hasNextPage"):
            break
        after = pi.get("endCursor")
    return out


def normalise(metrics: dict) -> tuple[int, int, str, bool] | None:
    """-> (impressions, engagements, basis, capped) or None when no impressions are reported."""
    basis = next((k for k in IMPRESSION_KEYS if k in metrics), None)
    if basis is None:
        return None
    imp = int(round(max(0.0, metrics[basis])))
    eng = int(round(sum(max(0.0, metrics[k]) for k in ENGAGEMENT_KEYS if k in metrics)))
    capped = eng > imp
    return imp, min(eng, imp), basis, capped


# -------------------------------------------------------------- YouTube --
def youtube_readings(yt, video_ids: list, start: str, end: str) -> tuple[dict, list]:
    """video_id -> {"status", "metrics"}; plus warnings. videos.list costs 1 unit per call."""
    out, warns = {}, []
    for i in range(0, len(video_ids), 50):
        chunk = video_ids[i:i + 50]
        _, raw = yt._api("GET", f"{P.YT_API}/videos?part=statistics,status&id={','.join(chunk)}")
        for it in P._json(raw).get("items") or []:
            st = it.get("statistics") or {}
            m = {}
            for src, dst in (("viewCount", "views"), ("likeCount", "likes"), ("commentCount", "comments")):
                if src in st:
                    try:
                        m[dst] = float(st[src])
                    except (TypeError, ValueError):
                        pass
            out[it["id"]] = {"status": (it.get("status") or {}).get("privacyStatus"), "metrics": m,
                             "updated_at": None}
    if video_ids:
        q = urllib.parse.urlencode({"ids": "channel==MINE", "startDate": start, "endDate": end,
                                    "metrics": "engagedViews,shares", "dimensions": "video",
                                    "filters": "video==" + ",".join(video_ids[:200])})
        try:
            _, raw = yt._api("GET", f"{YT_ANALYTICS}?{q}")
            doc = P._json(raw)
            cols = [c.get("name") for c in doc.get("columnHeaders") or []]
            for row in doc.get("rows") or []:
                r = dict(zip(cols, row))
                if r.get("video") in out:
                    for k in ("engagedViews", "shares"):
                        if isinstance(r.get(k), (int, float)):
                            out[r["video"]]["metrics"][k] = float(r[k])
        except P.PublishError as e:
            warns.append(f"YouTube Analytics skipped ({e.kind}): {e}")
    return out, warns


def normalise_youtube(m: dict) -> tuple[int, int, str, bool] | None:
    if "views" not in m:
        return None
    imp = int(m["views"])
    eng = int(sum(m.get(k, 0) for k in ("likes", "comments", "shares")))
    return imp, min(eng, imp), "views", eng > imp


# ------------------------------------------------------------- storage --
def read_rows(path: str) -> tuple[dict, list]:
    """Latest row per post_id, and warnings for bad lines (skipped, never fatal)."""
    latest, warns = {}, []
    if not os.path.exists(path):
        return latest, warns
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                r = json.loads(line)
                if r.get("schema") != METRICS_SCHEMA:
                    raise ValueError("wrong schema")
                pid = r["post_id"]
                imp, eng = int(r["impressions"]), int(r["engagements"])
                if imp < 0 or eng < 0 or eng > imp:
                    raise ValueError("impossible counts")
                at = str(r["measured_at"])
            except (ValueError, KeyError, TypeError) as e:
                warns.append(f"metrics line {n} skipped: {e}")
                continue
            if pid not in latest or at >= latest[pid]["measured_at"]:
                latest[pid] = r
    return latest, warns


def append_rows(path: str, rows: list) -> None:
    if not rows:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


# -------------------------------------------------------------- scoring --
def beta_score(imp: int, eng: int) -> dict:
    a, b = PRIOR[0] + eng, PRIOR[1] + max(0, imp - eng)
    mean = a / (a + b)
    sd = math.sqrt(a * b / ((a + b) ** 2 * (a + b + 1)))
    return {"rate": round(eng / imp, 4) if imp else None, "score": round(mean, 4),
            "low": round(max(0.0, mean - 1.96 * sd), 4), "high": round(min(1.0, mean + 1.96 * sd), 4)}


def score_tags(latest: dict, ledger: dict) -> dict:
    """platform -> tag kind (angle/hook/trend/format/sound) -> value -> stats. Never across platforms."""
    agg: dict = {}
    for pid, r in latest.items():
        rec = ledger.get(pid) or {}
        plat = r["platform"]
        for kind, val in (("angle", r.get("angle")), ("hook", r.get("hook_id") or rec.get("hook_id")),
                          ("trend", r.get("trend") or rec.get("trend")),
                          ("format", r.get("asset_type") or rec.get("asset_type")),
                          ("sound", r.get("sound_recipe") or rec.get("sound_recipe")),   # AK-109
                          ("link", r.get("link_variant") or rec.get("link_variant"))):     # AK-131 link test
            if not val:
                continue
            s = agg.setdefault(plat, {}).setdefault(kind, {}).setdefault(val, {"posts": 0, "impressions": 0,
                                                                              "engagements": 0})
            s["posts"] += 1
            s["impressions"] += int(r["impressions"])
            s["engagements"] += int(r["engagements"])
    for plat, kinds in agg.items():
        for kind, vals in kinds.items():
            for val, s in vals.items():
                s.update(beta_score(s["impressions"], s["engagements"]))
                s["verdict"] = ("too early to tell" if s["impressions"] < MIN_IMPRESSIONS else "scored")
            ranked = sorted((v for v in vals.values() if v["verdict"] == "scored"),
                            key=lambda v: -v["score"])
            if len(ranked) >= 2 and ranked[0]["low"] > ranked[-1]["high"]:
                best = [k for k, v in vals.items() if v is ranked[0]][0]
                worst = [k for k, v in vals.items() if v is ranked[-1]][0]
                vals[best]["verdict"] = "clearly ahead"
                vals[worst]["verdict"] = "clearly behind"
    return agg


# ------------------------------------------------------------------ run --
def run(root: str, now: dt.datetime, publishers: "P.Publishers", buffer_client=None, youtube_client=None) -> dict:
    ledger_path = os.path.join(root, "data", "g6", "post_ledger.jsonl")
    perf = os.path.join(root, "data", "performance")
    metrics_path = os.path.join(perf, "post_metrics.jsonl")
    rep = {"now": P.now_iso(now), "rows": 0, "errors": [], "warnings": [], "awaiting": 0,
           "unmeasurable": 0, "platform_failed": [], "mode": "mock" if publishers.mock else "live"}
    ledger, bad = C.read_ledger(ledger_path)
    if bad:
        rep["warnings"].append(f"ledger has {len(bad)} unreadable line(s); those posts are not read")
    latest, warns = read_rows(metrics_path)
    rep["warnings"] += warns
    ready = publishers.readiness()
    posted = {pid: r for pid, r in ledger.items() if r.get("status") in ("scheduled", "sent", "released")}

    readings: dict = {}
    # Buffer
    buf_posts = {pid: r for pid, r in posted.items() if r.get("route") == "buffer" and r.get("remote_id")}
    if buf_posts:
        if not any(ready[p][0] for p in ("pinterest", "tiktok", "instagram")):
            rep["errors"].append("Buffer not connected: Buffer posts not read")
        else:
            try:
                b = buffer_client or publishers.buffer()
                chans = sorted({r.get("channel_id") for r in buf_posts.values() if r.get("channel_id")})
                got = buffer_readings(b, publishers.channels.get("organization_id"), chans)
                for pid, r in buf_posts.items():
                    if r["remote_id"] in got:
                        readings[pid] = ("buffer", got[r["remote_id"]])
            except P.PublishError as e:
                rep["errors"].append(f"Buffer metrics: {e.kind}: {e}")
    # YouTube
    yt_posts = {pid: r for pid, r in posted.items() if r.get("route") == "youtube" and r.get("remote_id")}
    if yt_posts:
        if not ready["youtube_shorts"][0]:
            rep["errors"].append("YouTube not connected: Shorts not read")
        else:
            try:
                yt = youtube_client or publishers.youtube()
                start = min(r["due_at"][:10] for r in yt_posts.values())
                got, w = youtube_readings(yt, sorted({r["remote_id"] for r in yt_posts.values()}),
                                          start, now.date().isoformat())
                rep["warnings"] += w
                for pid, r in yt_posts.items():
                    if r["remote_id"] in got:
                        readings[pid] = ("youtube", got[r["remote_id"]])
            except P.PublishError as e:
                rep["errors"].append(f"YouTube metrics: {e.kind}: {e}")

    # rows: one per post whose numbers changed
    new_rows, status = [], {}
    for pid, r in sorted(posted.items()):
        src, rd = readings.get(pid, (None, None))
        platform_status = rd.get("status") if rd else None
        entry = {"platform": r["platform"], "book_slug": r.get("book_slug"), "due_at": r.get("due_at"),
                 "route": r.get("route"), "angle": r.get("angle"), "ledger_status": r.get("status"),
                 "platform_status": platform_status, "remote_id": r.get("remote_id")}
        if r.get("route") == "rss":
            entry["measured"] = "not measured per pin (RSS route)"
            rep["unmeasurable"] += 1
        elif platform_status == "error":
            entry["measured"] = "platform reported an error: not posted"
            rep["platform_failed"].append(pid)
        elif rd is None:
            entry["measured"] = "no reading yet"
            rep["awaiting"] += 1
        else:
            n = normalise_youtube(rd["metrics"]) if src == "youtube" else normalise(rd["metrics"])
            if n is None:
                entry["measured"] = "posted; platform has not reported numbers yet"
                rep["awaiting"] += 1
            else:
                imp, eng, basis, capped = n
                entry.update(measured="yes", impressions=imp, engagements=eng)
                prev = latest.get(pid)
                if not prev or (prev["impressions"], prev["engagements"]) != (imp, eng):
                    row = {"schema": METRICS_SCHEMA, "post_id": pid, "platform": r["platform"],
                           "angle": r.get("angle") or "unknown", "hook_id": r.get("hook_id"),
                           "trend": r.get("trend"), "book_slug": r.get("book_slug"),
                           "asset_type": r.get("asset_type"), "sound_recipe": r.get("sound_recipe"),
                           "link_variant": r.get("link_variant"),       # AK-131: site / amazon / none
                           "posted_at": r.get("due_at"), "measured_at": P.now_iso(now),
                           "impressions": imp, "engagements": eng, "impressions_basis": basis,
                           "engagements_capped": capped, "source": src,
                           "source_updated_at": rd.get("updated_at"), "raw": rd["metrics"]}
                    new_rows.append(row)
                    latest[pid] = row
        status[pid] = entry
    append_rows(metrics_path, new_rows)
    rep["rows"] = len(new_rows)

    scores = score_tags(latest, ledger)
    by_day: dict = {}
    for row in latest.values():
        d = (row.get("posted_at") or "")[:10]
        k = (row.get("book_slug") or "?", d)
        s = by_day.setdefault(k, {"impressions": 0, "engagements": 0, "posts": 0})
        s["impressions"] += row["impressions"]
        s["engagements"] += row["engagements"]
        s["posts"] += 1
    P.atomic_write_json(os.path.join(perf, "post_status.json"),
                        {"generated_at": P.now_iso(now), "note": ATTRIBUTION_NOTE, "posts": status})
    P.atomic_write_json(os.path.join(perf, "angle_scores.json"),
                        {"generated_at": P.now_iso(now), "note": ATTRIBUTION_NOTE,
                         "method": f"Beta({PRIOR[0]:g},{PRIOR[1]:g}) prior on engagements/impressions, "
                                   f"per platform only, by angle / hook / trend / format (asset type) / sound (recipe: asmr_only or bed:<mood>); under {MIN_IMPRESSIONS} impressions = too early to tell; "
                                   "'clearly ahead' only when 95% intervals do not overlap",
                         "platforms": scores,
                         "timing_by_book_and_post_day": [{"book_slug": b, "posted_on": d, **v}
                                                         for (b, d), v in sorted(by_day.items())]})
    rep["scores"] = scores
    rep["posts_tracked"] = len(posted)
    rep["result"] = "OK" if not rep["errors"] else ("FAILED" if not new_rows and posted else "OK")
    return rep


def write_state(root: str, rep: dict | None, publishers: "P.Publishers") -> dict:
    mock = publishers.mock
    tracked = rep.get("posts_tracked", 0) if rep else 0
    n_scored = sum(1 for kinds in (rep or {}).get("scores", {}).values()
                   for v in kinds.get("angle", {}).values() if v["verdict"] != "too early to tell")
    if mock:
        status, reason = "WAITING", "Built and tested; this run used mocks (simulated)."
    elif rep and rep["errors"] and not rep["rows"]:
        status, reason = "WAITING", rep["errors"][0]
    elif not tracked:
        status, reason = "WAITING", "Nothing posted yet, so nothing to read."
    else:
        status, reason = "LIVE", f"Reading {tracked} posts; {n_scored} platform-angle pairs scored."
    state = {
        "agent_id": AGENT_ID, "name": "Performance Reader", "group": "G6", "kind": "code",
        "status": status, "reason": reason, "ticket": TICKET,
        "last_run": rep["now"] if rep else None, "last_result": rep.get("result") if rep else None,
        "inputs": ["data/g6/post_ledger.jsonl", "Buffer Post.metrics", "YouTube Data + Analytics APIs"],
        "outputs": [{"label": "Per-post numbers (g6.post_metrics/v1)", "path": "data/performance/post_metrics.jsonl",
                     "kind": "jsonl"},
                    {"label": "Posted / not posted", "path": "data/performance/post_status.json", "kind": "json"},
                    {"label": "Angle scores", "path": "data/performance/angle_scores.json", "kind": "json"}],
        "metrics": {"posts_tracked": tracked, "rows_written_last_run": rep["rows"] if rep else 0,
                    "awaiting_numbers": rep["awaiting"] if rep else 0,
                    "not_measurable_rss": rep["unmeasurable"] if rep else 0,
                    "failed_on_platform": len(rep["platform_failed"]) if rep else 0,
                    "angles_scored": n_scored},
        "attribution": ATTRIBUTION_NOTE,
        "warnings": (rep or {}).get("warnings", [])[:10],
        "errors": (rep or {}).get("errors", [])[:10],
        "quality": {"checked_by": "g0_verifier", "score": None, "note": "not yet checked"},
        "honesty": "simulated" if (mock or not tracked) else "delayed",
    }
    P.atomic_write_json(os.path.join(root, "data", "state", f"{AGENT_ID}.json"), state)
    # Every account step this needs is already on g6_publishers' list (same Buffer key, same
    # YouTube consent, which includes yt-analytics.readonly). Nothing new to ask.
    P.atomic_write_json(os.path.join(root, "data", "needs", f"{AGENT_ID}.json"), [])
    return state


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "status"])
    ap.add_argument("--root", default=REPO)
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--now")
    a = ap.parse_args(argv)
    now = (dt.datetime.fromisoformat(a.now.replace("Z", "+00:00")) if a.now
           else dt.datetime.now(dt.timezone.utc))
    pubs = P.Publishers(P.load_env(os.path.join(a.root, ".env")), mock=a.mock)
    if a.cmd == "status":
        s = write_state(a.root, None, pubs)
        print(f"{s['status']}: {s['reason']}")
        return 0
    rep = run(a.root, now, pubs)
    write_state(a.root, rep, pubs)
    print(f"posts {rep['posts_tracked']}  new rows {rep['rows']}  awaiting {rep['awaiting']}  "
          f"rss-unmeasured {rep['unmeasurable']}  errors {len(rep['errors'])}  result {rep['result']}")
    for e in rep["errors"] + rep["warnings"]:
        print("  ", e)
    return 0 if rep["result"] == "OK" else 3


if __name__ == "__main__":
    sys.exit(main())
