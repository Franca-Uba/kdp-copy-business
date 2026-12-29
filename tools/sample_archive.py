#!/usr/bin/env python3
"""
Weekly rank sampler (G7 Learn & Measure, AK-17).

Re-observes tracked ASINs through Canopy and appends the result to the local
SQLite archive. The history clock matters most: an observation not recorded
is gone for good.

Budget. Canopy's free tier is 100 requests/month and one ASIN lookup costs one
request. Re-sampling every tracked ASIN weekly would exceed the tier on its
own and starve Gate 1 (~10 requests per niche). So the sampler:
  * takes at most --max lookups per run (default 9, i.e. ~39/month weekly),
  * never lets its own requests in a calendar month (UTC) pass --monthly-cap
    (default 40), leaving ~60/month for Gate 1,
  * picks which ASINs to look at: our own titles first, then whichever
    tracked ASIN has gone longest without an observation. The panel rotates
    instead of the same 9 books being watched forever.

Honesty. A failed lookup is logged as a failed request and writes NO snapshot.
It never writes a guessed or carried-forward rank. Three broken calls in a row
abort the run (bad key, outage, rate limit), so a broken key cannot quietly
burn the month's budget. A lookup that answers with no rank (a new book with no
sales yet) is logged as failed but is not a broken call, so it never stops the run.

Every run is recorded in the `runs` table, including skipped and failed runs,
so the dashboard can show "last sampled" honestly.

    python tools/sample_archive.py                 # normal weekly run
    python tools/sample_archive.py --dry-run       # show the plan, spend nothing
    python tools/sample_archive.py --status        # budget + last runs, spend nothing

Reads CANOPY_KEY from the environment or from .env in the project root.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "archive.db"
ENDPOINT = os.environ.get("CANOPY_ENDPOINT", "https://graphql.canopyapi.co/")
MAX_CONSECUTIVE_FAILURES = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
  observed_at TEXT NOT NULL, asin TEXT NOT NULL, title TEXT,
  books_rank INTEGER, sub_category TEXT, sub_rank INTEGER,
  ratings_total INTEGER, rating REAL, price TEXT,
  source TEXT, is_ours INTEGER DEFAULT 0,
  PRIMARY KEY (asin, observed_at));
CREATE TABLE IF NOT EXISTS canopy_requests (
  at TEXT NOT NULL, purpose TEXT NOT NULL, asin TEXT, ok INTEGER NOT NULL, note TEXT,
  paid INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS runs (
  started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL,
  planned INTEGER, sampled INTEGER, failed INTEGER, note TEXT);
"""


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_key() -> str | None:
    key = os.environ.get("CANOPY_KEY")
    if key:
        return key.strip()
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("CANOPY_KEY="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                # The template's placeholder is not a key.
                if val and val != "your-canopy-api-key":
                    return val
    return None


def connect(db: Path) -> sqlite3.Connection:
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.executescript(SCHEMA)
    if "paid" not in {r[1] for r in con.execute("PRAGMA table_info(canopy_requests)")}:   # AK-97 migration
        con.execute("ALTER TABLE canopy_requests ADD COLUMN paid INTEGER NOT NULL DEFAULT 0")
        con.commit()
    return con


def month_used(con: sqlite3.Connection, purpose: str = "sampler") -> int:
    month = now()[:7]  # YYYY-MM, UTC
    return con.execute(
        "SELECT COUNT(*) FROM canopy_requests WHERE purpose=? AND substr(at,1,7)=?",
        (purpose, month)).fetchone()[0]


def plan(con: sqlite3.Connection, limit: int) -> list[tuple[str, int]]:
    """Our titles first, then stalest observation first. Returns (asin, is_ours).

    Our titles registered by the Outcome Sampler (AK-39, table our_titles) are
    included even before their first observation, so title #1 is ranked from week 1."""
    has_ours = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='our_titles'"
                           ).fetchone()
    ours_sql = "UNION ALL SELECT asin, 1, NULL FROM our_titles" if has_ours else ""
    rows = con.execute(f"""
        SELECT asin, MAX(ours) AS ours, MAX(last) AS last FROM (
          SELECT asin, is_ours AS ours, observed_at AS last FROM snapshots {ours_sql})
        GROUP BY asin
        ORDER BY ours DESC, last IS NOT NULL, last ASC, asin ASC LIMIT ?""", (limit,)).fetchall()
    return [(a, o) for a, o, _ in rows]


def lookup(asin: str, key: str, timeout: int = 60) -> dict | None:
    """One Canopy request. Returns a snapshot row, or None if no usable rank came back."""
    q = ('{ amazonProduct(input:{asinLookup:{asin:%s}}) { asin title '
         'bestSellerRankings { categoryName rank } ratingsTotal rating '
         'price { display } } }' % json.dumps(asin))
    req = urllib.request.Request(
        ENDPOINT, data=json.dumps({"query": q}).encode(),
        headers={"Content-Type": "application/json", "API-KEY": key})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read().decode())
    if d.get("errors"):
        raise RuntimeError(f"api errors: {str(d['errors'])[:200]}")
    p = (d.get("data") or {}).get("amazonProduct")
    if not p:
        return None
    br = p.get("bestSellerRankings") or []
    if isinstance(br, dict):
        br = [br]
    br = [x for x in br if isinstance(x, dict) and isinstance(x.get("rank"), int)]
    books = next((x["rank"] for x in br if x.get("categoryName") == "Books"), None)
    subs = [x for x in br if x.get("categoryName") != "Books"]
    best = min(subs, key=lambda x: x["rank"]) if subs else None
    if books is None and best is None:
        return None  # nothing to record; do not write an empty observation
    return {
        "asin": asin,
        "title": (p.get("title") or "")[:140] or None,
        "books_rank": books,
        "sub_category": (best or {}).get("categoryName"),
        "sub_rank": (best or {}).get("rank"),
        "ratings_total": p.get("ratingsTotal"),
        "rating": p.get("rating"),
        "price": (p.get("price") or {}).get("display") if isinstance(p.get("price"), dict) else None,
    }


def status(con: sqlite3.Connection, cap: int) -> None:
    used = month_used(con)
    n, asins = con.execute("SELECT COUNT(*), COUNT(DISTINCT asin) FROM snapshots").fetchone()
    print(f"archive: {n} observations of {asins} ASINs")
    print(f"sampler requests this month (UTC {now()[:7]}): {used} of {cap}")
    for r in con.execute("SELECT started_at,status,planned,sampled,failed,note FROM runs "
                         "ORDER BY started_at DESC LIMIT 5"):
        print("  run", *r)


def main() -> int:
    ap = argparse.ArgumentParser(description="Weekly rank sampler")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--max", type=int, default=9, help="max lookups this run")
    ap.add_argument("--monthly-cap", type=int, default=40,
                    help="max sampler requests per calendar month (UTC)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--log", type=Path, help="append all output here (used by the scheduler)")
    a = ap.parse_args()

    if a.log:
        a.log.parent.mkdir(parents=True, exist_ok=True)
        fh = open(a.log, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = fh
        print(f"--- {now()} ---")

    if not a.db.exists():
        print(f"archive not found: {a.db}\n"
              "load it first: python data/load_archive.py data/archive_snapshots.jsonl data/archive.db")
        return 2
    con = connect(a.db)

    if a.status:
        status(con, a.monthly_cap)
        return 0

    started = now()

    def finish(st: str, planned=0, sampled=0, failed=0, note="") -> None:
        if not a.dry_run:
            con.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?)",
                        (started, now(), st, planned, sampled, failed, note))
            con.commit()
        print(f"{st}: planned {planned}, sampled {sampled}, failed {failed}. {note}".strip())

    remaining = max(0, a.monthly_cap - month_used(con))
    limit = min(a.max, remaining)
    targets = plan(con, limit) if limit > 0 else []

    if not targets:
        why = ("monthly budget used" if remaining == 0 else "no tracked ASINs in the archive")
        finish("SKIPPED", note=why)
        return 0

    if a.dry_run:
        print(f"would sample {len(targets)} (budget left this month: {remaining}):")
        for asin, ours in targets:
            print(f"  {asin}{'  [ours]' if ours else ''}")
        return 0

    key = load_key()
    if not key:
        finish("SKIPPED", planned=len(targets), note="CANOPY_KEY not set in .env")
        return 2

    sampled = failed = streak = 0
    for asin, ours in targets:
        at = now()
        broken = False
        try:
            row = lookup(asin, key)
            ok, note = row is not None, None if row else "no rank returned"
        except Exception as e:  # any failure (HTTP, dropped connection, bad JSON) = no row
            # Found in testing: http.client.RemoteDisconnected is not a URLError,
            # and a narrow except let it crash the run before it was logged.
            row, ok, note, broken = None, False, f"{type(e).__name__}: {str(e)[:150]}", True
        # Count every attempt against the budget, success or not: we cannot
        # know whether Canopy billed a failed call, so assume it did.
        paid = int(con.execute("SELECT COUNT(*) FROM canopy_requests WHERE substr(at,1,7)=?",
                               (at[:7],)).fetchone()[0] > 100)   # AK-97: past Canopy's free 100 (this row counted)
        con.execute("INSERT INTO canopy_requests (at, purpose, asin, ok, note) VALUES (?,?,?,?,?)",
                    (at, "sampler", asin, int(ok), note))
        if paid:
            con.execute("UPDATE canopy_requests SET paid=1 WHERE rowid=last_insert_rowid()")
        if row:
            con.execute("INSERT OR IGNORE INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (at, asin, row["title"], row["books_rank"], row["sub_category"],
                         row["sub_rank"], row["ratings_total"], row["rating"], row["price"],
                         "canopy", ours))
            sampled += 1
            streak = 0
        else:
            failed += 1
            # AK-242: only a broken call (HTTP error, bad key, outage) counts towards the stop. Canopy answering
            # "no rank" is normal for our own new books with no sales yet; they are looked up first, so three of
            # them stopped every run (14 and 21 Dec) before any other book was sampled.
            streak = streak + 1 if broken else 0
        con.commit()
        print(f"  {asin}: {'rank ' + str(row['books_rank']) if row else 'FAILED (' + str(note) + ')'}")
        if streak >= MAX_CONSECUTIVE_FAILURES:
            finish("FAILED", len(targets), sampled, failed,
                   f"stopped after {streak} failures in a row; last: {note}")
            return 1

    finish("OK" if failed == 0 else "PARTIAL", len(targets), sampled, failed)
    # AK-132: a lookup with no rank (a new book with no sales yet) is normal, not a broken job. Exit 1 only
    # when nothing at all was sampled; a PARTIAL run is recorded honestly in `runs` and exits 0. On 20 Nov
    # three PARTIAL exits made the Chief of Staff switch this task off.
    return 0 if sampled > 0 or not targets else 1


if __name__ == "__main__":
    sys.exit(main())
