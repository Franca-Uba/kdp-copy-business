"""Supervisor, slice 4 (AK-77): did the work really happen in the outside world?

Independent checks around what the marketing agents own. The Supervisor never posts, edits a post or calls
Buffer: it reads the post ledger the coordinator writes (including the outcomes Buffer confirmed), the post
copy, the book's own facts, and asks our own website whether a picture or video is really there.

  post-failed    a post failed and was left: nothing retried it and nobody was asked        (incident 4)
  post-media     the picture or video of a post handed to Buffer, due in the next 3 days, is not on our site (incident 4)
  post-outcome   a post's day has passed and we still don't know whether it went out;
                 or nobody has asked Buffer for outcomes in the last day                    (incident 6)
  post-facts     a post that is going out, or went out, says the book is something it isn't (incident 5)
  identity       a connection is signed in to an account that is not the business account   (incident 7)
  posts-tomorrow tomorrow has fewer than the daily target (6) of posts ready                 (AK-202)

Reading only. One network call per media file to our own site (cached), and for identity one read-only
call per connection through the provider's official API, in the daily preflight only. Stdlib only.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import g0_ceo as ceo  # noqa: E402

TZ = ceo.TZ
BUSINESS_EMAIL = "brand@example.com"
GOING_OUT = ("planned", "sending", "scheduled")


def _finding(check, subject, status, what, severity="medium", action=None, evidence=None, urgent=False):
    import g0_supervisor as sv
    return sv.finding(check, subject, status, what, severity, action, evidence, urgent)


def load_posts(root: Path) -> tuple[list[dict], str | None]:
    """Every post we know of, with the latest thing the ledger says about it. (posts, error)."""
    ledger = root / "data" / "g6" / "post_ledger.jsonl"
    if not ledger.exists():
        return [], "no post ledger yet"
    last: dict[str, dict] = {}
    words: dict[str, dict] = {}     # the ledger's record of a post's words: what was handed over (sent_text), else a repair's text
    media: dict[str, str] = {}      # AK-202: the file the coordinator actually handed to Buffer (its planned event's media_path)
    due: dict[str, str] = {}        # AK-207: when the coordinator planned the post to go out (its planned event's due_at)
    for r in ceo.read_jsonl(ledger):
        if isinstance(r.get("post_id"), str) and r.get("event"):
            last[r["post_id"]] = r
            if isinstance(r.get("due_at"), str) and r["due_at"].strip():
                due[r["post_id"]] = r["due_at"]
            if isinstance(r.get("media_path"), str) and r["media_path"].strip():
                media[r["post_id"]] = r["media_path"]
            if isinstance(r.get("sent_text"), str) and r["sent_text"].strip():
                words[r["post_id"]] = {"text": r["sent_text"], "title": r.get("sent_title"), "from": "ledger (words sent)"}
            elif isinstance(r.get("text"), str) and r["text"].strip():
                words[r["post_id"]] = {"text": r["text"], "title": r.get("title"), "from": "ledger"}
    copy: dict[str, dict] = {}
    # posts.json is the writer's first draft and goes stale; posts.final.json has every approved revision applied.
    # The draft is read for the media path and date only; its WORDS are never trusted (see check_facts).
    for name, trusted in (("posts.json", False), ("posts.final.json", True)):
        for p in sorted((root / "out").glob(f"*/marketing/posts/{name}")) if (root / "out").is_dir() else []:
            d, err = ceo.read_json(p)
            rows = d.get("posts") if isinstance(d, dict) else d
            for it in rows if isinstance(rows, list) else []:
                if isinstance(it, dict) and isinstance(it.get("post_id"), str):
                    old = copy.get(it["post_id"], {})
                    copy[it["post_id"]] = {**old, **{k: v for k, v in it.items() if v is not None}, "_book": p.parents[2].name,
                                           "_words": "final file" if trusted else "draft file"}
    posts = []
    for pid, ev in last.items():
        c = copy.get(pid, {})
        parts = pid.split(":")
        w = words.get(pid)
        posts.append({"post_id": pid, "book": c.get("_book") or parts[0], "platform": c.get("platform") or (parts[1] if len(parts) > 1 else None),
                      # AK-207: the day the post is due is the ledger's planned due_at (local), not the draft's date. The planner
                      # moves a draft to a later free slot, so a 15 Dec draft queued in Buffer for 22 Dec was called "lost".
                      "date": _local_day(due.get(pid)) or c.get("date") or (parts[2] if len(parts) > 2 else None),
                      "due_at": due.get(pid),
                      "text": (w or c).get("text"), "title": (w or c).get("title"),
                      "words_from": w["from"] if w else c.get("_words", "draft file"),
                      "asset_path": c.get("asset_path"), "media_path": media.get(pid), "event": ev.get("event"), "at": ev.get("at"), "why": ev.get("why"),
                      "kind": ev.get("kind"), "has_copy": bool(c)})
    return posts, None


def _local_day(iso) -> str | None:
    try:
        t = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.astimezone(TZ).date().isoformat()


def _day(p: dict) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(p.get("date"))[:10])
    except ValueError:
        return None


def check_failed(posts: list[dict], now: dt.datetime) -> list[dict]:
    out = []
    for p in posts:
        age = ceo.hours_since(p.get("at"), now)
        if p["event"] == "failed" and age is not None and age >= 2:
            out.append(_finding("post-failed", p["post_id"], "fail",
                                f"The {p['platform']} post for {p['date']} failed {age:.0f} h ago and was left: {ceo.clean(p.get('why'), 140)}",
                                "high", {"type": "open_ticket", "title": f"A {p['platform']} post failed and nothing retried it",
                                         "text": f"{p['post_id']}: {ceo.clean(p.get('why'), 300)}. A failure may not be the last word "
                                                 "without a cause and a decision (retry, replace or drop)."},
                                ["data/g6/post_ledger.jsonl"]))
    return out or [_finding("post-failed", "all", "pass", "No post is sitting in a failed state", "info")]


EXPIRED_WINDOW_H = 26     # AK-196: one finding per day of expiries, raised at the first run after one happens


def check_expired(root: Path, now: dt.datetime, hours: float = EXPIRED_WINDOW_H) -> list[dict]:
    """AK-196: any post that expired unsent in the last day is a failure, always (7-9 Dec: 9 expired, the canary
    said "fixed", self-repair said "nothing to fix", nobody was told). Reads the ledger's own events."""
    ids, damaged = [], 0
    try:
        fh = open(root / "data" / "g6" / "post_ledger.jsonl", encoding="utf-8")
    except OSError:
        return []
    with fh:
        for line in fh:
            if '"expired"' not in line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                damaged += 1
                continue
            age = ceo.hours_since(r.get("at"), now)
            if r.get("event") == "expired" and age is not None and 0 <= age <= hours:
                ids.append(str(r.get("post_id")))
    if not ids:
        return [_finding("posts-expired", "Posting canary", "pass", "No post expired unsent in the last day", "info")]
    ids = sorted(set(ids))
    return [_finding("posts-expired", "Posting canary", "fail",
                     f"{len(ids)} post(s) expired unsent in the last day ({', '.join(ids[:4])}"
                     + (" and more" if len(ids) > 4 else "") + "): every planned post must go out",
                     "high", {"type": "open_ticket", "title": f"{len(ids)} post(s) expired unsent",
                              "text": "Posts expired unsent: " + ", ".join(ids[:20]) + ". AK-196: a planned post must "
                                      "never expire; find why its slot was not given back or refilled."},
                     ["data/g6/post_ledger.jsonl", "data/g6/canary.jsonl"])]


def check_tomorrow(root: Path, now: dt.datetime, coverage=None, target=None) -> list[dict]:
    """AK-202: tomorrow must have the daily target (about 6) of posts sent, planned or approved and waiting. Fewer is a
    failure, not a pass (12 Dec: 13-18 Dec had 0-3 approved posts each and every check said fine). Self-repair answers
    it by topping the days up and re-running the coordinator (fill + writer + reviewer); its retry limit and the
    3-in-7-days rule turn a day that stays short into one ticket. High when even every pending draft passing would
    not reach the target."""
    if (Path(root) / "data" / "g6" / "PAUSE").exists():
        return [_finding("posts-tomorrow", "Posting plan", "pass", "Posting is paused, so no posts are due tomorrow", "info")]
    try:
        import g6_loop_owner as LO
        tgt = LO.daily_target(str(root)) if target is None else int(target)
        if coverage is None:
            books = LO.live_books(str(root))
            if not books:          # nothing is live, so nothing is due: not this check's business
                return []
            rows = LO.coverage(str(root), now, days=2, books=books)
        else:
            rows = coverage(str(root), now, days=2)
    except Exception as e:  # noqa: BLE001 - a check that can't run says so, never "fine"
        return [_finding("posts-tomorrow", "Posting plan", "unknown",
                         f"Tomorrow's posting plan could not be read ({type(e).__name__})", "medium")]
    day = (now.astimezone(TZ).date() + dt.timedelta(days=1)).isoformat()
    row = next((r for r in rows or [] if isinstance(r, dict) and r.get("date") == day), None)
    if row is None or tgt <= 0:
        return [_finding("posts-tomorrow", "Posting plan", "unknown", f"No posting plan row for {day}", "low")]
    have = int(row.get("expected") or 0)
    pending = int(row.get("pending") or 0)
    if have >= tgt:
        return [_finding("posts-tomorrow", "Posting plan", "pass", f"Tomorrow ({day}) has {have} posts ready (target {tgt})",
                         "info")]
    short = have + pending < tgt
    return [_finding("posts-tomorrow", "Posting plan", "fail",
                     f"Tomorrow ({day}) has only {have} of {tgt} posts ready ({pending} draft(s) still waiting for the "
                     f"AI editor)" + ("; even if they all pass the day is short" if short else ""),
                     "high" if short else "medium",
                     None, ["data/g6/post_ledger.jsonl", "data/g6/loop_owner.json"])]


def check_outcome(root: Path, posts: list[dict], now: dt.datetime) -> list[dict]:
    out = []
    today = now.astimezone(TZ).date()
    late = [p for p in posts if p["event"] in ("sending", "scheduled") and p["platform"] != "youtube_shorts"
            and _day(p) is not None and _day(p) < today]
    for p in late[:5]:
        out.append(_finding("post-outcome", p["post_id"], "fail",
                            f"The {p['platform']} post for {p['date']} was handed over, its day has passed, and we have no record "
                            "that it went out or failed", "high",
                            {"type": "open_ticket", "title": f"Unknown outcome for a {p['platform']} post",
                             "text": f"{p['post_id']} is still '{p['event']}' in the ledger. Read its outcome from the platform."},
                            ["data/g6/post_ledger.jsonl"]))
    o, err = ceo.read_json(root / "data" / "g6" / "outcomes.json")
    waiting = [p for p in posts if p["event"] in ("sending", "scheduled")]
    if waiting:
        age = ceo.hours_since((o or {}).get("checked_at"), now) if isinstance(o, dict) else None
        if age is None or age > 26 or (isinstance(o, dict) and o.get("ok") is False):
            out.append(_finding("post-outcome", "sync", "fail",
                                "Nobody has asked Buffer what happened to our posts "
                                + ("yet" if age is None else f"for {age:.0f} h" if age > 26 else "successfully: the last check failed")
                                + f"; {len(waiting)} post(s) are waiting for an outcome", "high",
                                {"type": "open_ticket", "title": "Post outcomes are not being read back from Buffer",
                                 "text": "data/g6/outcomes.json is missing, old or failed. The dashboard's posted counts can't be trusted until it runs."},
                                ["data/g6/outcomes.json"]))
    return out or [_finding("post-outcome", "all", "pass", f"Every post whose day has passed has an outcome ({len(posts)} posts)", "info")]


def check_facts(root: Path, posts: list[dict], now: dt.datetime) -> list[dict]:
    """An independent second look with the same rule the reviewer uses: the checker is not the maker."""
    try:
        import g6_book_facts as bf
    except Exception as ex:
        return [_finding("post-facts", "all", "unknown", f"The book-facts rule could not be loaded ({type(ex).__name__})", "high")]
    out, checked, facts_cache = [], 0, {}
    for p in posts:
        recent = p["event"] == "sent" and (ceo.hours_since(p.get("at"), now) or 999) <= 7 * 24
        if not (p["event"] in GOING_OUT or recent) or not p["has_copy"]:
            continue
        if p["book"] not in facts_cache:
            concept, _ = ceo.read_json(root / "out" / p["book"] / "concept.json")
            facts_cache[p["book"]] = bf.facts_from_concept(concept)
        res = bf.check(" \n ".join(str(x) for x in (p.get("title"), p.get("text")) if x and x != "None"), facts_cache[p["book"]])
        checked += 1
        if res["ok"] is False and p.get("words_from") == "draft file":
            # Only the draft file has words for this post. On 13 Nov 2026 the draft file still held wording that had
            # already been corrected before sending, so a draft alone never accuses a post: it is "can't tell".
            out.append(_finding("post-facts", p["post_id"], "unknown",
                                f"The draft of the {p['platform']} post for {p['date']} says something untrue about the book, and the "
                                "neither the ledger nor posts.final.json records the words it will really be sent with", "medium"))
            continue
        if res["ok"] is False:
            sent = p["event"] == "sent"
            src = ""
            out.append(_finding("post-facts", p["post_id"], "fail",
                                f"The {p['platform']} post for {p['date']} " + ("went out saying" if sent else "is about to say")
                                + f" something untrue about the book{src}: {ceo.clean('; '.join(res['problems']), 200)}", "critical" if sent else "high",
                                {"type": "ask_owner", "title": f"A {p['platform']} post says something untrue about the book"
                                 + (" and has already gone out. Delete it?" if sent else ". Stop it?"),
                                 "text": ceo.clean("; ".join(res["problems"]), 300) + ". Reply: stop it / it is fine."},
                                ["data/g6/post_ledger.jsonl"], urgent=True))
        elif res["ok"] is None:
            out.append(_finding("post-facts", p["book"], "unknown", f"{p['book']}: the book's own description could not be read, so what "
                                "its posts say about it is not being double-checked", "high"))
            break
    return out or [_finding("post-facts", "all", "pass", f"{checked} outgoing or recent post(s) say only true things about the book", "info")]


def head(url: str, timeout: float = 8) -> int | None:
    """HTTP status of our own media file, or None when the site could not be reached."""
    for method in ("HEAD", "GET"):
        req = urllib.request.Request(url, method=method, headers={"User-Agent": "kdp-supervisor/1", "Range": "bytes=0-0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status
        except urllib.error.HTTPError as ex:
            if ex.code in (403, 405, 501) and method == "HEAD":
                continue
            return ex.code
        except Exception:
            return None
    return None


def check_media(root: Path, posts: list[dict], mem: dict, now: dt.datetime, fetch=head, budget_s: float = 40,
                clock=time.monotonic) -> list[dict]:
    base = (ceo.env_values(root, ("G6_SITE_BASE_URL",)).get("G6_SITE_BASE_URL") or "").rstrip("/")
    today = now.astimezone(TZ).date()
    # AK-226: only posts already handed to the platform. A planned post's media is deployed and confirmed by the coordinator
    # just before it sends (pre_send, AK-114), so checking it earlier cried 404 for files that were never late, and the
    # self-repair redeployed the site 6 times in a week for nothing.
    due = [p for p in posts if p["event"] in ("scheduled", "sending") and (p.get("media_path") or p.get("asset_path")) and p["platform"] != "youtube_shorts"
           and _day(p) is not None and today <= _day(p) <= today + dt.timedelta(days=3)]
    if not due:
        return [_finding("post-media", "all", "pass", "No post with media is due in the next 3 days", "info")]
    if not base.startswith("https://"):
        return [_finding("post-media", "all", "unknown", "The website address (G6_SITE_BASE_URL) is not set, so media can't be checked", "high")]
    seen_ok = mem.setdefault("media_ok", {})
    for k in [k for k, v in seen_ok.items() if (ceo.hours_since(v, now) or 99) > 6]:
        seen_ok.pop(k)
    out, start, unreachable, checked = [], clock(), 0, 0
    for p in sorted(due, key=lambda x: str(x["date"])):
        # AK-202: the URL Buffer was given (the ledger's media_path), not the draft's path: a draft can name its
        # finished cut while the post was scheduled with the base clip, and checking the cut cried "404" for a live file.
        url = (f"{base}/" + str(p["media_path"]).lstrip("/") if p.get("media_path")
               else f"{base}/media/{p['book']}/" + str(p["asset_path"]).replace("\\", "/"))
        if url in seen_ok:
            checked += 1
            continue
        if clock() - start > budget_s:
            break
        code = fetch(url)
        checked += 1
        if code == 200 or code == 206:
            seen_ok[url] = ceo.iso(now)
        elif code is None:
            unreachable += 1
        else:
            out.append(_finding("post-media", p["post_id"], "fail",
                                f"The {p['platform']} post for {p['date']} needs a file that is not on our website (HTTP {code}): "
                                f"{url.rsplit('/', 1)[-1][:70]}", "high",
                                {"type": "open_ticket", "title": f"Media missing from the website for a {p['platform']} post due {p['date']}",
                                 "text": f"{url} answered {code}. Publish the media before the post is sent, or the post will fail."},
                                ["data/g6/post_ledger.jsonl"]))
    if unreachable and not out:
        out.append(_finding("post-media", "site", "unknown", f"Our website did not answer for {unreachable} media file(s), so they could not be checked", "medium"))
    return out or [_finding("post-media", "all", "pass", f"The media for {checked} post(s) due in the next 3 days is on the website", "info")]


def run_checks(root: Path, mem: dict, now: dt.datetime, fetch=head) -> list[dict]:
    """The every-run part. Media is asked about at most once an hour."""
    posts, err = load_posts(root)
    if err:
        return [_finding("posts", "ledger", "unknown", f"Posts can't be supervised: {err}", "low")]
    out = (check_failed(posts, now) + check_outcome(root, posts, now) + check_facts(root, posts, now)
           + check_expired(root, now) + check_tomorrow(root, now))
    if (ceo.hours_since(mem.get("media_checked"), now) or 99) >= 1:
        mem["media_checked"] = ceo.iso(now)
        mem["media_last"] = [f for f in check_media(root, posts, mem, now, fetch) if f["status"] != "pass"]
    return out + [f for f in mem.get("media_last") or [] if isinstance(f, dict)]


# ------------------------------------------------------------------ identity (preflight only)


def gmail_email(root: Path) -> tuple[str | None, str | None]:
    """(email, error) of the mailbox the Email Agent is signed in to, through Gmail's own API."""
    import needs_checks as nc
    env, t = nc.env_values(root), nc.Transport()
    tok, _, why = nc._google_token(t, env, "GMAIL_REFRESH_TOKEN", ("GMAIL_CLIENT_ID", "YOUTUBE_CLIENT_ID"),
                                   ("GMAIL_CLIENT_SECRET", "YOUTUBE_CLIENT_SECRET"))
    if not tok:
        return None, why
    st, doc = t.request("GET", "https://gmail.googleapis.com/gmail/v1/users/me/profile", {"Authorization": f"Bearer {tok}"})
    if st == 200 and isinstance(doc, dict) and doc.get("emailAddress"):
        return str(doc["emailAddress"]).strip().lower(), None
    return None, f"Gmail answered HTTP {st}"


def drive_email(root: Path) -> tuple[str | None, str | None]:
    import shutil

    import g0_drive_backup as db
    exe = db.rclone_exe() if os.path.exists(db.rclone_exe()) else shutil.which("rclone")
    if not exe:
        return None, "rclone was not found"
    e = db.drive_email(exe)
    return (e, None) if e else (None, "Drive did not say which account the backup uses")


PROBES = {"Email inbox (Gmail)": gmail_email, "Nightly backup (Google Drive)": drive_email}


def check_identity(root: Path, probes: dict | None = None, expected: str = BUSINESS_EMAIL) -> list[dict]:
    out = []
    for name, fn in (probes or PROBES).items():
        try:
            email, err = fn(root)
        except Exception as ex:
            email, err = None, f"{type(ex).__name__}"
        if not email:
            out.append(_finding("identity", name, "unknown", f"{name}: could not confirm which account it is signed in to ({ceo.clean(err, 80)})", "medium"))
        elif email.lower() != expected:
            hidden = email[:2] + "***@" + email.split("@")[-1]
            out.append(_finding("identity", name, "fail", f"{name} is signed in to {hidden}, not the business account {expected}", "critical",
                                {"type": "ask_owner", "title": f"{name} is connected to the wrong account",
                                 "text": f"It should be {expected}. It needs signing in again with the business account. Reply when done."},
                                urgent=True))
        else:
            out.append(_finding("identity", name, "pass", f"{name} is on the business account", "info"))
    return out
