#!/usr/bin/env python3
"""
G7 Outcome Sampler (AK-39): copies sold, royalty and rank for OUR titles.

No bot touches KDP and KDP has no public sales API. The legitimate route is the
one experienced publishers use: the owner downloads a report from
kdpreports.amazon.com and this agent imports the file. One step for her: drag
the file onto the "Drop KDP report here" desktop shortcut, or drop it in
data/kdp_reports/inbox/ and run `import`.

What it reads. KDP doesn't publish the exact layout of its downloads, and the
layout has changed (old Sales Dashboard -> KDP Reports, 2024-2026). So the parser
is driven by column NAMES, not positions. It finds the header row on every sheet,
maps KDP's documented column names (help pages G201488550, G200641190,
G6BZ4M9PVJ8YSCW8, read 2026-11-07), and refuses a file it can't map instead of
guessing. Accepts .xlsx and .csv.

Honesty rules (each one has a broken-input test):
  * a file with no recognisable columns is REJECTED and moved to rejected/
    with a .why.txt; nothing is written;
  * an empty report (headers, no rows) is imported as "no sales", not an error;
  * the same file twice is skipped (sha256); an overlapping later report
    REPLACES the overlapping days (KDP revises refunds), never adds to them;
  * exact duplicate rows inside one file are dropped and counted; two rows with
    the same day/book/marketplace but different numbers reject the file;
  * the "Combined sales" tab repeats the per-format tabs, so it is ignored
    whenever a per-format tab is present (otherwise every copy counts twice);
  * royalty is kept in its own currency. Only USD is added to the dollar total;
    other currencies are reported separately, never converted with a made-up
    rate. Copies are currency-free, which is why the hit test uses copies.
  * a missing royalty column stores NULL, never an estimate.

Rank. Our titles' rank comes from the weekly sampler (tools/sample_archive.py),
which samples our ASINs first. Daily rank through Canopy is not affordable:
20 titles x 30 days = 600 requests against a 40/month sampler cap. The KDP
report gives daily copies, which is the better signal anyway.

    python tools/agents/g7_outcome_sampler.py import [FILE ...]   # inbox if no files
    python tools/agents/g7_outcome_sampler.py status
    python tools/agents/g7_outcome_sampler.py register ASIN --title "..." [--isbn 978...] [--launched YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = ROOT / "data" / "archive.db"
REPORTS = ROOT / "data" / "kdp_reports"
STATE = ROOT / "data" / "state" / "g7_outcome_sampler.json"
NEEDS = ROOT / "data" / "needs" / "g7_outcome_sampler.json"
LEDGER = ROOT / "data" / "slot_ledger.jsonl"
AGENT_ID = "g7_outcome_sampler"
STALE_DAYS = 8          # a report older than this is "delayed" on the dashboard

SCHEMA = """
CREATE TABLE IF NOT EXISTS our_titles (
  asin TEXT PRIMARY KEY, isbn TEXT, title TEXT, format TEXT,
  launched_on TEXT, added_at TEXT NOT NULL, source TEXT);
CREATE TABLE IF NOT EXISTS kdp_imports (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, file TEXT NOT NULL,
  sha256 TEXT NOT NULL, status TEXT NOT NULL, rows INTEGER, first_day TEXT,
  last_day TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS kdp_sales (
  sale_date TEXT NOT NULL, ident TEXT NOT NULL, asin TEXT, title TEXT,
  marketplace TEXT NOT NULL, format TEXT NOT NULL, royalty_type TEXT NOT NULL,
  txn_type TEXT NOT NULL, units_sold INTEGER, units_refunded INTEGER,
  net_units INTEGER NOT NULL, list_price REAL, royalty REAL, currency TEXT,
  import_id INTEGER NOT NULL,
  PRIMARY KEY (sale_date, ident, marketplace, format, royalty_type, txn_type));
"""

# --------------------------------------------------------------- column mapping
# Normalised header -> field. Names from KDP help pages (see module docstring).
COLUMNS = {
    "date": ["royalty date", "order date", "date", "sale date"],
    "title": ["title", "book title"],
    "ident": ["asin/isbn", "asin", "isbn", "isbn/asin"],
    "marketplace": ["marketplace", "store"],
    "royalty_type": ["royalty type"],
    "txn_type": ["transaction type"],
    "units_sold": ["units sold", "paid units", "units ordered", "paid units ordered"],
    "units_refunded": ["units refunded"],
    "net_units": ["net units sold", "net units"],
    "list_price": ["average list price without tax", "avg list price without tax",
                   "average list price", "avg list price"],
    "royalty": ["royalty", "royalties", "estimated royalty", "total earnings", "earnings"],
    "currency": ["currency"],
    "format": ["format"],
}
_LOOKUP = {name: field for field, names in COLUMNS.items() for name in names}

MARKET_CCY = {
    "amazon.com": "USD", "amazon.co.uk": "GBP", "amazon.de": "EUR", "amazon.fr": "EUR",
    "amazon.es": "EUR", "amazon.it": "EUR", "amazon.nl": "EUR", "amazon.com.be": "EUR",
    "amazon.ie": "EUR", "amazon.ca": "CAD", "amazon.com.au": "AUD",
    "amazon.co.jp": "JPY", "amazon.pl": "PLN", "amazon.se": "SEK", "amazon.com.br": "BRL",
    "amazon.com.mx": "MXN", "amazon.in": "INR",
}


class ReportError(Exception):
    """The file can't be imported honestly. The message is shown to the owner."""


def norm(h) -> str:
    s = str(h or "").strip().lower().replace(" ", " ")
    s = re.sub(r"[.’'()*:]", "", s)
    s = s.replace("–", "-").replace("_", " ")
    return re.sub(r"\s+", " ", s).strip()


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso_now() -> str:
    return now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------- value parsing
def parse_int(v, field: str, where: str) -> int | None:
    if v is None or (isinstance(v, str) and v.strip() in ("", "-", "--")):
        return None
    if isinstance(v, bool):
        raise ReportError(f"{where}: '{field}' is not a number ({v!r})")
    if isinstance(v, (int, float)):
        if float(v) != int(v):
            raise ReportError(f"{where}: '{field}' is not a whole number ({v!r})")
        return int(v)
    s = str(v).strip().replace(",", "")
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    if not re.fullmatch(r"-?\d+(\.0+)?", s):
        raise ReportError(f"{where}: '{field}' is not a number ({v!r})")
    n = int(float(s))
    return -n if neg else n


def parse_money(v, field: str, where: str) -> tuple[float | None, str | None]:
    """Returns (amount, currency symbol hint)."""
    if v is None or (isinstance(v, str) and v.strip() in ("", "-", "--")):
        return None, None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v), None
    s = str(v).strip()
    hint = None
    for sym, ccy in (("US$", "USD"), ("CA$", "CAD"), ("C$", "CAD"), ("A$", "AUD"), ("$", None),
                     ("£", "GBP"), ("€", "EUR"), ("¥", "JPY"), ("₹", "INR")):
        if sym in s:
            hint = hint or ccy
            s = s.replace(sym, "")
    m = re.fullmatch(r"\s*([A-Z]{3})?\s*(-?[\d,]*\.?\d+)\s*([A-Z]{3})?\s*", s)
    if not m:
        raise ReportError(f"{where}: '{field}' is not an amount ({v!r})")
    hint = m.group(1) or m.group(3) or hint
    return float(m.group(2).replace(",", "")), hint


def parse_date(v, where: str) -> str:
    if isinstance(v, dt.datetime):
        return v.date().isoformat()
    if isinstance(v, dt.date):
        return v.isoformat()
    s = str(v or "").strip()
    if not s:
        raise ReportError(f"{where}: the date is empty")
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%m/%d/%y", "%b %d, %Y", "%B %d, %Y",
                "%d %b %Y", "%d %B %Y", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    raise ReportError(f"{where}: can't read the date {s!r}")


def isbn13_to_asin(isbn: str) -> str | None:
    """A KDP paperback's ASIN is its ISBN-10. Only 978- ISBNs have one."""
    d = re.sub(r"[^0-9Xx]", "", isbn or "")
    if len(d) == 10:
        return d.upper()
    if len(d) != 13 or not d.startswith("978"):
        return None
    core = d[3:12]
    check = (11 - sum((10 - i) * int(c) for i, c in enumerate(core)) % 11) % 11
    return core + ("X" if check == 10 else str(check))


def market_key(m: str) -> str:
    return str(m or "").strip().lower().replace("www.", "")


# --------------------------------------------------------------- reading files
def read_tables(path: Path) -> list[tuple[str, list[list]]]:
    """[(sheet name, rows)] for .xlsx / .csv. Raises ReportError on unreadable files."""
    suf = path.suffix.lower()
    if not path.exists() or path.stat().st_size == 0:
        raise ReportError("the file is empty (0 bytes); download the report again")
    if suf in (".xlsx", ".xlsm"):
        try:
            import openpyxl
        except ImportError as e:  # pragma: no cover
            raise ReportError("openpyxl is not installed: pip install -r requirements.txt") from e
        try:
            # AK-181: not read_only. KDP's Dashboard download has no stored sheet size, so read_only mode
            # saw only cell A1 of each sheet and rejected the owner's first real report. The files are small.
            wb = openpyxl.load_workbook(path, data_only=True)
        except Exception as e:
            raise ReportError(f"not a readable Excel file ({type(e).__name__})") from e
        out = [(ws.title, [list(r) for r in ws.iter_rows(values_only=True)]) for ws in wb.worksheets]
        wb.close()
        return out
    if suf in (".csv", ".txt"):
        raw = path.read_bytes()
        for enc in ("utf-8-sig", "cp1252"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        return [(path.stem, [r for r in csv.reader(io.StringIO(text), dialect)])]
    if suf == ".xls":
        raise ReportError("this is an old-style .xls file; open it in Excel and Save As .xlsx, "
                          "or download the report again (KDP Reports gives .xlsx)")
    raise ReportError(f"unsupported file type {suf or '(none)'}; KDP reports are .xlsx or .csv")


def find_header(rows: list[list]) -> tuple[int, dict[str, int]] | None:
    """The first row (of the top 25) that maps an identifier/title AND a units column."""
    for i, row in enumerate(rows[:25]):
        m: dict[str, int] = {}
        for j, cell in enumerate(row):
            f = _LOOKUP.get(norm(cell))
            if f and f not in m:
                m[f] = j
        has_book = "ident" in m or "title" in m
        has_units = "net_units" in m or "units_sold" in m
        if has_book and has_units:
            return i, m
    return None


def sheet_format(name: str) -> str | None:
    n = norm(name)
    if "order" in n:      # AK-181: "eBook Orders Placed" counts orders, not royalty: counting it too would
        return None       # double the eBook Royalty sheet's sales (the Dashboard download has both)
    if "paperback" in n:
        return "paperback"
    if "hardcover" in n:
        return "hardcover"
    if "ebook" in n or "kindle" in n or "e-book" in n:
        return "ebook"
    return None


SKIP_SHEETS = ("combined", "summary", "kenp", "pre-order", "preorder", "promotion", "payment")


def parse_report(path: Path, month: str | None = None) -> tuple[list[dict], dict]:
    """Rows ready to store + a report of what was found. Raises ReportError."""
    tables = read_tables(path)
    found: list[tuple[str, str | None, int, dict]] = []
    seen_headers = []
    for name, rows in tables:
        h = find_header(rows)
        if not h:
            first = next((r for r in rows if any(c not in (None, "") for c in r)), [])
            seen_headers.append(f"{name}: {[c for c in first if c not in (None, '')][:8]}")
            continue
        found.append((name, sheet_format(name), *h))
    if not found:
        raise ReportError(
            "no sheet has KDP's columns (need a title or ASIN/ISBN column and a "
            "'Units Sold' or 'Net Units Sold' column). Found: " + "; ".join(seen_headers)[:400])
    per_format = [f for f in found if f[1]]
    if per_format:
        use = per_format
        ignored = [f[0] for f in found if not f[1]]
    else:
        use = [f for f in found if not any(k in norm(f[0]) for k in ("kenp",))]
        ignored = []
    info = {"sheets": [f[0] for f in use], "ignored_sheets": ignored, "dup_rows": 0,
            "currencies": set(), "skipped_total_rows": 0}

    out: dict[tuple, dict] = {}
    for name, fmt, hi, cols in use:
        if "date" not in cols and not month:
            raise ReportError(
                f"sheet '{name}' has no date column, so the copies can't be placed in time. "
                "Download the Royalties Estimator or Orders report instead (they have dates), "
                "or re-run with --month YYYY-MM for a monthly report")
        rows = tables[[t[0] for t in tables].index(name)][1]
        for r_i, row in enumerate(rows[hi + 1:], start=hi + 2):
            if not any(c not in (None, "") for c in row):
                continue
            where = f"{path.name} / {name} / row {r_i}"
            get = lambda f: row[cols[f]] if f in cols and cols[f] < len(row) else None  # noqa: E731
            title = str(get("title") or "").strip()
            ident_raw = str(get("ident") or "").strip()
            if norm(title).startswith("total") or norm(ident_raw).startswith("total") or \
               (not title and not ident_raw):
                info["skipped_total_rows"] += 1
                continue
            day = parse_date(get("date"), where) if "date" in cols else f"{month}-01"
            sold = parse_int(get("units_sold"), "Units Sold", where)
            refunded = parse_int(get("units_refunded"), "Units Refunded", where)
            net = parse_int(get("net_units"), "Net Units Sold", where)
            if net is None:
                if sold is None:
                    raise ReportError(f"{where}: no units on this row")
                net = sold - (refunded or 0)
            elif sold is not None and refunded is not None and sold - refunded != net:
                raise ReportError(f"{where}: Units Sold {sold} - Refunded {refunded} != Net {net}")
            royalty, hint = parse_money(get("royalty"), "Royalty", where)
            price, hint2 = parse_money(get("list_price"), "List Price", where)
            mk = str(get("marketplace") or "").strip() or "unknown"
            ccy = str(get("currency") or "").strip().upper() or hint or hint2 or \
                MARKET_CCY.get(market_key(mk))
            if royalty is not None and not ccy:
                raise ReportError(f"{where}: a royalty with no currency and an unknown "
                                  f"marketplace {mk!r}; can't tell what money it is")
            if ccy:
                info["currencies"].add(ccy)
            fmt_row = fmt or (norm(get("format")) or "unknown")
            ident = ident_raw or f"title:{title}"
            asin = None
            if ident_raw:
                asin = isbn13_to_asin(ident_raw) if re.sub(r"\D", "", ident_raw).startswith("97") \
                    else ident_raw.upper()
            rec = {"sale_date": day, "ident": ident, "asin": asin, "title": title or None,
                   "marketplace": mk, "format": fmt_row,
                   "royalty_type": str(get("royalty_type") or "").strip(),
                   "txn_type": str(get("txn_type") or "").strip() or "Standard",
                   "units_sold": sold, "units_refunded": refunded, "net_units": net,
                   "list_price": price, "royalty": royalty, "currency": ccy}
            key = tuple(rec[k] for k in ("sale_date", "ident", "marketplace", "format",
                                          "royalty_type", "txn_type"))
            if key in out:
                if out[key] == rec:
                    info["dup_rows"] += 1
                    continue
                raise ReportError(f"{where}: two different rows for the same day, book, "
                                  f"marketplace and type ({day}, {title or ident}, {mk}); "
                                  "can't tell which is right")
            out[key] = rec
    info["currencies"] = sorted(info["currencies"])
    return list(out.values()), info


# --------------------------------------------------------------- database
def connect(db: Path) -> sqlite3.Connection:
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.executescript(SCHEMA)
    return con


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def store(con: sqlite3.Connection, path: Path, rows: list[dict], info: dict, digest: str) -> dict:
    days = sorted({r["sale_date"] for r in rows})
    with con:
        cur = con.execute(
            "INSERT INTO kdp_imports (at,file,sha256,status,rows,first_day,last_day,note) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (iso_now(), path.name, digest, "OK" if rows else "EMPTY", len(rows),
             days[0] if days else None, days[-1] if days else None,
             json.dumps({k: v for k, v in info.items() if v}, default=list)))
        imp = cur.lastrowid
        # A newer report replaces what it covers: KDP revises refunds and estimates.
        # Replace per (day, book) so a report covering some books doesn't wipe others.
        for day, ident in {(r["sale_date"], r["ident"]) for r in rows}:
            con.execute("DELETE FROM kdp_sales WHERE sale_date=? AND ident=?", (day, ident))
        con.executemany(
            "INSERT INTO kdp_sales VALUES (:sale_date,:ident,:asin,:title,:marketplace,:format,"
            ":royalty_type,:txn_type,:units_sold,:units_refunded,:net_units,:list_price,"
            ":royalty,:currency,:imp)", [{**r, "imp": imp} for r in rows])
        for r in rows:  # every title in the owner's KDP report is ours
            if r["asin"]:
                con.execute("INSERT OR IGNORE INTO our_titles (asin,isbn,title,format,launched_on,"
                            "added_at,source) VALUES (?,?,?,?,?,?,?)",
                            (r["asin"], r["ident"] if r["ident"] != r["asin"] else None,
                             r["title"], r["format"], None, iso_now(), f"kdp report {path.name}"))
    return {"import_id": imp, "rows": len(rows), "days": (days[0], days[-1]) if days else None}


def import_file(con: sqlite3.Connection, path: Path, month: str | None = None) -> dict:
    """Never raises for a bad report: returns {"status": OK|EMPTY|DUPLICATE|REJECTED, ...}."""
    try:
        digest = sha256(path)
    except OSError as e:
        return {"file": path.name, "status": "REJECTED", "why": f"can't read the file: {e}"}
    prev = con.execute("SELECT at FROM kdp_imports WHERE sha256=? AND status IN ('OK','EMPTY')",
                       (digest,)).fetchone()
    if prev:
        return {"file": path.name, "status": "DUPLICATE", "why": f"same file already imported {prev[0]}"}
    try:
        rows, info = parse_report(path, month)
    except ReportError as e:
        with con:
            con.execute("INSERT INTO kdp_imports (at,file,sha256,status,rows,note) VALUES (?,?,?,?,?,?)",
                        (iso_now(), path.name, digest, "REJECTED", 0, str(e)))
        return {"file": path.name, "status": "REJECTED", "why": str(e)}
    res = store(con, path, rows, info, digest)
    warn = []
    if info["dup_rows"]:
        warn.append(f"{info['dup_rows']} exact duplicate rows dropped")
    if info["ignored_sheets"]:
        warn.append("ignored (repeats the per-format tabs): " + ", ".join(info["ignored_sheets"]))
    other = [c for c in info["currencies"] if c != "USD"]
    if other:
        warn.append("royalty in " + ", ".join(other) + " kept in that currency, not converted")
    return {"file": path.name, "status": "OK" if rows else "EMPTY", **res, "warnings": warn}


def ledger_launches() -> dict[str, str]:
    """title -> first publish/submit date, read-only from the slot ledger (AK-18)."""
    try:
        sys.path.insert(0, str(ROOT / "tools"))
        import slot_ledger as L
        entries, errors = L.load(LEDGER)
        out: dict[str, str] = {}
        for e in L.live(entries):
            if e["kind"] in ("publish", "submit") and e.get("title"):
                out.setdefault(norm(e["title"]), e["_at"].date().isoformat())
        return out
    except Exception:
        return {}


def title_outcomes(con: sqlite3.Connection, today: dt.date | None = None) -> list[dict]:
    """Per title: launch, copies, royalty by currency, best 30-day window in the first
    90 days, latest rank. The Scorekeeper (AK-40) judges hits from this."""
    today = today or now_utc().date()
    launches = ledger_launches()
    titles: dict[str, dict] = {}
    for asin, isbn, title, fmt, launched in con.execute(
            "SELECT asin,isbn,title,format,launched_on FROM our_titles"):
        titles[asin] = {"asin": asin, "ident": None, "isbn": isbn, "title": title, "format": fmt,
                        "launched_on": launched}
    for ident, asin, title in con.execute(
            "SELECT DISTINCT ident, asin, title FROM kdp_sales WHERE asin IS NULL"):
        titles.setdefault(ident, {"asin": None, "ident": ident, "isbn": None, "title": title, "format": None,
                                  "launched_on": None})
    out = []
    for key, t in titles.items():
        where, arg = ("asin=?", key) if t["asin"] else ("ident=?", key)
        daily = dict(con.execute(f"SELECT sale_date, SUM(net_units) FROM kdp_sales WHERE {where} "
                                 "GROUP BY sale_date", (arg,)).fetchall())
        roy = {c: round(v, 2) for c, v in con.execute(
            f"SELECT currency, SUM(royalty) FROM kdp_sales WHERE {where} AND royalty IS NOT NULL "
            "GROUP BY currency", (arg,)) if c}
        first_sale = min(daily) if daily else None
        launched = t["launched_on"] or launches.get(norm(t["title"] or "")) or first_sale
        launch_src = ("registered" if t["launched_on"] else
                      "slot ledger" if launches.get(norm(t["title"] or "")) else
                      "first sale in report" if first_sale else None)
        best30 = best_start = None
        days_live = None
        if launched:
            l0 = dt.date.fromisoformat(launched)
            days_live = (today - l0).days
            horizon = min(90, max(days_live, 0))
            for s in range(0, max(horizon - 29, 1)):
                w = sum(v for d, v in daily.items()
                        if 0 <= (dt.date.fromisoformat(d) - l0).days - s < 30)
                if best30 is None or w > best30:
                    best30, best_start = w, (l0 + dt.timedelta(days=s)).isoformat()
        last30 = sum(v for d, v in daily.items() if 0 <= (today - dt.date.fromisoformat(d)).days < 30)
        rank = None
        if t["asin"]:
            try:
                rank = con.execute("SELECT observed_at, books_rank FROM snapshots WHERE asin=? "
                                   "AND books_rank IS NOT NULL ORDER BY observed_at DESC LIMIT 1",
                                   (t["asin"],)).fetchone()
            except sqlite3.OperationalError:  # archive tables absent
                rank = None
        out.append({**t, "launched_on": launched, "launch_source": launch_src, "days_live": days_live,
                    "copies_total": sum(daily.values()), "copies_last_30d": last30,
                    "best_30d_in_first_90": best30, "best_30d_starts": best_start,
                    "royalty_by_currency": roy, "last_sale_day": max(daily) if daily else None,
                    "rank": rank[1] if rank else None, "rank_at": rank[0] if rank else None})
    return sorted(out, key=lambda x: (x["launched_on"] or "9999", x["title"] or ""))


# --------------------------------------------------------------- state + needs
def atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# AK-181: the owner never got this reminder. It was switched off by the AK-108 rank default, although the CEO's
# default itself promised "one weekly report reminder on Needs you". It is now a real weekly card with plain
# steps. Menu names checked against KDP help G201488550 (Download report, top right), G6BZ4M9PVJ8YSCW8
# (Royalties Estimator = kdpreports.amazon.com/royalties) and G200641190 (report pages), read 2026-12-08.
NEED_ITEM = {
    "id": "g7_outcome_sampler-kdp-report",
    "what": "Download this week's KDP sales report and drop it in the KDP report folder",
    "where": "kdpreports.amazon.com (on the computer), then the \"KDP report inbox\" folder on your desktop",
    "steps": [
        "Go to kdpreports.amazon.com and sign in as usual.",
        "In the menu on the left, click \"Royalties Estimator\".",
        "Set the filters to all marketplaces and all formats, and pick the longest date range offered.",
        "Click \"Download report\" in the top-right corner. The file (.xlsx) goes to your Downloads folder.",
        "Drag that file onto the \"Drop KDP report here\" icon on your desktop, or into the \"KDP report inbox\" "
        "folder there. A dropped file is imported within 10 minutes. The icon imports it at once and shows the result.",
        "Nothing else to do: this card closes itself once the report is imported. "
        "If a file is refused, it is kept in data\\kdp_reports\\rejected with the reason, and an agent looks at it.",
    ],
    "why": ("KDP has no API and no bot may log in, so this file is the only source of copies sold "
            "and royalty. The kill rule (3 hits in 20 titles) is judged from it."),
    "effort": "3 min",
    "blocks": ["g7_outcome_sampler", "g7_scorekeeper"],
    "ticket": "AK-39",
    "kind": "action",
}


def this_monday(today: dt.date) -> dt.date:
    return today - dt.timedelta(days=today.weekday())


def report_need(today: dt.date, live: bool, last_import: dt.date | None) -> list[dict]:
    """The weekly Monday card: once a title is live, every week that has no imported report yet (AK-181)."""
    if not live:
        return []
    monday = this_monday(today)
    if last_import is not None and last_import >= monday:
        return []
    return [{**NEED_ITEM, "when": f"this week (since Monday {monday.isoformat()})", "due": monday.isoformat()}]


def write_state(con: sqlite3.Connection, last_result: str | None, note: str = "",
                state_path: Path = STATE, needs_path: Path = NEEDS, today: dt.date | None = None) -> dict:
    today = today or now_utc().date()
    outs = title_outcomes(con, today)
    last_ok = con.execute("SELECT at, last_day FROM kdp_imports WHERE status IN ('OK','EMPTY') "
                          "ORDER BY id DESC LIMIT 1").fetchone()
    n_ok, n_rej = con.execute("SELECT SUM(status IN ('OK','EMPTY')), SUM(status='REJECTED') "
                              "FROM kdp_imports").fetchone()
    live_titles = [o for o in outs if o["launched_on"]] or []
    published = ledger_launches()
    usd = round(sum(o["royalty_by_currency"].get("USD", 0) for o in outs), 2)
    other = {}
    for o in outs:
        for c, v in o["royalty_by_currency"].items():
            if c != "USD":
                other[c] = round(other.get(c, 0) + v, 2)
    age = None
    if last_ok:
        age = (today - dt.date.fromisoformat(last_ok[0][:10])).days
    if not last_ok and not published:
        status, reason, honesty = ("WAITING", "Ready. No title is live yet; the first KDP report "
                                   "comes after title #1.", "not yet checked")
    elif not last_ok:
        status, reason, honesty = ("WAITING", "A title is live but no KDP report has been "
                                   "imported yet.", "not yet checked")
    elif age is not None and age > STALE_DAYS:
        status, reason, honesty = ("LIVE", f"Last KDP report imported {age} days ago.", "delayed")
    else:
        status, reason, honesty = ("LIVE", f"Sales up to {last_ok[1] or 'n/a'} from the KDP report.",
                                   "live")
    if note:
        reason = f"{reason} {note}".strip()
    state = {
        "agent_id": AGENT_ID, "name": "Outcome Sampler", "group": "G7", "kind": "code",
        "status": status, "reason": reason, "ticket": "AK-39",
        "last_run": iso_now(), "last_result": last_result,
        "inputs": ["data/kdp_reports/inbox/*.xlsx|csv (KDP Reports download)",
                   "data/archive.db snapshots (weekly rank, tools/sample_archive.py)",
                   "data/slot_ledger.jsonl (launch dates)"],
        "outputs": [{"label": "Sales by day (kdp_sales)", "path": "data/archive.db", "kind": "sqlite"},
                    {"label": "Per-title outcomes", "path": "data/state/g7_outcome_sampler.json",
                     "kind": "json"}],
        "metrics": {"titles_tracked": len(outs), "titles_with_launch": len(live_titles),
                    "copies_sold_total": sum(o["copies_total"] for o in outs),
                    "copies_last_30d": sum(o["copies_last_30d"] for o in outs),
                    "royalty_usd_total": usd, "royalty_other_currencies": other,
                    "reports_imported": n_ok or 0, "reports_rejected": n_rej or 0,
                    "last_report_age_days": age,
                    "last_sale_day_covered": last_ok[1] if last_ok else None},
        "titles": outs,
        "quality": {"checked_by": "g0_verifier", "score": None, "note": "not yet checked"},
        "honesty": honesty,
    }
    atomic_write(state_path, state)
    last_import = dt.date.fromisoformat(last_ok[0][:10]) if last_ok else None
    atomic_write(needs_path, report_need(today, bool(published or last_ok), last_import))
    return state


# --------------------------------------------------------------- CLI
def move(path: Path, folder: str, why: str | None = None) -> Path:
    dest_dir = REPORTS / folder
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = now_utc().strftime("%Y%m%dT%H%M%SZ")
    dest = dest_dir / f"{stamp}_{path.name}"
    shutil.move(str(path), dest)
    if why:
        dest.with_name(dest.name + ".why.txt").write_text(why + "\n", encoding="utf-8")
    return dest


def cmd_import(a) -> int:
    con = a.con
    files = [Path(f) for f in a.files] if a.files else sorted(
        p for p in (REPORTS / "inbox").glob("*") if p.is_file() and not p.name.startswith("~$"))
    if not files:
        print("Nothing to import: drop the KDP report in data/kdp_reports/inbox/ "
              "or drag it onto the desktop icon.")
        write_state(con, "SKIPPED", state_path=a.state, needs_path=a.needs)
        return 0
    worst = 0
    for f in files:
        res = import_file(con, f, a.month)
        st = res["status"]
        if st in ("OK", "EMPTY"):
            days = res.get("days")
            print(f"{st}: {f.name}: {res['rows']} rows" + (f", {days[0]} to {days[1]}" if days else
                                                            " (no sales in this report)"))
            for w in res.get("warnings", []):
                print(f"  note: {w}")
            if not a.keep:
                move(f, "imported")
        elif st == "DUPLICATE":
            print(f"SKIPPED: {f.name}: {res['why']}")
            if not a.keep:
                move(f, "imported", res["why"])
        else:
            worst = 1
            print(f"REJECTED: {f.name}: {res['why']}")
            if not a.keep:
                print(f"  kept in {move(f, 'rejected', res['why']).parent}")
    st = write_state(con, "FAILED" if worst else "OK", state_path=a.state, needs_path=a.needs)
    m = st["metrics"]
    print(f"Total: {m['copies_sold_total']} copies, ${m['royalty_usd_total']:.2f} USD royalty"
          + (f" + {m['royalty_other_currencies']}" if m["royalty_other_currencies"] else ""))
    return worst


def cmd_status(a) -> int:
    con = a.con
    st = write_state(con, None, state_path=a.state, needs_path=a.needs)
    print(f"{st['status']}: {st['reason']}")
    for t in st["titles"]:
        print(f"  {t['title'] or t['asin']}: launched {t['launched_on']} ({t['launch_source']}), "
              f"{t['copies_total']} copies, last 30d {t['copies_last_30d']}, "
              f"best 30d in first 90: {t['best_30d_in_first_90']}, rank {t['rank']} ({t['rank_at']})")
    return 0


def cmd_register(a) -> int:
    con = a.con
    asin = a.asin.strip().upper()
    if not re.fullmatch(r"[0-9A-Z]{10}", asin):
        print(f"not an ASIN: {a.asin!r} (10 letters/digits)")
        return 2
    if a.launched:
        dt.date.fromisoformat(a.launched)
    with con:
        con.execute("INSERT INTO our_titles (asin,isbn,title,format,launched_on,added_at,source) "
                    "VALUES (?,?,?,?,?,?,?) ON CONFLICT(asin) DO UPDATE SET "
                    "title=COALESCE(excluded.title,title), isbn=COALESCE(excluded.isbn,isbn), "
                    "launched_on=COALESCE(excluded.launched_on,launched_on)",
                    (asin, a.isbn, a.title, a.format, a.launched, iso_now(), "register"))
    write_state(con, "OK", state_path=a.state, needs_path=a.needs)
    print(f"registered {asin}; the weekly rank sampler now samples it first")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G7 Outcome Sampler (AK-39)")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--state", type=Path, default=STATE)
    ap.add_argument("--needs", type=Path, default=NEEDS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("import", help="import KDP report files (default: the inbox)")
    p.add_argument("files", nargs="*")
    p.add_argument("--month", help="YYYY-MM, only for a monthly report with no date column")
    p.add_argument("--keep", action="store_true", help="don't move files after import")
    p.add_argument("--pause", action="store_true", help="wait for Enter (desktop drop icon)")
    sub.add_parser("status")
    p = sub.add_parser("register", help="add one of our titles so rank is sampled")
    p.add_argument("asin")
    p.add_argument("--title")
    p.add_argument("--isbn")
    p.add_argument("--format", default="paperback")
    p.add_argument("--launched", help="YYYY-MM-DD")
    a = ap.parse_args(argv)
    if getattr(a, "month", None) and not re.fullmatch(r"\d{4}-\d{2}", a.month):
        print("--month must be YYYY-MM")
        return 2
    a.con = connect(a.db)
    try:
        rc = {"import": cmd_import, "status": cmd_status, "register": cmd_register}[a.cmd](a)
    finally:
        a.con.close()
    if getattr(a, "pause", False):
        input("\nPress Enter to close.")
    return rc


if __name__ == "__main__":
    sys.exit(main())
