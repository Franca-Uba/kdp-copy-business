#!/usr/bin/env python3
"""
Slot ledger (G5 Publish & Handoff, AK-18).

KDP lets an account create up to 2 new titles per format per week, and (since
the 5 Oct 2026 update) submit up to 2 new titles per format per week for the
first time. Both allowances reset every Sunday at 12:00 AM UTC; that is
Saturday 7 pm (winter) or 8 pm (summer) in Toronto. Unused allowance does not
roll over.
  Source: KDP Community, "Update on KDP Title Creation Limits", posted
  2026-09-21, updated 2026-10-05. Read in a browser on 2026-11-07:
  https://www.kdpcommunity.com/s/article/KDP-Title-Creation-Limits-Update

This file only RECORDS what the owner does by hand in KDP. Nothing here talks
to KDP or Amazon (AK-2: no bot touches KDP).

Every slot decision is recorded as one line in data/slot_ledger.jsonl:
  publish   created and submitted in one sitting (uses a creation AND a submission)
  draft     created in KDP but not submitted yet (uses a creation only)
  submit    first submission of a draft made earlier (uses a submission only)
  hold      a deliberate HOLD: nothing good enough this time (AK-5)
  void      cancels an earlier line that was a mistake; nothing is ever edited

The file is append-only, one JSON object per line, readable in Notepad.

HOLD tripwire (AK-5): two deliberate HOLDs in a row means Gate 1 is broken. A
third HOLD in a row is refused unless --override says why, and the dashboard
stays red until a book is published.

A slot that ends its week with nothing recorded is an EMPTY slot, not a HOLD
(AK-181). Nobody decided "nothing was good enough", so it says nothing about
Gate 1. It neither counts toward the tripwire nor breaks a HOLD streak.
empty_slot_cause() names the real reason from what the agents report: a
finished book waiting for the owner's KDP upload, a factory stage that failed,
or no Gate-1-ready concept in the backlog.

    python tools/slot_ledger.py status            # slots left, next reset, tripwire
    python tools/slot_ledger.py publish "Cottagecore Kitchen" [--at "2026-11-08 14:30"]
    python tools/slot_ledger.py hold --reason "nothing in the backlog passed Gate 2"
    python tools/slot_ledger.py void 3 --reason "typed the wrong title"

Times given without a zone are read as Toronto time and stored in UTC.
Exit codes: 0 ok · 1 refused · 2 ledger unreadable · 3 tripwire is tripped (status only).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo("America/Toronto")
except Exception:  # no tz database: fall back to this machine's zone
    LOCAL_TZ = dt.datetime.now().astimezone().tzinfo

HERE = Path(__file__).resolve().parent.parent
DEFAULT_LEDGER = HERE / "data" / "slot_ledger.jsonl"

SLOTS_PER_WEEK = 2
FORMATS = ("paperback", "ebook", "hardcover")
TRACKED = ("paperback",)  # the plan is paperback only (HANDOVER §3); others are counted if recorded
RULE_START = dt.datetime(2026, 9, 21, tzinfo=dt.timezone.utc)  # the 2-a-week rule took effect
TRIPWIRE = 2
SOURCE = ("KDP Community, 'Update on KDP Title Creation Limits', posted 2026-09-21, updated 2026-10-05; "
          "verified 2026-11-07. https://www.kdpcommunity.com/s/article/KDP-Title-Creation-Limits-Update")
KINDS = ("publish", "draft", "submit", "hold", "void")
UTC = dt.timezone.utc


# ---------------------------------------------------------------- time

def utcnow() -> dt.datetime:
    return dt.datetime.now(UTC)


def week_start(t: dt.datetime) -> dt.datetime:
    """Sunday 00:00 UTC at or before t. Monday is weekday 0, Sunday is 6."""
    t = t.astimezone(UTC)
    days_since_sunday = (t.weekday() + 1) % 7
    return (t - dt.timedelta(days=days_since_sunday)).replace(hour=0, minute=0, second=0, microsecond=0)


def next_reset(t: dt.datetime) -> dt.datetime:
    return week_start(t) + dt.timedelta(days=7)


def parse_when(s: str) -> dt.datetime:
    """'2026-11-08 14:30' (Toronto), '2026-11-08T19:30Z' or any ISO time with an offset."""
    s = s.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    t = dt.datetime.fromisoformat(s.replace(" ", "T", 1) if "T" not in s else s)
    if t.tzinfo is None:
        t = t.replace(tzinfo=LOCAL_TZ)
    return t.astimezone(UTC)


def iso(t: dt.datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def local(t: dt.datetime) -> str:
    return t.astimezone(LOCAL_TZ).strftime("%a %d %b %H:%M %Z")


def countdown(td: dt.timedelta) -> str:
    s = max(0, int(td.total_seconds()))
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d {h}h" if d else f"{h}h {m}m"


# ---------------------------------------------------------------- reading

class LedgerError(Exception):
    pass


def load(path: Path) -> tuple[list[dict], list[str]]:
    """All valid entries, plus one message per problem. Never raises.
    Any problem makes the whole ledger untrusted: writes are refused."""
    entries: list[dict] = []
    errors: list[str] = []
    if not path.exists():
        return entries, errors
    try:
        raw = path.read_bytes()
    except OSError as ex:
        return [], [f"cannot read {path}: {ex}"]
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return [], [f"{path.name} is not UTF-8 text"]
    if text and not text.endswith("\n"):
        errors.append(f"line {text.count(chr(10)) + 1}: the last line is cut off (no line end); a write may have been interrupted")
    ids: dict[int, dict] = {}
    last_id = 0
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
        except ValueError:
            errors.append(f"line {n}: not valid JSON")
            continue
        problem = check(d, ids, last_id)
        if problem:
            errors.append(f"line {n}: {problem}")
            continue
        d["_at"] = parse_when(d["at"])
        ids[d["id"]] = d
        last_id = d["id"]
        entries.append(d)
    return entries, errors


def check(d, ids: dict, last_id: int) -> str | None:
    if not isinstance(d, dict):
        return "not a JSON object"
    if not isinstance(d.get("id"), int) or isinstance(d.get("id"), bool):
        return "missing a whole-number id"
    if d["id"] <= last_id:
        return f"id {d['id']} is not after the previous id {last_id} (lines out of order or duplicated)"
    if d.get("kind") not in KINDS:
        return f"unknown kind {d.get('kind')!r}"
    try:
        at = parse_when(str(d.get("at", "")))
    except ValueError:
        return f"unreadable time {d.get('at')!r}"
    if not str(d.get("at", "")).endswith("Z"):
        return "time must be stored in UTC (ending in Z)"
    k = d["kind"]
    if k == "void":
        ref = d.get("ref")
        if ref not in ids:
            return f"void points at id {ref!r}, which is not an earlier line"
        if ids[ref]["kind"] == "void":
            return "a void cannot cancel another void"
        if not str(d.get("reason") or "").strip():
            return "a void needs a reason"
        return None
    if d.get("format") not in FORMATS:
        return f"unknown format {d.get('format')!r}"
    if at < RULE_START:
        return "dated before the 2-a-week rule started (2026-09-21)"
    if k in ("publish", "draft", "submit") and not str(d.get("title") or "").strip():
        return f"a {k} needs a title"
    if k == "hold" and not str(d.get("reason") or "").strip():
        return "a HOLD needs a reason"
    return None


def live(entries: list[dict]) -> list[dict]:
    voided = {e["ref"] for e in entries if e["kind"] == "void"}
    return [e for e in entries if e["kind"] != "void" and e["id"] not in voided]


# ---------------------------------------------------------------- the rules

def week_counts(entries: list[dict], ws: dt.datetime, fmt: str) -> dict:
    es = [e for e in live(entries) if e["format"] == fmt and week_start(e["_at"]) == ws]
    c = {"created": sum(e["kind"] in ("publish", "draft") for e in es),
         "submitted": sum(e["kind"] in ("publish", "submit") for e in es),
         "held": sum(e["kind"] == "hold" for e in es), "entries": sorted(es, key=lambda e: (e["_at"], e["id"]))}
    c["decided"] = c["submitted"] + c["held"]
    return c


def refuse_reason(entries: list[dict], kind: str, fmt: str, at: dt.datetime) -> str | None:
    c = week_counts(entries, week_start(at), fmt)
    wk = f"the week starting {week_start(at):%a %d %b} 00:00 UTC"
    if kind in ("publish", "draft") and c["created"] >= SLOTS_PER_WEEK:
        return f"KDP allows only {SLOTS_PER_WEEK} new {fmt} titles to be created in {wk}; {c['created']} already are."
    if kind in ("publish", "submit", "hold") and c["decided"] >= SLOTS_PER_WEEK:
        return (f"Both {fmt} slots in {wk} are already decided ({c['submitted']} used, {c['held']} held). "
                "Slots don't roll over. If one of those lines is a mistake, void it first.")
    return None


def decisions(entries: list[dict], now: dt.datetime, formats=TRACKED) -> list[dict]:
    """Every slot decision in time order, including SILENT holds: slots in a
    finished week with nothing recorded. Tracking starts with the first entry."""
    es = [e for e in live(entries) if e["format"] in formats and e["kind"] in ("publish", "submit", "hold")]
    out = [{"kind": "used" if e["kind"] != "hold" else "hold", "at": e["_at"], "entry": e} for e in es]
    if not es:
        return out
    first = min(week_start(e["_at"]) for e in live(entries) if e["format"] in formats)
    cur = week_start(now)
    w = first
    while w < cur:
        for fmt in formats:
            c = week_counts(entries, w, fmt)
            for _ in range(max(0, SLOTS_PER_WEEK - c["decided"])):
                out.append({"kind": "silent", "at": w + dt.timedelta(days=7) - dt.timedelta(seconds=1),
                            "entry": None, "format": fmt})
        w += dt.timedelta(days=7)
    out.sort(key=lambda d: (d["at"], d["entry"]["id"] if d["entry"] else 10**9))
    return out


def hold_streak(entries: list[dict], now: dt.datetime, formats=TRACKED) -> list[dict]:
    """The deliberate HOLDs since the last used slot. Empty (silent) slots are
    skipped: they are not a Gate 1 verdict (AK-181)."""
    streak: list[dict] = []
    for d in decisions(entries, now, formats):
        if d["kind"] == "used":
            streak = []
        elif d["kind"] == "hold":
            streak = streak + [d]
    return streak


def empty_since_used(entries: list[dict], now: dt.datetime, formats=TRACKED) -> list[dict]:
    """Slots in finished weeks, since the last used slot, that ended with nothing recorded."""
    out: list[dict] = []
    for d in decisions(entries, now, formats):
        if d["kind"] == "used":
            out = []
        elif d["kind"] == "silent":
            out.append(d)
    return out


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def empty_slot_cause(root: Path) -> dict:
    """Why are KDP slots going unused right now? Read from what the agents
    report; never raises. kind is one of:
      waiting_on_owner  a finished book is waiting for her KDP upload
      factory_failed     a book stopped at a factory stage
      no_ready_concept   the backlog has nothing Gate 1 passed
      unknown            the reports could not be read or say nothing
    `books` lists the books behind it (title, stage, reason)."""
    root = Path(root)
    fac = _read_json(root / "data" / "state" / "g0_book_factory.json")
    books = fac.get("books") if isinstance(fac, dict) else None
    books = [b for b in books if isinstance(b, dict)] if isinstance(books, list) else []
    waiting = [b for b in books if b.get("stage") == "publish" and b.get("status") == "waiting"]
    failed = [b for b in books if b.get("status") == "failed"]
    bl = _read_json(root / "data" / "backlog.json")
    counts = bl.get("counts") if isinstance(bl, dict) else None
    ready = counts.get("ready") if isinstance(counts, dict) and isinstance(counts.get("ready"), int) else None
    if ready is None and isinstance(bl, dict) and isinstance(bl.get("candidates"), list):
        ready = sum(1 for c in bl["candidates"] if isinstance(c, dict) and c.get("status") == "ready")

    def brief(b):
        return {"book_id": str(b.get("book_id") or "?"), "stage": str(b.get("stage_label") or b.get("stage") or "?"),
                "reason": str(b.get("reason") or "")[:200]}
    causes = []
    if waiting:
        causes.append({"kind": "waiting_on_owner", "books": [brief(b) for b in waiting],
                       "fix": "Publish the waiting book on KDP; its Needs-you card has the steps."})
    if failed:
        causes.append({"kind": "factory_failed", "books": [brief(b) for b in failed],
                       "fix": "The factory retries nightly; an agent fixes the failing stage."})
    if ready == 0 and not waiting:
        causes.append({"kind": "no_ready_concept", "books": [],
                       "fix": "Gate 1 runs on the backlog; nothing has passed yet."})
    if not causes:
        causes.append({"kind": "unknown", "books": [],
                       "fix": "No agent report explains it" + ("" if fac else " (book factory state unreadable)") + "."})
    return {"kind": causes[0]["kind"], "causes": causes, "ready_concepts": ready}


def summary(path: Path, now: dt.datetime | None = None, formats=TRACKED, weeks_back: int = 8) -> dict:
    """Everything the dashboard and `status` show. Never raises."""
    now = now or utcnow()
    entries, errors = load(path)
    ws = week_start(now)
    out = {"path": str(path), "exists": path.exists(), "ok": not errors, "errors": errors, "now": now,
           "week_start": ws, "reset": next_reset(now), "until_reset": next_reset(now) - now,
           "slots": SLOTS_PER_WEEK, "formats": {}, "history": [], "streak": [], "empty": [], "tripped": False,
           "n_entries": len(entries), "source": SOURCE}
    if errors:
        return out
    for fmt in sorted(set(formats) | {e["format"] for e in live(entries) if week_start(e["_at"]) == ws}):
        c = week_counts(entries, ws, fmt)
        tiles = [{"state": "used" if e["kind"] in ("publish", "submit") else "held", "entry": e}
                 for e in c["entries"] if e["kind"] != "draft"]
        tiles += [{"state": "empty", "entry": None}] * (SLOTS_PER_WEEK - len(tiles))
        out["formats"][fmt] = {**c, "tiles": tiles[:SLOTS_PER_WEEK],
                               "drafts": [e for e in c["entries"] if e["kind"] == "draft"],
                               "left": max(0, SLOTS_PER_WEEK - max(c["created"], c["decided"]))}
    first = [week_start(e["_at"]) for e in live(entries) if e["format"] in formats]
    out["tracking_from"] = min(first) if first else None
    for i in range(weeks_back, 0, -1):
        w = ws - dt.timedelta(days=7 * i)
        row = []
        for fmt in formats:
            c = week_counts(entries, w, fmt)
            row += ["used"] * c["submitted"] + ["held"] * c["held"]
            # before tracking began nothing was expected; after, an empty slot is a silent HOLD
            gap = "silent" if out["tracking_from"] and w >= out["tracking_from"] else "pre"
            row += [gap] * max(0, SLOTS_PER_WEEK - c["decided"])
        out["history"].append({"week": w, "tiles": row})
    out["streak"] = hold_streak(entries, now, formats)
    out["empty"] = empty_since_used(entries, now, formats)
    out["tripped"] = len(out["streak"]) >= TRIPWIRE
    return out


# ---------------------------------------------------------------- writing

def append(path: Path, rec: dict, now: dt.datetime | None = None, override: str | None = None) -> dict:
    """Validate against the rules and append one line. Raises LedgerError."""
    now = now or utcnow()
    entries, errors = load(path)
    if errors:
        raise LedgerError("The ledger has problems, so nothing was written. Fix the file by hand first:\n  "
                          + "\n  ".join(errors))
    at = rec["_at"]
    if at > now + dt.timedelta(minutes=5):
        raise LedgerError(f"{iso(at)} is in the future. Record a slot after it happens in KDP.")
    if at < RULE_START:
        raise LedgerError("That is before the 2-a-week rule started (2026-09-21).")
    k = rec["kind"]
    if k == "void":
        ids = {e["id"]: e for e in entries}
        if rec["ref"] not in ids:
            raise LedgerError(f"There is no line with id {rec['ref']}.")
        if ids[rec["ref"]]["kind"] == "void":
            raise LedgerError("That line is itself a void; voids cannot be voided.")
        if rec["ref"] not in {e["id"] for e in live(entries)}:
            raise LedgerError(f"Line {rec['ref']} is already voided.")
    else:
        why = refuse_reason(entries, k, rec["format"], at)
        if why:
            raise LedgerError(why)
        if k == "hold" and rec["format"] in TRACKED:
            streak = hold_streak(entries, max(now, at), TRACKED)
            if len(streak) >= TRIPWIRE:
                if not (override or "").strip():
                    raise LedgerError(
                        f"TRIPWIRE: there are already {len(streak)} HOLDs in a row. "
                        "Two holds in a row means Gate 1 is broken: fix the gate instead of holding again (AK-5). "
                        "If you really must hold a third time, add --override \"why\".")
                rec["override"] = override.strip()
    line = {"v": 1, "id": max([e["id"] for e in entries], default=0) + 1,
            "recorded_at": iso(now), **{k2: v for k2, v in rec.items() if not k2.startswith("_")}}
    line["at"] = iso(at)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")
        f.flush()
    return line


# ---------------------------------------------------------------- CLI

def print_status(s: dict) -> int:
    if not s["ok"]:
        print("SLOT LEDGER UNREADABLE — nothing below can be trusted:")
        for x in s["errors"]:
            print("  " + x)
        print(f"File: {s['path']}")
        return 2
    print(f"Week: {s['week_start']:%a %d %b %Y} 00:00 UTC")
    print(f"Next reset: {local(s['reset'])}  ({iso(s['reset'])}, in {countdown(s['until_reset'])})")
    for fmt, f in s["formats"].items():
        tiles = " ".join({"used": "[BOOK]", "held": "[HOLD]", "empty": "[    ]"}[t["state"]] for t in f["tiles"])
        print(f"{fmt:<10} {tiles}   {f['left']} left")
        for t in f["tiles"]:
            if t["entry"]:
                e = t["entry"]
                print(f"           #{e['id']} {t['state']}: {e.get('title') or e.get('reason')}  ({local(e['_at'])})")
        for e in f["drafts"]:
            print(f"           #{e['id']} draft, not yet submitted: {e['title']}")
    if not s["n_entries"]:
        print("No slots recorded yet.")
    if s["tripped"]:
        print(f"\n!!! TRIPWIRE: {len(s['streak'])} HOLDs in a row.")
        print("!!! Gate 1 is broken. Fix the gate instead of holding again (AK-5).")
        return 3
    if s["streak"]:
        print(f"\nHOLDs in a row: {len(s['streak'])} of {TRIPWIRE} (one more trips the wire).")
    if s.get("empty"):
        print(f"\nEmpty slots since the last book: {len(s['empty'])} "
              "(nothing recorded; not HOLDs, so they don't count toward the tripwire).")
    return 0


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="KDP slot ledger: 2 new titles per format per week, reset Sunday 00:00 UTC")
    ap.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    ap.add_argument("--now", help=argparse.SUPPRESS)  # testing only
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("status")
    p.add_argument("--json", action="store_true")
    for k, help_ in (("publish", "you created AND submitted a new title in KDP"),
                     ("draft", "you created a title in KDP but did not submit it yet"),
                     ("submit", "you submitted, for the first time, a draft made earlier")):
        p = sub.add_parser(k, help=help_)
        p.add_argument("title")
        p.add_argument("--format", choices=FORMATS, default="paperback")
        p.add_argument("--at", help="when it happened; no zone = Toronto time (default: now)")
        p.add_argument("--note")
    p = sub.add_parser("hold", help="deliberately leave a slot empty")
    p.add_argument("--reason", required=True)
    p.add_argument("--format", choices=FORMATS, default="paperback")
    p.add_argument("--at")
    p.add_argument("--override", help="required for a third HOLD in a row: why the gate is not being fixed first")
    p = sub.add_parser("void", help="cancel a line that was a mistake")
    p.add_argument("id", type=int)
    p.add_argument("--reason", required=True)
    a = ap.parse_args(argv)
    try:
        now = parse_when(a.now) if a.now else utcnow()
    except ValueError:
        print(f"Unreadable --now {a.now!r}")
        return 1

    if a.cmd == "status":
        s = summary(a.ledger, now)
        if a.json:
            print(json.dumps({"ok": s["ok"], "errors": s["errors"], "week_start": iso(s["week_start"]),
                              "reset": iso(s["reset"]), "tripped": s["tripped"], "streak": len(s["streak"]),
                              "formats": {f: {"left": v["left"], "created": v["created"], "submitted": v["submitted"],
                                              "held": v["held"]} for f, v in s["formats"].items()},
                              "source": SOURCE}, indent=2))
            return 2 if not s["ok"] else 3 if s["tripped"] else 0
        return print_status(s)

    try:
        at = parse_when(a.at) if getattr(a, "at", None) else now
    except ValueError:
        print(f"Unreadable time {a.at!r}. Use e.g. \"2026-11-08 14:30\" (Toronto) or \"2026-11-08T19:30Z\".")
        return 1
    rec: dict = {"kind": a.cmd, "_at": at}
    if a.cmd == "void":
        rec.update(ref=a.id, reason=a.reason)
    else:
        rec["format"] = a.format
        if a.cmd == "hold":
            rec["reason"] = a.reason
        else:
            rec["title"] = a.title
            if a.note:
                rec["note"] = a.note
    try:
        line = append(a.ledger, rec, now, getattr(a, "override", None))
    except LedgerError as ex:
        print("REFUSED: " + str(ex))
        return 1
    print(f"Recorded #{line['id']}: {line['kind']} {line.get('format', '')} "
          f"{line.get('title') or line.get('reason') or ''} at {local(at)} ({line['at']}), "
          f"week of {week_start(at):%a %d %b} UTC.")
    wall = at.astimezone(LOCAL_TZ).replace(tzinfo=UTC)  # the same clock reading, as if it were UTC
    if week_start(wall) != week_start(at):
        print(f"Note: on your clock this was {local(at)}, but KDP's week runs on UTC, where it is already "
              f"{at:%a %H:%M}. It counts in the week starting {week_start(at):%a %d %b}.")
    print()
    print_status(summary(a.ledger, now))  # still shouts if the wire is tripped
    return 0  # the line was written


if __name__ == "__main__":
    sys.exit(main())
