#!/usr/bin/env python3
"""G6 Coordinator (AK-37): a rules table, a queue, and one daily run. No framework.

It decides WHAT goes out WHERE and WHEN, and owns pacing and Pinterest's
anti-duplicate rule. Only g6_publishers talks to a platform.

  queue   = post copy from the Content Writer (g6.post_copy/v1, AK-36) joined to the
            book's marketing manifest (tools/marketing_assets.py), or the manifest's own
            suggested copy with --from-manifest (before AK-36 lands)
  rules   = RULES below (source: docs/research/g6_publishers.md §5)
  ledger  = data/g6/post_ledger.jsonl, append-only events; the current status of each post
            is the fold of its events. A send writes "sending" BEFORE the API call and
            "scheduled" after, so a crash never causes a double post: a "sending" with no
            result is reconciled against the platform before anything is resent.

Daily run:
  python tools/agents/g6_coordinator.py run --manifest out/<book>/manifest.json \
         [--copy out/<book>/post_copy.json | --from-manifest] [--mock] [--dry-run]

Safety switches: a file data/g6/PAUSE stops all sending. A spam / limit / auth error halts
that platform (recorded in data/g6/halts.json) until the owner clears it with
  python tools/agents/g6_coordinator.py clear-halt <platform>
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import sys
from zoneinfo import ZoneInfo

AGENTS_DIR = os.path.dirname(os.path.abspath(__file__))
TOOLS_DIR = os.path.dirname(AGENTS_DIR)
REPO = os.path.dirname(TOOLS_DIR)
for p in (AGENTS_DIR, TOOLS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)
import g6_publishers as P  # noqa: E402

AGENT_ID = "g6_coordinator"
TICKET = "AK-37"
TZ = ZoneInfo("America/Toronto")
COPY_SCHEMA = "g6.post_copy/v1"
LEDGER_SCHEMA = "g6.post_ledger/v1"

# ------------------------------------------------------------ RULES ------
# Weeks 1-4 of each platform (HANDOVER §7). After week 4 nothing is decided yet,
# so the same caps hold and state says so.
RULES = {
    "pinterest": {
        "slots": ["09:00", "12:00", "15:00", "18:00", "20:30"],   # >= 2.5 h apart, 08:00-21:00
        "target_per_day": 3, "max_per_day": 5,
        "burst_if_backlog_days": 7,     # go above target only with > 7 days of backlog
        "asset_types": ("pinterest_pin", "video_timelapse", "video_flipthrough", "video_kenburns", "video_hands", "video_closeup", "video_bloom", "video_marker", "video_calm"),   # AK-91: no video_ai_hands; AK-130: marker allowed
        "manifest_platform": "pinterest",
        "once_per_variant": True, "dhash_min_bits": 10, "same_design_gap_days": 3,
        "title_max": 100, "text_max": 490, "needs_title": True,   # AK-107: Buffer refuses Pinterest text > 500 chars (16 Nov failure); 10 spare
    },
    "tiktok": {
        "slots": ["19:00"], "target_per_day": 1, "max_per_day": 1,
        "asset_types": ("video_timelapse", "video_flipthrough", "video_kenburns", "video_hands", "video_closeup", "video_bloom", "video_marker", "video_calm"),   # AK-91: no video_ai_hands; AK-130: marker allowed
        "manifest_platform": "tiktok",
        "once_per_variant": True, "same_design_gap_days": 3,
        "text_max": 2200, "needs_title": False, "max_hashtags": 5,   # Buffer TikTok limit [V]
        "banned": [r"\bamazon\b", r"\bamzn\b"],   # no "available on Amazon" on TikTok (AK-15)
    },
    "instagram": {
        "slots": ["12:30"], "target_per_day": 1, "max_per_day": 1,
        "asset_types": ("video_timelapse", "video_flipthrough", "video_kenburns", "video_hands", "video_closeup", "video_bloom", "video_marker", "video_calm"),   # AK-91: no video_ai_hands; AK-130: marker allowed
        "manifest_platform": "instagram_reels",
        "once_per_variant": True, "same_design_gap_days": 3,
        # AK-107: Buffer's API allows 2,196 and counts every line break as 2 (developers.buffer.com, 17 Nov)
        "text_max": 2150, "newline_units": 2, "needs_title": False,
    },
    "youtube_shorts": {
        "slots": ["17:00"], "target_per_day": 1, "max_per_day": 1,
        "asset_types": ("video_timelapse", "video_flipthrough", "video_kenburns", "video_hands", "video_closeup", "video_bloom", "video_marker", "video_calm"),   # AK-91: no video_ai_hands; AK-130: marker allowed
        "manifest_platform": "youtube_shorts",
        "once_per_variant": True, "same_design_gap_days": 3,
        "title_max": 100, "text_max": 4900, "needs_title": True,
        # AK-107: YouTube Data API: description max 5000 BYTES (we add a "#Shorts" line, 9 bytes); title and
        # description may not contain < or > (developers.google.com/youtube/v3/docs/videos)
        "text_max_bytes": 4980, "no_angle_brackets": True,
        "max_duration_s": 180, "vertical": True,
    },
}
COMPETITORS = [r"\bcoco\s*wyo\b", r"\bbobbie\s*goods\b"]
BUFFER_QUEUE_CAP = 10          # Buffer Free: 10 scheduled posts per channel [V]
BUFFER_ORG_CAP = 10            # AK-72: Buffer's API reports limits.scheduledPosts = 10 on the
#                                organisation (get_account, read 2026-11-13). Its help pages say "per
#                                channel"; we hold to the stricter reading, so we can never over-queue.
BUFFER_DAILY_SELF_CAP = 100    # our own ceiling, well under Buffer Free's 600 / 24 h [V]
LEAD_MIN = 20                  # never schedule closer than this to now
HORIZON_DAYS = 7               # how far ahead the plan looks
SEND_AHEAD_H = {"buffer": 72, "youtube": 24,   # push to the platform this far ahead
                "tiktok_api": 1}   # AK-64: TikTok's API posts at once, so send in the hour before the slot
FINAL = ("scheduled", "released", "sent")       # counts as posted
# AK-196: a planned post whose go-live gate closed after it was planned (the reviewer sent it back, a fact
# check failed) gives its slot back at once ("unplanned") so another approved post takes the slot, instead
# of sitting in it until it expires (8-10 Dec: 11 posts expired that way). Both states may be planned again.
REPLANNABLE = ("expired", "unplanned")
LIVE_STATES = ("planned", "sending", "uncertain") + FINAL


# --------------------------------------------------------- guardrails ----
class GuardUnavailable(RuntimeError):
    pass


def _medical(text: str) -> list[str]:
    """AK-15's health-claim list, imported, never copied. Fails closed."""
    try:
        from marketing_assets import medical_claims
    except (ImportError, SystemExit) as e:
        raise GuardUnavailable(f"health-claim check unavailable: {e}") from None
    return list(medical_claims(text))


def text_len(s: str, newline_units: int = 1) -> int:
    """AK-107: length as Buffer counts it (UTF-16 code units: an emoji outside the BMP is 2; on Instagram
    a line break is 2). Never less than Python's len(), so the limit also holds if a route counts code points."""
    s = str(s)
    return len(s.encode("utf-16-le")) // 2 + (newline_units - 1) * s.count(chr(10))


def copy_problems(platform: str, title: str, text: str) -> list[str]:
    r = RULES[platform]
    out = []
    blob = f"{title}\n{text}"
    for bad in _medical(blob):
        out.append(f"health claim: {bad!r}")
    for pat in COMPETITORS + r.get("banned", []):
        for m in re.finditer(pat, blob, re.I):
            out.append(f"not allowed on {platform}: {m.group(0)!r}")
    if not text.strip():
        out.append("empty text")
    if r.get("needs_title") and not title.strip():
        out.append("missing title")
    if text_len(title) > r.get("title_max", 10**6):
        out.append(f"title over {r['title_max']} chars")
    if text_len(text, r.get("newline_units", 1)) > r["text_max"]:
        out.append(f"text over {r['text_max']} chars")
    if r.get("text_max_bytes") and len(text.encode("utf-8")) > r["text_max_bytes"]:
        out.append(f"text over {r['text_max_bytes']} bytes")
    if r.get("no_angle_brackets") and re.search(r"[<>]", blob):
        out.append(f"{platform} does not allow < or > in the title or text")
    return out


# ------------------------------------------------------------- queue -----
def _load(path: str, what: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), None
    except FileNotFoundError:
        return None, f"{what} not found: {path}"
    except (OSError, ValueError) as e:
        return None, f"{what} unreadable: {e}"


def load_manifest(path: str) -> tuple[dict | None, list[str]]:
    m, err = _load(path, "manifest")
    if err:
        return None, [err]
    errs = []
    if not isinstance(m, dict) or not isinstance(m.get("assets"), list):
        return None, ["manifest has no assets list"]
    slug = ((m.get("book") or {}).get("slug") or "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
        errs.append(f"manifest book.slug invalid: {slug!r}")
    for i, a in enumerate(m["assets"]):
        for k in ("path", "type", "variant_id", "dedupe_group", "visual_dhash", "platforms"):
            if not isinstance(a, dict) or k not in a:
                errs.append(f"asset {i} missing {k}")
                break
        else:
            if not re.fullmatch(r"[0-9a-f]{16}", str(a["visual_dhash"])):
                errs.append(f"asset {i} visual_dhash not 16 hex chars")
    return (m if not errs else None), errs


def items_from_copy(copy_doc, manifest: dict) -> tuple[list[dict], list[dict]]:
    posts = copy_doc.get("posts") if isinstance(copy_doc, dict) else copy_doc
    if not isinstance(posts, list):
        return [], [{"post_id": None, "why": "post copy file is not a list or {posts: [...]}"}]
    raw = []
    for p in posts:
        if not isinstance(p, dict):
            raw.append((None, "item is not an object"))
            continue
        if p.get("schema") != COPY_SCHEMA:
            raw.append((p, f"schema {p.get('schema')!r}, want {COPY_SCHEMA}"))
            continue
        if p.get("status") == "blocked":
            raw.append((p, "blocked by the Content Writer (status 'blocked')"))
            continue
        if p.get("status") == "withdrawn":     # AK-91: re-planned away (e.g. realistic AI video); kept on record only
            continue
        raw.append((p, None))
    return _join(raw, manifest, angle_default=None)


def items_from_manifest(manifest: dict) -> tuple[list[dict], list[dict]]:
    """Before AK-36's writer exists: one post per (asset, platform) with the manifest's copy."""
    raw = []
    slug = manifest["book"]["slug"]
    for a in manifest["assets"]:
        for plat, r in RULES.items():
            if a["type"] in r["asset_types"] and r["manifest_platform"] in a["platforms"]:
                raw.append(({"slot_id": f"{slug}:{plat}:{a['variant_id']}", "platform": plat,
                             "asset_variant_id": a["variant_id"],
                             "title": a.get("suggested_title", ""),
                             "text": a.get("suggested_description", ""),
                             "angle": "manifest_default", "hook_id": None,
                             "commercial_disclosure": "your_brand" if plat == "tiktok" else None}, None))
    return _join(raw, manifest, angle_default="manifest_default")


def _join(raw, manifest, angle_default) -> tuple[list[dict], list[dict]]:
    by_variant = {a["variant_id"]: a for a in manifest["assets"]}
    slug = manifest["book"]["slug"]
    items, rejects, seen = [], [], set()
    for p, err in raw:
        pid = (p or {}).get("slot_id") or (p or {}).get("post_id")
        if err:
            rejects.append({"post_id": pid, "why": err})
            continue
        try:
            plat = p["platform"]
            if plat not in RULES:
                raise ValueError(f"unknown platform {plat!r}")
            if not pid or not isinstance(pid, str):
                raise ValueError("missing slot_id")
            if pid in seen:
                raise ValueError("duplicate slot_id in queue")
            a = by_variant.get(p.get("asset_variant_id"))
            if not a:
                raise ValueError(f"asset_variant_id {p.get('asset_variant_id')!r} not in manifest")
            r = RULES[plat]
            if a["type"] not in r["asset_types"] or r["manifest_platform"] not in a["platforms"]:
                raise ValueError(f"{a['type']} is not made for {plat}")
            nested = p.get("copy") if isinstance(p.get("copy"), dict) else {}
            title = str(p.get("title") or nested.get("title") or "")
            text = str(p.get("text") or nested.get("text") or "")
            tags = [h for h in (p.get("hashtags") or nested.get("hashtags") or []) if isinstance(h, str)]
            probs = copy_problems(plat, title, text)
            if r.get("max_hashtags") is not None:
                n_tags = len(set(re.findall(r"#\w+", text.lower())) | {"#" + h.lower().lstrip("#") for h in tags})
                if n_tags > r["max_hashtags"]:
                    probs.append(f"{n_tags} hashtags, {plat} allows {r['max_hashtags']} via Buffer")
            if r.get("max_duration_s") and (a.get("duration_s") or 0) > r["max_duration_s"]:
                probs.append(f"video {a.get('duration_s')}s is over {r['max_duration_s']}s")
            if r.get("vertical") and not (a.get("height", 0) > a.get("width", 0)):
                probs.append("video is not vertical")
            if probs:
                raise ValueError("; ".join(probs))
            earliest = p.get("date")
            if earliest is not None:
                dt.date.fromisoformat(str(earliest))
        except GuardUnavailable:
            raise
        except (ValueError, KeyError, TypeError) as e:
            rejects.append({"post_id": pid, "why": str(e)})
            continue
        seen.add(pid)
        items.append({
            "post_id": pid, "platform": plat, "book_slug": slug,
            "variant_id": a["variant_id"], "asset_type": a["type"], "asset_path": a["path"],
            "dedupe_group": a["dedupe_group"], "visual_dhash": a["visual_dhash"],
            "design_ids": a.get("design_ids", []),
            "title": title, "text": text, "link": p.get("link") or nested.get("link"),
            "hashtags": tags,
            "board": str(p.get("board") or nested.get("board") or "") or None,
            "commercial_disclosure": p.get("commercial_disclosure") if isinstance(
                p.get("commercial_disclosure"), str) else None,
            "angle": p.get("angle") or angle_default, "hook_id": p.get("hook_id"),
            "trend": p.get("trend") if isinstance(p.get("trend"), str) else None,
            # AK-109: the sound recipe (asmr_only / bed:<mood>) is scored like angle and format
            "sound_recipe": (a.get("sound") or {}).get("recipe") if isinstance(a.get("sound"), dict) else None,
            "earliest": str(earliest) if earliest else None,
            # AK-202: the post's finished cut (hook, sound, ending): the file the AI editor judged. Sent when it is
            # on disk and on the website; the base clip stays as the fallback (see use_cuts and publish below).
            "cut_path": (str(p["asset_path"]) if p.get("finish") and p.get("asset_path")
                         and str(p["asset_path"]) != a["path"] and a["type"].startswith("video") else None),
        })
    return items, rejects


def use_cuts(items: list[dict], book_dir: str) -> None:
    """AK-202: a video item whose finished cut is on disk is planned with the cut; the base clip is kept as
    base_asset_path, so the deploy uploads both and a cut the website doesn't serve falls back to it."""
    for it in items:
        cut = it.get("cut_path")
        if cut and os.path.isfile(os.path.join(book_dir, *str(cut).replace("\\", "/").split("/"))):
            it["base_asset_path"] = it["asset_path"]
            it["asset_path"] = cut


# ------------------------------------------------------------ ledger -----
def read_ledger(path: str) -> tuple[dict, list[str]]:
    """Fold events into {post_id: record}. Corrupt lines are reported, never skipped silently:
    the caller refuses to SEND while the ledger is corrupt (idempotency depends on it)."""
    recs, bad = {}, []
    if not os.path.exists(path):
        return recs, bad
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
                if ev.get("schema") != LEDGER_SCHEMA or not ev.get("post_id") or not ev.get("event"):
                    raise ValueError("not a ledger event")
            except ValueError as e:
                bad.append(f"line {n}: {e}")
                continue
            r = recs.setdefault(ev["post_id"], {"events": 0})
            r.update({k: v for k, v in ev.items() if k not in ("schema", "event", "at")})
            r["status"] = ev["event"]
            r["status_at"] = ev["at"]
            r["events"] += 1
    return recs, bad


def append_event(path: str, post_id: str, event: str, now: dt.datetime, **fields) -> dict:
    ev = {"schema": LEDGER_SCHEMA, "post_id": post_id, "event": event, "at": P.now_iso(now), **fields}
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    return ev


# --------------------------------------------------------- planning ------
def hamming(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def local_date(iso: str) -> dt.date:
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ).date()


def account_week(platform: str, ledger: dict, now: dt.datetime) -> int:
    firsts = [r["due_at"] for r in ledger.values()
              if r.get("platform") == platform and r.get("status") in FINAL and r.get("due_at")]
    if not firsts:
        return 1
    d0 = local_date(min(firsts))
    return (now.astimezone(TZ).date() - d0).days // 7 + 1


def plan(items: list[dict], ledger: dict, now: dt.datetime, routes: dict,
         halted: set | None = None) -> tuple[list[dict], list[dict]]:
    """Assign due times to queue items not yet in the ledger. Pure: no I/O.

    Returns (new_entries, deferred). deferred = [{post_id, why}] for anything that
    can't be placed in the horizon (duplicate, cap full, too soon for its design).
    """
    halted = halted or set()
    live = [dict(r) for r in ledger.values() if r.get("status") in LIVE_STATES]
    new, deferred = [], []
    today = now.astimezone(TZ).date()
    by_plat: dict = {}
    for it in items:
        rec = ledger.get(it["post_id"])
        # AK-107: a post the platform refused ("failed") gets a new plan once its words were rewritten:
        # on 16 Nov Buffer refused a pin over 500 chars and the slot was lost for good.
        retry = bool(rec and rec.get("status") == "failed" and rec.get("kind") == "rejected"
                     and rec.get("sent_text") is not None and rec.get("sent_text") != it.get("text"))
        if rec and rec.get("status") not in REPLANNABLE and not retry:
            continue
        by_plat.setdefault(it["platform"], []).append(it)

    for plat, queue in by_plat.items():
        r = RULES[plat]
        if plat in halted:
            deferred += [{"post_id": i["post_id"], "why": f"{plat} is halted"} for i in queue]
            continue
        backlog_days = len(queue) / r["target_per_day"]
        per_day = r["max_per_day"] if backlog_days > r.get("burst_if_backlog_days", 10**9) else r["target_per_day"]
        per_day = min(per_day, r["max_per_day"])
        pending = list(queue)
        for day in range(HORIZON_DAYS):
            if not pending:
                break
            d = today + dt.timedelta(days=day)
            taken = [e for e in live + new if e["platform"] == plat and local_date(e["due_at"]) == d]
            room = per_day - len(taken)
            used_slots = {e["due_at"] for e in taken}
            for hhmm in r["slots"]:
                if room <= 0 or not pending:
                    break
                hh, mm = map(int, hhmm.split(":"))
                due = dt.datetime(d.year, d.month, d.day, hh, mm, tzinfo=TZ)
                if due < now + dt.timedelta(minutes=LEAD_MIN):
                    continue
                due_iso = P.now_iso(due)
                if due_iso in used_slots:
                    continue
                pick = None
                for it in pending:
                    why = _conflict(it, d, live + new, r)
                    if why is None:
                        pick = it
                        break
                if pick is None:
                    break
                pending.remove(pick)
                new.append({**pick, "due_at": due_iso, "route": routes[plat],
                            "media_path": P.media_rel_path(pick["book_slug"], pick["asset_path"]),
                            "base_media_path": (P.media_rel_path(pick["book_slug"], pick["base_asset_path"])
                                                if pick.get("base_asset_path") else None),
                            "account_week": None})
                used_slots.add(due_iso)
                room -= 1
        for it in pending:
            why = None
            for k in range(HORIZON_DAYS):
                why = _conflict(it, today + dt.timedelta(days=k), live + new, r)
                if why:
                    break
            deferred.append({"post_id": it["post_id"],
                             "why": why or f"{plat} is full for the next {HORIZON_DAYS} days"})
    return new, deferred


def _conflict(it: dict, day: dt.date, others: list[dict], r: dict) -> str | None:
    if it.get("earliest") and day < dt.date.fromisoformat(it["earliest"]):
        return f"not before {it['earliest']}"
    for e in others:
        if e["platform"] != it["platform"]:
            continue
        if r.get("once_per_variant") and e["variant_id"] == it["variant_id"]:
            return f"same asset already on {it['platform']} ({e['post_id']})"
        if r.get("dhash_min_bits") and hamming(e["visual_dhash"], it["visual_dhash"]) < r["dhash_min_bits"]:
            return f"looks near-identical to {e['post_id']} (spam risk)"
        gap = r.get("same_design_gap_days")
        if gap and e["dedupe_group"] == it["dedupe_group"] and abs((local_date(e["due_at"]) - day).days) < gap:
            return f"same design as {e['post_id']} within {gap} days"
    return None


# -------------------------------------------------------------- run ------
def _halts_path(root): return os.path.join(root, "data", "g6", "halts.json")


def read_halts(root: str) -> dict:
    d, _ = _load(_halts_path(root), "halts")
    return d if isinstance(d, dict) else {}


def write_halts(root: str, halts: dict) -> None:
    P.atomic_write_json(_halts_path(root), halts)


MEDIA_RETRY_WAIT_S = 45   # AK-114: a media 404 is retried once after this wait (a deploy can take a moment to show)


def run(root: str, manifests: list[str], copies: list, now: dt.datetime,
        publishers: "P.Publishers", dry_run: bool = False, from_manifest: bool = False,
        gate=None, pre_send=None, sleep=None) -> dict:
    """gate (AK-54): None = no go-live gating (unit tests of pacing only). Otherwise a
    callable(item) -> None if the post may go out, or the reason it is held (not approved,
    book not live...). Held posts are never planned, and a planned post whose gate has
    closed since (a later "Change:" answer) is not sent. g6_golive.daily always passes one.

    pre_send (AK-114): called once after planning and before anything is sent, so the website (which carries
    the media) is deployed and every due file answers 200 BEFORE a platform fetches it. On 17 Nov 9 posts
    planned and sent in the same run got "media URL returned 404"; the deploy ran after them. Its return
    value is kept as report["media"]."""
    import time as _time
    sleep = sleep or _time.sleep
    ledger_path = os.path.join(root, "data", "g6", "post_ledger.jsonl")
    report = {"now": P.now_iso(now), "rejected": [], "deferred": [], "planned": [], "sent": [],
              "failed": [], "uncertain": [], "released": [], "expired": [], "errors": [],
              "halted": {}, "paused": False, "held": [], "mode": "mock" if publishers.mock else "live",
              "dry_run": dry_run}
    items: list = []
    books: dict = {}
    file_of: dict = {}
    for mpath, cpath in zip(manifests, copies):
        m, errs = load_manifest(mpath)
        if errs:
            report["errors"] += [f"{mpath}: {e}" for e in errs]
            continue
        slug = m["book"]["slug"]
        books[slug] = {"title": m["book"].get("title", slug), "amazon_url": m["book"].get("amazon_url"),
                       "dir": os.path.dirname(os.path.abspath(mpath))}
        try:
            if isinstance(cpath, (dict, list)):
                its, rej = items_from_copy(cpath, m)
            elif cpath:
                doc, err = _load(cpath, "post copy")
                if err:
                    report["errors"].append(err)
                    continue
                its, rej = items_from_copy(doc, m)
            elif from_manifest:
                its, rej = items_from_manifest(m)
            else:
                report["errors"].append(f"{mpath}: no --copy file and no --from-manifest")
                continue
        except GuardUnavailable as e:
            report["errors"].append(str(e))
            report["result"] = "FAILED"
            return report
        skip = {s.strip() for s in (publishers.env.get("G6_SKIP_PLATFORMS") or "").split(",") if s.strip()}
        rej += [{"post_id": i["post_id"], "why": f"{i['platform']} switched off (G6_SKIP_PLATFORMS)"}
                for i in its if i["platform"] in skip]
        its = [i for i in its if i["platform"] not in skip]
        if gate is not None:
            for i in list(its):
                why = gate(i)
                if why:
                    report["held"].append({"post_id": i["post_id"], "why": why})
                    its.remove(i)
        use_cuts(its, books[slug]["dir"])
        items += its
        report["rejected"] += rej
        for it in its:
            file_of[it["post_id"]] = os.path.join(books[slug]["dir"], it["asset_path"])

    ledger, bad = read_ledger(ledger_path)
    if bad:
        report["errors"].append(f"ledger has {len(bad)} unreadable line(s) ({bad[0]}); "
                                "sending is blocked until it is fixed")
    halts = read_halts(root)
    report["halted"] = halts
    paused = os.path.exists(os.path.join(root, "data", "g6", "PAUSE"))
    report["paused"] = paused
    ready = publishers.readiness()
    routes = {p: publishers.route(p) for p in RULES}
    write = (lambda *a, **k: None) if dry_run else (lambda pid, ev, **f: append_event(ledger_path, pid, ev, now, **f))

    # 1. expire planned posts whose time passed without being sent (halt, no account yet...)
    for pid, rec in ledger.items():
        if rec.get("status") == "planned" and rec.get("due_at") and rec["due_at"] < P.now_iso(now):
            write(pid, "expired", reason="time passed before it was sent")
            rec["status"] = "expired"
            report["expired"].append(pid)

    # 1b. AK-196: a planned post that can't go out now (its gate closed since it was planned) gives its slot
    #     back, so the planning below hands the slot to an approved post. It is planned again, at a new slot,
    #     once its gate opens. Only with a gate: without one every item is sendable.
    if gate is not None and not bad:
        sendable_now = {i["post_id"] for i in items}
        held_why = {h["post_id"]: h["why"] for h in report["held"]}
        for pid, rec in ledger.items():
            if rec.get("status") != "planned" or pid in sendable_now or rec.get("route") == "rss":
                continue
            why = held_why.get(pid) or "no longer in the approved copy"
            write(pid, "unplanned", reason=f"slot given back: {why}"[:300], freed_due_at=rec.get("due_at"))
            rec["status"] = "unplanned"
            report.setdefault("unplanned", []).append({"post_id": pid, "due_at": rec.get("due_at"), "why": why})

    can_send = not (bad or paused or dry_run)
    # 2. reconcile anything left mid-send by an earlier crash (before planning, so a
    #    send that never arrived is re-planned in this same run)
    if can_send:
        for pid, rec in list(ledger.items()):
            if rec.get("status") not in ("sending", "uncertain"):
                continue
            try:
                rid = publishers.reconcile({**rec, "post_id": pid})
            except P.PublishError as e:
                report["uncertain"].append({"post_id": pid, "why": f"could not check: {e}"})
                continue
            if rid:
                write(pid, "scheduled", remote_id=rid, note="found on platform after an interrupted send")
                rec["status"] = "scheduled"
            else:
                write(pid, "expired", reason="interrupted send never reached the platform; will re-plan")
                rec["status"] = "expired"

    # 3. plan new slots
    new, deferred = plan(items, ledger, now, routes, set(halts))
    report["deferred"] = deferred
    for e in new:
        e["account_week"] = account_week(e["platform"], ledger, now)
        fields = {k: e[k] for k in ("platform", "book_slug", "variant_id", "asset_type", "asset_path",
                                    "media_path", "dedupe_group", "visual_dhash", "design_ids", "title",
                                    "text", "link", "hashtags", "board", "commercial_disclosure", "angle", "hook_id",
                                    "trend", "sound_recipe", "due_at", "route",
                                    "account_week")}
        for k in ("base_asset_path", "base_media_path"):         # AK-202: only when a cut is sent
            if e.get(k):
                fields[k] = e[k]
        write(e["post_id"], "planned", **fields)
        ledger[e["post_id"]] = {**fields, "post_id": e["post_id"], "status": "planned"}
        report["planned"].append({"post_id": e["post_id"], "platform": e["platform"],
                                  "due_at": e["due_at"], "route": e["route"], "angle": e["angle"]})

    if paused:
        report["errors"].append("PAUSE file present: nothing sent")
    if not can_send:
        report["result"] = "OK" if not report["errors"] else "FAILED"
        return report

    # 3b. AK-72: a planned post always carries the words that are approved NOW. The ledger keeps
    #     its own copy from planning time, so a later correction (a "Change:" rewrite, a fixed
    #     fact) would otherwise go out with the old words.
    current = {i["post_id"]: i for i in items}
    for pid, rec in ledger.items():
        it = current.get(pid)
        if rec.get("status") != "planned" or not it:
            continue
        new = {k: it.get(k) for k in ("title", "text", "hashtags") if rec.get(k) != it.get(k)}
        if new:
            write(pid, "planned", note="words updated to the approved version", **new)
            rec.update(new)
            report.setdefault("reworded", []).append(pid)

    # 3c. AK-114: deploy and confirm media first, then send
    if pre_send is not None:
        try:
            report["media"] = pre_send()
        except Exception as e:  # noqa: BLE001  the per-post media check below still guards each send
            report["errors"].append(f"media check before sending failed: {type(e).__name__}: {e}"[:300])

    # 4. send what is due within each route's window, respecting caps and halts
    waited = [False]

    def publish(entry):
        """AK-114: a media 404 is retried once, after one wait per run, before it counts.
        AK-202: a finished cut the website doesn't serve falls back to the base clip, so the switch to cuts can
        never make a post fail or expire. The result carries the file really sent, for the ledger."""
        try:
            return publishers.publish(entry)
        except P.PublishError as e:
            if e.kind != "media":
                raise
            if not waited[0]:
                sleep(MEDIA_RETRY_WAIT_S)
                waited[0] = True
            try:
                return publishers.publish(entry)
            except P.PublishError as e2:
                if e2.kind != "media" or not entry.get("base_media_path") or entry["base_media_path"] == entry.get("media_path"):
                    raise
                why = f"cut not on the website ({e2}); sent the base clip"[:300]
                base = {**entry, "media_path": entry["base_media_path"], "asset_path": entry.get("base_asset_path") or entry.get("asset_path"),
                        "file_path": _file_for({**entry, "asset_path": entry.get("base_asset_path") or entry.get("asset_path")}, books)}
                res = publishers.publish(base)
                report.setdefault("cut_fallback", []).append({"post_id": entry.get("post_id"), "why": why})
                return {**res, "media_path": base["media_path"], "asset_path": base["asset_path"], "cut_fallback": why}
    buffer_queued: dict = {}
    for rec in ledger.values():
        if rec.get("route") == "buffer" and rec.get("status") == "scheduled" and rec["due_at"] > P.now_iso(now):
            buffer_queued[rec["platform"]] = buffer_queued.get(rec["platform"], 0) + 1
    stop_route: set = set()
    sendable = {i["post_id"] for i in items}
    for pid, rec in sorted(ledger.items(), key=lambda kv: kv[1].get("due_at") or ""):
        if rec.get("status") != "planned":
            continue
        if gate is not None and pid not in sendable:
            continue  # its gate closed after it was planned: it stays planned, then expires
        plat, route = rec["platform"], rec["route"]
        if plat in halts or route in stop_route:
            continue
        if not ready[plat][0]:
            continue  # account boundary: stays planned, expires, gets re-planned
        due = dt.datetime.fromisoformat(rec["due_at"].replace("Z", "+00:00"))
        if route == "rss":
            if local_date(rec["due_at"]) <= now.astimezone(TZ).date():
                write(pid, "released", released_at=P.now_iso(now))
                rec.update(status="released", released_at=P.now_iso(now))
                report["released"].append(pid)
            continue
        if due > now + dt.timedelta(hours=SEND_AHEAD_H[route]):
            continue
        if route == "buffer":
            if buffer_queued.get(plat, 0) >= BUFFER_QUEUE_CAP or sum(buffer_queued.values()) >= BUFFER_ORG_CAP:
                # the queue is full: this post stays planned and goes in as earlier ones are sent
                report.setdefault("queue_full", []).append(pid)
                continue
            b = publishers.buffer()
            if getattr(b, "requests", 0) >= BUFFER_DAILY_SELF_CAP:
                stop_route.add("buffer")
                continue
        entry = {**rec, "post_id": pid, "file_path": file_of.get(pid) or _file_for(rec, books)}
        # AK-77: the "sending" row carries the exact words handed over, so there is one record of
        # what was really sent, whatever posts.json or its revisions say later
        write(pid, "sending", sent_title=rec.get("title"), sent_text=rec.get("text"),
              sent_hashtags=rec.get("hashtags"))
        try:
            res = publish(entry)
        except P.PublishError as e:
            if e.kind in P.PublishError.HALT:
                halts[plat] = {"kind": e.kind, "why": str(e), "at": P.now_iso(now), "post_id": pid}
                write_halts(root, halts)
                write(pid, "planned", note=f"not sent: {plat} halted")
                report["failed"].append({"post_id": pid, "kind": e.kind, "why": str(e)})
            elif e.kind in ("rate_limit", "transient"):
                write(pid, "uncertain", why=str(e))
                stop_route.add(route)
                report["uncertain"].append({"post_id": pid, "why": str(e)})
            elif e.kind == "config":
                write(pid, "planned", note=f"not sent: {e}")
                stop_route.add(route)
                report["errors"].append(str(e))
            elif e.kind == "media":
                # AK-72: the picture or video isn't on our website (yet). The post stays planned and
                # is tried again on the next run; on 12 Nov this was final and 7 posts were lost.
                # AK-114: retried once after a wait already; it waits for the next run (not a failed run: the
                # media check's card says what is missing).
                write(pid, "planned", note=f"not sent: {e}")
                report.setdefault("media_wait", []).append({"post_id": pid, "kind": e.kind, "why": str(e)})
            else:
                write(pid, "failed", kind=e.kind, why=str(e))
                report["failed"].append({"post_id": pid, "kind": e.kind, "why": str(e)})
            continue
        write(pid, "scheduled", **res)
        rec["status"] = "scheduled"
        if route == "buffer":
            buffer_queued[plat] = buffer_queued.get(plat, 0) + 1
        report["sent"].append({"post_id": pid, "platform": plat, "due_at": rec["due_at"], **res})
    report["halted"] = halts
    report["buffer_queue"] = {"scheduled": sum(buffer_queued.values()), "cap": BUFFER_ORG_CAP,
                              "waiting_for_room": len(report.get("queue_full", []))}
    report["result"] = "OK" if not (report["errors"] or report["failed"]) else "FAILED"
    return report


def _file_for(rec: dict, books: dict) -> str:
    b = books.get(rec.get("book_slug")) or {}
    return os.path.join(b.get("dir", ""), rec.get("asset_path", ""))


def build_site_from_ledger(root: str, site_dir: str, env: dict, books: dict | None = None) -> dict:
    """Site = media for every planned/scheduled post + feed of released RSS pins."""
    ledger, bad = read_ledger(os.path.join(root, "data", "g6", "post_ledger.jsonl"))
    if bad:
        raise P.PublishError("config", f"ledger unreadable ({bad[0]}); site not rebuilt")
    base = env.get("G6_SITE_BASE_URL")
    if P.is_placeholder(base):
        raise P.PublishError("config", "G6_SITE_BASE_URL not set")
    books = books or {}
    media, rss = [], []
    for pid, r in ledger.items():
        if r.get("status") not in LIVE_STATES or not r.get("media_path"):
            continue
        b = books.get(r["book_slug"]) or {}
        for ap, mp in ((r.get("asset_path"), r["media_path"]), (r.get("base_asset_path"), r.get("base_media_path"))):
            if not ap or not mp:
                continue
            src = os.path.join(b.get("dir") or os.path.join(root, "out", r["book_slug"]), ap)
            if os.path.isfile(src):        # AK-202: a cut post carries its base clip too, as the fallback
                media.append((src, mp))
        if r.get("route") == "rss" and r.get("status") == "released":
            rss.append({**r, "post_id": pid})
    titles = {s: {"title": (books.get(s) or {}).get("title", s),
                  "amazon_url": (books.get(s) or {}).get("amazon_url")}
              for s in {r["book_slug"] for r in ledger.values() if r.get("book_slug")}}
    return P.build_site(site_dir, base, titles, media, rss, env.get("PINTEREST_SITE_VERIFY"))


# ------------------------------------------------------------ state ------
def summarise(ledger: dict, now: dt.datetime) -> dict:
    today = now.astimezone(TZ).date()
    out = {"by_status": {}, "today": {}, "next_7_days": {}}
    for r in ledger.values():
        s = r.get("status", "?")
        out["by_status"][s] = out["by_status"].get(s, 0) + 1
        if r.get("due_at") and s in LIVE_STATES:
            d = local_date(r["due_at"])
            if d == today:
                out["today"][r["platform"]] = out["today"].get(r["platform"], 0) + 1
            if 0 <= (d - today).days < 7:
                k = d.isoformat()
                out["next_7_days"].setdefault(k, {})
                out["next_7_days"][k][r["platform"]] = out["next_7_days"][k].get(r["platform"], 0) + 1
    return out


def published_books(root: str) -> tuple[list[str], str | None]:
    """AK-48: titles the owner has SUBMITTED in KDP, from the slot ledger she records by hand
    (its "publish" entries are written when she presses Publish, while KDP still says "In
    review"). Submitted is not live: AK-54's live gate needs an Amazon link (g6_golive).
    Returns (titles, problem). A missing ledger means none yet."""
    try:
        import slot_ledger as SL
    except ImportError as e:
        return [], f"slot ledger code missing ({e})"
    from pathlib import Path
    entries, errors = SL.load(Path(root) / "data" / "slot_ledger.jsonl")
    if errors:
        return [], "slot ledger unreadable"
    return [e.get("title", "?") for e in SL.live(entries) if e["kind"] in ("publish", "submit")], None


def write_state(root: str, report: dict | None, publishers: "P.Publishers", now: dt.datetime,
                gates: dict | None = None) -> dict:
    """gates (AK-54, from g6_golive): {"waiting_on": [...], "reason": str, "books": {...},
    "needs": [...settled items]}. When it names a gate, the reason says exactly that gate."""
    ledger, bad = read_ledger(os.path.join(root, "data", "g6", "post_ledger.jsonl"))
    halts = read_halts(root)
    summ = summarise(ledger, now)
    ready = publishers.readiness()
    n_ready = sum(ok for ok, _ in ready.values())
    mock = publishers.mock
    books, book_problem = published_books(root)
    # AK-48: the reason is derived from facts (readiness, slot ledger, post ledger), never
    # from build-time text. Before, it said "nothing posts until your accounts are connected"
    # long after Buffer, Pinterest, Instagram and TikTok were connected.
    if bad:
        status, reason = "PARTLY BUILT", "The post ledger has unreadable lines; sending is blocked."
    elif halts:
        status, reason = "WAITING", f"Halted on {', '.join(halts)}: needs you to check and clear."
    elif mock:
        status, reason = "WAITING", "Built and tested; this was a mock run, so nothing was posted."
    elif not n_ready:
        status, reason = "WAITING", "Built and tested; nothing posts until your accounts are connected."
    elif not ledger and not books:
        names = ", ".join(p for p, (ok, _) in ready.items() if ok)
        status, reason = "WAITING", (f"Accounts ready on {n_ready} of {len(ready)} platforms ({names}); "
                                     "waiting for a live book: "
                                     + (f"{book_problem}." if book_problem else "none is published on KDP yet."))
    elif not ledger:
        # AK-54: a KDP submission is not a live book (it sits "In review" with no Amazon page)
        status, reason = "WAITING", (f"{books[0]} is submitted to KDP; waiting for it to go live on Amazon "
                                     f"(accounts ready on {n_ready} of {len(ready)} platforms).")
    elif n_ready < len(RULES):
        status, reason = "PARTLY BUILT", f"Posting on {n_ready} of {len(RULES)} platforms."
    else:
        status, reason = "LIVE", "Daily run is pacing posts on all platforms."
    if gates and not bad and not halts:
        if gates.get("waiting_on"):
            status, reason = "WAITING", gates["reason"] + (" Mock run: nothing was posted." if mock else "")
        elif n_ready:
            reason = gates["reason"] + " " + reason
    week = {p: account_week(p, ledger, now) for p in RULES}
    state = {
        "agent_id": AGENT_ID, "name": "Coordinator", "group": "G6", "kind": "code",
        "status": status, "reason": reason, "ticket": TICKET,
        "last_run": report["now"] if report else None,
        "last_result": report.get("result") if report else None,
        "inputs": ["out/<book>/manifest.json", "out/<book>/post_copy.json (g6.post_copy/v1)",
                   "data/g6/post_ledger.jsonl"],
        "outputs": [{"label": "Post ledger (every post, every status)", "path": "data/g6/post_ledger.jsonl",
                     "kind": "jsonl"},
                    {"label": "Rules and research", "path": "docs/research/g6_publishers.md", "kind": "md"}],
        "metrics": {
            "posts_total": len(ledger),
            **{f"posts_{k}": v for k, v in summ["by_status"].items()},
            **{f"today_{k}": v for k, v in summ["today"].items()},
            "rejected_last_run": len(report["rejected"]) if report else 0,
            "deferred_last_run": len(report["deferred"]) if report else 0,
            "platforms_ready": n_ready,
            "books_submitted": len(books),
            **({"books_live": sum(1 for b in gates["books"].values() if b.get("live")),
                "posts_approved": sum(b.get("approved", 0) for b in gates["books"].values()),
                "posts_held": sum(b.get("held", 0) for b in gates["books"].values())} if gates else {}),
        },
        "gates": ({k: gates[k] for k in ("waiting_on", "books", "change_requests") if k in gates}
                  if gates else None),
        "schedule_next_7_days": summ["next_7_days"],
        "rules": {p: {"per_day": f"{r['target_per_day']}-{r['max_per_day']}", "slots": r["slots"],
                      "account_week": week[p],
                      "note": "weeks 1-4 rules" if week[p] <= 4 else "after week 4: rules not decided yet, "
                                                                       "week 1-4 caps still apply"}
                  for p, r in RULES.items()},
        "halted": halts,
        **({"answers": gates["answers"]} if gates and "answers" in gates else {}),
        "last_run_report": ({k: report.get(k, []) for k in ("held", "rejected", "deferred", "failed",
                                                             "uncertain", "errors")}
                            if report else None),
        "quality": {"checked_by": "g0_verifier", "score": None, "note": "not yet checked"},
        "honesty": "simulated" if (mock or not n_ready) else "live",
    }
    P.atomic_write_json(os.path.join(root, "data", "state", f"{AGENT_ID}.json"), state)
    needs = []
    for plat, h in halts.items():
        needs.append({"id": f"{AGENT_ID}-halt-{plat}", "what": f"Check {plat}: posting stopped by itself",
                      "where": f"{plat} and Buffer (desktop)",
                      "steps": [f"1. Read why: {h['why']}",
                                f"2. Log in to {plat} as the brand account and look for a warning or "
                                "restriction email.",
                                "3. If the account is fine, reply 'clear " + plat + "'. Claude runs "
                                "clear-halt. If it's restricted, reply with what the warning says."],
                      "why": "A spam, limit or login error stops a platform so we never pile up strikes",
                      "when": "now", "effort": "5 min", "blocks": [AGENT_ID], "ticket": TICKET,
                      "kind": "approval"})
    if bad:
        needs.append({"id": f"{AGENT_ID}-ledger", "what": "Nothing for you: Claude must repair the post ledger",
                      "where": "data/g6/post_ledger.jsonl", "steps": ["1. Claude only. Listed so it shows."],
                      "why": "Sending stays blocked until it is readable", "when": "now", "effort": "0 min",
                      "blocks": [AGENT_ID], "ticket": TICKET, "kind": "info"})
    needs += (gates or {}).get("needs", [])
    P.atomic_write_json(os.path.join(root, "data", "needs", f"{AGENT_ID}.json"), needs)
    return state


# -------------------------------------------------------------- CLI ------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "status", "clear-halt"])
    ap.add_argument("platform", nargs="?")
    ap.add_argument("--root", default=REPO)
    ap.add_argument("--manifest", action="append", default=[])
    ap.add_argument("--copy", action="append", default=[])
    ap.add_argument("--from-manifest", action="store_true")
    ap.add_argument("--mock", action="store_true", help="fake Buffer/YouTube; nothing is posted")
    ap.add_argument("--dry-run", action="store_true", help="plan only; write nothing to the ledger")
    ap.add_argument("--now", help="ISO time, for testing")
    a = ap.parse_args(argv)
    now = (dt.datetime.fromisoformat(a.now.replace("Z", "+00:00")) if a.now
           else dt.datetime.now(dt.timezone.utc))
    env = P.load_env(os.path.join(a.root, ".env"))
    pubs = P.Publishers(env, mock=a.mock)
    if a.cmd == "clear-halt":
        h = read_halts(a.root)
        if a.platform not in h:
            print(f"{a.platform} is not halted")
            return 1
        h.pop(a.platform)
        write_halts(a.root, h)
        write_state(a.root, None, pubs, now)
        print(f"cleared {a.platform}")
        return 0
    if a.cmd == "status":
        s = write_state(a.root, None, pubs, now)
        print(f"{s['status']}: {s['reason']}")
        return 0
    if a.mock and not a.dry_run and os.path.abspath(a.root) == os.path.abspath(REPO):
        print("--mock against the real ledger would record fake posts; add --dry-run or use --root <temp>")
        return 2
    copies = a.copy + [None] * (len(a.manifest) - len(a.copy))
    rep = run(a.root, a.manifest, copies, now, pubs, dry_run=a.dry_run, from_manifest=a.from_manifest)
    if not a.dry_run:
        write_state(a.root, rep, pubs, now)
    for k in ("planned", "sent", "released", "deferred", "rejected", "failed", "uncertain", "errors"):
        if rep[k]:
            print(f"{k}: {len(rep[k])}")
            for x in rep[k][:12]:
                print("   ", json.dumps(x, ensure_ascii=False)[:200])
    print(f"result: {rep['result']}  mode: {rep['mode']}{'  (dry run)' if a.dry_run else ''}")
    return 0 if rep["result"] == "OK" else 3


if __name__ == "__main__":
    sys.exit(main())
