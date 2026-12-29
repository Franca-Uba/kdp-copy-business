"""AK-132: the weekly rank sampler's exit code. On 20 Nov three PARTIAL runs (a new book had no Amazon rank yet)
exited 1 and the Chief of Staff switched the task off. A PARTIAL run is normal and exits 0; only a run that
sampled nothing exits non-zero. Canopy is mocked: no live lookup, no budget used."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import sample_archive as SA  # noqa: E402

ROW = {"title": "t", "books_rank": 1234, "sub_category": None, "sub_rank": None, "ratings_total": 0,
       "rating": None, "price": None}


class Exit(unittest.TestCase):
    def setUp(self):
        self.db = Path(tempfile.mkdtemp(prefix="sa-")) / "archive.db"
        con = SA.connect(self.db)
        for a in ("B0NEWBOOK1", "1645585417", "1961737086"):
            con.execute("INSERT OR IGNORE INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        ("2026-11-01T00:00:00Z", a, "t", 10, None, None, 0, None, None, "canopy", 0))
        con.commit()
        con.close()

    def run_with(self, lookup):
        argv = ["sample_archive.py", "--db", str(self.db), "--max", "3"]
        with mock.patch.object(SA, "load_key", return_value="k"), mock.patch.object(SA, "lookup", side_effect=lookup), \
                mock.patch.object(sys, "argv", argv):
            return SA.main()

    def test_new_book_without_rank_is_partial_and_exits_0(self):
        self.assertEqual(self.run_with(lambda asin, key: None if asin == "B0NEWBOOK1" else ROW), 0)
        con = SA.connect(self.db)
        self.assertEqual(con.execute("SELECT status FROM runs").fetchone()[0], "PARTIAL")   # still recorded honestly

    def test_nothing_sampled_still_exits_1(self):
        self.assertEqual(self.run_with(lambda asin, key: None), 1)

    def test_lookup_crash_on_every_asin_exits_1(self):
        def boom(asin, key):
            raise ConnectionError("dropped")
        self.assertEqual(self.run_with(boom), 1)


class OwnBooksFirst(unittest.TestCase):
    """AK-242: our 3 own books (no sales, no rank) are looked up first. 'No rank' stopped every run after them,
    so nothing else was ever sampled (14 and 21 Dec). Only broken calls may stop the run."""
    OURS = ("B0OURS0001", "B0OURS0002", "B0OURS0003")
    OTHERS = ("1645585417", "1961737086", "1441342532")

    def setUp(self):
        self.db = Path(tempfile.mkdtemp(prefix="sa-")) / "archive.db"
        con = SA.connect(self.db)
        for a, ours in [(a, 1) for a in self.OURS] + [(a, 0) for a in self.OTHERS]:
            con.execute("INSERT OR IGNORE INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        ("2026-11-01T00:00:00Z", a, "t", 10, None, None, 0, None, None, "canopy", ours))
        con.commit()
        con.close()
        self.calls = []

    def run_with(self, lookup):
        def spy(asin, key):
            self.calls.append(asin)
            return lookup(asin, key)
        argv = ["sample_archive.py", "--db", str(self.db), "--max", "6"]
        with mock.patch.object(SA, "load_key", return_value="k"), mock.patch.object(SA, "lookup", side_effect=spy), \
                mock.patch.object(sys, "argv", argv):
            return SA.main()

    def test_three_unranked_own_books_do_not_stop_the_run(self):
        code = self.run_with(lambda asin, key: None if asin in self.OURS else ROW)
        self.assertEqual(code, 0)
        self.assertEqual(self.calls[:3], list(self.OURS))           # ours really are first: the case that broke
        self.assertEqual(len(self.calls), 6)                          # and every other book was still looked up
        con = SA.connect(self.db)
        st, sampled, failed = con.execute("SELECT status, sampled, failed FROM runs").fetchone()
        self.assertEqual((st, sampled, failed), ("PARTIAL", 3, 3))

    def test_three_broken_calls_in_a_row_still_stop_the_run(self):
        def boom(asin, key):
            raise ConnectionError("401 bad key")
        self.assertEqual(self.run_with(boom), 1)
        self.assertEqual(len(self.calls), 3)                          # a broken key can't burn the month

    def test_no_rank_then_broken_calls_counts_only_the_broken(self):
        def mixed(asin, key):
            if asin in self.OURS[:2]:
                return None
            raise ConnectionError("outage")
        self.assertEqual(self.run_with(mixed), 1)
        self.assertEqual(len(self.calls), 5)                          # 2 'no rank' + 3 broken, then stop


if __name__ == "__main__":
    unittest.main()
