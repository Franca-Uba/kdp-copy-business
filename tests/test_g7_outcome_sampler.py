"""Tests for the G7 Outcome Sampler (AK-39), mostly broken input.

    python -m unittest tests/test_g7_outcome_sampler.py -v
"""
import datetime as dt
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools" / "agents"))
sys.path.insert(0, str(HERE.parent / "tools"))
sys.path.insert(0, str(HERE))
import g7_outcome_sampler as O  # noqa: E402
import kdp_sample as S  # noqa: E402

D0 = dt.date(2026, 11, 10)
TODAY = dt.date(2026, 12, 20)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self.tmp.name)
        self.con = O.connect(self.dir / "archive.db")
        O.LEDGER = self.dir / "no_ledger.jsonl"   # isolate from the real slot ledger

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def report(self, name="r.xlsx", rows=None, **kw):
        rows = S.paperback_rows(D0, 30, refund_on=3) if rows is None else rows
        return S.make_report(self.dir / name, rows, **kw)

    def imp(self, path, **kw):
        return O.import_file(self.con, path, **kw)

    def total(self):
        return self.con.execute("SELECT COALESCE(SUM(net_units),0) FROM kdp_sales").fetchone()[0]

    def state(self):
        return O.write_state(self.con, "OK", state_path=self.dir / "s.json",
                             needs_path=self.dir / "n.json", today=TODAY)


class GoodInput(Base):
    def test_realistic_report_imports_and_ignores_combined_tab(self):
        r = self.imp(self.report())
        self.assertEqual(r["status"], "OK")
        # 30 days x 2, one refund. Combined tab would double it to 118.
        self.assertEqual(self.total(), 59)
        self.assertTrue(any("Combined" in w for w in r["warnings"]))

    def test_total_row_and_title_line_are_skipped(self):
        self.imp(self.report())
        n = self.con.execute("SELECT COUNT(*) FROM kdp_sales").fetchone()[0]
        self.assertEqual(n, 30)

    def test_isbn13_978_maps_to_asin(self):
        self.assertEqual(O.isbn13_to_asin("9781234567897"), "123456789X")
        self.assertEqual(O.isbn13_to_asin("978-0-306-40615-7"), "0306406152")
        self.assertIsNone(O.isbn13_to_asin("9798765432108"))

    def test_csv_with_dollar_signs_and_us_dates(self):
        p = self.dir / "orders.csv"
        p.write_text("Royalty Date,Title,ASIN/ISBN,Marketplace,Units Sold,Units Refunded,"
                     "Net Units Sold,Royalty\n11/10/2026,Book,B0TESTTEST,Amazon.com,3,0,3,$9.45\n"
                     "11/11/2026,Book,B0TESTTEST,Amazon.com,\"1,000\",0,\"1,000\",\"$3,150.00\"\n",
                     encoding="utf-8")
        r = self.imp(p)
        self.assertEqual(r["status"], "OK", r)
        self.assertEqual(self.total(), 1003)
        cur = self.con.execute("SELECT DISTINCT currency FROM kdp_sales").fetchall()
        self.assertEqual(cur, [("USD",)])

    def test_outcomes_best_window_and_launch(self):
        self.imp(self.report())
        t = O.title_outcomes(self.con, TODAY)[0]
        self.assertEqual(t["launched_on"], D0.isoformat())
        self.assertEqual(t["launch_source"], "first sale in report")
        self.assertEqual(t["best_30d_in_first_90"], 59)
        self.assertEqual(t["royalty_by_currency"]["USD"], round(59 * 3.15, 2))

    def test_state_and_needs_follow_contract(self):
        self.imp(self.report())
        s = self.state()
        for k in ("agent_id", "name", "group", "kind", "status", "reason", "ticket", "last_run",
                  "last_result", "inputs", "outputs", "metrics", "quality", "honesty"):
            self.assertIn(k, s)
        self.assertEqual(s["metrics"]["copies_sold_total"], 59)
        on_disk = json.loads((self.dir / "s.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["agent_id"], "g7_outcome_sampler")
        self.assertFalse((self.dir / "s.json.tmp").exists())

    def test_waiting_before_any_title(self):
        s = self.state()
        self.assertEqual(s["status"], "WAITING")
        self.assertEqual(s["honesty"], "not yet checked")
        needs = json.loads((self.dir / "n.json").read_text(encoding="utf-8"))
        self.assertEqual(needs, [])           # nothing is live, so there is no report to fetch

    def test_weekly_card_once_a_title_is_live_and_it_closes_on_import(self):
        # AK-181: the owner never got this reminder; it is now a real weekly card with plain steps
        O.LEDGER.write_text(json.dumps({"v": 1, "id": 1, "kind": "publish", "format": "paperback",
                                        "title": "Ours", "at": "2026-11-10T04:00:00Z"}) + "\n", encoding="utf-8")
        self.state()
        needs = json.loads((self.dir / "n.json").read_text(encoding="utf-8"))
        self.assertEqual(len(needs), 1)
        n = needs[0]
        self.assertEqual(n["kind"], "action")
        self.assertEqual(n["due"], "2026-12-14")                        # TODAY is Sun 20 Dec: this week's Monday
        self.assertTrue(any("Royalties Estimator" in x for x in n["steps"]))
        self.assertTrue(any("Download report" in x for x in n["steps"]))
        self.assertIn("kdpreports.amazon.com", n["steps"][0])
        f = self.report()
        O.main(["--db", str(self.dir / "archive.db"), "--state", str(self.dir / "s.json"),
                "--needs", str(self.dir / "n.json"), "import", str(f), "--keep"])
        self.assertEqual(json.loads((self.dir / "n.json").read_text(encoding="utf-8")), [])

    def test_report_need_weeks(self):
        mon, sun = dt.date(2026, 12, 14), dt.date(2026, 12, 20)
        self.assertEqual(O.report_need(sun, False, None), [])
        self.assertEqual(len(O.report_need(mon, True, None)), 1)
        self.assertEqual(O.report_need(sun, True, mon), [])                    # imported this Monday
        self.assertEqual(len(O.report_need(mon, True, dt.date(2026, 12, 13))), 1)   # last week's import: ask again

    def test_register_feeds_rank_sampler_plan(self):
        import sample_archive as SA
        con = SA.connect(self.dir / "archive.db")
        con.execute("INSERT INTO snapshots (observed_at, asin, books_rank) VALUES "
                    "('2026-11-01T00:00:00Z','B0OTHER001',5000)")
        con.commit()
        O.main(["--db", str(self.dir / "archive.db"), "--state", str(self.dir / "s.json"),
                "--needs", str(self.dir / "n.json"), "register", "B0OURS0001", "--title", "Ours"])
        con.commit()
        plan = SA.plan(con, 2)
        self.assertEqual(plan[0], ("B0OURS0001", 1))
        con.close()


class RealKdpDashboardFile(Base):
    """AK-181: the owner's first real report (KDP Reports > Dashboard download, Dec 2026, no sales yet) was
    REJECTED: openpyxl read_only mode saw only cell A1 of each sheet. A copy is kept as a fixture."""
    FIX = HERE / "fixtures" / "kdp_dashboard_dec2026_zero_sales.xlsx"

    def test_every_sheet_is_read_in_full(self):
        tables = dict(O.read_tables(self.FIX))
        self.assertIn("Net Units Sold", tables["Paperback Royalty"][0])
        self.assertEqual(tables["Summary"][1][0], "December 2026")

    def test_headers_with_no_rows_import_as_zero_sales_not_rejected(self):
        import shutil
        f = self.dir / "KDP_Dashboard-x.xlsx"
        shutil.copy(self.FIX, f)
        res = self.imp(f)
        self.assertEqual(res["status"], "EMPTY", res)
        self.assertEqual(self.total(), 0)

    def test_orders_sheets_are_not_counted_as_sales(self):
        _, info = O.parse_report(self.FIX)
        self.assertNotIn("eBook Orders Placed", info["sheets"])
        self.assertNotIn("Orders Processed", info["sheets"])


class BrokenInput(Base):
    def test_empty_file_is_rejected(self):
        p = self.dir / "empty.xlsx"
        p.write_bytes(b"")
        r = self.imp(p)
        self.assertEqual(r["status"], "REJECTED")
        self.assertIn("empty", r["why"])

    def test_report_with_no_rows_is_empty_not_error(self):
        r = self.imp(self.report(rows=[]))
        self.assertEqual(r["status"], "EMPTY")
        self.assertEqual(self.total(), 0)

    def test_wrong_columns_rejected_and_nothing_written(self):
        p = self.dir / "wrong.csv"
        p.write_text("Name,Price,Colour\nBook,9.99,red\n", encoding="utf-8")
        r = self.imp(p)
        self.assertEqual(r["status"], "REJECTED")
        self.assertIn("KDP's columns", r["why"])
        self.assertEqual(self.total(), 0)

    def test_garbage_bytes_named_xlsx(self):
        p = self.dir / "fake.xlsx"
        p.write_bytes(b"this is not a zip")
        self.assertEqual(self.imp(p)["status"], "REJECTED")

    def test_old_xls_gets_a_clear_message(self):
        p = self.dir / "old.xls"
        p.write_bytes(b"\xd0\xcf\x11\xe0junk")
        r = self.imp(p)
        self.assertIn("Save As .xlsx", r["why"])

    def test_text_in_units_rejects_whole_file(self):
        rows = S.paperback_rows(D0, 3)
        rows[1][7] = "lots"
        r = self.imp(self.report(rows=rows))
        self.assertEqual(r["status"], "REJECTED")
        self.assertIn("not a number", r["why"])
        self.assertEqual(self.total(), 0)

    def test_net_units_that_dont_add_up(self):
        rows = S.paperback_rows(D0, 3)
        rows[0][9] = 7
        self.assertEqual(self.imp(self.report(rows=rows))["status"], "REJECTED")

    def test_no_date_column_needs_month(self):
        p = self.dir / "monthly.csv"
        p.write_text("Title,ASIN,Marketplace,Currency,Units Sold,Units Refunded,Net Units Sold,"
                     "Total Earnings\nBook,B0TESTTEST,Amazon.com,USD,10,0,10,31.50\n", encoding="utf-8")
        r = self.imp(p)
        self.assertEqual(r["status"], "REJECTED")
        self.assertIn("no date column", r["why"])
        r = self.imp(p, month="2026-11")
        self.assertEqual(r["status"], "OK")
        self.assertEqual(self.total(), 10)

    def test_unparseable_date(self):
        rows = S.paperback_rows(D0, 2)
        rows[0][0] = "sometime"
        self.assertEqual(self.imp(self.report(rows=rows))["status"], "REJECTED")


class Duplicates(Base):
    def test_same_file_twice_counts_once(self):
        p = self.report()
        self.imp(p)
        r = self.imp(p)
        self.assertEqual(r["status"], "DUPLICATE")
        self.assertEqual(self.total(), 59)

    def test_overlapping_reports_replace_not_add(self):
        self.imp(self.report("a.xlsx", rows=S.paperback_rows(D0, 30)))           # 60
        # A later download covering days 20-39: KDP revised day 20 with a refund.
        later = S.paperback_rows(D0 + dt.timedelta(days=20), 20, refund_on=0)
        self.imp(self.report("b.xlsx", rows=later))
        # days 0-19: 40, days 20-39: 39
        self.assertEqual(self.total(), 79)

    def test_exact_duplicate_rows_dropped_and_reported(self):
        rows = S.paperback_rows(D0, 5)
        rows.append(list(rows[2]))
        r = self.imp(self.report(rows=rows))
        self.assertEqual(r["status"], "OK")
        self.assertEqual(self.total(), 10)
        self.assertTrue(any("duplicate" in w for w in r["warnings"]))

    def test_conflicting_duplicate_rows_reject(self):
        rows = S.paperback_rows(D0, 5)
        bad = list(rows[2])
        bad[7], bad[9] = 5, 5
        rows.append(bad)
        r = self.imp(self.report(rows=rows))
        self.assertEqual(r["status"], "REJECTED")
        self.assertIn("two different rows", r["why"])

    def test_report_for_other_book_does_not_wipe_first(self):
        self.imp(self.report("a.xlsx", rows=S.paperback_rows(D0, 10)))
        self.imp(self.report("b.xlsx", rows=S.paperback_rows(D0, 10, title=S.TITLE_B,
                                                               isbn=S.ISBN_B)))
        self.assertEqual(self.total(), 40)


class Currency(Base):
    def test_other_currency_kept_separate(self):
        rows = S.paperback_rows(D0, 10) + S.paperback_rows(
            D0, 5, per_day=1, market="Amazon.co.uk", ccy="GBP", price=8.99, royalty_each=2.40)
        r = self.imp(self.report(rows=rows))
        self.assertTrue(any("GBP" in w for w in r["warnings"]))
        s = self.state()
        self.assertEqual(s["metrics"]["royalty_usd_total"], round(20 * 3.15, 2))
        self.assertEqual(s["metrics"]["royalty_other_currencies"], {"GBP": 12.0})
        self.assertEqual(s["metrics"]["copies_sold_total"], 25)   # copies are currency-free

    def test_currency_inferred_from_marketplace_when_column_missing(self):
        p = self.dir / "r.csv"
        p.write_text("Date,Title,ASIN,Marketplace,Units Sold,Royalty\n"
                     "2026-11-10,Book,B0TESTTEST,Amazon.de,1,2.10\n", encoding="utf-8")
        self.imp(p)
        self.assertEqual(self.con.execute("SELECT currency FROM kdp_sales").fetchone()[0], "EUR")

    def test_royalty_with_unknown_currency_rejected(self):
        p = self.dir / "r.csv"
        p.write_text("Date,Title,ASIN,Marketplace,Units Sold,Royalty\n"
                     "2026-11-10,Book,B0TESTTEST,Mystery Store,1,2.10\n", encoding="utf-8")
        r = self.imp(p)
        self.assertEqual(r["status"], "REJECTED")
        self.assertIn("currency", r["why"])

    def test_missing_royalty_is_null_not_estimated(self):
        p = self.dir / "r.csv"
        p.write_text("Date,Title,ASIN,Marketplace,Units Sold\n2026-11-10,Book,B0TESTTEST,"
                     "Amazon.com,4\n", encoding="utf-8")
        self.imp(p)
        self.assertIsNone(self.con.execute("SELECT royalty FROM kdp_sales").fetchone()[0])


class Cli(Base):
    def test_inbox_files_move_to_imported_and_rejected(self):
        O.REPORTS = self.dir / "kdp_reports"
        inbox = O.REPORTS / "inbox"
        inbox.mkdir(parents=True)
        S.make_report(inbox / "good.xlsx", S.paperback_rows(D0, 3))
        (inbox / "bad.csv").write_text("x,y\n1,2\n", encoding="utf-8")
        rc = O.main(["--db", str(self.dir / "archive.db"), "--state", str(self.dir / "s.json"),
                     "--needs", str(self.dir / "n.json"), "import"])
        self.assertEqual(rc, 1)
        self.assertEqual(list(inbox.iterdir()), [])
        self.assertEqual(len(list((O.REPORTS / "imported").glob("*good.xlsx"))), 1)
        self.assertEqual(len(list((O.REPORTS / "rejected").glob("*bad.csv.why.txt"))), 1)


if __name__ == "__main__":
    unittest.main()
