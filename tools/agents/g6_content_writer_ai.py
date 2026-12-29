#!/usr/bin/env python3
"""G6 Content Writer, AI stage (AK-60): page-aware captions and the redraft loop.

The template writer (g6_content_writer.py) makes the first draft for each slot. This stage looks at
the post's real picture (the pin, or the first, middle and last frames of a video) and rewrites the hook,
caption, title, hashtags, alt text and on-screen text so the words match what is actually shown,
in the platform's style. The angle tag is kept, so AK-55 scoring still works.

Loop (one writer round per post per run; the reviewer judges in the same 07:30 run):
  template draft --(AI writer v1)--> reviewer --revise--> AI writer v2 --> reviewer --revise-->
  escalate to the owner with both versions. At most MAX_ROUNDS AI versions per post.
A post is (re)written when:
  - it has no AI version yet and the reviewer hasn't approved it (or hasn't seen it), or
  - the reviewer's latest verdict on the current words is "revise" (or an AI-editor reject; a rules
    reject is final), or the owner answered "[post_id] Change: ...".
The editor's fixes and the owner's words are the writer's notes. Each new version goes back to the
INDEPENDENT reviewer (g6_content_reviewer: its own brief, its own fresh context, its own rubric). The
writer never sees the reviewer's reasoning beyond the fixes, and the reviewer never sees the writer's.

Guardrails before and after: every AI version must pass the same rules the reviewer's guardrail
runs (health claims, "Amazon" on TikTok, trademarks, "hand-drawn", hashtag caps, length limits,
near-miss wellness words). A version that fails is retried once with the problems, then dropped (the
old words stay). The reviewer runs the rules again on the stored version.

Versions are stored the existing way: out/<book>/marketing/posts/revisions.json (golive applies them),
with history in data/g6/redrafts.json. Nothing is posted here.

  python tools/agents/g6_content_writer_ai.py run    [--root R] [--book SLUG] [--dry-run]
  python tools/agents/g6_content_writer_ai.py status [--root R]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import time as _time
import os
import re
import shutil
import sys
import tempfile

AGENTS_DIR = os.path.dirname(os.path.abspath(__file__))
TOOLS_DIR = os.path.dirname(AGENTS_DIR)
REPO = os.path.dirname(TOOLS_DIR)
for _p in (AGENTS_DIR, TOOLS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import ai_runtime as AI  # noqa: E402
import owner_answers as fa  # noqa: E402
import defaults as D  # noqa: E402  (AK-108: a disagreement becomes a default, not a question)
import g6_content_reviewer as R  # noqa: E402
import g6_coordinator as C  # noqa: E402
import g6_feels_human as FH  # noqa: E402  AK-131: the reviewer's feels-human word gate (hashtags <= 4)
import g6_creative_intel as I  # noqa: E402  AK-131: Creative Intel's novelty check (repeated hook / text)

AGENT_ID = "g6_content_writer"           # the Content Writer; this is its AI stage
TICKET = "AK-60"
VERSION = "ai-writer/1"
MAX_ROUNDS = 2
TEMPLATE_VERSION = "template-writer/ak138"   # AK-138: the template writer's fresh words when the AI can't
MAX_TEMPLATE_TRIES = 2       # then the draft is withdrawn and its slot re-planned with another picture
SOON_DAYS = 2                # a post due this soon gets template words now rather than wait for the AI
BRIEF = os.path.join(REPO, "docs", "agents", f"{AGENT_ID}.md")
NEED_PREFIX = f"{AGENT_ID}-ai-"
ESC_NEED = f"{NEED_PREFIX}escalated"

SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["what_i_see", "hook", "title", "text", "hashtags", "alt_text", "on_screen_text", "changes"],
    "properties": {
        "what_i_see": {"type": "string", "minLength": 10, "maxLength": 600},
        "hook": {"type": "string", "minLength": 3, "maxLength": 120},
        "title": {"type": ["string", "null"], "maxLength": 100},
        "text": {"type": "string", "minLength": 10, "maxLength": 2200},
        "hashtags": {"type": "array", "maxItems": 5, "items": {"type": "string", "minLength": 2, "maxLength": 40}},
        "alt_text": {"type": "string", "minLength": 10, "maxLength": 500},
        "on_screen_text": {"type": ["string", "null"], "maxLength": 80},
        "changes": {"type": "array", "maxItems": 6, "items": {"type": "string", "maxLength": 300}},
    },
}


def _now_iso(now: dt.datetime) -> str:
    return now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def redrafts_path(root: str) -> str:
    return os.path.join(root, "data", "g6", "redrafts.json")


# ------------------------------------------------------------- guardrails ----
def tidy(post: dict, ans: dict) -> dict:
    """AK-196: correct, in code, the slips a rule can state exactly, so they never cost an AI retry:
    hashtags given with '#' or as phrases, more hashtags than the platform and the feels-human gate allow (the
    first ones in the text are kept, the rest leave the text and the list), the text's #tags and the list
    disagreeing, and a title over the platform's limit (cut at a word). Anything a rule can't fix stays for
    problems() and the model. Pure: returns a new answer."""
    a = dict(ans or {})
    plat = post.get("platform")
    rules = C.RULES.get(plat, {})
    cap = min(FH.MAX_HASHTAGS, int(rules.get("max_hashtags") or FH.MAX_HASHTAGS))
    text = str(a.get("text") or "")
    listed = []
    for t in a.get("hashtags") or []:
        for w in re.findall(r"\w+", str(t)):
            listed.append(w)
    order, seen = [], set()
    for w in re.findall(r"#(\w+)", text) + listed:
        if w.lower() not in seen:
            seen.add(w.lower())
            order.append(w)
    keep = order[:cap]
    kept = {w.lower() for w in keep}
    text = re.sub(r"[ \t]*#(\w+)", lambda m: m.group(0) if m.group(1).lower() in kept else "", text)
    in_text = {w.lower() for w in re.findall(r"#(\w+)", text)}
    missing = [w for w in keep if w.lower() not in in_text]
    if missing:
        text = text.rstrip() + ("\n" if text.strip() else "") + " ".join(f"#{w}" for w in missing)
    text = re.sub(r"[ \t]+\n", "\n", re.sub(r"\n{3,}", "\n\n", text)).rstrip()
    a["text"] = text
    a["hashtags"] = keep
    title = str(a.get("title") or "")
    tmax = rules.get("title_max")
    if tmax and len(title) > tmax:
        cut = title[:tmax].rsplit(" ", 1)[0].rstrip(" ,;:-")
        a["title"] = cut or title[:tmax]
    return a


def problems(post: dict, ans: dict, feed: list[dict] | None = None) -> list[str]:
    """The rules every AI version must pass before it is stored (the reviewer runs them again).

    AK-131: these are now ALL the text gates the version meets later, so a version that fails one is
    retried here instead of being sent back or rejected after it is stored: the feels-human word gate
    (more than 4 hashtags reads as a bot; the Buffer cap of 5 was not enough), and, against `feed`
    (earlier posts on this platform), Creative Intel's repeated-hook / alike-text block and the
    reviewer's near-duplicate check. A repeated asset is the Director's to fix, so it is not checked."""
    errs = []
    tags_text = [t.lower() for t in re.findall(r"#(\w+)", ans.get("text") or "")]
    tags = [str(t).lstrip("#").lower() for t in ans.get("hashtags") or []]
    if any(str(t).startswith("#") or not re.fullmatch(r"#?\w+", str(t)) for t in ans.get("hashtags") or []):
        errs.append("hashtags must be single words without '#'")
    if sorted(set(tags_text)) != sorted(set(tags)):
        errs.append(f"the #tags in text {sorted(set(tags_text))} differ from hashtags {sorted(set(tags))}")
    plat = post.get("platform")
    rules = C.RULES.get(plat, {})
    title = ans.get("title") or ""
    if rules.get("needs_title") and not title.strip():
        errs.append(f"{plat} needs a title")
    if rules.get("title_max") and len(title) > rules["title_max"]:
        errs.append(f"title is {len(title)} chars; {plat} allows {rules['title_max']}")
    cand = dict(post, title=title or None, text=ans.get("text") or "", hashtags=tags)
    cfg, _ = R.config(os.devnull)
    same = [h for h in (feed or []) if isinstance(h, dict) and h.get("platform") == plat
            and h.get("post_id") != post.get("post_id")]
    flat = [dict(h, text=str((h.get("copy") or {}).get("text") or h.get("text") or ""),
                 status=None) for h in same]          # status None: asset reuse is not the writer's
    j = R.judge(cand, None, flat, {"seen": {plat: {"angles": {post.get("angle")}, "formats": {R.fmt(post)}}}}, cfg)
    errs += [r for r in j["reasons"] if r.startswith("near-duplicate")]
    errs += [c["why"] for c in FH.word_checks(f"{title}\n{ans.get('text') or ''}", tags) if not c["ok"]]
    if same:
        nov = {"post_id": post.get("post_id"), "platform": plat, "hook": ans.get("hook") or post.get("hook") or "",
               "copy": {"text": ans.get("text") or ""}, "asset_variant_id": None}
        _, notes, _ = I.novelty(nov, same)
        errs += [f"repeats an earlier post: {n}" for n in notes if n.startswith(("same hook", "text "))
                 and not n.startswith("text overlaps")]
    if j["verdict"] == "reject":
        errs += j["reasons"]
    errs += [r for r in j["reasons"] if j["verdict"] == "revise"
             and ("hashtags" in r or r.startswith(("text over", "title over")))]   # AK-107: length too
    errs += [e for e in j.get("_esc_all", []) if e.startswith(("near-miss", "names a brand", "mentions"))]
    for k in ("hook", "alt_text", "on_screen_text"):
        v = ans.get(k) or ""
        bad = R._hits(R.HAND_CLAIMS + R.IP_MARKS, v)
        try:
            bad += C.copy_problems(plat, "title", v) if v and plat in C.RULES else []   # field-only check
        except C.GuardUnavailable as e:
            bad.append(str(e))
        errs += [f"{k}: {b}" for b in bad]
    return errs


# ------------------------------------------------------------------ plan ----
def latest_reviews(root: str) -> dict:
    """(post_id, sha) -> the reviewer's latest record for those exact words."""
    log, _ = R._reviews_log(root)
    return {k: v["last"] for k, v in log.items() if v.get("last")}


def fixes_from(rec: dict) -> list[str]:
    return [re.sub(r"^AI editor:\s*", "", r) for r in rec.get("reasons") or [] if str(r).startswith("AI editor:")]


# AK-131: what a rewrite of the words cannot fix (the video or picture itself). Everything else the
# reviewer sends back (hashtags, length, near-duplicate, repeated hook, weak hook, wrong fact, stock
# phrases) is the writer's to fix, also when only the rules said so.
NOT_WORDS = re.compile(r"^V\d|first frame|slide-style band|uncoloured page|flat fill|thumbnail|same asset|"
                       r"still or uncoloured|no ending|can't be posted as", re.I)


def words_fixable(reasons) -> list[str]:
    if not isinstance(reasons, (list, tuple)):
        return []
    return [r for r in reasons if isinstance(r, str) and r and not NOT_WORDS.search(r)]


def fresh_records(root: str, rows: list[dict], now: dt.datetime) -> dict:
    """AK-131: the reviewer's verdict on each post's CURRENT words, right now: rules plus cached AI-editor
    verdicts, no model call, nothing written. The review log is only written by the 07:30 run after the
    writer has gone, so the writer used to act on yesterday's verdict (on 23 Nov six posts sat behind a
    16 Nov reject that the reviewer turned into a revise minutes later). {} if the reviewer can't run."""
    try:
        out = R.review(root, R.load_books(root, rows), rows, now, write=False, ai_mode="cache")
        recs = out.get("records") if isinstance(out, dict) else None
        return recs if isinstance(recs, dict) else {}
    except Exception:  # noqa: BLE001 - fall back to the review log
        return {}


def quality_blocks(book: dict) -> tuple[dict, str]:
    """AK-138: post_id -> Creative Intel's wording-only blocks (scores.json beside posts.json), and when
    those scores were made. A block on the asset or format is not the writer's, so it is left out."""
    pdir = os.path.dirname(book["revisions"]) if book.get("revisions") else os.path.join(book.get("base") or "", "posts")
    sc = _read(os.path.join(pdir, "scores.json"), {}) or {}
    if not isinstance(sc, dict):
        return {}, ""
    out = {x["post_id"]: [str(r) for r in x.get("blocked") or []] for x in sc.get("posts") or []
           if isinstance(x, dict) and x.get("post_id") and str(x.get("verdict", "")).upper() == "BLOCKED"
           and R.wording_only(x.get("blocked"))}
    return out, str(sc.get("generated_at") or "")


def wording_reject(rec: dict) -> bool:
    """AK-138: a reviewer reject whose every reason is Creative Intel's block on the WORDS (repeated hook,
    alike text) is rewritten like a revise. A health claim, a wrong fact or a broken asset stays final."""
    rs = [re.sub(r"^quality check:\s*", "", str(r)) for r in rec.get("reasons") or []]
    return bool(rs) and R.wording_only(rs)


def plan(root: str, books: list[dict], rows: list[dict], fresh: dict | None = None,
         now: dt.datetime | None = None) -> list[dict]:
    """Which posts to (re)write this run, with the notes for each. Also posts to escalate.

    AK-138: every UPCOMING draft held on its words is rewritten under the current rules: a reviewer
    revise (the AI editor's fixes, or the rules' own reasons such as "5 hashtags"), and a Creative Intel
    block on the words (repeated hook, alike text). Before AK-138 a rules-only revise of an AI version
    waited for an AI editor that never came, and a quality block was never rewritten at all, so the
    drafts written before the AK-131 fixes stayed held for good. A day that has passed is skipped."""
    today = (now or dt.datetime.now(dt.timezone.utc)).astimezone(C.TZ).date()
    rd = _read(redrafts_path(root), {}) or {}
    rd = rd if isinstance(rd, dict) else {}
    revs_log = latest_reviews(root)
    answers = R.post_answers(rows)
    ledger, _ = R._ledger(root)
    jobs = []
    for b in books:
        blocks, scored_at = quality_blocks(b)
        for p in b["posts"]:
            pid = p.get("post_id")
            if not pid or ledger.get(pid, {}).get("status") in C.FINAL:
                continue
            day = post_day(pid) or _day(p.get("date"))
            if day is not None and day < today:
                continue                          # AK-138: too late to post; never spend a rewrite on it
            h = rd.get(pid) or {}
            if p.get("status") == "withdrawn" or h.get("status") == "withdrawn":
                continue                          # AK-108: withdrawn by default (or AK-91): never rewritten
            n = len(h.get("versions") or [])
            rec = revs_log.get((pid, R.post_sha(p)))
            f = (fresh or {}).get(pid)
            if isinstance(f, dict) and f.get("verdict") and f.get("sha") in (None, R.post_sha(p)):
                rec = f                           # AK-131: today's verdict on these words beats the log
            ans = answers.get(pid) or {}
            owner_change = (not ans.get("ok") and not ans.get("stop") and ans.get("text")
                             and str(ans.get("at") or "") > str(h.get("owner_at_used") or ""))
            notes, why = [], None
            if owner_change:
                notes, why = [f"the owner asked: {str(ans.get('text'))[:300]}"], "owner_change"
            elif pid in blocks and str(p.get("revised_at") or "") <= scored_at:
                # AK-138: Creative Intel blocked THESE words (not a later rewrite) for repeating a post
                notes, why = [f"quality check: {r}" for r in blocks[pid]], "quality_blocked"
            elif rec and rec.get("verdict") == "approve":
                continue
            elif rec and rec.get("verdict") in ("revise", "reject"):
                ai_fixes = fixes_from(rec)
                if rec["verdict"] == "reject" and not ai_fixes and not wording_reject(rec):
                    continue                      # a rules reject is final: never rewritten around
                text_fix = words_fixable(rec.get("reasons"))
                if not ai_fixes and n and not text_fix:
                    continue                      # only the video/picture is wrong: words can't fix it (re-plan)
                notes = ai_fixes or text_fix or [r for r in rec.get("reasons") or []]
                why = "reviewer_" + rec["verdict"]
            elif n == 0:
                why = "page_aware_first"          # never reviewed and never AI-written
            else:
                continue                          # an AI version waiting for its review
            jobs.append({"book": b, "post": p, "notes": notes, "why": why, "round": n + 1,
                         "history": h, "owner_at": ans.get("at") if owner_change else None,
                         "_due": (day or dt.date.max).isoformat()})
    # AK-196: posting first: the soonest post is rewritten first, so the run's job limit and the day's AI cap go
    # to posts about to go out, never to next week's (10 Dec: far-ahead rewrites used the day's runs).
    jobs.sort(key=lambda j: (j["_due"], j["post"].get("post_id") or ""))
    return jobs


# ------------------------------------------------------------------ write ----
def task_text(job: dict, names: list[str]) -> str:
    p, b = job["post"], job["book"]
    c = p.get("copy") or {}
    rules = {k: v for k, v in C.RULES.get(p.get("platform"), {}).items()
             if k in ("title_max", "text_max", "needs_title", "max_hashtags")}
    if "max_hashtags" in rules:      # AK-131: the feels-human gate allows 4, fewer than Buffer's 5
        rules["max_hashtags"] = min(rules["max_hashtags"], FH.MAX_HASHTAGS)
    body = {
        "platform": p.get("platform"), "platform_limits": rules, "date": p.get("date"), "season": p.get("season"),
        "angle": p.get("angle"), "asset_type": R.fmt(p),
        "book": {"title": b.get("title"), "tagline": b.get("tagline")},
        "current_draft": {"hook": p.get("hook"), "title": p.get("title"), "text": p.get("text"),
                          "hashtags": p.get("hashtags"), "alt_text": c.get("alt_text"),
                          "on_screen_text": c.get("on_screen_text")},
        "notes_to_address": job["notes"],
        # AK-131: never reuse one of these hooks; the quality check blocks a repeated hook
        "hooks_already_used_on_this_platform": sorted({str(h.get("hook")) for h in job.get("feed") or []
                                                     if h.get("hook") and h.get("platform") == p.get("platform")
                                                     and h.get("post_id") != p.get("post_id")})[:25],
        # AK-200: the on-screen words already shown on this platform too, so the new ones are varied up front
        "on_screen_text_already_used_on_this_platform": sorted({
            str((h.get("copy") or {}).get("on_screen_text") or h.get("on_screen_text"))
            for h in job.get("feed") or []
            if ((h.get("copy") or {}).get("on_screen_text") or h.get("on_screen_text"))
            and h.get("platform") == p.get("platform") and h.get("post_id") != p.get("post_id")})[:25],
        "visual_files": names,
    }
    return (f"Write this post. First open each image in visual_files with the Read tool ({', '.join(names)}). "
            "Then write words that match exactly what is shown.\n\n" + json.dumps(body, ensure_ascii=False, indent=1))


URGENT_DAYS = 2     # AK-180: posting-critical: the rewrite of a post due within this many days runs at P1


def job_priority(post: dict, now: dt.datetime) -> int:
    """1 (posting-critical) for a post due within URGENT_DAYS, else the writer's usual class (2)."""
    try:
        due = dt.date.fromisoformat(str(post.get("date")))
    except ValueError:
        return 2
    from zoneinfo import ZoneInfo
    today = now.astimezone(ZoneInfo("America/Toronto")).date()
    return 1 if (due - today).days <= URGENT_DAYS else 2


def write_one(root: str, job: dict, now: dt.datetime, runner=None) -> dict:
    """-> {"status": ok|unavailable|capped|off, "answer", "why", "cost_usd"}"""
    p, b = job["post"], job["book"]
    asset = os.path.join(b["base"], p["asset_path"]) if b.get("base") and p.get("asset_path") else None
    if not asset or not os.path.isfile(asset):
        return {"status": "unavailable", "why": "the image or video file is missing; the writer can't see it"}
    tmp = tempfile.mkdtemp(prefix="ai_wvis_")
    try:
        files, prob = R.visual_files(asset, tmp)
        if prob:
            return {"status": "unavailable", "why": prob}
        kw = {"runner": runner} if runner else {}
        kw["priority"] = job_priority(p, now)     # AK-180: a rewrite for a post due within 2 days is P1
        res = AI.run_job(root, AGENT_ID, f"{p['post_id']}#v{job['round']}", BRIEF, task_text(job, list(files)),
                         SCHEMA, files=files, check=lambda a: problems(p, a, job.get("feed")), now=now,
                         fix=lambda a: tidy(p, a), **kw)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"status": res["status"], "answer": res.get("answer"), "why": res["why"], "cost_usd": res["cost_usd"],
            "attempts": res.get("attempts", 0)}


def store(root: str, job: dict, ans: dict, now: dt.datetime, rd: dict, by: str = VERSION) -> None:
    """The new words become the post's current version (revisions.json) and join its history."""
    p, b = job["post"], job["book"]
    pid = p["post_id"]
    tags = [str(t).lstrip("#") for t in ans["hashtags"]]
    revs = _read(b["revisions"], {}) or {}
    revs = revs if isinstance(revs, dict) else {}
    revs[pid] = {"title": ans["title"] or None, "text": ans["text"], "hashtags": tags, "hook": ans["hook"],
                 "alt_text": ans["alt_text"], "on_screen_text": ans["on_screen_text"],
                 "revised_at": _now_iso(now), "by": by, "version": job["round"]}
    _write(b["revisions"], revs)
    h = rd.setdefault(pid, {"book": b["slug"], "platform": p.get("platform"), "versions": [],
                            "original": {"hook": p.get("hook"), "title": p.get("title"), "text": p.get("text")}})
    h.setdefault("versions", [])
    h.setdefault("book", b["slug"])
    h.setdefault("platform", p.get("platform"))
    if not h["versions"]:                       # remember the template draft once, as written
        h["original"] = {"hook": p.get("hook"), "title": p.get("title"), "text": p.get("text"),
                         "hashtags": p.get("hashtags")}
    newp = dict(p, title=revs[pid]["title"], text=ans["text"], hashtags=tags)
    h["versions"].append({"v": job["round"], "at": _now_iso(now), "why": job["why"], "notes": job["notes"], "by": by,
                          "sha": R.post_sha(newp), "hook": ans["hook"], "title": ans["title"], "text": ans["text"],
                          "hashtags": tags, "alt_text": ans["alt_text"], "on_screen_text": ans["on_screen_text"],
                          "what_i_see": ans["what_i_see"], "changes": ans["changes"]})
    if job.get("owner_at"):
        h["owner_at_used"] = job["owner_at"]
    h["status"] = "awaiting_review"


# -------------------------------------------------------------------- run ----
LOCK_STALE_S = 1800


def _lock(root: str):
    """AK-131: one writer run at a time (the 07:30 go-live and the hourly AI run both call run()); both
    rewrite redrafts.json and revisions.json. A lock older than 30 minutes is from a killed run."""
    path = os.path.join(root, "data", "g6", "ai_writer.lock")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return path
        except FileExistsError:
            try:
                if _time.time() - os.path.getmtime(path) > LOCK_STALE_S:
                    os.remove(path)
                    continue
            except OSError:
                pass
            return None
    return None


def run(root: str, books: list[dict], rows: list[dict], now: dt.datetime, write: bool = True,
        runner=None, deadline: float | None = None, fresh: dict | None = None) -> dict:
    """books: [{"slug","title","tagline","posts" (revisions applied),"base","revisions"}].
    fresh: the reviewer's current verdicts (fresh_records); None = read them here (AK-131)."""
    lock = _lock(root) if write else None
    if write and lock is None:
        return {"stats": {"written": 0, "unavailable": 0, "capped": 0, "off": 0, "escalated": 0, "cost_usd": 0.0},
                "results": [], "redrafts": {}, "skipped": "another writer run is in progress"}
    try:
        if fresh is None:
            fresh = fresh_records(root, rows, now)
        return _run(root, books, rows, now, write, runner, deadline, fresh)
    finally:
        if lock:
            try:
                os.remove(lock)
            except OSError:
                pass


WRITE_BATCH = 5     # AK-200: posts written per AI call (the day's cap counts calls, so one call covers up to 5 posts)


def batch_schema(pids: list[str]) -> dict:
    item = dict(SCHEMA)
    item["required"] = ["post_id"] + list(SCHEMA["required"])
    item["properties"] = {"post_id": {"type": "string", "enum": list(pids)}} | SCHEMA["properties"]
    return {"type": "object", "additionalProperties": False, "required": ["posts"],
            "properties": {"posts": {"type": "array", "minItems": len(pids), "maxItems": len(pids), "items": item}}}


def batch_check(pids: list[str]):
    """Structure only: every post written exactly once. A post whose own words fail problems() is dropped from the
    batch afterwards (and gets template words, as when the AI is unavailable), so one bad item never costs the
    other posts a retry."""
    def check(a: dict) -> list[str]:
        got = [r.get("post_id") for r in a.get("posts") or [] if isinstance(r, dict)]
        miss = [x for x in pids if x not in got]
        dup = sorted({x for x in got if got.count(x) > 1})
        return ([f"no post written for {', '.join(miss[:3])}"] if miss else []) + (
            [f"written twice: {', '.join(dup[:3])}"] if dup else [])
    return check


def write_batch(root: str, jobs: list[dict], now: dt.datetime, runner=None) -> dict:
    """AK-200: several rewrites in ONE AI call. -> {post_id: result shaped like write_one's}. Each answer is tidied
    and must pass problems() on its own, against the feed plus the batch's earlier answers (no two posts in a
    batch share a hook)."""
    out: dict = {}
    tmp = tempfile.mkdtemp(prefix="ai_wvis_")
    try:
        files, parts, ready = {}, [], []
        for job in jobs:
            p, b = job["post"], job["book"]
            asset = os.path.join(b["base"], p["asset_path"]) if b.get("base") and p.get("asset_path") else None
            if not asset or not os.path.isfile(asset):
                out[p["post_id"]] = {"status": "unavailable", "attempts": 0,
                                     "why": "the image or video file is missing; the writer can't see it"}
                continue
            name = f"post_{len(ready) + 1}.jpg"
            prob = R.contact_sheet(asset, os.path.join(tmp, name))
            if prob:
                out[p["post_id"]] = {"status": "unavailable", "why": prob, "attempts": 0}
                continue
            files[name] = os.path.join(tmp, name)
            parts.append(f"### Post {len(ready) + 1}: post_id {p['post_id']}\n" + task_text(job, [name]).split("\n\n", 1)[1])
            ready.append(job)
        if not ready:
            return out
        pids = [j["post"]["post_id"] for j in ready]
        task = (f"This job holds {len(ready)} separate posts. Write EACH one on its own, exactly as you would write a "
                "single post: same rules, its own picture. For each post first open its image with the Read tool (a "
                "video's start, middle and end frames sit side by side in that image, left to right). No two posts "
                "in this job may share a hook or on-screen words, and none may reuse a hook or on-screen words "
                "listed for its platform. Answer with one post per entry in `posts`, each carrying its post_id."
                "\n\n" + "\n\n".join(parts))
        kw = {"runner": runner} if runner else {}
        prio = min(job_priority(j["post"], now) for j in ready)
        res = AI.run_job(root, AGENT_ID, f"batch{len(ready)}:{pids[0]}#v{ready[0]['round']}", BRIEF, task,
                         batch_schema(pids), files=files, check=batch_check(pids), now=now, priority=prio,
                         max_turns=len(ready) + 3, **kw)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    share = round(float(res.get("cost_usd") or 0) / len(ready), 6)
    if not res["ok"]:
        for j in ready:
            out[j["post"]["post_id"]] = {"status": res["status"], "why": res["why"], "cost_usd": share,
                                         "attempts": res.get("attempts", 0)}
        return out
    by_id = {r["post_id"]: {k: v for k, v in r.items() if k != "post_id"} for r in res["answer"]["posts"]}
    seen: list[dict] = []
    for j in ready:
        p = j["post"]
        ans = by_id[p["post_id"]]
        try:
            ans = tidy(p, ans)
        except Exception:  # noqa: BLE001 - an untidy answer is still checked below
            pass
        errs = problems(p, ans, (j.get("feed") or []) + seen)
        if errs:
            out[p["post_id"]] = {"status": "invalid", "why": "; ".join(errs[:3]), "cost_usd": share,
                                 "attempts": res.get("attempts", 0)}
            continue
        seen.append({"post_id": p["post_id"], "platform": p.get("platform"), "hook": ans.get("hook"),
                     "copy": {"text": ans.get("text"), "on_screen_text": ans.get("on_screen_text")}})
        out[p["post_id"]] = {"status": "ok", "answer": ans, "why": "", "cost_usd": share,
                             "attempts": res.get("attempts", 0)}
    return out


def _ai_ready(job: dict, cfg: dict) -> bool:
    return cfg["enabled"] and (job["round"] <= MAX_ROUNDS or job["why"] == "owner_change")


def _run(root: str, books: list[dict], rows: list[dict], now: dt.datetime, write: bool,
         runner, deadline: float | None, fresh: dict) -> dict:
    cfg, _ = AI.config(root)
    rd = _read(redrafts_path(root), {}) or {}
    rd = rd if isinstance(rd, dict) else {}
    stats = {"written": 0, "unavailable": 0, "capped": 0, "off": 0, "escalated": 0, "template": 0, "replaced": 0,
             "cost_usd": 0.0}
    limit = int((cfg.get("max_jobs_by_agent") or {}).get(AGENT_ID, cfg["max_jobs_per_run"]))
    revs_log = latest_reviews(root)             # sync each post's status with the reviewer's latest verdict
    for b in books:
        for p in b["posts"]:
            h = rd.get(p.get("post_id"))
            if not h or not h.get("versions") or h.get("status") in ("escalated", "withdrawn"):
                continue
            rec = revs_log.get((p["post_id"], R.post_sha(p)))
            if rec and h["versions"][-1].get("sha") == R.post_sha(p):
                h["status"] = {"approve": "approved", "revise": "revise", "reject": "rejected"}.get(
                    rec.get("verdict"), h.get("status"))
                h["versions"][-1]["review"] = {"verdict": rec.get("verdict"), "reasons": rec.get("reasons"),
                                               "escalate": rec.get("escalate"), "at": rec.get("at")}
    calls, results = 0, []
    try:                                        # AK-131: what the new words must not repeat
        import g6_content_writer as W
        feed = W.feed_history(root, now)
    except Exception:  # noqa: BLE001 - without it the reviewer still checks repeats afterwards
        feed = []
    today = now.astimezone(C.TZ).date()
    jobs = plan(root, books, rows, fresh, now)
    pre: dict = {}                              # AK-200: answers from a batch call, by post_id
    for idx, job in enumerate(jobs):
        pid = job["post"]["post_id"]
        job["feed"] = feed
        h = rd.get(pid) or {}
        ai_round = job["round"] <= MAX_ROUNDS or job["why"] == "owner_change"
        if ai_round and not cfg["enabled"]:
            stats["off"] += 1
        elif ai_round and pid not in pre and (not write or calls >= limit
                                              or (deadline is not None and _time.monotonic() >= deadline)):
            day = post_day(pid) or _day(job["post"].get("date"))
            if not write or job["why"] == "page_aware_first" or (day and day > today + dt.timedelta(days=SOON_DAYS)):
                results.append({"post_id": pid, "status": "deferred"})      # AK-78: out of time this run
                continue
        elif ai_round:
            if pid not in pre:
                chunk = [job] + [j for j in jobs[idx + 1:] if _ai_ready(j, cfg)][:WRITE_BATCH - 1]
                for j in chunk:
                    j["feed"] = feed
                if len(chunk) == 1:
                    pre[pid] = write_one(root, job, now, runner)
                else:
                    pre.update(write_batch(root, chunk, now, runner))
                calls += any(pre.get(j["post"]["post_id"], {}).get("attempts", 0) > 0 for j in chunk)
            r = pre.pop(pid, None) or {"status": "unavailable", "why": "not answered in its batch", "attempts": 0}
            stats["cost_usd"] += float(r.get("cost_usd") or 0)
            if r["status"] == "ok":
                store(root, job, r["answer"], now, rd)
                stats["written"] += 1
                ans = r["answer"]           # AK-200: later rewrites this run must not repeat these words either
                feed = [x for x in feed if x.get("post_id") != pid] + [dict(
                    job["post"], hook=ans.get("hook"), text=ans.get("text"),
                    copy={"text": ans.get("text"), "on_screen_text": ans.get("on_screen_text")})]
                results.append({"post_id": pid, "status": "ok", "round": job["round"], "for": job["why"]})
                continue
            stats["capped" if r["status"] == "capped" else "off" if r["status"] == "off" else "unavailable"] += 1
            h = rd.setdefault(pid, {"versions": []})
            h["last_error"] = {"at": _now_iso(now), "why": r["why"]}
            results.append({"post_id": pid, "status": r["status"], "why": r.get("why"), "round": job["round"],
                            "for": job["why"]})
        if not write or job["why"] == "page_aware_first":
            continue        # a first template draft not yet reviewed keeps its words until the reviewer sees them
        # AK-138: the AI is limited (off, capped, unavailable, out of time for a post due soon) or has
        # failed MAX_ROUNDS times: the template writer drafts fresh words under the current rules. Never
        # escalated to the owner and never left held. Twice failed as a template too: withdrawn, so the
        # day's slot is re-planned with another picture (replan_formats) instead of staying a gap.
        rd[pid] = h = rd.get(pid) or h
        if int(h.get("template_tries") or 0) >= MAX_TEMPLATE_TRIES:
            ok, msg = withdraw(root, {"post_ids": [pid]}, rd, now, by="AK-138",
                               why=f"{MAX_TEMPLATE_TRIES} template redrafts were still sent back; the slot is re-planned")
            stats["replaced"] += ok
            results.append({"post_id": pid, "status": "withdrawn" if ok else "kept", "why": msg})
            continue
        import g6_content_writer as TW
        ans, probs = TW.fresh_words(job["book"], job["post"], feed,
                                    check=lambda a, _p=job["post"]: problems(_p, a, feed))
        if ans:
            store(root, job, ans, now, rd, by=TEMPLATE_VERSION)
            h = rd[pid]
            h["template_tries"] = int(h.get("template_tries") or 0) + 1
            h.pop("escalated_at", None)
            stats["template"] += 1
            results.append({"post_id": pid, "status": "template", "round": job["round"], "for": job["why"]})
            feed = [x for x in feed if x.get("post_id") != pid] + [dict(job["post"], hook=ans["hook"],
                                                                       text=ans["text"], copy={"text": ans["text"]})]
        elif probs and str(probs[0]).startswith(TW.CANNOT):
            h["last_error"] = {"at": _now_iso(now), "why": probs[0]}        # a broken book: kept and said
            results.append({"post_id": pid, "status": "kept", "why": probs[0]})
        else:
            ok, msg = withdraw(root, {"post_ids": [pid]}, rd, now, by="AK-138",
                               why="no wording passes the current rules: " + "; ".join(probs[:2]))
            stats["replaced"] += ok
            results.append({"post_id": pid, "status": "withdrawn" if ok else "kept", "why": msg, "problems": probs})
    stats["cost_usd"] = round(stats["cost_usd"], 4)
    out = {"stats": stats, "results": results, "redrafts": rd}
    if write:
        _write(redrafts_path(root), rd)
        write_state(root, out, now)
    return out


# ------------------------------------------------------------ state/needs ----
def esc_need_id(pid: str) -> str:
    return f"{ESC_NEED}-" + re.sub(r"[^a-z0-9]+", "-", str(pid).lower()).strip("-")


def _day(v) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def post_day(pid: str) -> dt.date | None:
    m = re.search(r":(\d{4}-\d{2}-\d{2})(?::|$)", str(pid))
    try:
        return dt.date.fromisoformat(m.group(1)) if m else None
    except ValueError:
        return None


def default_due(pid: str, now: dt.datetime) -> dt.datetime:
    """Noon (Toronto) the day before the post, but never later than the usual two-day window."""
    day = post_day(pid)
    due = now + dt.timedelta(hours=D.VETO_H)
    if day:
        from zoneinfo import ZoneInfo
        noon_before = dt.datetime.combine(day - dt.timedelta(days=1), dt.time(12), tzinfo=ZoneInfo("America/Toronto"))
        due = min(due, noon_before)
    return due


def needs_items(rd: dict, now: dt.datetime | None = None, prev: list | None = None, root: str | None = None) -> list[dict]:
    """AK-108 (only money depends on the owner): each post the writer and editor couldn't agree on becomes a default,
    'We'll withdraw that post on <date> unless you say no'. Only if she says no does the old pick-the-words card
    come back, because then she has chosen to look at it herself."""
    esc = {pid: h for pid, h in rd.items() if isinstance(h, dict) and h.get("status") == "escalated"}
    if not esc:
        return []
    now = now or dt.datetime.now(dt.timezone.utc)
    items, picks = [], {}
    for pid in sorted(esc):
        nid = esc_need_id(pid)
        if root is not None and D.vetoed(root, nid):
            picks[pid] = esc[pid]
            continue
        if root is not None and D.in_force(root, nid):
            continue                              # fired; withdraw() already marked it (or will on retry)
        items.append(D.card(AGENT_ID, nid, f"withdraw the post {pid} (the AI writer and the AI editor never agreed on "
                                           "its words), so nothing half-checked goes out",
                            action="withdraw_post", now=now, prev=prev, due=default_due(pid, now),
                            why=f"After {MAX_ROUNDS} AI rewrites the editor still asked for changes. Both versions "
                                "are in data/g6/redrafts.json. Reply no if you'd rather pick the words yourself.",
                            ticket=TICKET, blocks=[AGENT_ID, "g6_content_reviewer"], task="marketing-review",
                            post_ids=[pid]))
    if not picks:
        return items
    esc = picks
    return items + [{"id": ESC_NEED,
             "what": f"Pick the words for {len(esc)} post(s) the AI writer and the AI editor couldn't agree on",
             "where": "data/g6/redrafts.json (both versions per post); reply '[post_id] Approved' or "
                      "'[post_id] Change: <your words>'",
             "why": f"After {MAX_ROUNDS} AI rewrites the editor still asked for changes",
             "when": "before " + min(str(pid.split(":")[2]) if pid.count(":") >= 2 else "?" for pid in esc),
             "effort": f"{max(1, 2 * len(esc))} min", "blocks": [AGENT_ID, "g6_content_reviewer"],
             "ticket": TICKET, "kind": "approval", "task": "marketing-review", "post_ids": sorted(esc)[:30]}]


def write_state(root: str, out: dict, now: dt.datetime) -> None:
    """Merge the AI stage into the Content Writer's own state and needs (the template stage keeps them)."""
    sp = os.path.join(root, "data", "state", f"{AGENT_ID}.json")
    st = _read(sp, {}) or {}
    st = st if isinstance(st, dict) else {}
    rd = out["redrafts"]
    versions = sum(len(h.get("versions") or []) for h in rd.values())
    by_status: dict[str, int] = {}
    for h in rd.values():
        by_status[h.get("status") or "?"] = by_status.get(h.get("status") or "?", 0) + 1
    usage = AI.write_summary(root, now)
    st.setdefault("agent_id", AGENT_ID)
    st.setdefault("name", "Content Writer")
    st.setdefault("group", "G6")
    st.update({
        "uses_ai": versions > 0, "kind": "AI" if versions else st.get("kind", "code"),
        "ai_what": ("language model (Claude, headless) rewrites each post to match its picture and redrafts "
                    "what the AI editor sends back; templates make the first draft" if versions else
                    "code (templates): AI stage has not written a version yet"),
        "ai_run": {"at": _now_iso(now), **out["stats"], "versions_total": versions, "posts": by_status,
                   "max_rounds": MAX_ROUNDS, "brief": "docs/agents/g6_content_writer.md", "version": VERSION,
                   "ticket": TICKET},
        "ai_usage": {k: usage[k] for k in ("today", "cap", "by_agent_today", "billing")},
    })
    s = out["stats"]
    note = (f"AI writer: {s['written']} new version(s) this run, {versions} in all; "
            f"{by_status.get('escalated', 0)} left unsent after {MAX_ROUNDS} rounds without agreement "
            "(not sent, not asked of you)")
    if s["unavailable"] or s["capped"]:
        note += f"; {s['unavailable'] + s['capped']} couldn't be written (AI unavailable or cap)"
    if s.get("template") or s.get("replaced"):     # AK-138
        note += (f"; template writer redrafted {s.get('template', 0)} held post(s) under the current rules"
                 + (f", {s['replaced']} withdrawn for re-planning (no wording passed)" if s.get("replaced") else ""))
    base_reason = str(st.get("reason") or "").split(" | AI writer:")[0]
    st["reason"] = (base_reason + " | " + note) if base_reason else note
    outs = [o for o in st.get("outputs") or [] if o.get("path") != "data/g6/redrafts.json"]
    st["outputs"] = outs + [{"label": "AI rewrites (all versions)", "path": "data/g6/redrafts.json", "kind": "json"}]
    _write(sp, st)
    np_ = os.path.join(root, "data", "needs", f"{AGENT_ID}.json")
    cur = _read(np_, []) or []
    cur = [i for i in cur if isinstance(i, dict) and not str(i.get("id", "")).startswith(NEED_PREFIX)]
    prev = [i for i in (_read(np_, []) or []) if isinstance(i, dict) and str(i.get("id", "")).startswith(NEED_PREFIX)]
    items = needs_items(rd, now, prev, root)
    items, _rows, d_acted = D.run(root, AGENT_ID, items, lambda it: withdraw(root, it, rd, now), now)
    fa.record(root, d_acted)
    mine, acted = fa.settle(root, AGENT_ID, items)
    fa.record(root, acted)
    _write(np_, cur + mine)
    if _rows:
        _write(redrafts_path(root), rd)


def withdraw(root: str, item: dict, rd: dict, now: dt.datetime, by: str = "AK-108 default",
             why: str = "the AI writer and the AI editor never agreed on its words; the owner did not say no"
             ) -> tuple[bool, str]:
    """The default fired: mark the post withdrawn in its book's posts.json (never sent, never reviewed again).
    A post still queued with a platform is left alone and the default fails (it stays visible). A post that
    already went out (sent) can't be withdrawn, so the default is spent: it closes, saying so. Before 24 Nov
    that case failed too, and one card retried 44 times on the owner's dashboard for a post sent on 19 Nov."""
    pid = (item.get("post_ids") or [None])[0]
    if not pid:
        return False, "the card names no post"
    slug = str(pid).split(":")[0]
    import g6_golive as G
    book = next((b for b in G.find_books(root) if b["slug"] == slug), None)
    if not book:
        return False, f"no posts.json for book {slug!r}"
    doc = _read(book["posts"], None)
    if not isinstance(doc, dict) or not isinstance(doc.get("posts"), list):
        return False, f"{book['posts']} is unreadable; nothing withdrawn"
    post = next((x for x in doc["posts"] if isinstance(x, dict) and x.get("post_id") == pid), None)
    if post is None:
        return False, f"{pid} is not in {os.path.basename(book['posts'])}"
    ledger, _ = R._ledger(root)
    st = (ledger.get(pid) or {}).get("status")
    if st == "sent":
        rd.setdefault(pid, {"versions": []})["status"] = "sent"
        return True, f"{pid} already went out, so there is nothing to withdraw; card closed"
    if st and st not in ("planned",) + C.REPLANNABLE:
        return False, f"{pid} is already with a platform ({st}); left alone"
    if post.get("status") != "withdrawn":
        post.update(status="withdrawn", withdrawn_at=_now_iso(now), withdrawn_by=by, withdrawn_why=why)
        _write(book["posts"], doc)
    h = rd.setdefault(pid, {"versions": []})
    h["status"] = "withdrawn"
    h["withdrawn_at"] = _now_iso(now)
    return True, f"{pid} withdrawn in {os.path.relpath(book['posts'], root)}"


# -------------------------------------------------------------------- CLI ----
def load_books(root: str, slug: str | None = None) -> list[dict]:
    import g6_golive as G
    out = []
    for b in G.find_books(root):
        if slug and b["slug"] != slug:
            continue
        doc = _read(b["posts"], {}) or {}
        posts = [p for p in (doc.get("posts") or []) if isinstance(p, dict)] if isinstance(doc, dict) else []
        G.apply_revisions(posts, _read(b["revisions"], {}) or {})
        m = _read(b["manifest"], {}) or {}
        out.append({**b, "posts": posts, "base": os.path.dirname(b["manifest"]),
                    "tagline": (m.get("book") or {}).get("tagline")})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run", "status"])
    ap.add_argument("--root", default=REPO)
    ap.add_argument("--book")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    now = dt.datetime.now(dt.timezone.utc)
    rows = fa.load(a.root)["rows"]
    books = load_books(a.root, a.book)
    if a.cmd == "status":
        for j in plan(a.root, books, rows):
            print(f"round {j['round']} {j['why']:18} {j['post']['post_id']}")
        return 0
    out = run(a.root, books, rows, now, write=not a.dry_run)
    for r in out["results"]:
        print(f"{r['status']:11} {r['post_id']} {r.get('why') or ''}")
    print(json.dumps(out["stats"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
