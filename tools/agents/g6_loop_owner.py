#!/usr/bin/env python3
"""G6 posting-loop owner (AK-180): one place that says what the marketing loop does when its rules clash,
and that keeps every day posting.

Why (25 Nov - 7 Dec 2026: 20 posts sent, 21 expired): parts of the loop each followed their own rule and
nothing owned the result. A video that failed its look check left its day empty; the 35% format cap dropped a
filled slot rather than repeat a format; the website deploy failed on one oversize file and every new post
404'd; nobody noticed for a week. This module owns the outcome "a post goes out every day".

The standing rules, in order (the first that applies decides; written down once, read by the loop, the
canary, the Creative Director and the lead):
  1. money        Only money depends on the owner. Nothing here spends, and no post waits for her OK.
  2. brand_look   Old-look media is never posted (AK-102/139/140): it is replaced, never patched.
  3. ai_advice    The AI editor's colour, crop and look notes are advice, never a hold (63ab7c3).
  4. ai_outage    An AI outage (login, cap, timeout) never holds a post past its slot: a post that passes
                  every code check and the measured feels-human checks goes out after its veto window (AK-107).
  5. post_daily   Posting beats a perfect mix: the 35% format cap chooses BETWEEN formats; it never leaves a
                  day empty. A day with nothing to send gets a fallback (below).
  6. one_file     One broken file never stops the others (an oversize video is shrunk or left out alone).

Fallback for a day that would be empty (the next FILL_DAYS days, all live books together), cheapest first:
  a. pull forward  an approved, unsent, current-look Pinterest pin dated later moves to the empty day (its
                   reviewer verdict stays: verdicts are tied to the words, not the date);
  b. fresh pin     the re-plan's slot path drafts a new Pinterest pin for that day (Creative Director + writer,
                   no AI needed); it goes through the reviewer and the veto window like any post;
  c. fresh clip    when the video platforms have no unused clip left, one more brand-look bloom clip is
                   rendered (g6_bloom_video, the AK-102/139 path), at most one render per run.

  python tools/agents/g6_loop_owner.py coverage [--root R] [--days 7]
  python tools/agents/g6_loop_owner.py fill     [--root R] [--dry-run]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys

AGENTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(AGENTS_DIR))
if AGENTS_DIR not in sys.path:
    sys.path.insert(0, AGENTS_DIR)

TICKET = "AK-180"
FILL_DAYS = 3            # look this far ahead for empty days (a fresh draft needs a run to be reviewed and sent)
PULL_AHEAD_DAYS = 14     # a pin dated this far ahead may be pulled forward
FORMAT_CAP_MAY_EMPTY_SLOT = False      # rule 5: the cap never leaves a day empty
SENT_STATES = ("scheduled", "sent", "released", "sending", "uncertain")
VIDEO_PLATFORMS = ("instagram", "tiktok", "youtube_shorts")
# AK-202: each day aims for this many posts, all live books together (config: data/g6/loop_owner_config.json
# {"daily_target": n}). Before, only an EMPTY day got a fallback, so the plan sat at 1-2 posts a day while
# withdrawn slots (a video cut that failed, two rewrites sent back) were never topped up.
DAILY_TARGET = 6
TOP_UP_DAYS = 7          # AK-202: the whole week ahead (was 4: 18 Dec stayed at 0); a new draft needs a run to be written, reviewed and cleared
MAX_NEW_PER_RUN = 16     # new drafts per run at most (the writer and reviewer batch them; this bounds a run)
MAX_WAITING = 60         # AK-202 backpressure: no new top-up drafts while this many in the window wait for the editor
PLATFORM_ORDER = ("pinterest", "instagram", "youtube_shorts", "tiktok")

STANDING_RULES = [
    {"id": "money", "rule": "Only money depends on the owner; no post waits for her OK", "source": "AK-108"},
    {"id": "brand_look", "rule": "Old-look media is never posted; it is replaced, never patched",
     "source": "AK-102, AK-139, AK-140"},
    {"id": "ai_advice", "rule": "The AI editor's colour, crop and look notes are advice, never a hold",
     "source": "AK-88 lead ruling 63ab7c3"},
    {"id": "ai_outage", "rule": "An AI outage never holds a post that passes every code check past its slot",
     "source": "AK-107, AK-180"},
    {"id": "post_daily", "rule": "Posting beats a perfect mix: the 35% cap picks formats, it never empties a day",
     "source": "AK-91, AK-180"},
    {"id": "one_file", "rule": "One broken file never stops the others", "source": "AK-130, AK-180"},
]

# clash -> (winning rule, what the loop does)
CLASHES = {
    "format_cap_vs_empty_day": ("post_daily", "keep the post; the week goes over the cap and the mix says so"),
    "look_note_vs_post": ("ai_advice", "post; the note is logged as advice for Creative Intel"),
    "ai_unavailable_vs_slot": ("ai_outage", "release on the code checks after the veto window"),
    "old_look_vs_slot": ("brand_look", "withdraw and fill the day with a fallback"),
    "approval_vs_slot": ("money", "never wait for the owner unless it costs money"),
    "oversize_file_vs_deploy": ("one_file", "shrink that file or leave it out; deploy the rest"),
}


def resolve(clash: str) -> dict:
    """The decision for a known clash between rules (unknown clash: post, rule 5)."""
    rule, action = CLASHES.get(clash, ("post_daily", "post; nothing in the standing rules forbids it"))
    return {"clash": clash, "rule": rule, "action": action}


def cap_may_empty_slot() -> bool:
    return FORMAT_CAP_MAY_EMPTY_SLOT


def _now_iso(now: dt.datetime) -> str:
    return now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def live_books(root: str) -> list[dict]:
    """Books with a live.json (their Amazon page is known): the only ones that post."""
    import g6_golive as G
    return [b for b in G.find_books(root) if os.path.isfile(os.path.join(root, "out", b["slug"], "live.json"))]


def _day(iso: str | None, tz) -> dt.date | None:
    if not iso:
        return None
    try:
        return dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).astimezone(tz).date()
    except ValueError:
        return None


def slots_by_day(root: str, slugs: set, tz) -> dict:
    """AK-196: local day -> how many distinct posts were ever given a slot that day (every "planned" event with
    a due time, whatever became of the post). That is the day's real plan; a post that gave its slot back or
    expired still counts, so a day that lost a slot shows as short."""
    out: dict = {}
    seen = set()
    try:
        fh = open(os.path.join(root, "data", "g6", "post_ledger.jsonl"), encoding="utf-8")
    except OSError:
        return out
    with fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            pid = r.get("post_id")
            if r.get("event") != "planned" or not r.get("due_at") or str(pid).split(":")[0] not in slugs:
                continue
            d = _day(r["due_at"], tz)
            if d is not None and (pid, d) not in seen:
                seen.add((pid, d))
                out[d] = out.get(d, 0) + 1
    return out


def coverage(root: str, now: dt.datetime, days: int = 7, books: list[dict] | None = None) -> list[dict]:
    """Per local day (today first): posts already with a platform, posts planned in the ledger, and drafts
    the reviewer approved that are not in the ledger yet. A day with none of them is empty.

    AK-196: a day is also short when fewer posts will go out than it had slots ("slots"): a post that gave
    its slot back (the reviewer sent it back after it was planned) and found no approved replacement left a
    hole the old day-level check never saw (9 Dec: 5 planned, 4 expired, the day counted as covered)."""
    import g6_coordinator as C
    import g6_golive as G
    tz = C.TZ
    today = now.astimezone(tz).date()
    ledger, _ = C.read_ledger(os.path.join(root, "data", "g6", "post_ledger.jsonl"))
    books = live_books(root) if books is None else books
    slugs = {b["slug"] for b in books}
    reviews = G.latest_verdicts(root)
    slots = slots_by_day(root, slugs, tz)
    out = []
    for k in range(days):
        d = today + dt.timedelta(days=k)
        row = {"date": d.isoformat(), "sent": 0, "scheduled": 0, "planned": 0, "ready": 0, "pending": 0, "expired": 0,
               "slots": slots.get(d, 0)}
        for pid, r in ledger.items():
            if str(pid).split(":")[0] not in slugs or _day(r.get("due_at"), tz) != d:
                continue
            st = r.get("status")
            if st == "sent":           # AK-202: only a platform-confirmed send counts as sent
                row["sent"] += 1
            elif st in SENT_STATES:    # scheduled / sending / released / uncertain: handed over, not yet out
                row["scheduled"] += 1
            elif st == "planned":
                row["planned"] += 1
        for b in books:
            doc = _read(b["posts"], {}) or {}
            for p in doc.get("posts") or []:
                if not isinstance(p, dict) or p.get("date") != d.isoformat() or p.get("status") in ("withdrawn", "blocked"):
                    continue
                lr = ledger.get(p.get("post_id"))
                if lr and lr.get("status") not in C.REPLANNABLE:
                    continue          # already counted by its due day
                v = (reviews.get(p.get("post_id")) or {}).get("verdict")
                if v == "approve":
                    row["ready"] += 1
                elif v != "reject":
                    row["pending"] += 1      # AK-202: drafted, not judged yet (or being rewritten)
        row["expected"] = row["sent"] + row["scheduled"] + row["planned"] + row["ready"]
        row["short"] = max(0, row["slots"] - row["expected"])
        row["empty"] = row["expected"] == 0 or row["short"] > 0
        out.append(row)
    return out


def _pin_candidates(root: str, b: dict, day: dt.date, ledger: dict, reviews: dict,
                    protect: set | None = None) -> list[dict]:
    """Approved, unsent, current-look Pinterest pins of this book dated after `day`, soonest last-in-line first."""
    import g6_coordinator as C
    import g6_golive as G
    man = _read(b["manifest"], {}) or {}
    by_id = {a.get("variant_id"): a for a in (man.get("assets") or []) if isinstance(a, dict)}
    doc = _read(b["posts"], {}) or {}
    out = []
    for p in doc.get("posts") or []:
        if not isinstance(p, dict) or p.get("platform") != "pinterest" or p.get("status") in ("withdrawn", "blocked"):
            continue
        try:
            pd = dt.date.fromisoformat(str(p.get("date")))
        except ValueError:
            continue
        if not (day < pd <= day + dt.timedelta(days=PULL_AHEAD_DAYS)) or pd.isoformat() in (protect or set()):
            continue          # protect: a day whose only post this is (moving it would just move the gap)
        lr = ledger.get(p.get("post_id"))
        if lr and lr.get("status") not in C.REPLANNABLE:
            continue
        a = by_id.get(p.get("asset_variant_id"))
        if not (isinstance(a, dict) and a.get("type") == "pinterest_pin" and G._look_ok(a)):
            continue
        if (reviews.get(p.get("post_id")) or {}).get("verdict") != "approve":
            continue
        out.append(p)
    return sorted(out, key=lambda p: str(p.get("date")), reverse=True)     # the furthest one moves: least disruption


def pull_forward(root: str, books: list[dict], day: dt.date, now: dt.datetime, dry_run: bool = False,
                 protect: set | None = None) -> dict | None:
    """Fallback a: move one approved current-look pin to `day`. None when no book has one."""
    import g6_coordinator as C
    import g6_golive as G
    import g6_publishers as P
    ledger, _ = C.read_ledger(os.path.join(root, "data", "g6", "post_ledger.jsonl"))
    reviews = G.latest_verdicts(root)
    for b in books:
        cands = _pin_candidates(root, b, day, ledger, reviews, protect)
        if not cands:
            continue
        pick = cands[0]
        rec = {"how": "pull_forward", "book": b["slug"], "post_id": pick["post_id"], "from": pick.get("date"),
               "to": day.isoformat()}
        if dry_run:
            return rec | {"dry_run": True}
        doc = _read(b["posts"], {}) or {}
        for p in doc.get("posts") or []:
            if isinstance(p, dict) and p.get("post_id") == pick["post_id"]:
                p.update(date=day.isoformat(), moved_by=TICKET, moved_from=pick.get("date"), moved_at=_now_iso(now),
                         moved_why="fallback: this day had nothing to post (loop owner, rule post_daily)")
        P.atomic_write_json(b["posts"], doc)
        G.refresh_final_posts(b, now)
        return rec
    return None


def fresh_pin(root: str, books: list[dict], day: dt.date, now: dt.datetime, runner=subprocess.run,
              dry_run: bool = False) -> dict | None:
    """Fallback b: draft a new Pinterest pin for `day` through the re-plan slot path."""
    import g6_creative_director as D
    import g6_golive as G
    why = []
    for b in books:
        doc = _read(b["posts"], {}) or {}
        posts = [p for p in doc.get("posts") or [] if isinstance(p, dict) and p.get("post_id")]
        active = [p for p in posts if p.get("status") not in ("withdrawn", "blocked")]
        wk = G._week_starts(doc)(day)
        nxt = max((int(m.group(1)) for p in posts for m in [G.REPLAN_ID_RE.search(p["post_id"])] if m), default=0) + 1
        want = [{"platform": "pinterest", "date": day.isoformat()}]
        if dry_run:
            return {"how": "fresh_pin", "book": b["slug"], "date": day.isoformat(), "dry_run": True}
        wrec = G.draft_slots(root, b, wk, active, want, f"r{nxt}", runner, {"unfilled": []})
        G.refresh_final_posts(b, now)
        fresh = _read(b["posts"], {}) or {}
        made = [p["post_id"] for p in fresh.get("posts") or [] if isinstance(p, dict)
                and str(p.get("post_id", "")).split(":")[-1].startswith(f"r{nxt}") and p.get("status") != "blocked"]
        if made:
            return {"how": "fresh_pin", "book": b["slug"], "post_ids": made, "date": day.isoformat()}
        why.append(f"{b['slug']}: " + "; ".join(str(u.get("why")) for u in wrec.get("unfilled") or [])[:200])
        _ = D  # imported so a missing Creative Director fails here, loudly
    return {"how": "fresh_pin", "ok": False, "why": " | ".join(why) or "no live book"}


def video_short(root: str, today: dt.date, days: int = FILL_DAYS) -> list[str]:
    """Books whose last re-plan left a video slot in the next `days` days empty for want of an unused clip."""
    rp = _read(os.path.join(root, "data", "g6", "replan.json"), {}) or {}
    end = (today + dt.timedelta(days=days)).isoformat()
    out = []
    for b in rp.get("books") or []:
        for w in b.get("weeks") or []:
            for u in w.get("unfilled") or []:
                if (isinstance(u, dict) and u.get("platform") in VIDEO_PLATFORMS and today.isoformat() <= str(u.get("date")) <= end
                        and re.search(r"no .*(asset|clip).*left|no unused asset", str(u.get("why")))):
                    out.append(b.get("book"))
    return sorted({x for x in out if x})


def fresh_clip(root: str, books: list[dict], today: dt.date, runner=subprocess.run, budget: dict | None = None,
               dry_run: bool = False) -> dict | None:
    """Fallback c: one more brand-look bloom clip for a book whose video slots ran out of unused clips."""
    import g6_golive as G
    short = [b for b in books if b["slug"] in video_short(root, today)]
    if not short:
        return None
    b = short[0]
    if dry_run:
        return {"how": "fresh_clip", "book": b["slug"], "dry_run": True}
    r = G.render_blooms(root, b, 1, runner, budget)          # AK-190: one renderer for the re-plan and the owner
    return {"how": "fresh_clip", "book": b["slug"], "ok": r["ok"], "have": r["have"], "why": r["why"]}


def daily_target(root: str) -> int:
    cfg = _read(os.path.join(root, "data", "g6", "loop_owner_config.json"), {}) or {}
    v = cfg.get("daily_target") if isinstance(cfg, dict) else None
    return int(v) if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 30 else DAILY_TARGET


def plan_top_up(root: str, books: list[dict], cov: list[dict], target: int, bands: dict, today: dt.date,
                limit: int = MAX_NEW_PER_RUN) -> list[dict]:
    """AK-202: the {book, platform, date} slots that bring each day up to `target` posts (expected + pending),
    each platform inside its weekly band per book (Growth Lead playbook), spread so a day mixes platforms and
    books. Pure: no files written."""
    import g6_golive as G
    import g6_creative_director as D
    want: list[dict] = []
    active: dict = {}
    for b in books:
        doc = _read(b["posts"], {}) or {}
        active[b["slug"]] = ([p for p in doc.get("posts") or [] if isinstance(p, dict)
                              and p.get("status") not in ("withdrawn", "blocked")], G._week_starts(doc))
    for row in cov:
        d = dt.date.fromisoformat(row["date"])
        if d <= today:
            continue                                  # today's sends are already decided
        need = max(0, target - row["expected"] - row.get("pending", 0))
        for _ in range(need):
            if len(want) >= limit:
                return want
            best = None
            for b in books:
                posts, week_of = active[b["slug"]]
                wk = week_of(d)
                end = wk + dt.timedelta(days=6)
                for plat in PLATFORM_ORDER:
                    top = int(bands.get(plat, 0))
                    inweek = sum(1 for p in posts if p.get("platform") == plat
                                 and wk <= (D._iso(p.get("date")) or dt.date.min) <= end)
                    inweek += sum(1 for w in want if w["book"] == b["slug"] and w["platform"] == plat
                                  and wk <= dt.date.fromisoformat(w["date"]) <= end)
                    if inweek >= top:
                        continue
                    today_n = sum(1 for bb in books for p in active[bb["slug"]][0]
                                  if p.get("platform") == plat and p.get("date") == row["date"])
                    today_n += sum(1 for w in want if w["platform"] == plat and w["date"] == row["date"])
                    mine = sum(1 for w in want if w["book"] == b["slug"] and w["date"] == row["date"])
                    key = (today_n, mine, inweek / max(1, top), PLATFORM_ORDER.index(plat))
                    if best is None or key < best[0]:
                        best = (key, {"book": b["slug"], "platform": plat, "date": row["date"], "week": wk.isoformat()})
            if best is None:
                break                                 # every platform of every book is at the top of its band
            want.append(best[1])
    return want


NO_ASSET_RE = re.compile(r"no .*(asset|clip|pin).*left|no unused asset")


def more_pins(root: str, b: dict, k: int, runner=subprocess.run) -> dict:
    """AK-202: render k more current-look Pinterest pins for a book (one per page not yet pinned; g6_search_pins,
    no AI, seconds each). -> {"ok", "have", "made", "why"}. Never raises."""
    import g6_golive as G

    def have() -> int:
        man = _read(b.get("manifest") or "", {}) or {}
        return sum(1 for a in (man.get("assets") or [] if isinstance(man, dict) else [])
                   if isinstance(a, dict) and a.get("type") == "pinterest_pin" and G._look_ok(a))
    if not b.get("manifest"):
        return {"ok": False, "have": 0, "made": 0, "why": "the book has no marketing manifest"}
    n0 = have()
    try:
        r = runner([sys.executable.replace("pythonw.exe", "python.exe"), os.path.join(AGENTS_DIR, "g6_search_pins.py"),
                    "--manifest", b["manifest"], "--concept", os.path.join(root, "out", b["slug"], "concept.json"),
                    "--n", str(n0 + max(1, int(k))), "--root", root],
                   cwd=root, capture_output=True, text=True, timeout=900)
        tail = ((getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "")).strip().splitlines()[-1:]
    except Exception as e:  # noqa: BLE001 - a render must never stop the run
        tail = [f"{type(e).__name__}: {e}"]
    n1 = have()
    return {"ok": n1 > n0, "have": n1, "made": max(0, n1 - n0),
            "why": "" if n1 > n0 else (tail[0][:200] if tail else "pin renderer gave no output")}


def top_up(root: str, books: list[dict], now: dt.datetime, runner=subprocess.run, dry_run: bool = False,
           days: int = TOP_UP_DAYS) -> dict:
    """AK-202: draft new slots so each of the next `days` days reaches daily_target posts. A video slot with no
    unused clip falls back to a Pinterest pin on the same day (pins and stills are the fallback). Never raises."""
    import g6_creative_director as D
    import g6_coordinator as C
    import g6_golive as G
    target = daily_target(root)
    out = {"target": target, "wanted": [], "drafted": [], "fallback_pins": 0, "unfilled": []}
    try:
        today = now.astimezone(C.TZ).date()
        cov = coverage(root, now, days=days + 1, books=books)
        # AK-202 backpressure: drafts already waiting for the AI editor in the window. More drafts would only queue
        # behind them (and use the writer's and reviewer's runs); past-dated held posts never clear, so they don't count.
        waiting = sum(int(r.get("pending") or 0) for r in cov if str(r.get("date") or "") > today.isoformat())
        out["waiting"] = waiting
        if waiting > MAX_WAITING:
            out["skipped"] = (f"{waiting} drafts in the next {days} days are still waiting for the AI editor "
                              f"(over {MAX_WAITING}); no new drafts until they are judged")
            return out
        rules = D.mix_rules(root, now)
        bands = {p: int(b[1]) for p, b in rules["posts_per_week"].items()}
        want = plan_top_up(root, books, cov, target, bands, today)
        out["wanted"] = want
        if dry_run or not want:
            return out
        by_book = {b["slug"]: b for b in books}
        groups: dict = {}
        for w in want:
            groups.setdefault((w["book"], w["week"]), []).append({"platform": w["platform"], "date": w["date"]})
        for (slug, wk), slots in groups.items():
            b = by_book[slug]
            for attempt in range(2):          # second pass: video slots with no clip become pins
                if not slots:
                    break
                doc = _read(b["posts"], {}) or {}
                posts = [p for p in doc.get("posts") or [] if isinstance(p, dict) and p.get("post_id")]
                act = [p for p in posts if p.get("status") not in ("withdrawn", "blocked")]
                nxt = max((int(m.group(1)) for p in posts for m in [G.REPLAN_ID_RE.search(p["post_id"])] if m),
                          default=0) + 1
                wrec = G.draft_slots(root, b, dt.date.fromisoformat(wk), act, slots, f"r{nxt}", runner, {"unfilled": []})
                G.refresh_final_posts(b, now)
                fresh = _read(b["posts"], {}) or {}
                made = [p["post_id"] for p in fresh.get("posts") or [] if isinstance(p, dict)
                        and str(p.get("post_id", "")).split(":")[-1].startswith(f"r{nxt}") and p.get("status") != "blocked"]
                out["drafted"] += made
                short = [u for u in wrec.get("unfilled") or [] if isinstance(u, dict)]
                if attempt == 0:
                    slots = [{"platform": "pinterest", "date": u.get("date")} for u in short
                             if u.get("platform") in VIDEO_PLATFORMS and u.get("date")]
                    out["fallback_pins"] += len(slots)
                    no_pin = [u for u in short if u.get("platform") == "pinterest" and NO_ASSET_RE.search(str(u.get("why")))]
                    if no_pin or slots:       # pins take seconds: make the ones these slots need, then retry them
                        out.setdefault("pins_rendered", {})[slug] = more_pins(root, b, len(no_pin) + len(slots), runner)
                    slots += [{"platform": "pinterest", "date": u.get("date")} for u in no_pin if u.get("date")]
                    out["unfilled"] += [dict(u, book=slug) for u in short
                                        if u.get("platform") not in VIDEO_PLATFORMS and u not in no_pin]
                else:
                    out["unfilled"] += [dict(u, book=slug) for u in short]
    except Exception as e:  # noqa: BLE001 - the owner must never stop the run that calls it
        out["error"] = f"{type(e).__name__}: {e}"[:300]
    return out


def fill(root: str, now: dt.datetime, runner=subprocess.run, dry_run: bool = False, days: int = FILL_DAYS,
         budget: dict | None = None) -> dict:
    """Make sure each of the next `days` days (tomorrow first; today only if a later run can still send) has a
    post. Writes data/g6/loop_owner.json (not on a dry run). Never raises."""
    import g6_coordinator as C
    out = {"at": _now_iso(now), "dry_run": dry_run, "rules": [r["id"] for r in STANDING_RULES], "filled": [],
           "unfilled": [], "clip": None}
    try:
        books = live_books(root)
        cov = coverage(root, now, days=days + 1, books=books)
        local = now.astimezone(C.TZ)
        for row in cov:
            # a day in the window with at most one post never gives that post away (refreshed after each move)
            protect = {r["date"] for r in coverage(root, now, days=days + 1, books=books) if r["expected"] <= 1}
            d = dt.date.fromisoformat(row["date"])
            if not row["empty"]:
                continue
            if d == local.date() and local.hour >= 18:      # the evening run is the last send of the day
                out["unfilled"].append({"date": row["date"], "why": "today, after the last send of the day"})
                continue
            got = pull_forward(root, books, d, now, dry_run, protect) or fresh_pin(root, books, d, now, runner, dry_run)
            if got and got.get("ok", True):
                out["filled"].append(got)
            else:
                out["unfilled"].append({"date": row["date"], "why": (got or {}).get("why", "no fallback")})
        out["top_up"] = top_up(root, books, now, runner, dry_run)          # AK-202: ~6 a day, not just "not empty"
        out["clip"] = fresh_clip(root, books, local.date(), runner, budget, dry_run)
        out["coverage"] = coverage(root, now, days=7, books=books) if not dry_run else cov
    except Exception as e:  # noqa: BLE001 - the owner must never stop the run that calls it
        out["error"] = f"{type(e).__name__}: {e}"[:300]
    out["ok"] = not out["unfilled"] and not out.get("error")
    if not dry_run:
        import g6_publishers as P
        P.atomic_write_json(os.path.join(root, "data", "g6", "loop_owner.json"), {"schema": "g6.loop_owner/v1", **out})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["coverage", "fill", "rules"])
    ap.add_argument("--root", default=REPO)
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--now")
    a = ap.parse_args(argv)
    now = dt.datetime.fromisoformat(a.now.replace("Z", "+00:00")) if a.now else dt.datetime.now(dt.timezone.utc)
    if a.cmd == "rules":
        print(json.dumps({"rules": STANDING_RULES, "clashes": {k: resolve(k) for k in CLASHES}}, indent=1))
    elif a.cmd == "coverage":
        for row in coverage(a.root, now, a.days):
            print(json.dumps(row))
    else:
        print(json.dumps(fill(a.root, now, dry_run=a.dry_run), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
