#!/usr/bin/env python3
"""
Work & fixes log (AK-82): what Claude sessions changed, in plain words, so it stops living only in chat.

Three sources, joined by the dashboard, so nothing depends on someone remembering:

  data/worklog.jsonl   one line per note, append-only. A later line with the same id updates it.
  git                  every merge on the main line. A merge nobody wrote a note for still shows.
  Jira                 tickets In Progress ("being worked on now"); read by the dashboard, passed in here.

The one command, right after each merge (it records the commit itself):

    python tools/worklog.py add --ticket AK-72 --status done --area marketing \
        --what "Next week's posts are now drafted automatically" --why "Posts stopped after 19 Nov"

    --status   doing | done | waiting   (waiting = waiting on the owner)
    --area     today | marketing | books | agents | sales | cost | dashboard
    --id       give the same id again to update a note (doing -> done). Default: made from ticket + what.

    python tools/worklog.py list            # the joined feed, newest first
    python tools/worklog.py check           # exit 1 when a recent merge has no plain note

Plain language only: this is read by the owner on the dashboard. No keys or passwords; they are refused.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
STATUSES = ("doing", "done", "waiting")
AREAS = ("today", "marketing", "books", "agents", "sales", "cost", "dashboard")
TICKET_RE = re.compile(r"^AK-\d{1,5}$")
TICKET_IN = re.compile(r"\bAK-\d{1,5}\b")
MAX_WHAT, MAX_WHY = 160, 240
TRACK_FROM = "2026-11-14T03:00:00Z"   # the rule "every merge gets a plain note" starts here; older merges are history
NOTE_GRACE_H = 2             # a merge may go this long without its note before it is reported
STALE_DOING_H = 48           # a "doing" note nobody touched for this long is flagged
COVER_WINDOW_H = 6           # a note this soon after a merge of the same ticket covers that merge
NOISE = re.compile(r"^(agent state snapshot|merge (main|remote-tracking|branch 'main'|origin/main)\b|wip\b)", re.I)
_SECRET = [re.compile(p, re.I) for p in (
    r"\b(sk|pk|rk|ghp|gho|xox[abp]|AKIA|AIza|ya29)[-_A-Za-z0-9]{12,}", r"-----BEGIN [A-Z ]*PRIVATE KEY",
    r"\b(password|passwd|token|secret|api[_ -]?key)\s*[:=]\s*\S{6,}", r"\b[A-Za-z0-9+/_-]{40,}\b")]
AREA_WORDS = (("marketing", r"post|pin|pinterest|tiktok|instagram|youtube|buffer|video|marketing|content|brief|caption"),
              ("books", r"book|cover|interior|page|handoff|kdp|toadstool|cottagecore|factory"),
              ("sales", r"sales|royalt|rank|scorekeeper|outcome sampler"),
              ("cost", r"spend|cost|usage|limit|budget|canopy|plan"),
              ("dashboard", r"dashboard|needs card|needs you|truth"),
              ("agents", r"agent|supervisor|auditor|chief of staff|ceo|backup|email|watchdog|task|schedul"))


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_ts(s) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def looks_like_secret(text: str) -> bool:
    t = str(text or "")
    for rx in _SECRET:
        for m in rx.finditer(t):
            s = m.group(0)
            if rx is _SECRET[-1] and (not (any(c.isdigit() for c in s) and any(c.isalpha() for c in s)) or "/" in s):
                continue  # a long plain word or a path, not a key
            return True
    return False


def guess_area(text: str) -> str:
    low = str(text or "").lower()
    for area, words in AREA_WORDS:
        if re.search(words, low):
            return area
    return "today"


def path_of(root: Path) -> Path:
    return root / "data" / "worklog.jsonl"


# ------------------------------------------------------------------ git

_git_cache: dict = {}


def _git(root: Path, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=8,
                           encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def head(root: Path) -> str | None:
    out = _git(root, "rev-parse", "HEAD")
    return out.strip() if out else None


def plain_subject(subject: str) -> str:
    """'Merge AK-72: next week drafted from claude/x' -> 'Next week drafted'."""
    t = re.sub(r"\s+from\s+\S+\s*$", "", subject.strip())
    t = re.sub(r"^merge\s+(claude/\S+\s*)?", "", t, flags=re.I)
    t = re.sub(r"^AK-\d+[^:()]{0,40}?:\s*", "", t.strip(" :()")).strip(" :()")
    return (t[:1].upper() + t[1:])[:MAX_WHAT] if t else subject[:MAX_WHAT]


def merges(root: Path, limit: int = 60, ttl: float = 60.0) -> tuple[list[dict], str | None]:
    """Merges and direct commits on the main line, newest first. (rows, why-not) - never raises.

    Cached for a minute: git is asked at most once a minute however often the page loads."""
    key = str(root)
    c = _git_cache.get(key)
    if c and time.time() - c[0] < ttl:
        return c[1], c[2]
    out = _git(root, "log", "--first-parent", f"-n{limit}", "--format=%H%x1f%cI%x1f%P%x1f%s")
    if out is None:
        res = ([], "git could not be read here")
    else:
        rows = []
        for line in out.splitlines():
            parts = line.split("\x1f")
            if len(parts) != 4 or NOISE.match(parts[3]):
                continue
            h, when, parents, subj = parts
            m = TICKET_IN.search(subj)
            rows.append({"commit": h, "at": parse_ts(when), "merge": len(parents.split()) > 1, "subject": subj,
                         "ticket": m.group(0) if m else None, "what": plain_subject(subj)})
        res = (rows, None)
    _git_cache[key] = (time.time(), *res)
    return res


# ------------------------------------------------------------------ the log

def load(root: Path) -> tuple[list[dict], int]:
    """Notes, latest line per id winning. (notes newest first, bad line count). Never raises."""
    p = path_of(root)
    by: dict[str, dict] = {}
    bad = 0
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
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
        at = parse_ts(r.get("at")) if isinstance(r, dict) else None
        if not isinstance(r, dict) or not r.get("id") or not str(r.get("what") or "").strip() \
                or r.get("status") not in STATUSES or not at:
            bad += 1
            continue
        prev = by.get(str(r["id"]))
        r = dict(r, _at=at, _first=prev["_first"] if prev else at, _n=(prev["_n"] + 1) if prev else 1)
        by[str(r["id"])] = r
    return sorted(by.values(), key=lambda r: r["_at"], reverse=True), bad


def make_id(ticket: str | None, what: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", what.lower()).strip("-")[:32]
    return f"{(ticket or 'note').lower()}-{slug}-{hashlib.sha1(what.encode()).hexdigest()[:6]}"


def add(root: Path, *, what: str, status: str, why: str = "", ticket: str | None = None, area: str | None = None,
        who: str = "", note_id: str | None = None, commit: str | None = "auto", now: dt.datetime | None = None) -> dict:
    """Append one note. Raises ValueError with a plain reason when it is refused."""
    what, why = " ".join(str(what or "").split()), " ".join(str(why or "").split())
    if not what:
        raise ValueError("--what is empty: say in plain words what changed")
    if len(what) > MAX_WHAT or len(why) > MAX_WHY:
        raise ValueError(f"too long: --what up to {MAX_WHAT} characters, --why up to {MAX_WHY}")
    if status not in STATUSES:
        raise ValueError(f"--status must be one of {', '.join(STATUSES)}")
    if ticket and not TICKET_RE.match(ticket):
        raise ValueError("--ticket must look like AK-72")
    if area and area not in AREAS:
        raise ValueError(f"--area must be one of {', '.join(AREAS)}")
    if looks_like_secret(what) or looks_like_secret(why):
        raise ValueError("that looks like a key or password: nothing was saved")
    rec = {"id": note_id or make_id(ticket, what), "at": iso(now or utcnow()), "what": what, "why": why,
           "status": status, "ticket": ticket, "area": area or guess_area(f"{what} {why}"), "who": who or None,
           "commit": head(root) if commit == "auto" else commit}
    p = path_of(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


# ------------------------------------------------------------------ the joined feed

def feed(root: Path, jira_issues: dict | None = None, now: dt.datetime | None = None, use_git: bool = True) -> dict:
    """Everything the dashboard shows. {"items": [...], "bad", "git_note", "unnoted": [...]}.

    item: {kind: note|merge|ticket, status, what, why, ticket, area, at, who, auto, stale}"""
    now = now or utcnow()
    notes, bad = load(root)
    rows, git_note = merges(root) if use_git else ([], "git not read")
    items: list[dict] = []
    for n in notes:
        age_h = (now - n["_at"]).total_seconds() / 3600
        items.append({"kind": "note", "status": n["status"], "what": n["what"], "why": n.get("why") or "",
                      "ticket": n.get("ticket"), "area": n.get("area") if n.get("area") in AREAS else "today",
                      "at": n["_at"], "who": n.get("who"), "auto": False, "commit": n.get("commit"),
                      "stale": n["status"] == "doing" and age_h > STALE_DOING_H})
    unnoted = []
    for m in rows:
        if not m["merge"] or not m["at"]:
            continue
        covered = any(
            (n.get("commit") and str(n["commit"]).startswith(m["commit"][:12])) or
            (m["ticket"] and n.get("ticket") == m["ticket"] and n["status"] == "done"
             and 0 <= (n["_at"] - m["at"]).total_seconds() <= COVER_WINDOW_H * 3600)
            for n in notes)
        if covered:
            continue
        if any(u["what"] == m["what"] for u in unnoted):   # the same change merged twice (two branches): one line
            continue
        it = {"kind": "merge", "status": "done", "what": m["what"], "why": "", "ticket": m["ticket"],
              "area": guess_area(m["subject"]), "at": m["at"], "who": None, "auto": True, "commit": m["commit"],
              "stale": False}
        items.append(it)
        unnoted.append(it)
    noted_doing = {i["ticket"] for i in items if i["status"] == "doing" and i["ticket"]}
    for key, iss in (jira_issues or {}).items():
        if not isinstance(iss, dict) or str(iss.get("status") or "").lower() != "in progress" or key in noted_doing:
            continue
        items.append({"kind": "ticket", "status": "doing", "what": str(iss.get("summary") or key)[:MAX_WHAT], "why": "",
                      "ticket": key, "area": guess_area(str(iss.get("summary") or "")), "at": None, "who": None,
                      "auto": True, "commit": None, "stale": False})
    old = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    items.sort(key=lambda i: i["at"] or old, reverse=True)
    return {"items": items, "bad": bad, "git_note": git_note, "unnoted": unnoted}


def gaps(root: Path, now: dt.datetime | None = None, days: float = 7) -> dict:
    """What the Truth Auditor reports: {"unnoted": merges with no plain note, "quiet": doing notes untouched 48 h,
    "bad", "git_note"}. Only merges after TRACK_FROM and older than the grace period count."""
    now = now or utcnow()
    f = feed(root, None, now)
    start = max(parse_ts(TRACK_FROM), now - dt.timedelta(days=days))
    late = [i for i in f["unnoted"] if i["at"] and start <= i["at"] <= now - dt.timedelta(hours=NOTE_GRACE_H)]
    return {"unnoted": late, "quiet": [i for i in f["items"] if i["stale"]], "bad": f["bad"], "git_note": f["git_note"]}


# ------------------------------------------------------------------ CLI

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Work & fixes log (AK-82)")
    ap.add_argument("--root", default=str(REPO))
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="add or update a note")
    a.add_argument("--what", required=True)
    a.add_argument("--why", default="")
    a.add_argument("--status", required=True, choices=STATUSES)
    a.add_argument("--ticket")
    a.add_argument("--area", choices=AREAS)
    a.add_argument("--who", default="")
    a.add_argument("--id", dest="note_id")
    sub.add_parser("list", help="the joined feed")
    c = sub.add_parser("check", help="exit 1 when a merge in the last days has no plain note")
    c.add_argument("--days", type=float, default=7)
    args = ap.parse_args(argv)
    root = Path(args.root)
    if args.cmd == "add":
        try:
            rec = add(root, what=args.what, why=args.why, status=args.status, ticket=args.ticket, area=args.area,
                      who=args.who, note_id=args.note_id)
        except ValueError as ex:
            print(f"Not saved: {ex}", file=sys.stderr)
            return 2
        print(f"Saved {rec['id']} ({rec['status']}, {rec['area']}). It shows on the dashboard at the next page load.")
        return 0
    f = feed(root)
    if args.cmd == "list":
        for i in f["items"][:40]:
            when = i["at"].astimezone().strftime("%d %b %H:%M") if i["at"] else "now"
            print(f"{when:13} {i['status']:7} {i['ticket'] or '-':7} {i['area']:9} {'(no note) ' if i['auto'] else ''}{i['what']}")
        if f["git_note"]:
            print(f"note: {f['git_note']}")
        return 0
    g = gaps(root, days=args.days)
    for i in g["unnoted"]:
        print(f"no plain note: {i['commit'][:9]} {i['ticket'] or '-'} {i['what']}")
    for i in g["quiet"]:
        print(f"quiet for 2 days: {i['ticket'] or '-'} {i['what']}")
    return 1 if g["unnoted"] or g["quiet"] else 0


if __name__ == "__main__":
    sys.exit(main())
