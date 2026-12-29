"""Money box (Today) and live usage-based spend (Cost): numbers come from the ledger and live meters only."""
import datetime as dt
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
import dashboard as D  # noqa: E402
import money_view as M  # noqa: E402

TODAY = dt.date(2026, 12, 21)
LEDGER = {"version": 1, "home_currency": "CAD", "fx_to_cad": {"CAD": 1.0, "USD": 1.4}, "items": [
    {"id": "dom", "name": "Domain x.com", "vendor": "Cloudflare", "amount": 18.44, "currency": "CAD", "amount_cad": 18.44,
     "period": "yearly", "purchased": "2026-11-12", "next_renewal": "2027-11-12", "status": "active"},
    {"id": "canopy-pay", "name": "Canopy API pay-as-you-go", "vendor": "Canopy", "amount": 0.0, "currency": "USD", "period": "monthly",
     "purchased": "2026-11-15", "next_renewal": "2026-12-01", "status": "active"},
    {"id": "free", "name": "Buffer", "vendor": "Buffer", "amount": 0, "currency": "USD", "period": "free", "status": "active"},
    {"id": "ads", "name": "Ads test", "vendor": "Amazon Ads", "amount": 0.0, "currency": "CAD", "period": "monthly",
     "purchased": "2026-12-11", "next_renewal": "2027-01-11", "status": "active"},
    {"id": "claude", "name": "Claude plan Pro", "vendor": "Anthropic", "amount": 25.0, "currency": "CAD", "amount_cad": 25.0,
     "period": "monthly", "purchased": "2026-12-22", "next_renewal": "2026-12-22", "status": "active"}]}


def write(p: Path, text: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


class Money(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "tools").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def ledger(self, doc=LEDGER):
        write(self.root / "data/spend/ledger.json", doc if isinstance(doc, str) else json.dumps(doc))

    def archive(self, rows, table=True):
        (self.root / "data").mkdir(exist_ok=True)
        con = sqlite3.connect(self.root / "data" / "archive.db")
        if table:
            con.execute("CREATE TABLE canopy_requests (at TEXT NOT NULL, purpose TEXT NOT NULL, asin TEXT, ok INTEGER NOT NULL, note TEXT, paid INTEGER NOT NULL DEFAULT 0)")
            con.executemany("INSERT INTO canopy_requests(at,purpose,ok,paid) VALUES (?,?,?,?)", rows)
        con.commit()
        con.close()

    def rows(self, nov, dec, free=100):
        r = [(f"2026-11-{1 + i % 28:02d}T10:00:00Z", "t", 1, 1) for i in range(nov)]
        r += [(f"2026-12-{1 + i % 20:02d}T10:00:00Z", "t", 1, 1) for i in range(dec)]
        r += [("2026-11-02T10:00:00Z", "t", 1, 0)] * free
        return r

    def test_live_amounts_from_the_table(self):
        self.ledger()
        self.archive(self.rows(320, 244))
        m = M.collect(self.root, TODAY)
        can = next(u for u in m["usage"] if "months" in u)
        self.assertEqual([(x["month"], x["n"], x["usd"]) for x in can["months"]], [("2026-11", 320, 3.2), ("2026-12", 244, 2.44)])
        self.assertIn(("Canopy API pay-as-you-go · 2026-11 usage", 3.2), [(r["name"], r["amount"]) for r in m["recent"]])
        nx = {r["name"]: r for r in m["next"]}
        self.assertEqual(nx["Canopy API pay-as-you-go"]["amount"], 2.44)
        self.assertEqual(nx["Canopy API pay-as-you-go"]["date"], dt.date(2027, 1, 1))
        self.assertEqual(nx["Claude plan Pro"]["date"], dt.date(2026, 12, 22))     # tomorrow, from the ledger
        self.assertEqual(nx["Claude plan Pro"]["amount"], 25.0)
        self.assertFalse(nx["Ads test"]["known"])
        self.assertEqual(m["month"]["by_cur"], {"USD": 2.44})
        self.assertEqual(m["month"]["cad"], 3.42)

    def test_it_follows_the_table_when_it_grows(self):
        self.ledger()
        self.archive(self.rows(320, 300))
        self.assertEqual(M.collect(self.root, TODAY)["month"]["by_cur"], {"USD": 3.0})
        self.archive(self.rows(320, 900), table=False)   # (no new table: db already has one; rows appended below)
        con = sqlite3.connect(self.root / "data" / "archive.db")
        con.executemany("INSERT INTO canopy_requests(at,purpose,ok,paid) VALUES (?,?,?,?)", [("2026-12-05T00:00:00Z", "t", 1, 1)] * 400)
        con.commit(); con.close()
        self.assertEqual(M.collect(self.root, TODAY)["month"]["by_cur"], {"USD": 5.0})   # capped at US$5

    def test_broken_inputs(self):
        # missing ledger, empty file, corrupt, wrong shape, empty items
        for doc in (None, "", "{broken", "[]", {"items": "x"}, {"items": [], "fx_to_cad": {"CAD": 1}}):
            if doc is not None:
                self.ledger(doc)
            m = M.collect(self.root, TODAY)
            if doc == {"items": [], "fx_to_cad": {"CAD": 1}}:
                self.assertTrue(m["ok"]); self.assertEqual(m["recent"], []); self.assertEqual(m["next"], [])
            else:
                self.assertFalse(m["ok"], doc)
        # ledger fine, archive missing or without the table: usage is UNKNOWN, not zero
        self.ledger()
        m = M.collect(self.root, TODAY)
        self.assertTrue(m["ok"]); self.assertEqual(m["month"]["by_cur"], {})
        self.assertIn("unreadable", next(u for u in m["usage"] if "months" in u)["why"])
        self.archive([], table=False)
        m = M.collect(self.root, TODAY)
        self.assertEqual(next(u for u in m["usage"] if "months" in u)["months"], [])
        # junk fields inside items must not raise
        self.ledger({"fx_to_cad": {"CAD": 1, "USD": 1.4}, "items": [5, {"name": "x", "period": "monthly", "next_renewal": "nope"},
                     {"name": "y", "period": "yearly", "amount": "a", "next_renewal": "2027-01-01", "purchased": 7}]})
        self.assertTrue(M.collect(self.root, TODAY)["ok"])

    def test_pages_render_and_show_real_numbers(self):
        self.ledger()
        self.archive(self.rows(320, 244))
        s = D.collect(self.root, allow_jira=False)
        today = D.render("today", s)
        self.assertNotIn("This page hit an error", today)
        self.assertIn('class="card moneybox"', today)
        self.assertIn("US$3.20", today)
        self.assertIn("US$2.44", today)
        self.assertIn("CA$18.44", today)
        self.assertIn("22 Dec", today)
        self.assertLess(today.index('class="card moneybox"'), today.index("Needs you now"))
        cost = D.render("cost", s)
        self.assertNotIn("This page hit an error", cost)
        self.assertIn("US$3.20", cost); self.assertIn("320 lookups", cost)
        # broken ledger: both pages still render, the box says it doesn't know
        self.ledger("{broken")
        s = D.collect(self.root, allow_jira=False)
        t = D.render("today", s)
        self.assertIn("not known right now", t)
        self.assertNotIn("This page hit an error", D.render("cost", s))
        (self.root / "data/spend/ledger.json").unlink()
        s = D.collect(self.root, allow_jira=False)
        self.assertIn("not known right now", D.render("today", s))


if __name__ == "__main__":
    unittest.main()
