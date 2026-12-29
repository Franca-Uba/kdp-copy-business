#!/usr/bin/env python3
"""
Shared Canopy request ledger (AK-27).

Canopy plan (AK-97, the owner approved pay-as-you-go on 2026-11-15): the first 100 requests a calendar
month are free, then US$0.01 each, with a HARD CAP of US$5 a month. 100 free + 500 paid = 600 requests,
and nothing here can make a 601st. Four users share it:

    sampler   60   weekly rank sampler (AK-17, enforces its own cap)
    gate1    410   niche_gate.py, 9 requests per niche (--n 7): about 45 niches a month
    scout     90   g1_keyword_scout, autocomplete expansion
    keywords  40   g2_keyword_research (AK-134): autocomplete for a book's 7 keyword boxes, about 10 per book

Every row records whether it was a paid request (`paid` = 1 once the month's 100 free are used), and
summary() reports the paid count and the estimated cost in US dollars.

Every request is written to `canopy_requests` in data/archive.db BEFORE the call
goes out (ok=0, note "in flight") and updated after it returns, so a crash
mid-call still counts against the month. A failed call counts too: we cannot
know whether Canopy billed it, so we assume it did.

Each purpose's cap is reserved for it: gate1 + scout can never eat the
sampler's unused allowance, and nothing can push the month past TOTAL_CAP,
even if the sampler is run with a higher --monthly-cap.

    python tools/canopy_ledger.py            # this month's usage, spend nothing
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "archive.db"

FREE_PER_MONTH = 100          # Canopy's free allowance
PRICE_USD = 0.01              # per request after the free 100 (pay-as-you-go)
HARD_CAP_USD = 5.00           # the owner's monthly ceiling (2026-11-15); never raise without her yes
TOTAL_CAP = FREE_PER_MONTH + round(HARD_CAP_USD / PRICE_USD)   # 600
CAPS = {"sampler": 60, "gate1": 410, "scout": 90, "keywords": 40}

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
CREATE TABLE IF NOT EXISTS autocomplete (
  at TEXT NOT NULL, term TEXT NOT NULL, purpose TEXT NOT NULL,
  suggestions TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS gate1_results (
  at TEXT NOT NULL, keyword TEXT NOT NULL, verdict TEXT NOT NULL,
  requests_used INTEGER, reasons TEXT, evidence TEXT);
"""


class BudgetExceeded(RuntimeError):
    """Raised instead of making a request the month cannot afford."""


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(db: Path = DEFAULT_DB) -> sqlite3.Connection:
    db = Path(db)
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(canopy_requests)")}
    if "paid" not in cols:                       # archives made before AK-97
        con.execute("ALTER TABLE canopy_requests ADD COLUMN paid INTEGER NOT NULL DEFAULT 0")
        con.commit()
    return con


def used(con: sqlite3.Connection, purpose: str | None = None, month: str | None = None) -> int:
    month = month or now()[:7]
    if purpose is None:
        return con.execute("SELECT COUNT(*) FROM canopy_requests WHERE substr(at,1,7)=?",
                           (month,)).fetchone()[0]
    return con.execute("SELECT COUNT(*) FROM canopy_requests WHERE purpose=? AND substr(at,1,7)=?",
                       (purpose, month)).fetchone()[0]


def remaining(con: sqlite3.Connection, purpose: str, month: str | None = None) -> int:
    """Requests `purpose` may still make this month. Never negative."""
    if purpose not in CAPS:
        raise ValueError(f"unknown purpose {purpose!r}; expected one of {sorted(CAPS)}")
    return max(0, effective_caps(con, month)[purpose] - used(con, purpose, month))


# When something spends beyond its cap (the sampler run with a higher
# --monthly-cap, or a request under an unknown purpose), the excess is taken
# from these caps in this order, so the month total still cannot pass TOTAL_CAP.
EXCESS_ORDER = ["gate1", "scout", "keywords", "sampler"]


def effective_caps(con: sqlite3.Connection, month: str | None = None) -> dict:
    month = month or now()[:7]
    u = {p: used(con, p, month) for p in CAPS}
    excess = used(con, None, month) - sum(min(u[p], CAPS[p]) for p in CAPS)
    caps = dict(CAPS)
    for p in EXCESS_ORDER:
        take = min(excess, max(0, caps[p] - u[p]))
        caps[p] -= take
        excess -= take
    return caps


def spend(con: sqlite3.Connection, purpose: str, fn: Callable[[], Any], *,
          label: str | None = None, ok: Callable[[Any], bool] = lambda r: True) -> Any:
    """Make one request through the ledger. Raises BudgetExceeded without calling fn."""
    if remaining(con, purpose) <= 0 or used(con) >= TOTAL_CAP:
        raise BudgetExceeded(f"{purpose} has no Canopy requests left this month "
                             f"({used(con, purpose)}/{CAPS[purpose]}, all {used(con)}/{TOTAL_CAP}, "
                             f"hard cap US${HARD_CAP_USD:.2f})")
    paid = int(used(con) >= FREE_PER_MONTH)
    cur = con.execute("INSERT INTO canopy_requests (at, purpose, asin, ok, note, paid) VALUES (?,?,?,?,?,?)",
                      (now(), purpose, label, 0, "in flight", paid))
    con.commit()
    rid = cur.lastrowid
    try:
        result = fn()
    except Exception as e:
        con.execute("UPDATE canopy_requests SET ok=0, note=? WHERE rowid=?",
                    (f"{type(e).__name__}: {str(e)[:150]}", rid))
        con.commit()
        raise
    good = False
    try:
        good = bool(ok(result))
    except Exception:
        good = False
    con.execute("UPDATE canopy_requests SET ok=?, note=? WHERE rowid=?",
                (int(good), None if good else "bad response", rid))
    con.commit()
    return result


def save_autocomplete(con: sqlite3.Connection, term: str, purpose: str, suggestions: list) -> None:
    clean = [s for s in suggestions if isinstance(s, str) and s.strip()]
    con.execute("INSERT INTO autocomplete VALUES (?,?,?,?)",
                (now(), term.strip().lower(), purpose, json.dumps(clean)))
    con.commit()


def paid_count(con: sqlite3.Connection, month: str | None = None) -> int:
    """Paid requests this month: everything past the free 100 (the rows' own `paid` flag can lag
    for rows written before AK-97, so the count is derived from the month's total)."""
    return max(0, used(con, None, month) - FREE_PER_MONTH)


def summary(con: sqlite3.Connection) -> dict:
    paid = paid_count(con)
    return {
        "month": now()[:7],
        "total": {"used": used(con), "cap": TOTAL_CAP},
        "billing": {"free": FREE_PER_MONTH, "paid_used": paid, "paid_cap": TOTAL_CAP - FREE_PER_MONTH,
                    "price_usd": PRICE_USD, "est_cost_usd": round(paid * PRICE_USD, 2),
                    "hard_cap_usd": HARD_CAP_USD},
        **{p: {"used": used(con, p), "cap": c, "left": remaining(con, p)} for p, c in CAPS.items()},
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Canopy request ledger: usage this month")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    a = ap.parse_args()
    if not a.db.exists():
        print(f"archive not found: {a.db}")
        return 2
    print(json.dumps(summary(connect(a.db)), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
