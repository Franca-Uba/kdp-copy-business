"""AK-201 item 5: series planning. Run: python -m unittest tests/test_series.py
Mocked roots only (temp out/ and archive.db); no live data is touched."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools" / "agents"))
sys.path.insert(0, str(REPO / "tools"))
sys.path.insert(0, str(REPO / "tests"))
import series as SR  # noqa: E402
import brand_rules as BR  # noqa: E402
import g1_backlog as B  # noqa: E402
from test_g1_backlog import Base, NOW, PASS_EV, TODAY, seed  # noqa: E402

TAIL = "Bold and Easy Coloring Book for Adults and Seniors with 52 Single-Sided Designs"


def root_with(units=0, asin="B0TEST0001", title="Cottagecore Kitchen"):
    tmp = tempfile.TemporaryDirectory()
    r = Path(tmp.name)
    (r / "out" / "cottagecore-kitchen").mkdir(parents=True)
    (r / "out" / "cottagecore-kitchen" / "live.json").write_text(json.dumps({"asin": asin, "title": title}))
    (r / "data").mkdir()
    con = sqlite3.connect(r / "data" / "archive.db")
    con.execute("create table kdp_sales (sale_date text, ident text, asin text, title text, marketplace text, "
                "format text, royalty_type text, txn_type text, units_sold int, units_refunded int, "
                "net_units int, list_price real, royalty real, currency text, import_id int)")
    if units:
        con.execute("insert into kdp_sales values ('2026-12-01','x',?,?,'US','paperback','60%','sale',?,0,?,9.99,2,"
                    "'USD',1)", (asin, title, units, units))
    con.commit()
    con.close()
    return tmp, r


class Definition(unittest.TestCase):
    def test_file_defines_the_adult_and_kids_series(self):
        s = SR.all_series()
        self.assertEqual(s["cozy-worlds"]["audience"], "adults")
        self.assertEqual(s["cozy-worlds"]["style"], "bold-easy")
        self.assertIn("cottagecore-kitchen", s["cozy-worlds"]["members"])
        self.assertEqual(SR.series_for("kids"), "little-colourers")
        for x in s.values():   # Amazon.com metadata: US spelling, and the Series name carries no number
            self.assertNotRegex(x["name"] + x["subtitle_tail"], r"(?i)colour|\d")

    def test_missing_or_broken_section_means_no_series(self):
        for bad in (None, {}, {"x": "not a dict"}, {"y": {"name": "No tail"}}):
            with mock.patch.object(BR, "get", lambda k, bad=bad: bad):
                self.assertEqual(SR.all_series(), {})
                self.assertEqual(SR.fit({"keyword": "cozy coloring book"})["factor"], 1.0)
                self.assertEqual(SR.check("T", "x", {"series_id": "cozy-worlds", "design_count": 5}),
                                 ["series 'cozy-worlds' is not defined in config/brand_rules.yaml"])


class Evidence(unittest.TestCase):
    def test_no_sales_is_a_small_plus(self):
        tmp, r = root_with(0)
        with tmp:
            sup = SR.support(str(r), "cozy-worlds")
            self.assertEqual((sup["published"], sup["units"]), (["cottagecore-kitchen"], 0))
            f = SR.fit({"keyword": "mushroom coloring book for adults"}, str(r))
            self.assertEqual((f["series"], f["sold"], f["factor"]), ("cozy-worlds", False, SR.FIT_BONUS))

    def test_sales_are_a_bigger_plus(self):
        tmp, r = root_with(3)
        with tmp:
            f = SR.fit({"keyword": "cozy cafe coloring book"}, str(r))
            self.assertEqual((f["sold"], f["units"], f["factor"]), (True, 3, SR.SOLD_BONUS))

    def test_kids_keyword_joins_the_kids_series(self):
        tmp, r = root_with(3)
        with tmp:
            f = SR.fit({"keyword": "dinosaur coloring book for kids 4-8"}, str(r))
            self.assertEqual((f["series"], f["sold"]), ("little-colourers", False))  # adult sales don't count

    def test_sales_match_by_asin_only(self):
        tmp, r = root_with(0)
        with tmp:
            con = sqlite3.connect(r / "data" / "archive.db")      # another book whose title contains ours
            con.execute("insert into kdp_sales values ('2026-12-01','y','B0OTHER999','Cottagecore Kitchen Two',"
                        "'US','paperback','60%','sale',9,0,9,9.99,2,'USD',1)")
            con.commit()
            con.close()
            self.assertEqual(SR.support(str(r), "cozy-worlds")["units"], 0)

    def test_follow_up_ok_needs_member_and_threshold(self):
        sup = {"titles": ["cottagecore kitchen"], "units": SR.FOLLOW_UP_MIN_UNITS}
        self.assertTrue(SR.follow_up_ok(sup, "Too close to our own 'Cottagecore Kitchen': we would split"))
        self.assertFalse(SR.follow_up_ok(sup, "Too close to our own 'Toadstool Hollow': we would split"))
        self.assertFalse(SR.follow_up_ok(dict(sup, units=SR.FOLLOW_UP_MIN_UNITS - 1),
                                         "Too close to our own 'Cottagecore Kitchen': x"))
        self.assertFalse(SR.follow_up_ok(sup, "garbage"))
        self.assertFalse(SR.follow_up_ok({}, None))

    def test_broken_sales_db_reads_as_no_sales(self):
        tmp, r = root_with(0)
        with tmp:
            (r / "data" / "archive.db").write_bytes(b"not a database")
            self.assertEqual(SR.support(str(r), "cozy-worlds")["units"], 0)
            (r / "out" / "cottagecore-kitchen" / "live.json").write_text("{broken")
            self.assertEqual(SR.support(str(r), "cozy-worlds")["published"], [])


class Pattern(unittest.TestCase):
    def test_conform_keeps_the_hook(self):
        self.assertEqual(SR.conform("A Year of Cozy Scenes - Coloring Book for Grown Ups", "cozy-worlds", 52),
                         f"A Year of Cozy Scenes - {TAIL}")

    def test_hookless_subtitle_is_kept_not_refused(self):
        s = "A Bold and Easy Cozy Coloring Book for Adults"
        self.assertEqual(SR.conform(s, "cozy-worlds", 52), s)
        self.assertEqual(SR.check("The Hedgewitch's Cottage", s, {"series_id": "cozy-worlds", "design_count": 52}), [])
        self.assertFalse(SR.followed(s, "cozy-worlds", 52))

    def test_check_catches_a_broken_pattern(self):
        c = {"series_id": "cozy-worlds", "design_count": 52}
        self.assertEqual(SR.check("Toadstool Hollow", f"Tiny Houses - {TAIL}", c), [])
        p = SR.check("Toadstool Hollow", "Tiny Houses - Bold Coloring Book with 52 Designs", c)
        self.assertIn("does not follow", p[0])
        self.assertEqual(SR.check("x", "y", {}), [])                # not a series book: nothing to check

    def test_no_series_or_count_leaves_subtitle(self):
        self.assertEqual(SR.conform("Hook - rest", None, 52), "Hook - rest")
        self.assertEqual(SR.conform("Hook - rest", "cozy-worlds", 0), "Hook - rest")


class Backlog(Base):
    """The backlog favours series books; a near-copy of our own book goes ahead only once the series has sold."""
    def ready_pair(self):
        self.seeds([seed("cozy cafe coloring book for adults", "Cottagecore Kitchen Two"),
                    seed("dinosaur coloring book for kids", "Dino Days")])
        self.db([("2026-11-08T04:00:59Z", "cozy cafe coloring book", "PASS", PASS_EV),
                 ("2026-11-08T04:00:59Z", "dinosaur coloring book", "PASS", PASS_EV)])

    def test_series_recorded_and_score_nudged(self):
        self.ready_pair()
        t = self.by_title(B.run(self.root, today=TODAY, now=NOW, write=False))
        c = t["Dino Days"]
        self.assertEqual(c["series"]["series"], "little-colourers")
        self.assertEqual(c["series"]["factor"], SR.FIT_BONUS)

    def test_near_copy_rejected_without_sales(self):
        self.ready_pair()
        t = self.by_title(B.run(self.root, today=TODAY, now=NOW, write=False))
        self.assertEqual(t["Cottagecore Kitchen Two"]["status"], "rejected")

    def run_with(self, sup):
        self.ready_pair()
        with mock.patch.object(SR, "support", lambda root, sid: sup.get(sid, {"units": 0, "why": "none"})):
            return self.by_title(B.run(self.root, today=TODAY, now=NOW, write=False))["Cottagecore Kitchen Two"]

    def test_near_copy_becomes_series_follow_up_with_sales(self):
        c = self.run_with({"cozy-worlds": {"units": 12, "titles": ["cottagecore kitchen"], "why": "12 sold"}})
        self.assertNotEqual(c["status"], "rejected", c["status_reasons"])
        self.assertTrue(c["series"]["sold"])
        self.assertIn("follow_up_of", c["series"])

    def test_one_sale_is_not_enough(self):            # destroyer row 90: units > 0 unlocked it
        c = self.run_with({"cozy-worlds": {"units": 4, "titles": ["cottagecore kitchen"], "why": "4 sold"}})
        self.assertEqual(c["status"], "rejected")
        self.assertTrue(c["series"]["sold"])          # still the bigger ranking plus
        self.assertNotIn("follow_up_of", c["series"])

    def test_sales_in_this_series_never_unlock_a_copy_of_another_book(self):
        c = self.run_with({"cozy-worlds": {"units": 50, "titles": ["toadstool hollow"], "why": "50 sold"}})
        self.assertEqual(c["status"], "rejected")
        self.assertNotIn("follow_up_of", c["series"])

    def test_series_failure_never_breaks_the_backlog(self):
        self.ready_pair()
        with mock.patch.object(SR, "fit", side_effect=RuntimeError("boom")):
            t = self.by_title(B.run(self.root, today=TODAY, now=NOW, write=False))
        self.assertEqual(t["Dino Days"]["series"]["factor"], 1.0)


class Bridge(unittest.TestCase):
    def test_new_book_brief_joins_its_series(self):
        import backlog_bridge as BB
        from test_backlog_bridge import PLAN, candidate
        b = BB.build_brief(candidate(), {"title": "Toadstool Hollow", "subtitle": "x"}, dict(PLAN), "tst")
        self.assertEqual((b["series_id"], b["series"]), ("cozy-worlds", "Kettle & Crayon Cozy Worlds"))
        b = BB.build_brief(candidate(), {"title": "Toadstool Hollow", "subtitle": "x"},
                           dict(PLAN, series_id=None), "tst")                 # the plan may keep a one-off
        self.assertNotIn("series_id", b)


class Handoff(unittest.TestCase):
    def test_series_name_reaches_owner_kdp_form(self):
        from test_build_handoff import CONCEPT, checklist
        md = checklist(dict(CONCEPT, series_id="cozy-worlds", series="Kettle & Crayon Cozy Worlds"))
        self.assertIn("| Series | `Kettle & Crayon Cozy Worlds`", md)
        self.assertIn("| Series | Leave blank |", checklist(CONCEPT))      # a one-off book: unchanged


if __name__ == "__main__":
    unittest.main()
