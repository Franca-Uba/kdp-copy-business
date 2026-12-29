#!/usr/bin/env python3
"""G6 go-live gates (AK-54): marketing starts by itself, but only safely.

Part of the G6 Coordinator (same agent id, same state and needs files). Two gates must
both be open before a post can reach Buffer:

  live gate      a book is live only when it has a real Amazon link or ASIN, given by
                 the owner as an answer to its "paste the Amazon link" ask. A KDP submission
                 is NOT live (it sits "In review" with no Amazon page). The first time a
                 book is seen live, it is stored once: out/<book>/live.json, the marketing
                 manifest's book.amazon_url, the rank sampler's our_titles table
                 (data/archive.db, sampled first as is_ours) and the website's
                 "See it on Amazon" button (g6_brand_site set-amazon-url + deploy).
  approval gate  a post is sendable only if the owner approved it in the AK-51 gallery:
                 "[post_id] Approved", or the whole week ("done" on the week ask). A
                 "[post_id] Change: ..." answer holds that post and hands her words to the
                 Content Writer side (data/g6/change_requests.json); the rewrite is stored
                 with `revise`. An approval is tied to the text it approved: if the text
                 changes afterwards, the new words are judged again (AK-138: by the reviewer
                 and the veto window while the owner-OK gate is off; never by the owner).
                 AK-57 alternative (approval by exception): a post the independent Content
                 Reviewer approved, with no escalation, whose veto window has passed with no
                 "[post_id] Stop" from the owner (g6_content_reviewer.release). Her explicit
                 answer always wins; "Stop" holds a post at any time before it is sent.

  python tools/agents/g6_golive.py daily [--mock --root <temp>] [--dry-run] [--no-site]
  python tools/agents/g6_golive.py status
  python tools/agents/g6_golive.py perf   [--mock --root <temp>]   # "KDP Performance Reader" task
  python tools/agents/g6_golive.py revise <book-slug> <post_id> --text-file f.txt [--title "..."]

`daily` is what the "KDP Marketing coordinator" scheduled task runs
(tools/install_marketing_schedule.ps1). The PAUSE file, halts, pacing and Buffer's queue
cap are the Coordinator's own and unchanged.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys

AGENTS_DIR = os.path.dirname(os.path.abspath(__file__))
TOOLS_DIR = os.path.dirname(AGENTS_DIR)
REPO = os.path.dirname(TOOLS_DIR)
for _p in (AGENTS_DIR, TOOLS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import owner_answers as fa  # noqa: E402
import g6_content_reviewer as R  # noqa: E402
import g6_content_writer_ai as W  # noqa: E402
import g6_coordinator as C  # noqa: E402
import g6_publishers as P  # noqa: E402

AGENT_ID = C.AGENT_ID
TICKET = "AK-54"
WEEK_NEED = "g6_content_writer-approve-week-1"     # the AK-51 gallery's ask (Content Writer owns it)
# Asks whose answer is a book's Amazon link. Book 1's was written by the lead session (AK-43);
# every book also has our own ask, shown only while that one isn't open.
LINK_NEEDS = {"cottagecore-kitchen": ["g0_lead_session-book1-asin"]}
WEEK_DAYS = 7

# ------------------------------------------------------------ the link -----
TLDS = r"com|ca|co\.uk|de|fr|it|es|nl|se|pl|com\.au|co\.jp|com\.mx|com\.br|in|ie|com\.be"
URL_RE = re.compile(r"https?://(?:www\.|smile\.)?amazon\.(" + TLDS + r")(?=[/?#])[^\s<>\"']*?"
                    r"/(?:dp|gp/product|gp/aw/d)/([A-Za-z0-9]{10})(?![A-Za-z0-9])", re.I)
ANY_AMAZON_RE = re.compile(r"https?://(?:[\w-]+\.)*amazon\.[a-z.]+[^\s]*", re.I)
SHORT_RE = re.compile(r"https?://(?:amzn\.to|a\.co|amzn\.eu)/\S+", re.I)
BARE_RE = re.compile(r"(?<![A-Za-z0-9])(B0[A-Z0-9]{8}|\d{9}[\dX])(?![A-Za-z0-9])")


def isbn10_ok(s: str) -> bool:
    if not re.fullmatch(r"\d{9}[\dX]", s):
        return False
    return sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(s)) % 11 == 0


def asin_ok(a: str) -> bool:
    """A paperback's ASIN is its ISBN-10 (checksum must hold); other ASINs are B0 + 8."""
    return bool(re.fullmatch(r"B0[A-Z0-9]{8}", a)) and any(c.isdigit() for c in a[2:]) or isbn10_ok(a)


def parse_link(text: str) -> dict:
    """{'ok': True, 'asin', 'url', 'marketplace'} or {'ok': False, 'why'}. Never raises."""
    t = str(text or "")
    m = URL_RE.search(t)
    if m:
        asin = m.group(2).upper()
        if not asin_ok(asin):
            return {"ok": False, "why": f"the link's product code {asin} is not a valid ASIN"}
        tld = m.group(1).lower()
        return {"ok": True, "asin": asin, "marketplace": f"amazon.{tld}",
                "url": f"https://www.amazon.{tld}/dp/{asin}"}
    if SHORT_RE.search(t):
        return {"ok": False, "why": "that is a short link; paste the full Amazon page address"}
    if ANY_AMAZON_RE.search(t):
        return {"ok": False, "why": "that Amazon address has no product code (/dp/...) in it"}
    for cand in BARE_RE.findall(t.upper()):
        if asin_ok(cand):
            return {"ok": True, "asin": cand, "marketplace": "amazon.com",
                    "url": f"https://www.amazon.com/dp/{cand}"}
    if re.search(r"(?<!\d)97[89]\d{10}(?!\d)", re.sub(r"[-\s]", "", t)):
        return {"ok": False, "why": "that is an ISBN-13, which exists before the book is live; "
                                    "paste the Amazon page address instead"}
    return {"ok": False, "why": "no Amazon link or ASIN in it"}


# ------------------------------------------------------------ helpers ------
def _now_iso(now: dt.datetime) -> str:
    return P.now_iso(now)


def _read(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def own_link_need(slug: str) -> str:
    return f"{AGENT_ID}-{slug}-amazon-link"


def find_books(root: str) -> list[dict]:
    """Books with a marketing manifest and drafted posts (out/<slug>/marketing/...)."""
    out = []
    for mpath in sorted(glob.glob(os.path.join(root, "out", "*", "marketing", "manifest.json"))):
        mdir = os.path.dirname(mpath)
        posts = os.path.join(mdir, "posts", "posts.json")
        if not os.path.isfile(posts):
            continue
        m = _read(mpath, {}) or {}
        slug = (m.get("book") or {}).get("slug") or os.path.basename(os.path.dirname(mdir))
        out.append({"slug": slug, "title": (m.get("book") or {}).get("title") or slug,
                    "manifest": mpath, "posts": posts,
                    "revisions": os.path.join(mdir, "posts", "revisions.json"),
                    "live_file": os.path.join(root, "out", slug, "live.json")})
    return out


def submitted_on(root: str, title: str) -> str | None:
    titles, _ = C.published_books(root)
    if title not in titles:
        return None
    try:
        import slot_ledger as SL
        from pathlib import Path
        ents, _ = SL.load(Path(root) / "data" / "slot_ledger.jsonl")
        hits = [e for e in SL.live(ents) if e.get("title") == title and e["kind"] in ("publish", "submit")]
        return str(hits[0].get("at") or hits[0].get("recorded_at") or "")[:10] or None
    except Exception:  # noqa: BLE001  (a date is only decoration)
        return None


# ----------------------------------------------------------- live gate -----
def live_gate(root: str, book: dict, rows: list[dict]) -> dict:
    """Is this book live? Reads live.json, else the owner's answers to its link asks."""
    rec = _read(book["live_file"])
    if isinstance(rec, dict) and rec.get("asin") and asin_ok(str(rec["asin"])) and \
            str(rec.get("url", "")).startswith("https://www.amazon."):
        return {"live": True, "asin": rec["asin"], "url": rec["url"], "since": rec.get("since"),
                "stored": True, "rec": rec}
    needs = LINK_NEEDS.get(book["slug"], []) + [own_link_need(book["slug"])]
    answers = [r for r in rows if r.get("need_id") in needs]
    for r in reversed(answers):                       # newest first
        p = parse_link(r.get("text"))
        if p["ok"]:
            return {"live": True, "asin": p["asin"], "url": p["url"], "since": r.get("at"),
                    "marketplace": p["marketplace"], "stored": False, "from_need": r["need_id"]}
    out = {"live": False, "submitted_on": submitted_on(root, book["title"])}
    if answers:
        last = answers[-1]
        out["bad_reply"] = {"need_id": last["need_id"], "at": last.get("at"),
                            "text": str(last.get("text") or "")[:120], "why": parse_link(last.get("text"))["why"]}
    return out


def register_asin(root: str, asin: str, title: str, launched: str | None) -> None:
    """Same row the Outcome Sampler's `register` writes; sample_archive.py samples it first."""
    db = os.path.join(root, "data", "archive.db")
    os.makedirs(os.path.dirname(db), exist_ok=True)
    con = sqlite3.connect(db)
    try:
        with con:
            con.execute("CREATE TABLE IF NOT EXISTS our_titles (asin TEXT PRIMARY KEY, isbn TEXT, title TEXT, "
                        "format TEXT, launched_on TEXT, added_at TEXT NOT NULL, source TEXT)")
            con.execute("INSERT INTO our_titles (asin,isbn,title,format,launched_on,added_at,source) "
                        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(asin) DO UPDATE SET "
                        "title=COALESCE(excluded.title,title), launched_on=COALESCE(launched_on,excluded.launched_on)",
                        (asin, asin if isbn10_ok(asin) else None, title, "paperback", launched,
                         dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "g6_golive AK-54"))
    finally:
        con.close()


def site_steps(root: str, slug: str, url: str, runner=subprocess.run) -> str:
    """The website's buy button. AK-114: add-book puts the book on the site if it isn't there yet (17 Nov:
    Toadstool Hollow went live but books.json had no entry, so set-amazon-url failed and the site never showed
    it), then deploy, then a real fetch of the live page proves it: page 200, its Amazon link, its cover 200."""
    script = os.path.join(root, "tools", "agents", "g6_brand_site.py")
    if not os.path.isfile(script):
        script = os.path.join(AGENTS_DIR, "g6_brand_site.py")
    py = sys.executable.replace("pythonw.exe", "python.exe")
    for args in (["add-book", slug, url, "--root", root], ["deploy", "--root", root], ["verify-book", slug, url]):
        r = runner([py, script, *args], cwd=root, capture_output=True, text=True, timeout=900)
        if r.returncode != 0:
            tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-1:] or ["no output"]
            return f"failed at {args[0]}: {tail[0][:200]}"
    return "deployed"   # only once verify-book saw the live page with its link and cover


def store_live(root: str, book: dict, gate: dict, now: dt.datetime, site: bool = True,
               runner=subprocess.run) -> dict:
    """Store a live book once; each step is retried on later runs until it succeeds."""
    rec = gate.get("rec") or {"schema": "g6.live/v1", "slug": book["slug"], "title": book["title"],
                              "asin": gate["asin"], "url": gate["url"], "since": gate.get("since"),
                              "source": gate.get("from_need"), "recorded_at": _now_iso(now), "steps": {}}
    steps = rec.setdefault("steps", {})
    if steps.get("manifest") != "ok":
        m = _read(book["manifest"])
        if isinstance(m, dict) and isinstance(m.get("book"), dict):
            m["book"]["amazon_url"] = rec["url"]
            P.atomic_write_json(book["manifest"], m)
            steps["manifest"] = "ok"
        else:
            steps["manifest"] = "manifest unreadable"
    if steps.get("sampler") != "ok":
        try:
            register_asin(root, rec["asin"], book["title"], str(rec.get("since") or "")[:10] or None)
            steps["sampler"] = "ok"
        except sqlite3.Error as e:
            steps["sampler"] = f"failed: {e}"
    if site and steps.get("site") != "deployed":
        try:
            steps["site"] = site_steps(root, book["slug"], rec["url"], runner)
        except (OSError, subprocess.SubprocessError) as e:
            steps["site"] = f"failed: {e}"
    if steps.get("listing_kit") != "ok":   # AK-95: A+ images, bios, keyword audit, the owner's steps
        steps["listing_kit"] = listing_kit_step(root, book["slug"])
    P.atomic_write_json(book["live_file"], rec)
    return rec


def listing_kit_step(root: str, slug: str) -> str:
    """Build out/<slug>/listing-kit once the book is live; retried next run until it is 'ok'."""
    try:
        import g5_listing_kit as LK
        r = LK.build(root, slug)
        LK.write_status(root, [r])
        return "ok" if r["result"] == "OK" else f"failed: {r['reason']}"[:300]
    except Exception as e:  # noqa: BLE001 - the kit must never stop marketing
        return f"failed: {type(e).__name__}: {e}"[:300]


# ------------------------------------------------- date week 1 from live ----
LIVE_START_LAG_DAYS = 1   # week 1 starts the day after the book went live (see anchor_to_live)


def _local_day(iso) -> dt.date | None:
    try:
        t = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        return None
    return t.astimezone(C.TZ).date()


def _iso_day(s) -> bool:
    try:
        dt.date.fromisoformat(str(s))
        return True
    except ValueError:
        return False


def anchor_to_live(book: dict, gate: dict, doc: dict, posts: list[dict], ledger: dict,
                   now: dt.datetime, write: bool) -> dict | None:
    """Move a book's drafted plan so week 1 starts the day after it went live, once.

    The drafts were dated from a guessed go-live day. Once the book is live (KDP's
    "published" email -> live.json, or the owner's pasted link), every post `date` (a
    "not before" floor; the planner still applies per-day caps) shifts by the same number of
    days, so order and spacing are kept. Start = live day + 1, or today if that has passed:
    the KDP email can arrive any time of day, and the next morning gives the 18:30 run, the
    site deploy and the Amazon listing a night to settle, while being deterministic from the
    live date (the next-07:30 rule depends on when this happens to run).
    post_ids, words and approvals are untouched (approvals pin title+text+hashtags only).
    Never moves a plan twice (`rescheduled` marker) or once any of its posts reached the
    ledger. Returns what was done, or None when not applicable."""
    if not gate.get("live") or not posts or not isinstance(doc, dict):
        return None
    if doc.get("rescheduled"):
        return None
    if any(r.get("book_slug") == book["slug"] for r in ledger.values()):
        return None
    dates = []
    for p in posts:
        try:
            dates.append(dt.date.fromisoformat(str(p.get("date"))))
        except ValueError:
            return {"moved": False, "why": f"post {p.get('post_id')} has no valid date; plan left as drafted"}
    live_day, src = _local_day(gate.get("since")), "since"
    if live_day is None:   # live.json without a usable date: the day we first saw it live
        live_day, src = _local_day((gate.get("rec") or {}).get("recorded_at")), "recorded_at"
    if live_day is None:
        live_day, src = now.astimezone(C.TZ).date(), "first seen live"
    start = max(live_day + dt.timedelta(days=LIVE_START_LAG_DAYS), now.astimezone(C.TZ).date())
    shift = (start - min(dates)).days
    for p in posts:
        p["date"] = (dt.date.fromisoformat(str(p["date"])) + dt.timedelta(days=shift)).isoformat()
    mark = {"by": "g6_golive anchor_to_live", "at": _now_iso(now), "live_day": live_day.isoformat(),
            "live_day_from": src, "start": start.isoformat(), "shift_days": shift}
    if write:
        doc["rescheduled"] = mark          # posts are doc's own dicts, already moved in place
        P.atomic_write_json(book["posts"], doc)
        bpath = os.path.join(os.path.dirname(book["posts"]), "brief.json")
        brief = _read(bpath)
        if isinstance(brief, dict) and not brief.get("rescheduled"):
            for s in brief.get("slots") or []:
                if isinstance(s, dict) and s.get("date"):
                    try:
                        s["date"] = (dt.date.fromisoformat(str(s["date"])) + dt.timedelta(days=shift)).isoformat()
                    except ValueError:
                        pass
            if brief.get("start"):
                brief["start"] = start.isoformat()
            brief["rescheduled"] = mark
            P.atomic_write_json(bpath, brief)
    return {"moved": True, **mark}


# ------------------------------------------------------- approval gate -----
def text_sha(p: dict) -> str:
    blob = json.dumps([p.get("title") or "", p.get("text") or "", sorted(p.get("hashtags") or [])],
                      ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def apply_revisions(posts: list[dict], revs: dict) -> None:
    """A rewrite after a "Change:" answer replaces the draft's words (flat fields and copy)."""
    for p in posts:
        r = revs.get(p.get("post_id")) if isinstance(revs, dict) else None
        if not isinstance(r, dict):
            continue
        for k in ("title", "text", "hashtags"):
            if k in r:
                p[k] = r[k]
                if isinstance(p.get("copy"), dict):
                    p["copy"][k] = r[k]
        if r.get("hook"):                        # AK-60: the AI writer's version also sets these
            p["hook"] = r["hook"]
        for k in ("alt_text", "on_screen_text"):
            if k in r and isinstance(p.get("copy"), dict):
                p["copy"][k] = r[k]
        p["revised_at"] = r.get("revised_at")


def approvals(root: str, slug: str, posts: list[dict], rows: list[dict], now: dt.datetime,
              memory: dict, gate_off: bool | None = None) -> dict:
    """post_id -> {"ok": bool, "why": str}. `memory` (data/g6/approvals.json) pins each
    approval to the text it approved; it is updated in place.

    AK-138: with the owner-OK gate off (AK-107, the default), words that changed after her OK are
    never parked "waiting for your fresh approval": the verdict stays (stale / revised / change) so
    daily() hands them to the reviewer and the veto window, and the reason says that."""
    if gate_off is None:
        gate_off = not R.config(root)[0]["owner_ok_gate"]
    again = (lambda ask: "rewritten; the reviewer checks the new words") if gate_off else (lambda ask: ask)
    rv = R.post_answers(rows)          # gallery + AK-57 cards; '*' only from the week card
    week = rv.get("*")
    dates = sorted(str(p.get("date")) for p in posts if _iso_day(p.get("date")))
    week_end = (dt.date.fromisoformat(dates[0]) + dt.timedelta(days=WEEK_DAYS - 1)).isoformat() if dates else None
    out = {}
    for p in posts:
        pid = p.get("post_id")
        if not pid:
            continue
        own = rv.get(pid)
        in_week = bool(week and week_end and str(p.get("date") or "9999") <= week_end)
        cands = [x for x in ((own and {**own, "src": "post"}),
                             (in_week and {**week, "src": "week"})) if x]
        if not cands:
            out[pid] = {"ok": False, "why": "waiting for your approval", "verdict": None}
            continue
        last = max(cands, key=lambda x: str(x.get("at") or ""))
        if last.get("stop"):
            out[pid] = {"ok": False, "verdict": "stopped", "at": last.get("at"),
                        "why": "you stopped it"}
            continue
        if not last["ok"]:
            done = str(p.get("revised_at") or "") >= str(last.get("at") or "")
            out[pid] = {"ok": False, "verdict": "change", "at": last.get("at"), "request": last.get("text", ""),
                        "rewritten": done,
                        "why": again("rewritten as you asked; waiting for your fresh approval") if done
                        else "you asked for a change; waiting for the rewrite"}
            continue
        if p.get("revised_at") and str(p["revised_at"]) > str(last.get("at") or ""):
            out[pid] = {"ok": False, "verdict": "revised",
                        "why": again("rewritten after your approval; waiting for your fresh approval")}
            continue
        key = f"{slug}|{pid}"
        sha, seen = text_sha(p), memory.get(key)
        if not seen or seen.get("approved_at") != last.get("at"):
            memory[key] = {"sha": sha, "approved_at": last.get("at"), "pinned_at": _now_iso(now),
                           "via": last["src"]}
        elif seen.get("sha") != sha:
            out[pid] = {"ok": False, "verdict": "stale",
                        "why": again("its words changed after you approved it; waiting for your fresh approval")}
            continue
        out[pid] = {"ok": True, "verdict": "approved", "why": "", "via": last["src"]}
    return out


wording_only = R.wording_only       # AK-138: lives with the reviewer, which needs it too


# --------------------------------------------------------------- daily ----
LINK_EMAIL_DAYS = 4       # KDP says live "usually within 72 hours"; one spare day before anyone is asked


def _needs_for(root: str, books: list[dict], gates_by: dict, rows: list[dict]) -> tuple[list, list]:
    """Only what the owner must do. The week approval stays the Content Writer's single card
    (g6_coordinator is in its blocks). The link ask is ours only while no other is open."""
    lead = {x.get("id") for x in (_read(os.path.join(root, "data", "needs", "g0_lead_session.json"), []) or [])
            if isinstance(x, dict)}
    items, acted = [], []
    for b in books:
        g = gates_by[b["slug"]]["live"]
        if g["live"]:
            continue
        others_open = [n for n in LINK_NEEDS.get(b["slug"], []) if n in lead]
        if others_open and not g.get("bad_reply"):
            continue        # the lead's ask is open and already lists g6_coordinator in its blocks
        # AK-108 (only money depends on the owner): the G8 Email Agent reads KDP's "your book is live" email and
        # stores the link itself (route_live; it did so for Cottagecore Kitchen). Ask only if that email has
        # not come LINK_EMAIL_DAYS after she submitted the book, i.e. the automatic route has failed.
        if not g.get("bad_reply"):
            sub = submitted_on(root, b["title"])
            try:
                waited = (dt.date.today() - dt.date.fromisoformat(sub)).days if sub else None
            except ValueError:
                waited = None
            if waited is None or waited < LINK_EMAIL_DAYS:
                continue
        it = {"id": own_link_need(b["slug"]),
              "what": f"KDP's 'live' email for {b['title']} hasn't reached the business inbox: paste its Amazon link here",
              "where": "KDP Bookshelf: the paperback says LIVE, click 'View on Amazon' and copy the page "
                       "address (it contains /dp/). Or paste the 10-character ASIN.",
              "why": "Marketing posts start only once the book is really on Amazon; the website "
                     "gets its buy button and rank tracking starts from the same link",
              "when": "when KDP emails that it's live (usually within 72 hours)", "effort": "1 min",
              "blocks": [AGENT_ID, "g6_brand_site", "g7_outcome_sampler"], "ticket": TICKET, "kind": "info",
              "task": "publish-book-1" if b["slug"] == "cottagecore-kitchen" else f"publish-{b['slug']}"}
        if others_open:
            it["same_as"] = others_open[0]
        br = g.get("bad_reply")
        if br:
            # Her reply had no link: the ask stays open (settle would drop a "done" reply).
            it["answer"] = {"at": br["at"], "verdict": "unconfirmed", "text": br["text"],
                            "note": f"That reply has {br['why']}; the book stays 'not live' "
                                    "until a link arrives"}
            acted.append({"need_id": br["need_id"], "agent": AGENT_ID, "what": it["what"],
                          "answer_at": br["at"], "answer": br["text"], "verdict": "unconfirmed",
                          "note": br["why"], "acted_at": dt.datetime.now(dt.timezone.utc).strftime(
                              "%Y-%m-%dT%H:%M:%SZ"), "ticket": TICKET})
            items.append(it)
        else:
            keep, a = fa.settle(root, AGENT_ID, [it])
            items += keep
            acted += a
    return items, acted


def gates_summary(books: list[dict], gates_by: dict, changes: list) -> dict:
    waiting, parts, bk = [], [], {}
    for b in books:
        g = gates_by[b["slug"]]
        lv, ap = g["live"], g["approval"]
        n = len(ap)
        ok = sum(1 for v in ap.values() if v["ok"])
        bk[b["slug"]] = {"title": b["title"], "live": lv["live"], "amazon_url": lv.get("url"),
                         "approved": ok, "drafts": n, "held": n - ok,
                         "blocked_by_quality": sum(1 for v in ap.values() if v.get("verdict") == "blocked"),
                         "scores": {pid: v["score"] for pid, v in ap.items() if v.get("score") is not None},
                         "site": (lv.get("rec") or {}).get("steps", {}).get("site")}
        if not lv["live"]:
            waiting.append(f"{b['slug']}:live")
            sub = (f" (submitted to KDP {lv['submitted_on']}, in review: no Amazon link yet)"
                   if lv.get("submitted_on") else " (no Amazon link yet)")
            bad = (f"; your reply \"{lv['bad_reply']['text'][:40]}\" has {lv['bad_reply']['why']}"
                   if lv.get("bad_reply") else "")
            parts.append(f"waiting for {b['title']} to go live{sub}{bad}")
        if not ok:
            waiting.append(f"{b['slug']}:approval")
            parts.append(f"waiting for your approval of week 1 of {b['title']} ({ok} of {n} posts approved)")
    for b in books:
        g = gates_by[b["slug"]]
        ok = bk[b["slug"]]["approved"]
        if g["live"]["live"] and ok:
            parts.append(f"posting {ok} approved post(s) of {b['title']}"
                         + (f"; {bk[b['slug']]['held']} held for approval" if bk[b['slug']]["held"] else ""))
    if changes:
        parts.append(f"{len(changes)} post(s) wait for a rewrite you asked for")
    if not books:
        waiting.append("drafts")
        parts.append("no book has marketing drafts yet")
    posting = any(bk[s]["live"] and bk[s]["approved"] for s in bk)
    reason = "; ".join(parts) if parts else "nothing to do"
    reason = reason[0].upper() + reason[1:] + "."
    return {"waiting_on": [] if posting else waiting, "reason": reason, "books": bk,
            "change_requests": changes[:20]}


def daily(root: str, publishers, now: dt.datetime, dry_run: bool = False, site: bool = True,
          runner=subprocess.run, write: bool | None = None) -> tuple[dict, dict]:
    """dry_run: plan only, send nothing, store nothing. write: also refresh state and needs
    (default: not on a dry run; `status` sets it)."""
    write = (not dry_run) if write is None else write
    ans = fa.load(root)
    rows = ans["rows"]
    books = find_books(root)
    # AK-78: the AI stage (writer, then reviewer) gets AI_BUDGET_S of wall clock in total. On 12 Nov
    # it waited on memory for 40 minutes, longer than the task's 30-minute limit, so the run was
    # killed before it sent anything. After the deadline no new AI job starts: the reviewer falls
    # back to its saved verdicts and sending goes ahead. The 03:30 night window does the AI work.
    import time as _time
    ai_deadline = _time.monotonic() + AI_BUDGET_S
    if not dry_run:
        # AK-60: the AI writer rewrites what the reviewer sent back (one round per post per run), so
        # the reviewer below judges the new words in the same run, in its own fresh context
        try:
            W.run(root, W.load_books(root), rows, now, deadline=ai_deadline)
        except Exception as e:                   # the writer must never stop the coordinator
            print(f"AI writer skipped: {e}", file=sys.stderr)
    mem_path = os.path.join(root, "data", "g6", "approvals.json")
    memory = _read(mem_path, {}) or {}
    gates_by, manifests, docs, changes, rbooks = {}, [], [], [], []
    ledger, _ = C.read_ledger(os.path.join(root, "data", "g6", "post_ledger.jsonl"))
    for b in books:
        lv = live_gate(root, b, rows)
        if lv["live"] and not dry_run:
            lv["rec"] = store_live(root, b, lv, now, site=site, runner=runner)
        doc = _read(b["posts"], {})
        # AK-91: a withdrawn draft (re-planned away) is kept in posts.json as a record only:
        # it is never reviewed, approved, counted or sent
        posts = [p for p in ((doc or {}).get("posts") or []) if isinstance(p, dict)
                 and p.get("status") != "withdrawn"]
        lv["anchored"] = anchor_to_live(b, lv, doc, posts, ledger, now, write=not dry_run)
        apply_revisions(posts, _read(b["revisions"], {}) or {})
        ap = approvals(root, b["slug"], posts, rows, now, memory)
        if not dry_run:
            write_final_posts(b, posts, ap, now)
        # AK-55 quality check (scores.json beside posts.json): BLOCKED never goes out, even approved
        sc = _read(os.path.join(os.path.dirname(b["posts"]), "scores.json"), {}) or {}
        revised = {p.get("post_id"): str(p.get("revised_at") or "") for p in posts}
        for x in sc.get("posts") or [] if isinstance(sc, dict) else []:
            if isinstance(x, dict) and x.get("post_id") in ap:
                ap[x["post_id"]]["score"] = x.get("score")
                # AK-138: a block on the WORDS only judged words that have since been rewritten (the
                # rewrite met the same novelty check before it was stored); Creative Intel rescores
                # the new words on its next run. A block on anything else (asset, format) stands.
                if (str(x.get("verdict", "")).upper() == "BLOCKED" and wording_only(x.get("blocked"))
                        and revised.get(x["post_id"], "") > str(sc.get("generated_at") or "~")):
                    continue
                if str(x.get("verdict", "")).upper() == "BLOCKED":
                    why = "; ".join(map(str, x.get("blocked") or [])) or "quality check"
                    ap[x["post_id"]].update(ok=False, verdict="blocked", why=f"blocked by the quality check: {why}")
        for pid, v in ap.items():
            if v.get("verdict") == "change":
                changes.append({"book": b["slug"], "post_id": pid, "request": v.get("request", "")[:400],
                                "asked_at": v.get("at"), "status": v["why"]})
        gates_by[b["slug"]] = {"live": lv, "approval": ap}
        manifests.append(b["manifest"])
        docs.append({"posts": posts})
        rbooks.append({"slug": b["slug"], "title": b["title"], "posts": posts, "scores": sc,
                       "base": os.path.dirname(b["manifest"]), "live": lv.get("live") is True})  # AK-107

    # AK-57: the independent reviewer + the owner's veto window stand in for her explicit approval
    # only where she has not answered at all; BLOCKED, Change and Stop are never overridden.
    rv_out = R.review(root, rbooks, rows, now, write=not dry_run, ai_deadline=ai_deadline)
    # AK-107 (the owner, 16 Nov: "nothing should wait for my approval"): with the owner-OK gate off, a post
    # whose words changed after her OK (rewritten, stale, or rewritten as she asked) is not parked for a
    # fresh approval: the reviewer and the veto window decide, like any post she has not answered.
    gate_off = not R.config(root)[0]["owner_ok_gate"]
    for slug, g in gates_by.items():
        for pid, v in g["approval"].items():
            rec = rv_out["records"].get(pid)
            # AK-72: a wrong fact about the book never goes out, even on a post the owner approved
            if rec and (rec.get("facts") or {}).get("ok") is False:
                v = g["approval"][pid] = {**v, "ok": False, "verdict": "blocked",
                                          "why": "blocked: " + "; ".join((rec["facts"].get("problems") or ["wrong fact about the book"])[:2])}
                continue
            redo = gate_off and (v.get("verdict") in ("stale", "revised")
                                 or (v.get("verdict") == "change" and v.get("rewritten")))
            if (v.get("verdict") is None or redo) and rec:
                if rec["release"]["ok"]:
                    g["approval"][pid] = {**v, "ok": True, "verdict": "reviewer", "why": "",
                                          "via": "reviewer+veto window"}
                else:
                    v["why"] = rec["release"]["why"]
                    v["reviewer"] = rec["verdict"]

    def gate(item):
        g = gates_by.get(item["book_slug"])
        if not g:
            return "book unknown to the go-live gates"
        if not g["live"]["live"]:
            return "book not live on Amazon yet"
        v = g["approval"].get(item["post_id"])
        return None if (v and v["ok"]) else (v or {}).get("why", "waiting for your approval")

    outcomes = sync_outcomes(root, publishers, now, dry_run=dry_run)     # first: frees queue room, finds errors
    # AK-114: the media check runs INSIDE the coordinator, after this run's planning and before any send, so
    # posts planned and due in the same run are covered (17 Nov: 9 posts were sent before the deploy).
    report = C.run(root, manifests, docs, now, publishers, dry_run=dry_run, gate=gate,
                   pre_send=lambda: ensure_media(root, publishers, now, dry_run=dry_run, runner=runner))
    media = report.get("media")
    if media is None:                     # nothing could be sent this run (paused, dry run): still check and report
        media = ensure_media(root, publishers, now, dry_run=dry_run, runner=runner)
    report["media"] = media
    report["outcomes"] = outcomes
    summ = gates_summary(books, gates_by, changes)
    note = replan_note(_read(os.path.join(root, REPLAN_FILE), None))   # AK-91: open slots / cap breaks
    if note:
        summ["reason"] += " " + note
        summ["replan_note"] = note
    if not dry_run:
        P.atomic_write_json(mem_path, memory)
    if write:
        P.atomic_write_json(os.path.join(root, "data", "g6", "change_requests.json"),
                            {"schema": "g6.change_requests/v1", "updated": _now_iso(now),
                             "note": "the owner's 'Change:' answers. Rewrite with: python tools/agents/"
                                     "g6_golive.py revise <book> <post_id> --text-file f.txt; "
                                     "the reviewer and the veto window judge the rewrite (AK-138).",
                             "requests": changes})
        needs, acted = _needs_for(root, books, gates_by, rows)
        needs += media_need(report.get("media"))      # AK-72: media still not public after a redeploy
        needs += outcome_need(report.get("outcomes"))   # AK-72: a platform refused a post
        fa.record(root, acted)
        summ["needs"] = needs
        summ["answers"] = fa.summary(root, AGENT_ID)
        C.write_state(root, report, publishers, now, gates=summ)
        write_content_index(root, now)
    return report, summ


AI_BUDGET_S = 480           # AK-78: wall clock for the whole AI stage of one coordinator run
MEDIA_AHEAD_H = 72


def write_final_posts(book: dict, posts: list[dict], ap: dict, now: dt.datetime) -> None:
    """AK-77: posts.final.json, the drafts with every approved revision applied. posts.json is
    the writer's original output and is never rewritten, so on its own it goes stale (on 13 Nov
    it still said "herb garden" for pins that had been corrected and sent). Anything that checks
    what a post says must read this file, or the ledger's sent_text, not posts.json."""
    try:
        out = [{"post_id": p.get("post_id"), "platform": p.get("platform"), "date": p.get("date"),
                "title": p.get("title"), "text": p.get("text"), "hashtags": p.get("hashtags"),
                "asset_variant_id": p.get("asset_variant_id"), "revised_at": p.get("revised_at"),
                "trend": p.get("trend"),     # AK-100: the outside trend this post followed, if any
                "approval": (ap.get(p.get("post_id")) or {}).get("verdict")}
               for p in posts if isinstance(p, dict) and p.get("post_id")]
        P.atomic_write_json(os.path.join(os.path.dirname(book["posts"]), "posts.final.json"),
                            {"schema": "g6.posts_final/v1", "generated_at": _now_iso(now),
                             "note": "posts.json with approved revisions applied; rewritten on every coordinator run",
                             "posts": out})
    except Exception as e:  # noqa: BLE001 - a convenience file must never stop the run
        print(f"posts.final.json not written: {e}", file=sys.stderr)
MEDIA_NEED = "g6_coordinator-media-not-public"
OUTCOME_NEED = "g6_coordinator-post-errors"


def sync_outcomes(root: str, publishers, now: dt.datetime, dry_run: bool = False) -> dict:
    """AK-72: ask Buffer what became of every post we handed it, and write it to the ledger.
    Before this the ledger said "scheduled" for ever, so the dashboard showed 0 posted while pins
    were live, and a pin Pinterest refused went unnoticed. Appends events only:
      sent  -> "sent" with sent_at;   error -> "failed" (kind platform_error) with Buffer's message;
      a failed post that Buffer later sent (after a fix there) -> "sent".
    Never raises. Writes data/g6/outcomes.json for the needs card and the Truth Auditor."""
    out = {"checked_at": P.now_iso(now), "ok": True, "sent": [], "errors": [], "scheduled_in_buffer": None}
    path = os.path.join(root, "data", "g6", "post_ledger.jsonl")
    try:
        if getattr(publishers, "mock", False):
            return {**out, "note": "mock run: not checked"}
        ledger, bad = C.read_ledger(path)
        if bad:
            raise ValueError(f"ledger has unreadable lines ({bad[0]})")
        mine = {r["remote_id"]: (pid, r) for pid, r in ledger.items()
                if r.get("route") == "buffer" and r.get("remote_id") and r.get("status") in ("scheduled", "failed")}
        # posts already known as sent but with no public link yet: ask once more for the link only
        linkless = {r["remote_id"]: pid for pid, r in ledger.items()
                    if r.get("route") == "buffer" and r.get("remote_id") and r.get("status") == "sent"
                    and not r.get("post_url")}
        _sync_youtube(path, ledger, publishers, now, dry_run, out)
        if not mine and not linkless:
            out["ok"] = not out["errors"] and not out.get("error")
            return _save_outcomes(root, out, dry_run)
        ch = publishers.channels or {}
        chans = [v for v in (ch.get("channels") or {}).values() if v]
        posts = publishers.buffer().outcomes(ch.get("organization_id"), chans)
        out["scheduled_in_buffer"] = sum(1 for p in posts if p.get("status") == "scheduled")
        for p in posts:
            if not isinstance(p, dict):
                continue
            if p.get("id") in linkless and p.get("externalLink") and not dry_run:
                C.append_event(path, linkless[p["id"]], "sent", now, post_url=p["externalLink"],
                               note="public link recorded")
                out.setdefault("links", []).append(linkless[p["id"]])
            hit = mine.get(p.get("id"))
            if not hit:
                continue
            pid, rec = hit
            st = p.get("status")
            if st == "sent":
                if not dry_run:
                    C.append_event(path, pid, "sent", now, sent_at=p.get("sentAt"), kind=None, why=None,
                                   post_url=p.get("externalLink") or None, note="confirmed by Buffer")
                out["sent"].append(pid)
            elif st == "error":
                why = str((p.get("error") or {}).get("message") or "Buffer reports an error with no message")[:300]
                if rec.get("status") != "failed" or rec.get("why") != why:
                    if not dry_run:
                        C.append_event(path, pid, "failed", now, kind="platform_error", why=why)
                out["errors"].append({"post_id": pid, "platform": rec.get("platform"),
                                      "due_at": rec.get("due_at"), "why": why})
        # errors found on earlier runs stay on the card until Buffer says the post was sent
        for rid, (pid, rec) in mine.items():
            if (rec.get("status") == "failed" and rec.get("kind") == "platform_error"
                    and pid not in out["sent"] and pid not in [e["post_id"] for e in out["errors"]]):
                out["errors"].append({"post_id": pid, "platform": rec.get("platform"),
                                      "due_at": rec.get("due_at"), "why": rec.get("why")})
        out["ok"] = not out["errors"]
    except Exception as e:  # noqa: BLE001
        out.update(ok=False, error=f"could not read post outcomes from Buffer: {type(e).__name__}: {e}"[:300])
    return _save_outcomes(root, out, dry_run)


def _sync_youtube(path: str, ledger: dict, publishers, now: dt.datetime, dry_run: bool, out: dict) -> None:
    """AK-72: YouTube Shorts are uploaded private with a publish time, not through Buffer, so the
    Buffer check never sees them. Once a Short's time has passed, ask YouTube: public -> "sent"
    with its link; rejected, failed or gone -> "failed". A YouTube problem is noted in out and
    never stops the Buffer part."""
    due = {r["remote_id"]: (pid, r) for pid, r in ledger.items()
           if r.get("route") == "youtube" and r.get("remote_id") and r.get("status") == "scheduled"
           and str(r.get("due_at") or "9999") <= P.now_iso(now)}
    if not due:
        return
    try:
        _h, raw = publishers.youtube()._api(
            "GET", "https://www.googleapis.com/youtube/v3/videos?part=status&id=" + ",".join(sorted(due)))
        items = {v.get("id"): (v.get("status") or {}) for v in (json.loads(raw).get("items") or [])
                 if isinstance(v, dict)}
    except Exception as e:  # noqa: BLE001
        out["youtube_error"] = f"could not read YouTube: {type(e).__name__}: {e}"[:200]
        return
    for vid, (pid, rec) in due.items():
        st = items.get(vid)
        if st is None:
            why = "YouTube no longer lists this video (deleted or removed)"
        elif st.get("privacyStatus") == "public":
            if not dry_run:
                C.append_event(path, pid, "sent", now, sent_at=rec.get("due_at"),
                               post_url=f"https://www.youtube.com/shorts/{vid}", note="confirmed by YouTube")
            out["sent"].append(pid)
            continue
        elif st.get("uploadStatus") in ("rejected", "failed"):
            why = f"YouTube {st.get('uploadStatus')} the upload: {st.get('rejectionReason') or st.get('failureReason') or 'no reason given'}"
        else:
            continue                                    # still private or processing: look again next time
        if not dry_run:
            C.append_event(path, pid, "failed", now, kind="platform_error", why=why)
        out["errors"].append({"post_id": pid, "platform": rec.get("platform"), "due_at": rec.get("due_at"), "why": why})


def _save_outcomes(root: str, out: dict, dry_run: bool) -> dict:
    if not dry_run:
        P.atomic_write_json(os.path.join(root, "data", "g6", "outcomes.json"), {"schema": "g6.outcomes/v1", **out})
        write_content_index(root, dt.datetime.now(dt.timezone.utc))
    return out


# ------------------------------------------------- content index (AK-72) -----
USE_STATUS = {"sent": "posted", "released": "posted", "scheduled": "queued", "sending": "queued",
              "uncertain": "queued", "planned": "planned", "failed": "failed", "expired": "missed",
              "unplanned": "drafted"}     # AK-196: gave its slot back; a draft again until its gate opens
USE_RANK = ["posted", "queued", "planned", "drafted", "failed", "missed"]


def content_index(root: str, now: dt.datetime) -> dict:
    """Everything made for every book, and what became of it: one record per picture or video,
    with when it was made, whether it carries an AI label, and every post that uses it (platform,
    date, status, time sent, public link). the owner, 13 Nov 2026: "the dashboard should never miss
    any content ... I should never have to ask where a video is". The dashboard reads this one
    file; nothing here is typed by hand. Test clips that are not for posting are listed too."""
    ledger, _bad = C.read_ledger(os.path.join(root, "data", "g6", "post_ledger.jsonl"))
    books = []
    for b in find_books(root):
        mdir = os.path.dirname(b["manifest"])
        man = _read(b["manifest"], {}) or {}
        doc = _read(b["posts"], {}) or {}
        posts = [p for p in (doc.get("posts") or []) if isinstance(p, dict) and p.get("post_id")] \
            if isinstance(doc, dict) else []
        apply_revisions(posts, _read(b["revisions"], {}) or {})
        uses: dict = {}
        for p in posts:
            led = ledger.get(p["post_id"]) or {}
            st = USE_STATUS.get(led.get("status"), "drafted")
            if st == "drafted" and p.get("status") == "blocked":
                st = "failed"
            uses.setdefault(p.get("asset_variant_id"), []).append({
                "post_id": p["post_id"], "platform": p.get("platform"), "date": p.get("date"),
                "status": st, "due_at": led.get("due_at"), "sent_at": led.get("sent_at"),
                "url": led.get("post_url"), "why": led.get("why") if st == "failed" else None,
                "title": p.get("title"), "text": (p.get("text") or "")[:280]})

        def record(a: dict, base: str, test: bool) -> dict | None:
            if not isinstance(a, dict) or not isinstance(a.get("path"), str):
                return None
            rel = a["path"].replace("\\", "/")
            f = os.path.join(base, *rel.split("/"))
            try:
                made = dt.datetime.fromtimestamp(os.path.getmtime(f), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except OSError:
                made = None
            us = sorted(uses.get(a.get("variant_id"), []), key=lambda u: (str(u.get("due_at") or u.get("date")), u["post_id"]))
            best = min((USE_RANK.index(u["status"]) for u in us), default=None)
            cover = a.get("cover") if isinstance(a.get("cover"), str) else (rel if rel.lower().endswith((".jpg", ".png")) else None)
            return {"id": a.get("variant_id") or rel, "kind": a.get("type"), "template": a.get("template"),
                    "file": os.path.relpath(f, root).replace("\\", "/"), "exists": made is not None, "made_at": made,
                    "thumbnail": os.path.relpath(os.path.join(base, *cover.replace("\\", "/").split("/")), root).replace("\\", "/") if cover else None,
                    "page": (a.get("design_ids") or [None])[0] if isinstance(a.get("design_ids"), list) else None,
                    "ai_label_needed": bool(a.get("ai_label_needed")), "duration_s": a.get("duration_s"),
                    "review": (a.get("review") or {}).get("verdict") if isinstance(a.get("review"), dict) else None,
                    "status": "test only, not for posting" if test else (USE_RANK[best] if best is not None else "not used yet"),
                    "uses": us}
        assets = [r for r in (record(a, mdir, False) for a in (man.get("assets") or []) if True) if r] \
            if isinstance(man, dict) and isinstance(man.get("assets"), list) else []
        test = _read(os.path.join(mdir, "ai_test", "manifest.json"), {}) or {}
        promoted = {a.get("promoted_from") for a in (man.get("assets") or []) if isinstance(a, dict)} \
            if isinstance(man, dict) and isinstance(man.get("assets"), list) else set()
        if isinstance(test, dict) and isinstance(test.get("assets"), list):
            assets += [r for r in (record(a, os.path.join(mdir, "ai_test"), True) for a in test["assets"]
                                   if isinstance(a, dict) and a.get("path") not in promoted) if r]
        counts: dict = {}
        for a in assets:
            counts[a["status"]] = counts.get(a["status"], 0) + 1
        books.append({"slug": b["slug"], "title": b["title"], "assets": assets,
                      "counts": {"assets": len(assets), **counts,
                                 "posts": len(posts),
                                 "posts_posted": sum(1 for us in uses.values() for u in us if u["status"] == "posted")}})
    return {"schema": "g6.content_index/v1", "generated_at": _now_iso(now), "books": books}


def write_content_index(root: str, now: dt.datetime) -> str | None:
    """Rewrites data/g6/content_index.json. Never raises: the run that calls it must go on."""
    try:
        path = os.path.join(root, "data", "g6", "content_index.json")
        P.atomic_write_json(path, content_index(root, now))
        return path
    except Exception as e:  # noqa: BLE001
        print(f"content index not written: {type(e).__name__}: {e}", file=sys.stderr)
        return None


def outcome_need(o: dict | None) -> list[dict]:
    if not o or o.get("ok") or not (o.get("errors") or o.get("error")):
        return []
    errs = o.get("errors") or []
    first = errs[0] if errs else {}
    return [{
        "id": OUTCOME_NEED,
        "what": (f"{len(errs)} post(s) were refused by the platform and did not go out" if errs
                 else "I could not check with Buffer whether your posts went out"),
        "where": "Nothing for you to do yet: tell the lead session (or open Jira AK-72)",
        "why": (f"First one: {first.get('post_id', '?')} on {first.get('platform', '?')}, due {first.get('due_at', '?')}. "
                f"Buffer says: {first.get('why', o.get('error', ''))}")[:600],
        "when": "today", "effort": "0 min for you", "blocks": ["g6_coordinator"], "ticket": "AK-72",
        "kind": "info", "task": "marketing", "raised_at": o.get("checked_at"),
        "check": {"json": {"file": "data/g6/outcomes.json", "path": "ok", "equals": True}},
    }]


def media_due(root: str, now: dt.datetime, hours: int = MEDIA_AHEAD_H) -> list[dict]:
    """Planned posts due within `hours` that need a public media URL (Buffer and TikTok fetch it)."""
    ledger, _ = C.read_ledger(os.path.join(root, "data", "g6", "post_ledger.jsonl"))
    end = P.now_iso(now + dt.timedelta(hours=hours))
    return [{"post_id": pid, "media_path": r["media_path"], "due_at": r.get("due_at"), "base_media_path": r.get("base_media_path"),
             "want": "video" if str(r["media_path"]).lower().endswith((".mp4", ".mov", ".webm")) else "image"}
            for pid, r in sorted(ledger.items())
            if r.get("status") == "planned" and r.get("media_path") and r.get("route") in ("buffer", "tiktok_api")
            and str(r.get("due_at") or "") <= end]


def media_missing(publishers, due: list[dict], allow_base: bool = False) -> list[dict]:
    """The posts whose media URL is not a 200 of the right type. An unreachable site counts as missing."""
    base = publishers.site_base()
    if not base:
        return [{**d, "why": "no G6_SITE_BASE_URL"} for d in due]
    out, seen = [], {}

    def why_not(url, want):
        if url not in seen:
            try:
                P.check_media_url(publishers.t, url, want)
                seen[url] = None
            except P.PublishError as e:
                seen[url] = str(e)
            except Exception as e:  # noqa: BLE001 - network down, DNS, timeout: not public as far as we know
                seen[url] = f"could not check {url}: {type(e).__name__}"
        return seen[url]
    for d in due:
        url = f"{base}/{d['media_path']}"
        why = why_not(url, d["want"])
        # AK-202: a finished cut the site doesn't serve is sent as its base clip, so it is only missing if both are
        if why and allow_base and d.get("base_media_path") and d["base_media_path"] != d["media_path"]:
            if not why_not(f"{base}/{d['base_media_path']}", d["want"]):
                continue
        if why:
            out.append({**d, "url": url, "why": why})
    return out


MEDIA_SETTLE_S = (15, 30)   # AK-114: after a deploy, wait and check again (a new deploy can take a moment to show)


def ensure_media(root: str, publishers, now: dt.datetime, dry_run: bool = False, runner=subprocess.run,
                 before: dict | None = None, sleep=None) -> dict:
    """AK-72: every post due in the next 72 h must have its picture or video live on our website
    BEFORE it is sent. If any is missing, redeploy the brand site (which carries the media) and
    check again. What is still missing is written to data/g6/media_check.json, which raises a
    card for the owner and a Truth Auditor finding. Never raises: sending decides per post."""
    out = {"checked_at": P.now_iso(now), "due": 0, "missing": [], "deployed": None, "ok": True}
    if getattr(publishers, "mock", False):
        return {**out, "note": "mock run: not checked"}
    try:
        due = media_due(root, now)
        out["due"] = len(due)
        miss = media_missing(publishers, due) if due else []
        if miss and not dry_run:
            script = os.path.join(root, "tools", "agents", "g6_brand_site.py")
            if not os.path.isfile(script):
                script = os.path.join(AGENTS_DIR, "g6_brand_site.py")
            r = runner([sys.executable.replace("pythonw.exe", "python.exe"), script, "deploy"], cwd=root,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800,
                       env={**os.environ, "PYTHONIOENCODING": "utf-8"})   # wrangler prints emoji; cp1252 crashed it
            lines = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
            # the real reason (e.g. "Asset too large"), not wrangler's trailing "Logs were written to" line
            why = [ln for ln in lines if re.search(r"error|too large|failed", ln, re.I)]
            tail = (why or lines)[-1:] or ["no output"]
            out["deployed"] = "ok" if r.returncode == 0 else f"failed: {tail[0][:200]}"
            miss = media_missing(publishers, due)
            if miss and r.returncode == 0:
                import time as _time
                for wait in MEDIA_SETTLE_S:          # confirm HTTP 200 for each due file before anything is sent
                    (sleep or _time.sleep)(wait)
                    miss = media_missing(publishers, miss)
                    if not miss:
                        break
                out["settle_checks"] = len(MEDIA_SETTLE_S)
        if miss:     # AK-202: a cut still missing after the deploy is sent as its base clip; only both missing counts
            still = media_missing(publishers, miss, allow_base=True)
            left = {m.get("post_id") for m in still}
            out["cut_fallback"] = [m.get("post_id") for m in miss if m.get("post_id") not in left]
            miss = still
        out["missing"] = [{k: m.get(k) for k in ("post_id", "due_at", "url", "why")} for m in miss]
        out["ok"] = not miss
    except Exception as e:  # noqa: BLE001
        out.update(ok=False, error=f"media check could not run: {type(e).__name__}: {e}"[:300])
    if before and before.get("deployed") and not out.get("deployed"):
        out["deployed"] = before["deployed"]
    if not dry_run:
        P.atomic_write_json(os.path.join(root, "data", "g6", "media_check.json"),
                            {"schema": "g6.media_check/v1", **out})
    return out


def media_need(media: dict | None) -> list[dict]:
    """The card the owner sees when media is still not public after a redeploy."""
    if not media or media.get("ok") or not (media.get("missing") or media.get("error")):
        return []
    n = len(media.get("missing") or [])
    first = (media.get("missing") or [{}])[0]
    return [{
        "id": MEDIA_NEED,
        "what": (f"{n} post(s) due in the next 3 days can't go out: their picture or video is not on our website"
                 if n else "The check that post pictures and videos are on our website could not run"),
        "where": "Nothing for you to do yet: tell the lead session (or open Jira AK-72)",
        "why": ("Buffer and TikTok fetch each picture or video from kettleandcrayon.com. The website was "
                f"redeployed ({media.get('deployed') or 'not attempted'}) and they are still missing. "
                f"First one: {first.get('post_id', '?')}, due {first.get('due_at', '?')}: {first.get('why', media.get('error', ''))}")[:600],
        "when": "before the first of these posts is due", "effort": "0 min for you",
        "blocks": ["g6_coordinator"], "ticket": "AK-72", "kind": "info", "task": "marketing",
        "raised_at": media.get("checked_at"),
        "check": {"json": {"file": "data/g6/media_check.json", "path": "ok", "equals": True}},
    }]


def revise(root: str, slug: str, post_id: str, text: str, title: str | None, now: dt.datetime) -> str:
    """Store a rewrite (Content Writer side). It passes the same copy checks the Coordinator runs."""
    book = next((b for b in find_books(root) if b["slug"] == slug), None)
    if not book:
        raise SystemExit(f"no book {slug!r} with marketing drafts")
    doc = _read(book["posts"], {}) or {}
    post = next((p for p in doc.get("posts", []) if p.get("post_id") == post_id), None)
    if not post:
        raise SystemExit(f"no post {post_id!r} in {book['posts']}")
    t = title if title is not None else (post.get("title") or "")
    probs = C.copy_problems(post["platform"], t, text)
    if probs:
        raise SystemExit("rewrite refused: " + "; ".join(probs))
    revs = _read(book["revisions"], {}) or {}
    revs[post_id] = {"title": t or None, "text": text, "hashtags": re.findall(r"#(\w+)", text)
                     or post.get("hashtags") or [], "revised_at": _now_iso(now)}
    P.atomic_write_json(book["revisions"], revs)
    return book["revisions"]


# ------------------------------------------------- performance (lead, AK-54) -----
NEXT_BRIEF_LEAD_DAYS = 7    # plan and draft next week this many days before the drafted week ends, so
#                             the owner can see what is coming (AK-72: was 3, and only the plan was written)


def draft_next_week(root: str, b: dict, brief_path: str, start: dt.date, runner=subprocess.run,
                    tag: str = "") -> dict:
    """AK-72: turn next week's brief into real drafts and add them to the book's posts.json.

    Before this, the Creative Director's next brief was written and then nothing used it: no
    posts for week 2 were ever drafted, so new formats (close-ups, search pins, AI-hands clips)
    could never be scheduled. Now the Content Writer drafts the week into posts/week-<date>/ and
    the new posts are APPENDED to posts.json. Existing posts are never changed or re-ordered.
    The new posts then go through the same reviewer, veto window and approval as any other."""
    if not (_read(brief_path, {}) or {}).get("slots"):     # AK-180: an empty brief is skipped, never drafted
        return {"ok": False, "skipped": True, "why": f"{os.path.basename(brief_path)} has no slots; nothing to draft"}
    pdir = os.path.dirname(b["posts"])
    wdir = os.path.join(pdir, f"week-{start.isoformat()}" + (f"-{tag}" if tag else ""))
    concept = os.path.join(root, "out", b["slug"], "concept.json")
    cmd = [sys.executable.replace("pythonw.exe", "python.exe"), os.path.join(AGENTS_DIR, "g6_content_writer.py"),
           "--brief", brief_path, "--manifest", b["manifest"], "--concept", concept, "--out-dir", wdir,
           "--state-dir", os.path.join(root, "data", "state"), "--needs-dir", os.path.join(root, "data", "needs"),
           "--honesty", "live"]
    try:
        r = runner(cmd, cwd=root, capture_output=True, text=True, timeout=300)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "why": f"writer could not run: {type(e).__name__}"}
    if r.returncode in (0, 3) and os.path.exists(os.path.join(wdir, "posts.json")):
        # AK-102: one cut per video post; a cut that can't open on moving colour is withdrawn here and
        # its day is re-planned by replan_formats on the next run
        try:
            runner([sys.executable.replace("pythonw.exe", "python.exe"), os.path.join(AGENTS_DIR, "g6_video_finish.py"),
                    "--posts", os.path.join(wdir, "posts.json"), "--manifest", b["manifest"]],
                   cwd=root, capture_output=True, text=True, timeout=900)
        except Exception:  # noqa: BLE001 - an uncut video post is sent back by the reviewer (V5)
            pass
    new = _read(os.path.join(wdir, "posts.json"), {}) or {}
    fresh = [p for p in (new.get("posts") or []) if isinstance(p, dict) and p.get("post_id")] \
        if isinstance(new, dict) else []
    # exit 3 = some drafts failed a check: they are written with status "blocked" (never sent) and
    # the rest are good, so they are still added (AK-91: one similar pin used to drop the whole week)
    if r.returncode not in (0, 3) or not fresh:
        tail = ((getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "")).strip().splitlines()[-1:] or ["no output"]
        return {"ok": False, "why": f"writer made no drafts: {tail[0][:200]}"}
    doc = _read(b["posts"], {}) or {}
    if not isinstance(doc, dict) or not isinstance(doc.get("posts"), list):
        return {"ok": False, "why": "posts.json is unreadable; next week's drafts were not added"}
    have = {p.get("post_id") for p in doc["posts"] if isinstance(p, dict)}
    add = [p for p in fresh if p["post_id"] not in have]
    if add:
        doc["posts"] = doc["posts"] + add
        doc.setdefault("weeks", [])
        if start.isoformat() not in doc["weeks"]:
            doc["weeks"].append(start.isoformat())
        P.atomic_write_json(b["posts"], doc)
    blocked = sum(1 for p in add if p.get("status") == "blocked")
    return {"ok": True, "added": len(add), "blocked": blocked, "dir": wdir}



REPLAN_TAG = "r1"           # AK-91: slot-id prefix of the first re-plan (ids never collide with a week's own)
REPLAN_ID_RE = re.compile(r":r(\d+)\d\d$")    # r100.. = 1st re-plan, r200.. = 2nd, r1000.. = 10th (AK-190)
BLOOM_MIN = 3               # colour-bloom videos a book needs before AI-hands drafts are replaced
MARKER_MIN = 2              # AK-102: marker close-ups (brand look) a book needs before old clips are replaced
PIN_MIN = 8                 # AK-140: textured pins a book needs (Pinterest plans 5-14 a week, never one twice)
CALM_MIN = 1                # AK-144: calm colour-along (relaxation format) videos per book; about 10 min to render


PERF_LIMIT_S = 30 * 60      # the KDP Performance Reader task's time limit: Windows stops the run there
CALM_RENDER_S = 12 * 60     # AK-202: a calm render takes about 10 min, so it starts only with this much time left


def calm_has_time(used_s: float) -> bool:
    """AK-202, 12 Dec: the perf run was stopped by its 30 min limit twice in a row, during this last, optional
    render, after the re-plan, the loop owner's 7-day top-up and the reader had used about 20 min. Then the run's
    result was never written at all. The render now starts only if it can finish inside the limit."""
    return used_s + CALM_RENDER_S <= PERF_LIMIT_S - 60


def ensure_calm(root: str, books: list[dict], runner, budget: dict, dry_run: bool = False) -> list[dict]:
    """AK-144: every book gets CALM_MIN calm colour-along videos (the relaxation format, video_calm).
    Runs at the very end of the daily "perf" run (task KDP Performance Reader) and only when that run's
    re-plan rendered nothing, so replacements for old-look or withdrawn posts always come first and the
    reader and next week's drafts are never delayed. One render per run, all books; a failed render is
    reported and simply tried again on the next run."""
    out = []
    py = sys.executable.replace("pythonw.exe", "python.exe")
    for b in books:
        man = _read(b["manifest"], {}) or {}
        have = sum(1 for a in (man.get("assets") or []) if isinstance(a, dict) and a.get("type") == "video_calm"
                   and _look_ok(a))
        rec = {"book": b["slug"], "have": have, "want": CALM_MIN}
        out.append(rec)
        if have >= CALM_MIN:
            rec["status"] = "ok"
            continue
        if dry_run:
            rec["status"] = "would render"
            continue
        if budget.get("renders", 0) >= 1:
            rec["status"] = "waiting: this run already rendered; made on a later run"
            continue
        budget["renders"] = budget.get("renders", 0) + 1
        try:
            r = runner([py, os.path.join(AGENTS_DIR, "g6_marker_video.py"), "--manifest", b["manifest"],
                        "--n", str(CALM_MIN - have), "--calm"], cwd=root, capture_output=True, text=True, timeout=1200)
            tail = ((getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "")).strip().splitlines()[-1:]
        except subprocess.TimeoutExpired:
            tail = ["renderer ran out of time (20 min)"]
        except Exception as e:  # noqa: BLE001 - a render must never stop the re-plan
            tail = [f"{type(e).__name__}: {e}"]
        man = _read(b["manifest"], {}) or {}
        rec["have"] = sum(1 for a in (man.get("assets") or []) if isinstance(a, dict)
                          and a.get("type") == "video_calm" and _look_ok(a))
        rec["status"] = "rendered" if rec["have"] >= CALM_MIN else ("not made: " + (tail[0][:160] if tail else "no output")
                                                                   + "; tries again next run")
    return out


def _look_ok(a: dict) -> bool:
    """AK-102: rendered in the brand look (brand palette, no title header)."""
    import brand_palette as BP
    return BP.look_ok(a)      # AK-139: marker/bloom need the textured fill (FILL_LOOK)


def _ensure_look_videos(root: str, b: dict, runner, rec: dict, budget: dict | None = None) -> bool:
    """AK-102: render the brand-look marker close-ups and colour blooms a book needs, one at a time
    (each script only adds what is missing). True when the book has them all; finished clips are kept
    when a render runs out of time, and the next run makes the rest."""
    py = sys.executable.replace("pythonw.exe", "python.exe")
    for script, kind, want in (("g6_marker_video.py", "video_marker", MARKER_MIN),
                               ("g6_bloom_video.py", "video_bloom", BLOOM_MIN)):
        man = _read(b["manifest"], {}) or {}
        have = sum(1 for a in (man.get("assets") or []) if isinstance(a, dict) and a.get("type") == kind and _look_ok(a))
        if have >= want:
            continue
        if budget is not None and budget.get("renders", 0) >= 1:      # one render per run, all books
            rec["why"] = (f"waiting for brand-look {kind.split('_')[1]} videos ({have} of {want}): this run "
                          "already rendered for another book; made on the next run")
            return False
        if budget is not None:
            budget["renders"] = budget.get("renders", 0) + 1
        try:
            r = runner([py, os.path.join(AGENTS_DIR, script), "--manifest", b["manifest"], "--n", str(want)],
                       cwd=root, capture_output=True, text=True, timeout=1200)
        except subprocess.TimeoutExpired:
            r = type("R", (), {"stdout": "renderer ran out of time (20 min)", "stderr": ""})()
        man = _read(b["manifest"], {}) or {}
        have = sum(1 for a in (man.get("assets") or []) if isinstance(a, dict) and a.get("type") == kind and _look_ok(a))
        tail = ((getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "")).strip().splitlines()[-1:]
        rec["rendered"] = f"{kind}: {have} of {want}"
        if have < want:
            rec["why"] = (f"waiting for brand-look {kind.split('_')[1]} videos ({have} of {want}): "
                          + (tail[0][:160] if tail else "renderer gave no output") + "; tries again next run")
        else:   # one kind per run keeps the task inside its 30-minute limit; the next kind is tomorrow
            rec["why"] = f"brand-look {kind.split('_')[1]} videos made; the rest are made on the next run"
        return False
    return True


def _ensure_look_pins(root: str, b: dict, runner, rec: dict) -> bool:
    """AK-140: make the textured pins (coloured page, marker on paper, no band) a book needs before its
    old flat pins are withdrawn. Pins take seconds, so this is outside the one-video-render budget."""
    def have() -> int:
        man = _read(b["manifest"], {}) or {}
        return sum(1 for a in (man.get("assets") or []) if isinstance(a, dict)
                   and a.get("type") == "pinterest_pin" and _look_ok(a))
    if have() >= PIN_MIN:
        return True
    py = sys.executable.replace("pythonw.exe", "python.exe")
    try:
        r = runner([py, os.path.join(AGENTS_DIR, "g6_search_pins.py"), "--manifest", b["manifest"],
                    "--concept", os.path.join(root, "out", b["slug"], "concept.json"), "--n", str(PIN_MIN)],
                   cwd=root, capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        r = type("R", (), {"stdout": "pin renderer ran out of time (15 min)", "stderr": ""})()
    n = have()
    rec["pins"] = f"textured pins: {n} of {PIN_MIN}"
    if n:      # some new pins are enough to replace the old ones' slots; the rest are made next run
        return True
    tail = ((getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "")).strip().splitlines()[-1:]
    rec["why"] = ("waiting for textured pins (0 made): " + (tail[0][:160] if tail else "renderer gave no output")
                  + "; tries again next run")
    return False


REPLAN_FILE = os.path.join("data", "g6", "replan.json")


sys.path.insert(0, os.path.dirname(AGENTS_DIR))
from brand_palette import AK102_FROM  # noqa: E402


def _fmt(p: dict) -> str | None:
    parts = str(p.get("asset_variant_id") or "").split(":")
    return parts[1] if len(parts) >= 2 and parts[1] else (p.get("asset_type") or None)


def _week_starts(doc: dict):
    import g6_creative_director as D
    weeks = sorted({D._iso(w) for w in (doc.get("weeks") or []) if D._iso(w)})

    def week_of(d: dt.date) -> dt.date:
        starts = [w for w in weeks if w <= d]
        return max(starts) if starts else d - dt.timedelta(days=d.weekday())
    return week_of


def _spread(dates: list, busy: list, k: int) -> list:
    """k of the open dates (repeats allowed), each as far as possible from the platform's other
    posts that week, so a week doesn't bunch up at the start."""
    left, out, busy = list(dates), [], [d for d in busy if d]
    for _ in range(max(0, min(k, len(left)))):
        d = max(sorted(set(left)), key=lambda x: (min((abs((x - b).days) for b in busy), default=99),
                                                  -x.toordinal()))
        left.remove(d)
        out.append(d)
        busy.append(d)
    return out


def _band_why(plat: str, n: int, top) -> str:
    return (f"{plat.replace('_', ' ')} already has {n} posts that week, the top of its band ({top}); "
            "more posts add little (Growth Lead playbook)")


STUCK_DAYS = 2      # AK-131: re-plan a stuck post this many days before its slot (06:45 run, before the 07:30 send)


def latest_verdicts(root: str) -> dict:
    """post_id -> the reviewer's latest record (any words). A damaged log gives what could be read."""
    log, _ = R._reviews_log(root)
    out: dict = {}
    for (pid, _sha), v in log.items():
        last = v.get("last") if isinstance(v, dict) else None
        if isinstance(last, dict) and str(last.get("at") or "") >= str((out.get(pid) or {}).get("at") or ""):
            out[pid] = last
    return out


def stuck_why(p: dict, reviews: dict, redrafts: dict, today: dt.date) -> str | None:
    """AK-131 (posts expiring on 22-23 Nov): an unsent post due within STUCK_DAYS whose latest verdict
    is "revise" or "reject" for reasons rewriting the words cannot fix (the video or picture itself, or
    a rules reject the writer never rewrites), or that used up its rewrite rounds, would only expire at
    its slot. It is withdrawn and its slot re-planned instead. None = not stuck."""
    if not (isinstance(p.get("date"), str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", p["date"])):
        return None
    try:
        d = dt.date.fromisoformat(p["date"])
    except ValueError:
        return None
    if not (today <= d <= today + dt.timedelta(days=STUCK_DAYS)):
        return None
    rec = reviews.get(p.get("post_id"))
    h = redrafts.get(p.get("post_id")) if isinstance(redrafts.get(p.get("post_id")), dict) else {}
    if h.get("status") == "escalated":
        return "re-planned before its slot: two rewrites did not satisfy the reviewer"
    if not isinstance(rec, dict) or rec.get("verdict") not in ("revise", "reject"):
        return None
    reasons = [r for r in rec.get("reasons") or [] if isinstance(r, str)]
    ai_fixes = [r for r in reasons if r.startswith("AI editor:")]
    if rec["verdict"] == "reject" and not ai_fixes and not W.wording_reject(rec):   # AK-138: the writer
        return "re-planned before its slot: rejected by the rules (" + "; ".join(reasons[:1])[:120] + ")"
    if rec["verdict"] == "revise" and not ai_fixes and not W.words_fixable(reasons):
        return ("re-planned before its slot: the video or picture needs changing, not the words ("
                + "; ".join(reasons[:1])[:120] + ")")
    return None


def replan_formats(root: str, now: dt.datetime, runner=subprocess.run, dry_run: bool = False) -> dict:
    """AK-91 (AK-88 destroyer review): replace drafted posts that break the owner's format rules.

    AK-102: the same for an unsent video post dated from AK102_FROM whose clip was rendered before
    the brand look (pale fills, a title header): the book first gets its brand-look marker close-ups
    and blooms (rendered here, one at a time), then the post is withdrawn and its day re-planned.
    Posts whose cut failed (withdrawn by AK-102 in g6_video_finish) are re-planned the same way.

    A draft that is not yet with the Coordinator (no ledger record) and uses a realistic-looking
    AI format (the Growth Lead's playbook, e.g. video_ai_hands) is withdrawn: it stays in
    posts.json with status "withdrawn" and the reason, and is never reviewed or sent.
    Then EVERY upcoming withdrawn slot (platform + day, any week, also ones withdrawn by an
    earlier run) gets a replacement post on the same day and platform: the Creative Director
    picks an asset for exactly those slots (--slots), with the week's remaining posts counted
    (--keep), so the 35% cap holds for the whole week, and the Content Writer drafts them; they
    go through the usual reviewer and veto window. A slot is left empty only with a reason: the
    day has passed, the platform is already at the top of its weekly band, or no unused asset is
    left (no file twice on one platform). posts.final.json is rewritten so readers see the real
    plan at once. Nothing is withdrawn until the book has its colour-bloom videos, so a week is
    never emptied while the replacements can't be made (e.g. low memory): the Coordinator
    already refuses to send AI-hands posts, and the next run tries again.
    Writes data/g6/replan.json (not on a dry run); its "note" goes into the Coordinator's reason."""
    import g6_creative_director as D
    rules = D.mix_rules(root, now)
    bad_types = set(rules["realistic_ai_formats"])
    cap = float(rules["max_format_share"])
    band = {p: int(b[1]) for p, b in rules["posts_per_week"].items()}
    ledger, damaged = C.read_ledger(os.path.join(root, "data", "g6", "post_ledger.jsonl"))
    today = now.astimezone(C.TZ).date()
    tomorrow = today + dt.timedelta(days=1)
    out = {"books": [], "rules_notes": rules.get("notes", []), "at": _now_iso(now), "dry_run": dry_run,
           "cap": cap}
    if damaged:    # can't tell what is already queued, so nothing is withdrawn
        out["why"] = f"post ledger has {len(damaged)} damaged line(s); nothing withdrawn until it is fixed"
        return _replan_done(root, out, dry_run)
    budget = {"renders": 0}            # AK-102: at most one render per run, so the task stays inside 30 min
    reviews = latest_verdicts(root)    # AK-131: stuck posts are re-planned ahead of their slot
    redrafts = _read(os.path.join(root, "data", "g6", "redrafts.json"), {}) or {}
    redrafts = redrafts if isinstance(redrafts, dict) else {}
    for b in find_books(root):
        rec = {"book": b["slug"], "withdrawn": 0, "weeks": []}
        out["books"].append(rec)
        if not dry_run:       # AK-139: before the re-plan reads posts.json, so it sees the new cuts
            rec["cuts"] = cut_missing(root, b, today, runner)
        doc = _read(b["posts"], {})
        if not isinstance(doc, dict) or not isinstance(doc.get("posts"), list):
            rec["why"] = "posts.json unreadable"
            continue
        posts = [p for p in doc["posts"] if isinstance(p, dict) and p.get("post_id")]

        def unsent(p):    # not with any platform: no ledger record, or only planned/expired here, no remote id
            r = ledger.get(p["post_id"])
            return r is None or (r.get("status") in ("planned",) + C.REPLANNABLE and not r.get("remote_id"))
        man = _read(b["manifest"], {}) or {}
        by_id = {a.get("variant_id"): a for a in (man.get("assets") or []) if isinstance(a, dict)}

        def old_look(p):      # AK-102: an unsent video post on a clip rendered before the brand look
            a = by_id.get(p.get("asset_variant_id"))
            return (str(p.get("date") or "") >= AK102_FROM and isinstance(a, dict)
                    and str(a.get("type", "")).startswith("video_") and not _look_ok(a))

        def old_pin(p):       # AK-140: an unsent post on a pin drawn before the textured look
            a = by_id.get(p.get("asset_variant_id"))
            return (str(p.get("date") or "") >= AK102_FROM and isinstance(a, dict)
                    and a.get("type") == "pinterest_pin" and not _look_ok(a))
        def stuck(p):         # AK-131: due within STUCK_DAYS, sent back for what a rewrite can't fix
            return stuck_why(p, reviews, redrafts, today) is not None

        def retired(p):       # AK-131: a format the Director retired (e.g. the illustrated hand), any week
            a = by_id.get(p.get("asset_variant_id"))
            return isinstance(a, dict) and a.get("template") in D.RETIRED_TEMPLATES
        bad = [p for p in posts if p.get("status") not in ("withdrawn",)
               and (_fmt(p) in bad_types or old_look(p) or old_pin(p) or retired(p) or stuck(p))
               and unsent(p) and (D._iso(p.get("date")) or tomorrow) >= tomorrow - dt.timedelta(days=1)]
        held = [p["post_id"] for p in posts if _fmt(p) in bad_types and not unsent(p)
                and (ledger[p["post_id"]] or {}).get("status") in C.LIVE_STATES]
        if held:
            rec["already_with_coordinator"] = held      # reported, never touched: it may be queued already
        gone = {p["post_id"] for p in posts if p.get("status") == "withdrawn"
                and (_fmt(p) in bad_types or p.get("withdrawn_by") in ("AK-102", "AK-131", "AK-138", "AK-140"))}
        # AK-140: AK-138 (the writer) withdraws a post whose words failed twice "so the slot is re-planned";
        # until now its slot was never counted here, so those days stayed empty (5 Cottagecore pins, 23 Nov)
        if bad and any(old_look(p) for p in bad) and not dry_run and not _ensure_look_videos(root, b, runner, rec, budget):
            continue                    # AK-102: never withdraw before the replacements exist
        if bad and any(old_pin(p) for p in bad) and not dry_run and not _ensure_look_pins(root, b, runner, rec):
            continue                    # AK-140: the same for pins
        if bad:
            man = _read(b["manifest"], {}) or {}
            blooms = [a for a in (man.get("assets") or []) if isinstance(a, dict) and a.get("type") == "video_bloom"]
            if len(blooms) < BLOOM_MIN and not dry_run:
                try:
                    r = runner([sys.executable.replace("pythonw.exe", "python.exe"), os.path.join(AGENTS_DIR, "g6_bloom_video.py"),
                                "--manifest", b["manifest"], "--n", str(BLOOM_MIN)],
                               cwd=root, capture_output=True, text=True, timeout=1200)   # task limit is 30 min
                except subprocess.TimeoutExpired:   # finished clips are kept; the next run makes the rest
                    r = type("R", (), {"stdout": "renderer ran out of time (20 min)", "stderr": ""})()
                man = _read(b["manifest"], {}) or {}
                blooms = [a for a in (man.get("assets") or []) if isinstance(a, dict) and a.get("type") == "video_bloom"]
                if len(blooms) < BLOOM_MIN:
                    tail = ((getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "")).strip().splitlines()[-1:]
                    rec["why"] = (f"waiting for colour-bloom videos ({len(blooms)} of {BLOOM_MIN}): "
                                  + (tail[0][:160] if tail else "renderer gave no output") + "; tries again next run")
                    continue
            if dry_run:
                rec["would_withdraw"] = len(bad)
            else:
                stamp = _now_iso(now)
                for p in bad:
                    if stuck(p) and _fmt(p) not in bad_types and not retired(p):
                        p.update(status="withdrawn", withdrawn_at=stamp, withdrawn_by="AK-131",
                                 withdrawn_why=stuck_why(p, reviews, redrafts, today), withdrawn_asset_bad=True)
                    elif retired(p) and _fmt(p) not in bad_types:
                        tpl = by_id[p["asset_variant_id"]]["template"]
                        p.update(status="withdrawn", withdrawn_at=stamp, withdrawn_by="AK-131",
                                 withdrawn_why=f"format retired: {D.RETIRED_TEMPLATES[tpl]}")
                    elif old_pin(p) and _fmt(p) not in bad_types:
                        p.update(status="withdrawn", withdrawn_at=stamp, withdrawn_by="AK-140",
                                 withdrawn_why="pin drawn before the textured look (a title band, a table "
                                               "mockup or an airbrushed fill); replaced by a coloured-page "
                                               "pin, never patched")
                    elif _fmt(p) in bad_types:
                        p.update(status="withdrawn", withdrawn_at=stamp, withdrawn_by="AK-91",
                                 withdrawn_why=f"{_fmt(p)} looks like real footage but is AI-made: the owner's rule "
                                               "is that realistic content must never look AI")
                    else:
                        p.update(status="withdrawn", withdrawn_at=stamp, withdrawn_by="AK-102",
                                 withdrawn_why="video rendered before the brand look (pale fills, a title "
                                               "header, or a flat colour fill: AK-139); replaced by a "
                                               "brand-look clip, never patched")
                P.atomic_write_json(b["posts"], doc)
                rec["withdrawn"] = len(bad)
                # planned in our own ledger but never sent: close the plan here too (nothing exists remotely)
                lpath = os.path.join(root, "data", "g6", "post_ledger.jsonl")
                for p in bad:
                    if (ledger.get(p["post_id"]) or {}).get("status") == "planned":
                        C.append_event(lpath, p["post_id"], "expired", now,
                                       reason=f"withdrawn ({p.get('withdrawn_by')}): {p.get('withdrawn_why')}")
                        rec["unplanned"] = rec.get("unplanned", 0) + 1
        gone |= {p["post_id"] for p in bad}
        active = [p for p in posts if p["post_id"] not in gone and p.get("status") not in ("withdrawn", "blocked")]
        week_of = _week_starts(doc)
        # every withdrawn slot, minus the replacements already made for it (by any earlier re-plan)
        need: dict = {}
        for p in posts:
            d = D._iso(p.get("date"))
            if p["post_id"] in gone and d:
                need.setdefault(week_of(d), {}).setdefault((d, p.get("platform")), []).append(p["post_id"])
        stuck: dict = {}     # slots whose replacement exists but failed the writer's checks
        for p in posts:
            d = D._iso(p.get("date"))
            if d and REPLAN_ID_RE.search(p["post_id"]) and p["post_id"] not in gone:
                slot = need.get(week_of(d), {}).get((d, p.get("platform")))
                if slot:
                    slot.pop()
                    if p.get("status") == "blocked" and d >= tomorrow:
                        stuck.setdefault(week_of(d), []).append(
                            {"platform": p.get("platform"), "date": d.isoformat(),
                             "why": f"replacement {p['post_id']} is blocked by the writer's checks: "
                                    + "; ".join(map(str, ((p.get("checks") or {}).get("problems") or ["see posts.md"])[:1]))})
        nxt = max((int(m.group(1)) for p in posts for m in [REPLAN_ID_RE.search(p["post_id"])] if m), default=0) + 1
        open_n = 0
        for wk in sorted(need):
            end = wk + dt.timedelta(days=6)
            gaps = {k: len(v) for k, v in need[wk].items() if v}
            if (not gaps and not stuck.get(wk)) or end < today:   # nothing open, or a past week
                continue
            wrec = {"start": wk.isoformat(), "open_slots": sum(gaps.values()), "unfilled": list(stuck.get(wk, []))}
            rec["weeks"].append(wrec)
            want = []
            for plat in sorted({k[1] for k in gaps}, key=str):
                dates = sorted(d for (d, pl), n in gaps.items() if pl == plat for _ in range(n))
                for d in [d for d in dates if d < tomorrow]:
                    wrec["unfilled"].append({"platform": plat, "date": d.isoformat(),
                                             "why": "the day has passed or is today: too late for a new post"})
                dates = [d for d in dates if d >= tomorrow]
                mine = [D._iso(p.get("date")) for p in active if p.get("platform") == plat
                        and wk <= (D._iso(p.get("date")) or wk - dt.timedelta(days=1)) <= end]
                room = max(0, band.get(plat, 99) - len(mine)) if plat in band else 0
                pick = _spread(dates, mine, room)
                want += [{"platform": plat, "date": d.isoformat()} for d in pick]
                for d in pick:
                    dates.remove(d)
                for d in dates:
                    wrec["unfilled"].append({"platform": plat, "date": d.isoformat(),
                                             "why": _band_why(plat, len(mine) + len(pick), band.get(plat))
                                             if plat in band else "not a platform we post to"})
            wrec["requested"] = len(want)
            if not want:
                wrec["replanned"] = False
                open_n += len(wrec["unfilled"])
                continue
            if dry_run:
                wrec["would_request"] = want
                open_n += len(wrec["unfilled"])
                continue
            tag = f"r{nxt}"
            nxt += 1
            draft_slots(root, b, wk, active, want, tag, runner, wrec)
            refill = refill_video_slots(root, b, wk, wrec, gone, tomorrow, f"r{nxt}", runner, budget)   # AK-190
            if refill:
                wrec["fresh_clip"] = refill
                nxt += 1 if refill.get("tag") else 0
            open_n += len(wrec["unfilled"])
        rec["open_slots_left"] = open_n
        if not rec["weeks"] and not bad:
            rec["why"] = "nothing to replace"
        if not dry_run:
            refresh_final_posts(b, now)
        rec["upcoming_mix"] = upcoming_mix(b, today, cap, extra_gone={p["post_id"] for p in bad}, ledger=ledger)
    out["renders"] = budget["renders"]      # AK-144: the perf run renders a calm video only when this is 0
    return _replan_done(root, out, dry_run)


VIDEO_PLATFORMS = ("instagram", "tiktok", "youtube_shorts")
CLIP_SHORT_RE = re.compile(r"no .*(asset|clip).*left|no unused asset")


def clip_short(u: dict, tomorrow: dt.date) -> bool:
    """AK-190: an unfilled video slot (tomorrow or later) that is empty only because no unused clip is left."""
    return (isinstance(u, dict) and u.get("platform") in VIDEO_PLATFORMS and str(u.get("date") or "") >= tomorrow.isoformat()
            and bool(CLIP_SHORT_RE.search(str(u.get("why") or ""))))


def _bloom_max() -> int:
    try:
        import g6_bloom_video as BV
        return int(BV.MAX_CLIPS)
    except Exception:  # noqa: BLE001 - the renderer's own check still refuses a bad --n
        return 60


def render_blooms(root: str, b: dict, extra: int, runner=subprocess.run, budget: dict | None = None) -> dict:
    """Render `extra` more brand-look colour-bloom clips for a book (g6_bloom_video, the AK-102/139 path; the
    script only adds what is missing up to --n). At most one render per run, all books (the task's 30 min).
    -> {"ok": made at least one, "have", "made", "why"}. Never raises."""
    def count() -> int:
        man = _read(b["manifest"], {}) or {}
        return sum(1 for a in man.get("assets") or [] if isinstance(a, dict) and a.get("type") == "video_bloom"
                   and _look_ok(a))
    have = count()
    budget = budget if budget is not None else {"renders": 0}
    if budget.get("renders", 0) >= 1:
        return {"ok": False, "have": have, "made": 0, "why": "this run already rendered a video; the next run renders"}
    budget["renders"] = budget.get("renders", 0) + 1
    try:
        r = runner([sys.executable.replace("pythonw.exe", "python.exe"), os.path.join(AGENTS_DIR, "g6_bloom_video.py"),
                    "--manifest", b["manifest"], "--n", str(min(have + max(1, int(extra)), _bloom_max()))],
                   cwd=root, capture_output=True, text=True, timeout=1200)
        tail = ((getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "")).strip().splitlines()[-1:]
    except Exception as e:  # noqa: BLE001 - a render must never stop the run (finished clips are kept)
        tail = [f"{type(e).__name__}: {e}"]
    now_have = count()
    return {"ok": now_have > have, "have": now_have, "made": max(0, now_have - have),
            "why": "" if now_have > have else (tail[0][:200] if tail else "renderer gave no output")}


def refill_video_slots(root: str, b: dict, wk: dt.date, wrec: dict, gone: set, tomorrow: dt.date, tag: str,
                       runner=subprocess.run, budget: dict | None = None) -> dict | None:
    """AK-190 (Destroyer row 85): a withdrawn Instagram / TikTok / YouTube slot that the Creative Director left
    empty because no unused clip is left gets a fresh brand-look clip rendered now, and the slot is drafted
    again in the same run (before: it stayed empty; AK-180's loop owner rendered a clip but only a later
    re-plan used it). Updates wrec["unfilled"]; returns what it did, or None when no slot was short."""
    short = [u for u in wrec.get("unfilled") or [] if clip_short(u, tomorrow)]
    if not short:
        return None
    clip = render_blooms(root, b, len(short), runner, budget)
    out = {"slots": len(short), "clip": clip}
    if not clip["ok"]:
        for u in short:
            u["why"] = f"{u.get('why')}; a fresh clip could not be made now ({clip['why']})"
        return out
    doc = _read(b["posts"], {}) or {}
    active = [p for p in doc.get("posts") or [] if isinstance(p, dict) and p.get("post_id")
              and p["post_id"] not in gone and p.get("status") not in ("withdrawn", "blocked")]
    sub = draft_slots(root, b, wk, active, [{"platform": u["platform"], "date": u["date"]} for u in short], tag,
                      runner, {"unfilled": []})
    wrec["unfilled"] = [u for u in wrec["unfilled"] if u not in short] + sub["unfilled"]
    out.update(tag=tag, brief=sub.get("brief"), drafts=sub.get("drafts"), still_unfilled=len(sub["unfilled"]))
    return out


def draft_slots(root: str, b: dict, wk: dt.date, active: list[dict], want: list[dict], tag: str,
                runner=subprocess.run, wrec: dict | None = None) -> dict:
    """Draft posts for exactly these {platform, date} slots of week `wk` (AK-91 re-plan; AK-180 loop owner):
    the Creative Director picks an unused asset per slot (--slots, --keep), the Content Writer drafts them,
    and they go through the usual reviewer and veto window. Updates and returns `wrec` (brief, tag, mix,
    drafts, unfilled)."""
    wrec = wrec if wrec is not None else {"unfilled": []}
    wrec.setdefault("unfilled", [])
    end = wk + dt.timedelta(days=6)
    import g6_creative_director as D
    kept = [{"platform": p.get("platform"), "asset_variant_id": p.get("asset_variant_id"),
             "asset_type": _fmt(p), "date": p.get("date"),
             "week": wk <= (D._iso(p.get("date")) or wk - dt.timedelta(days=1)) <= end}
            for p in active]
    pdir = os.path.dirname(b["posts"])
    keep_path = os.path.join(pdir, f"keep-{wk.isoformat()}-{tag}.json")
    slots_path = os.path.join(pdir, f"slots-{wk.isoformat()}-{tag}.json")
    P.atomic_write_json(keep_path, kept)
    P.atomic_write_json(slots_path, want)
    target = os.path.join(pdir, f"brief-{wk.isoformat()}-{tag}.json")
    cmd = [sys.executable.replace("pythonw.exe", "python.exe"), os.path.join(AGENTS_DIR, "g6_creative_director.py"),
           "--manifest", b["manifest"], "--concept", os.path.join(root, "out", b["slug"], "concept.json"),
           "--out", target, "--start", wk.isoformat(),
           "--keep", keep_path, "--slots", slots_path, "--tag", tag, "--root", root,
           "--metrics", os.path.join(root, "data", "performance", "post_metrics.jsonl"),
           "--state-dir", os.path.join(root, "data", "state"),
           "--needs-dir", os.path.join(root, "data", "needs"), "--honesty", "live"]
    try:
        r = runner(cmd, cwd=root, capture_output=True, text=True, timeout=300)
        ok = r.returncode == 0 and os.path.exists(target)
    except Exception as e:  # noqa: BLE001 - one week's failure must not stop the others
        ok, r = False, type("R", (), {"stdout": f"{type(e).__name__}: {e}", "stderr": ""})()
    brief = (_read(target, {}) or {}) if ok else {}
    wrec.update(brief=ok, tag=tag, mix=brief.get("mix"))
    if not ok:
        tail = ((getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "")).strip().splitlines()[-1:]
        wrec["why"] = "Creative Director failed: " + (tail[0][:160] if tail else "no output")
        wrec["unfilled"] += [{**w, "why": wrec["why"]} for w in want]
    wrec["unfilled"] += [u for u in brief.get("unfilled") or [] if isinstance(u, dict)]
    wrec["drafts"] = draft_next_week(root, b, target, wk, runner, tag=tag) if brief.get("slots") else None
    if wrec["drafts"] and not wrec["drafts"].get("ok"):
        wrec["unfilled"] += [{"platform": s.get("platform"), "date": s.get("date"),
                              "why": wrec["drafts"]["why"]} for s in brief["slots"]]
    elif wrec["drafts"]:     # drafts the writer's checks blocked: added, never sent, said here
        fresh = _read(b["posts"], {}) or {}
        wrec["unfilled"] += [{"platform": p.get("platform"), "date": p.get("date"),
                              "why": f"replacement {p['post_id']} is blocked by the writer's checks: "
                                     + "; ".join(map(str, ((p.get("checks") or {}).get("problems") or ["see posts.md"])[:1]))}
                             for p in (fresh.get("posts") or []) if isinstance(p, dict)
                             and str(p.get("post_id", "")).split(":")[-1].startswith(tag)
                             and p.get("status") == "blocked"]
    return wrec


def cut_missing(root: str, b: dict, today: dt.date, runner=subprocess.run) -> dict:
    """AK-139: give every upcoming video post that has no cut yet its cut and ending (V5).
    Before this the cut was made only once, when a week was drafted; a cut that failed then (no
    cover file, a clip the run could not read) left the post held for "no ending" until it expired.
    g6_video_finish skips posts already cut, withdrawn or blocked, and days that have passed."""
    doc = _read(b["posts"], {}) or {}
    man = _read(b["manifest"], {}) or {}
    vids = {a.get("variant_id") for a in (man.get("assets") or []) if isinstance(a, dict)
            and str(a.get("type", "")).startswith("video_")}
    import brand_palette as BP
    vids = {a.get("variant_id") for a in (man.get("assets") or []) if isinstance(a, dict)
            and a.get("variant_id") in vids and BP.look_ok(a)}       # old-look clips are re-planned, not cut
    todo = [p for p in (doc.get("posts") or []) if isinstance(p, dict) and p.get("asset_variant_id") in vids
            and not p.get("finish") and p.get("status") not in ("withdrawn", "blocked")
            and str(p.get("date") or "") >= today.isoformat()]
    if not todo:
        return {"needed": 0}
    try:
        r = runner([sys.executable.replace("pythonw.exe", "python.exe"), os.path.join(AGENTS_DIR, "g6_video_finish.py"),
                    "--posts", b["posts"], "--manifest", b["manifest"], "--from", today.isoformat()],
                   cwd=root, capture_output=True, text=True, timeout=900)
        lines = ((getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "")).strip().splitlines()
        return {"needed": len(todo), "rc": getattr(r, "returncode", None), "said": lines[:1] + lines[1:6]}
    except Exception as e:  # noqa: BLE001 - uncut posts stay held (V5) and are tried again next run
        return {"needed": len(todo), "rc": None, "said": [f"{type(e).__name__}: {str(e)[:160]}"]}


DONE_STATES = ("sent", "released", "failed", "expired")    # already out, or not going out: not plan


def upcoming_mix(b: dict, today: dt.date, cap: float, extra_gone: set | None = None,
                 ledger: dict | None = None) -> list[dict]:
    """Format mix of every upcoming week in posts.json: withdrawn and blocked drafts, and posts
    the ledger says already went out (or failed / expired), are left out."""
    import g6_creative_director as D
    doc = _read(b["posts"], {})
    if not isinstance(doc, dict) or not isinstance(doc.get("posts"), list):
        return []
    week_of = _week_starts(doc)
    weeks: dict = {}
    for p in doc["posts"]:
        d = D._iso(p.get("date")) if isinstance(p, dict) else None
        if (d and d >= today and p.get("status") not in ("withdrawn", "blocked")
                and p.get("post_id") not in (extra_gone or set())
                and ((ledger or {}).get(p.get("post_id")) or {}).get("status") not in DONE_STATES):
            f = _fmt(p) or "unknown"
            w = weeks.setdefault(week_of(d), {})
            w[f] = w.get(f, 0) + 1
    out = []
    for wk in sorted(weeks):
        fm = weeks[wk]
        n = sum(fm.values())
        top, k = max(fm.items(), key=lambda kv: kv[1])
        ok = k / n <= cap + 1e-9
        why = ""
        if not ok:
            why = f"{top} is {round(100 * k / n)}% of {n} posts"
            if len(fm) * cap < 1:
                why += f"; only {len(fm)} format(s) in the week, too few to stay under the cap"
        out.append({"start": wk.isoformat(), "posts": n, "formats": fm, "top_format": top,
                    "top_share": round(k / n, 3), "ok": ok, "why": why})
    return out


def refresh_final_posts(b: dict, now: dt.datetime) -> None:
    """posts.final.json without withdrawn drafts and with new drafts added, approvals kept, so
    the Growth Lead and the dashboard see the real plan before the next daily run rewrites it."""
    doc = _read(b["posts"], {})
    if not isinstance(doc, dict) or not isinstance(doc.get("posts"), list):
        return
    posts = [p for p in doc["posts"] if isinstance(p, dict) and p.get("post_id")]
    gone = {p["post_id"] for p in posts if p.get("status") == "withdrawn"}
    path = os.path.join(os.path.dirname(b["posts"]), "posts.final.json")
    fin = _read(path, {})
    old = [x for x in (fin.get("posts") or []) if isinstance(x, dict)] if isinstance(fin, dict) else []
    have = {x.get("post_id") for x in old}
    rows = [x for x in old if x.get("post_id") not in gone]
    rows += [{"post_id": p["post_id"], "platform": p.get("platform"), "date": p.get("date"),
              "title": p.get("title"), "text": p.get("text"), "hashtags": p.get("hashtags"),
              "asset_variant_id": p.get("asset_variant_id"), "revised_at": p.get("revised_at"),
              "approval": None}
             for p in posts if p["post_id"] not in gone and p["post_id"] not in have]
    try:
        P.atomic_write_json(path, {"schema": "g6.posts_final/v1", "generated_at": _now_iso(now),
                                   "note": "posts.json with approved revisions applied; rewritten on every "
                                           "coordinator run (and by the AK-91 re-plan)",
                                   "posts": rows})
    except Exception as e:  # noqa: BLE001 - a convenience file must never stop the run
        print(f"posts.final.json not written: {e}", file=sys.stderr)


def replan_note(rp: dict | None) -> str:
    """One sentence for the Coordinator's state reason when the re-plan left something open."""
    if not isinstance(rp, dict):
        return ""
    if rp.get("why"):
        return "Re-plan: " + rp["why"] + "."
    bits = []
    for bk in rp.get("books") or []:
        w_ = str(bk.get("why") or "")
        if w_.startswith(("waiting for", "brand-look")):     # AK-102: a render waiting or failed shows here
            bits.append(f"{bk['book']}: {w_}")
        n = bk.get("open_slots_left") or 0
        if n:
            kinds: dict = {}
            for w in bk.get("weeks") or []:
                for u in w.get("unfilled") or []:
                    k = _why_kind(str(u.get("why", "")))
                    kinds[k] = kinds.get(k, 0) + 1
            bits.append(f"{n} withdrawn video slot(s) of {bk['book']} not replaced ("
                        + ", ".join(f"{v} {k}" for k, v in sorted(kinds.items(), key=lambda kv: -kv[1])) + ")")
        for w in bk.get("upcoming_mix") or []:
            if not w.get("ok"):
                bits.append(f"week of {w['start']} breaks the {round(100 * float(rp.get('cap', 0.35)))}% "
                            f"format cap: {w['why']}")
    return ("Re-plan: " + "; ".join(bits) + ".") if bits else ""


def _why_kind(why: str) -> str:
    if "top of its band" in why:
        return "platform already at the top of its weekly band"
    if "would push it over" in why:
        return "would break the format cap (no unused asset in another format)"
    if "asset left" in why:
        return "no unused asset for that platform"
    if "day has passed" in why:
        return "day already passed"
    if "blocked by the writer" in why:
        return "replacement blocked by the writer's checks"
    return why[:80]


def _replan_done(root: str, out: dict, dry_run: bool) -> dict:
    out["note"] = replan_note(out)
    if not dry_run:
        try:
            P.atomic_write_json(os.path.join(root, REPLAN_FILE), out)
        except Exception as e:  # noqa: BLE001
            print(f"replan.json not written: {e}", file=sys.stderr)
    return out


def perf_daily(root: str, publishers, now: dt.datetime, runner=subprocess.run) -> dict:
    """The "KDP Performance Reader" task. A no-op with an honest state until something has
    been posted. Then it reads engagement (g6_performance_reader) and, near the end of each
    drafted week, asks the Creative Director for NEXT week's brief from those scores. It never
    rewrites the current week's brief: that would change posts the owner already approved
    (the Creative Director is weekly by design, docs/research/g6_creative_director.md)."""
    import g6_performance_reader as R
    ledger, _ = C.read_ledger(os.path.join(root, "data", "g6", "post_ledger.jsonl"))
    posted = [r for r in ledger.values() if r.get("status") in ("scheduled", "sent", "released")]
    out = {"posted": len(posted), "reader": None, "briefs": []}
    if not posted:
        st = R.write_state(root, None, publishers)          # "Nothing posted yet, so nothing to read."
        out["reader"] = st["reason"]
        return out
    rep = R.run(root, now, publishers)
    R.write_state(root, rep, publishers)
    out["reader"] = f"{rep.get('posts_tracked', 0)} posts read, {rep['rows']} new rows, result {rep['result']}"
    metrics = os.path.join(root, "data", "performance", "post_metrics.jsonl")
    # AK-72: no early return when there are no numbers yet. The Director handles a cold start
    # itself; without this, a platform that reports nothing would stop week 2 ever being planned.
    today = now.astimezone(C.TZ).date()
    for b in find_books(root):
        # AK-138: the book factory writes the first brief to out/<slug>/g6-brief.json, not posts/brief.json,
        # so a factory-made book (Toadstool Hollow) was skipped here and its plan simply ran out on 24 Nov
        brief = (_read(os.path.join(os.path.dirname(b["posts"]), "brief.json"), {})
                 or _read(os.path.join(root, "out", b["slug"], "g6-brief.json"), {}) or {})
        doc = _read(b["posts"], {})
        posts = (doc.get("posts") if isinstance(doc, dict) else None) or []
        dates = sorted(str(p.get("date")) for p in posts if isinstance(p, dict) and _iso_day(p.get("date")))
        if not brief:      # AK-138: said, not silently skipped (the dashboard shows "briefs")
            out["briefs"].append({"book": b["slug"], "ok": False, "why": "no first brief to plan the next week from"})
            continue
        # AK-138: a plan that has ended (or is empty) restarts tomorrow, never on a day that has passed
        last = dt.date.fromisoformat(dates[-1]) if dates else today
        nxt = max(last + dt.timedelta(days=1), today + dt.timedelta(days=1))
        target = os.path.join(os.path.dirname(b["posts"]), f"brief-{nxt.isoformat()}.json")
        if (nxt - today).days > NEXT_BRIEF_LEAD_DAYS:
            continue
        if os.path.exists(target) and not (_read(target, {}) or {}).get("slots"):
            os.remove(target)           # AK-180: an old empty brief is planned again (assets may have come since)
        if os.path.exists(target):      # planned on an earlier run but never drafted: draft it now
            d = draft_next_week(root, b, target, nxt, runner)
            out["briefs"].append({"book": b["slug"], "start": nxt.isoformat(), "path": target, "ok": True,
                                  "drafts": d})
            continue
        concept = os.path.join(root, "out", b["slug"], "concept.json")
        cmd = [sys.executable.replace("pythonw.exe", "python.exe"), os.path.join(AGENTS_DIR, "g6_creative_director.py"),
               "--manifest", b["manifest"], "--concept", concept, "--out", target, "--start", nxt.isoformat(),
               "--metrics", metrics, "--state-dir", os.path.join(root, "data", "state"),
               "--needs-dir", os.path.join(root, "data", "needs"), "--root", root,
               "--honesty", "simulated" if publishers.mock else "live"]
        r = runner(cmd, cwd=root, capture_output=True, text=True, timeout=300)
        ok = r.returncode == 0 and os.path.exists(target)
        if r.returncode == 4:           # AK-180: nothing left to plan; the loop owner fills the days ahead
            out["briefs"].append({"book": b["slug"], "start": nxt.isoformat(), "ok": False, "nothing_to_plan": True,
                                  "why": ((r.stdout or "").strip().splitlines() or ["nothing to plan"])[-1][:200]
                                  + "; the posting loop owner makes fresh pins/clips for the days ahead"})
            continue
        out["briefs"].append({"book": b["slug"], "start": nxt.isoformat(), "path": target, "ok": ok,
                              "drafts": draft_next_week(root, b, target, nxt, runner) if ok else None})
    return out


def creative_intel(root: str, runner=subprocess.run) -> str:
    """AK-55: learn weights from post_metrics, refresh trends, rescore drafts. Runs after the
    reader every day, if that agent is present (its branch may not be merged yet)."""
    script = os.path.join(root, "tools", "agents", "g6_creative_intel.py")
    if not os.path.isfile(script):
        return "not installed"
    r = runner([sys.executable.replace("pythonw.exe", "python.exe"), script, "daily"], cwd=root,
               capture_output=True, text=True, timeout=900)
    return "ok" if r.returncode == 0 else f"exit {r.returncode} (2 = a book failed)"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["daily", "status", "revise", "perf", "sync", "index", "replan"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--root", default=REPO)
    ap.add_argument("--mock", action="store_true", help="fake Buffer/YouTube; nothing is posted")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-site", action="store_true", help="don't deploy the website when a book goes live")
    ap.add_argument("--text-file")
    ap.add_argument("--title")
    ap.add_argument("--now")
    ap.add_argument("--log")
    a = ap.parse_args(argv)
    if a.log:  # pythonw has no console: the scheduled task writes here
        os.makedirs(os.path.dirname(os.path.abspath(a.log)), exist_ok=True)
        sys.stdout = sys.stderr = open(a.log, "a", encoding="utf-8")
    now = (dt.datetime.fromisoformat(a.now.replace("Z", "+00:00")) if a.now
           else dt.datetime.now(dt.timezone.utc))
    print(f"--- {_now_iso(now)} {a.cmd}")
    if a.cmd == "revise":
        if len(a.args) != 2 or not a.text_file:
            print("usage: revise <book-slug> <post_id> --text-file f.txt [--title ...]")
            return 2
        with open(a.text_file, encoding="utf-8") as f:
            print("saved:", revise(a.root, a.args[0], a.args[1], f.read().strip(), a.title, now))
        return 0
    if a.mock and not a.dry_run and os.path.abspath(a.root) == os.path.abspath(REPO):
        print("--mock against the real ledger would record fake posts; add --dry-run or use --root <temp>")
        return 2
    env = P.load_env(os.path.join(a.root, ".env"))
    P.CHANNELS_FILE = os.path.join(a.root, "data", "g6", "buffer_channels.json")
    pubs = P.Publishers(env, mock=a.mock)
    if a.cmd == "index":     # AK-72: rebuild the content index by hand
        path = write_content_index(a.root, now)
        print("content index:", path or "FAILED")
        return 0 if path else 2
    if a.cmd == "sync":      # AK-72: every few hours, so the ledger and dashboard know what really went out
        o = sync_outcomes(a.root, pubs, now, dry_run=a.dry_run)
        print(f"sent: {len(o['sent'])}, errors: {len(o['errors'])}, scheduled in Buffer: {o['scheduled_in_buffer']}"
              + (f", problem: {o['error']}" if o.get("error") else ""))
        for e in o["errors"]:
            print("  ERROR", e["post_id"], "-", e["why"])
        return 0 if o["ok"] else 3
    if a.cmd == "replan":    # AK-91: by hand; the daily "perf" run does the same
        print(json.dumps(replan_formats(a.root, now, dry_run=a.dry_run), ensure_ascii=False, indent=1))
        return 0
    if a.cmd == "perf":
        import time as _t
        started = _t.monotonic()
        try:     # AK-91: first, so next week's drafting sees the re-planned week
            rp = replan_formats(a.root, now)
        except Exception as e:  # noqa: BLE001 - a re-plan problem must never stop the reader
            rp = {"error": f"{type(e).__name__}: {e}"}
        try:     # AK-180: the loop owner fills any of the next days the re-plan left with nothing to post
            import g6_loop_owner as LO
            budget = {"renders": (rp.get("renders") if isinstance(rp, dict) else 1) or 0}
            owner = LO.fill(a.root, now, budget=budget)
            if isinstance(rp, dict):
                rp["renders"] = budget["renders"]
        except Exception as e:  # noqa: BLE001 - the owner must never stop the reader
            owner = {"error": f"{type(e).__name__}: {e}"}
        res = perf_daily(a.root, pubs, now)
        res["replan"] = rp
        res["loop_owner"] = owner
        res["creative_intel"] = creative_intel(a.root)
        write_content_index(a.root, now)
        try:     # AK-144: last, so a slow render (about 10 min) can never delay the reader or next week's drafts
            if not calm_has_time(_t.monotonic() - started):
                raise TimeoutError(f"skipped: the run had used {int(_t.monotonic() - started) // 60} min of its "
                                   f"{PERF_LIMIT_S // 60}; the calm render is tried on the next run")
            res["calm"] = ensure_calm(a.root, find_books(a.root), subprocess.run,
                                      {"renders": (rp.get("renders") if isinstance(rp, dict) else 1) or 0})
        except Exception as e:  # noqa: BLE001 - the relaxation format must never fail the daily run
            res["calm"] = {"error": f"{type(e).__name__}: {e}"}
        print(json.dumps(res, ensure_ascii=False))
        return 0
    rep, summ = daily(a.root, pubs, now, dry_run=a.dry_run or a.cmd == "status", site=not (a.no_site or a.mock),
                      write=a.cmd == "status" or not a.dry_run)
    print(summ["reason"])
    for k in ("held", "planned", "sent", "deferred", "rejected", "failed", "uncertain", "errors"):
        if rep.get(k):
            print(f"{k}: {len(rep[k])}")
            for x in rep[k][:5]:
                print("   ", json.dumps(x, ensure_ascii=False)[:200])
    print(f"result: {rep['result']}  mode: {rep['mode']}{'  (dry run)' if a.dry_run else ''}")
    return 0 if rep["result"] == "OK" else 3


if __name__ == "__main__":
    sys.exit(main())
