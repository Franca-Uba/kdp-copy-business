"""Tests for the G7 Scorekeeper and Threshold Tuner (AK-40), mostly edge and broken input.

    python -m unittest tests/test_g7_scorekeeper.py -v
"""
import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools" / "agents"))
sys.path.insert(0, str(HERE.parent / "tools"))
import g7_outcome_sampler as O  # noqa: E402
import g7_scorekeeper as SK  # noqa: E402
import g7_threshold_tuner as TT  # noqa: E402

D0 = dt.date(2026, 6, 1)


def sales_csv(path: Path, title: str, asin: str, start: dt.date, days: int, per_day: int):
    lines = ["Royalty Date,Title,ASIN,Marketplace,Units Sold,Royalty"]
    for i in range(days):
        d = start + dt.timedelta(days=i)
        lines.append(f"{d.isoformat()},{title},{asin},Amazon.com,{per_day},{per_day * 3.15:.2f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self.tmp.name)
        self.con = O.connect(self.dir / "archive.db")
        O.LEDGER = self.dir / "none.jsonl"
        self.n = 0

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def book(self, per_day, days=95, start=D0, title=None, asin=None):
        self.n += 1
        title = title or f"Book {self.n}"
        asin = asin or f"B0TEST{self.n:04d}"
        r = O.import_file(self.con, sales_csv(self.dir / f"{self.n}.csv", title, asin, start, days, per_day))
        self.assertEqual(r["status"], "OK", r)
        return title

    def score(self, today=dt.date(2026, 12, 1)):
        return SK.score(self.con, today)


class Verdicts(Base):
    def test_hit_on_copies(self):
        self.book(3)                         # 90 copies per 30 days
        t = self.score()["titles"][0]
        self.assertEqual(t["verdict"], "HIT")

    def test_63_copies_is_not_a_hit(self):
        # 2/day for 31 days then 1 extra on day 0 = 63 max in any window? use exact: 2.1/day impossible,
        # so 2/day = 60 per window; plus a +3 burst on one day gives 63.
        self.book(2)
        O.import_file(self.con, sales_csv(self.dir / "burst.csv", "Book 1", "B0TEST0001",
                                          D0 + dt.timedelta(days=10), 1, 5))
        t = self.score()["titles"][0]
        self.assertEqual(t["best_30d_copies"], 63)
        self.assertEqual(t["verdict"], "NOT HIT")

    def test_64_copies_is_a_hit(self):
        self.book(2)
        O.import_file(self.con, sales_csv(self.dir / "burst.csv", "Book 1", "B0TEST0001",
                                          D0 + dt.timedelta(days=10), 1, 6))
        self.assertEqual(self.score()["titles"][0]["verdict"], "HIT")

    def test_pending_inside_90_days(self):
        self.book(1, days=20, start=dt.date(2026, 11, 10))
        t = self.score(dt.date(2026, 12, 1))["titles"][0]
        self.assertEqual(t["verdict"], "PENDING")

    def test_hit_declared_early(self):
        self.book(5, days=20, start=dt.date(2026, 11, 10))
        self.assertEqual(self.score(dt.date(2026, 12, 1))["titles"][0]["verdict"], "HIT")

    def test_report_gap_is_awaiting_not_miss(self):
        self.book(1, days=40)                 # report stops at day 40; 90 days long past
        t = self.score()["titles"][0]
        self.assertEqual(t["verdict"], "AWAITING REPORT")

    def test_sales_after_day_90_dont_count(self):
        self.book(1, days=90)
        O.import_file(self.con, sales_csv(self.dir / "late.csv", "Book 1", "B0TEST0001",
                                          D0 + dt.timedelta(days=95), 30, 5))
        t = self.score()["titles"][0]
        self.assertEqual(t["verdict"], "NOT HIT")

    def test_launch_from_slot_ledger_beats_first_sale(self):
        led = self.dir / "ledger.jsonl"
        led.write_text(json.dumps({"id": 1, "kind": "publish", "format": "paperback",
                                   "title": "Book 1", "at": "2026-09-25T12:00:00Z"}) + "\n", encoding="utf-8")
        O.LEDGER = led
        self.assertEqual(O.ledger_launches(), {"book 1": "2026-09-25"})
        self.book(3, days=95, start=dt.date(2026, 9, 28))
        t = self.score(dt.date(2027, 1, 15))["titles"][0]
        self.assertEqual(t["launched_on"], "2026-09-25")
        self.assertEqual(t["verdict"], "HIT")


class KillRule(unittest.TestCase):
    def test_cleared_at_three_hits(self):
        r = SK.kill_rule(["HIT", "NOT HIT", "HIT", "HIT"], 4)
        self.assertEqual(r["state"], "CLEARED")

    def test_open_early(self):
        r = SK.kill_rule(["NOT HIT"] * 5, 5)
        self.assertEqual(r["state"], "OPEN")
        self.assertEqual(r["best_case_hits"], 15)

    def test_kill_only_when_certain(self):
        v = ["NOT HIT"] * 17 + ["HIT"]                  # 1 hit + 2 unpublished = 3 possible
        self.assertEqual(SK.kill_rule(v, 18)["state"], "OPEN")
        v = ["NOT HIT"] * 18 + ["HIT"]                  # 1 hit + 1 unpublished = 2: certain
        self.assertEqual(SK.kill_rule(v, 19)["state"], "KILL")
        v = ["NOT HIT"] * 19 + ["HIT"]
        self.assertEqual(SK.kill_rule(v, 20)["state"], "KILL")

    def test_pending_titles_keep_it_open(self):
        v = ["NOT HIT"] * 17 + ["PENDING", "PENDING", "AWAITING REPORT"]
        self.assertEqual(SK.kill_rule(v, 20)["state"], "OPEN")

    def test_only_first_20_count(self):
        v = ["NOT HIT"] * 20 + ["HIT"] * 5
        self.assertEqual(SK.kill_rule(v, 25)["state"], "KILL")

    def test_empty(self):
        self.assertEqual(SK.kill_rule([], 0)["state"], "OPEN")


class State(Base):
    def test_waiting_with_no_titles(self):
        st = SK.write_state(self.con, self.dir / "s.json", self.dir / "n.json")
        self.assertEqual(st["status"], "WAITING")
        self.assertEqual(json.loads((self.dir / "n.json").read_text()), [])

    def test_kill_raises_decision_need(self):
        for _ in range(20):
            self.book(1)
        st = SK.write_state(self.con, self.dir / "s.json", self.dir / "n.json", today=dt.date(2026, 12, 1))
        self.assertEqual(st["kill_rule"]["state"], "KILL")
        needs = json.loads((self.dir / "n.json").read_text())
        self.assertEqual(needs[0]["kind"], "decision")
        self.assertEqual(SK.main(["--db", str(self.dir / "archive.db"), "--state", str(self.dir / "s.json"),
                                  "--needs", str(self.dir / "n.json")]), 3)


class Tuner(Base):
    def niche(self, name, **ev):
        p = self.dir / f"{name}.json"
        base = {"titles_at_viable_rank": 7, "entrenched_incumbents": 0, "median_price": 9.99,
                "titles_at_hit_rank": 3, "listings_returned": 60, "median_rank": 50000, "best_rank": 8000}
        p.write_text(json.dumps({"verdict": "PASS", "evidence": {**base, **ev}}), encoding="utf-8")
        return p

    def test_waiting_below_ten(self):
        for i in range(9):
            self.book(3)
        st = TT.write_state(self.con, self.dir / "s.json", self.dir / "n.json", self.dir / "r.jsonl",
                            today=dt.date(2026, 12, 1))
        self.assertEqual(st["status"], "WAITING")
        self.assertIn("has 9", st["reason"])

    def test_waiting_when_gate_records_missing(self):
        for i in range(10):
            self.book(3)
        st = TT.write_state(self.con, self.dir / "s.json", self.dir / "n.json", self.dir / "r.jsonl",
                            today=dt.date(2026, 12, 1))
        self.assertEqual(st["status"], "WAITING")
        self.assertIn("recorded", st["reason"])

    def test_proposes_robust_tightening_only(self):
        rec = self.dir / "r.jsonl"
        # 4 hits all with >= 6 selling; 8 misses, 4 of them with 3-4 selling.
        for i in range(12):
            hit = i < 4
            t = self.book(3 if hit else 1)
            selling = 6 + (i % 2) if hit else (3 + i % 2 if i < 8 else 8)
            TT.record(t, self.niche(f"n{i}", titles_at_viable_rank=selling), None, None, rec)
        st = TT.write_state(self.con, self.dir / "s.json", self.dir / "n.json", rec,
                            today=dt.date(2026, 12, 1))
        self.assertEqual(st["status"], "LIVE")
        props = {p["metric"]: p for p in st["analysis"]["proposals"]}
        self.assertIn("titles_at_viable_rank", props)
        self.assertEqual(props["titles_at_viable_rank"]["proposed"], 6)
        self.assertNotIn("median_price", props)   # identical values: nothing to learn
        needs = json.loads((self.dir / "n.json").read_text())
        self.assertTrue(all(n["kind"] == "approval" for n in needs))

    def test_one_title_cannot_flip_a_gate(self):
        pts = [(5, True), (5, True), (2, False), (5, False)] + [(5, False)] * 6
        bt = TT.best_tightening(pts, ">=")
        self.assertIsNone(bt)                     # only 1 miss screened out (< MIN_SCREENED)
        pts = [(5, True), (5, True), (2, False), (2, False)] + [(5, False)] * 6
        self.assertIsNotNone(TT.best_tightening(pts, ">="))
        self.assertFalse(TT.robust(pts[:2] + [(2, False)] + pts[4:], ">=")
                         and TT.best_tightening(pts[:2] + [(2, False)] + pts[4:], ">="))

    def test_no_hits_no_proposal(self):
        self.assertIsNone(TT.best_tightening([(1, False)] * 12, ">="))

    def test_record_refuses_failed_niche_and_empty_input(self):
        p = self.dir / "f.json"
        p.write_text(json.dumps({"verdict": "FAIL", "evidence": {}}), encoding="utf-8")
        with self.assertRaises(ValueError):
            TT.record("X", p, None, None, self.dir / "r.jsonl")
        with self.assertRaises(ValueError):
            TT.record("X", None, None, None, self.dir / "r.jsonl")

    def test_record_needs_unambiguous_cover_variant(self):
        c = self.dir / "c.json"
        c.write_text(json.dumps({"variants": [{"file": "a.png", "contrast": 50, "busyness": 0.2},
                                              {"file": "b.png", "contrast": 40, "busyness": 0.3}]}))
        with self.assertRaises(ValueError):
            TT.record("X", None, c, None, self.dir / "r.jsonl")
        rec = TT.record("X", None, c, "b.png", self.dir / "r.jsonl")
        self.assertEqual(rec["metrics"], {"contrast": 40, "busyness": 0.3})

    def test_damaged_record_lines_skipped(self):
        r = self.dir / "r.jsonl"
        r.write_text('{"title": "A", "metrics": {}}\nnot json\n{"no_title": 1}\n', encoding="utf-8")
        recs, errs = TT.load_records(r)
        self.assertEqual(len(recs), 1)
        self.assertEqual(len(errs), 2)



class AK132PendingShowsTheEstimate(unittest.TestCase):
    T = {"launched_on": "2026-11-12", "best_30d_in_first_90": 0, "best_30d_starts": None}
    D = dt.date(2026, 11, 22)

    def test_pending_book_says_what_the_estimate_is_based_on(self):
        v, why = SK.judge(self.T, None, self.D, None, 54321, True)
        self.assertEqual(v, "PENDING")
        self.assertIn("estimated from Amazon rank: best so far 54,321", why)
        self.assertIn("on track", why)
        v, why = SK.judge(self.T, None, self.D, None, 250000, True)
        self.assertIn("a hit needs 100,000 or better", why)

    def test_no_rank_yet_and_broken_rank_say_so(self):
        for rank in (None, 0, -5, "123"):
            v, why = SK.judge(self.T, None, self.D, None, rank, True)
            self.assertEqual(v, "PENDING")
            self.assertIn("no Amazon rank yet", why)

    def test_a_report_or_rank_mode_off_keeps_the_old_text(self):
        self.assertNotIn("rank", SK.judge(self.T, "2026-11-20", self.D, None, 5000, True)[1])
        self.assertNotIn("rank", SK.judge(self.T, None, self.D, None, 5000, False)[1])


if __name__ == "__main__":
    unittest.main()
