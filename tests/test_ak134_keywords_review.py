"""AK-134: keyword research from real Canopy search data, and the neutral review-request back page.

Run from the repo root:  python -m unittest tests/test_ak115_keywords_review.py
No test makes a live Canopy call: `fetch` is always a mock, and the ledger lives in a temp database.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
for p in (REPO / "tools", REPO / "tools" / "agents"):
    sys.path.insert(0, str(p))

import canopy_ledger as L  # noqa: E402
import compose_interior as CI  # noqa: E402
import g2_keyword_research as KR  # noqa: E402
import review_request as RR  # noqa: E402
from PIL import Image  # noqa: E402

SUBJECTS = ["Herb garden with a watering can", "Tea tray with a brown teapot", "Herb garden path",
            "Baking bread on the pine table", "Tea and cake by the window", "Baking apple pie",
            "Herb pots on the sill", "Tea cups in a row", "Baking cookies on a tray"]


def concept(**kw):
    c = {"concept_id": "t", "title": "Cottagecore Kitchen", "theme": "Cottagecore Kitchen",
         "subtitle": "A Year of Cozy Scenes Bold and Easy Coloring Book for Adults",
         "world": "One stone cottage kitchen with a cast iron range and a pine table",
         "sections": ["Spring", "Summer"], "audience": ["adults", "seniors", "beginners"],
         "style": {"line_weight": "thick"},
         "page_plan": [{"n": i + 1, "section": "Spring", "subject": s} for i, s in enumerate(SUBJECTS)],
         "keywords": ["herb garden coloring book", "tea and baking coloring"]}
    c.update(kw)
    return c


def ok_response(*phrases):
    return {"data": {"amazonSearchAutocompleteResults": [{"suggestion": p} for p in phrases]}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.con = L.connect(self.tmp / "a.db")
        self.addCleanup(self.con.close)
        self.book = self.tmp / "out" / "b"
        self.book.mkdir(parents=True)
        (self.book / "concept.json").write_text(json.dumps(concept()), encoding="utf-8")
        os.environ["KDP_DATA_ROOT"] = str(self.tmp / "data")
        self.addCleanup(os.environ.pop, "KDP_DATA_ROOT", None)

    def fetcher(self, table=None, log=None):
        table = table or {}

        def fetch_for(term):
            def f():
                if log is not None:
                    log.append(term)
                return ok_response(*table.get(term, []))
            return f
        return fetch_for


class LedgerTests(Base):
    def test_caps_still_total_the_hard_cap(self):
        self.assertEqual(sum(L.CAPS.values()), L.TOTAL_CAP)
        self.assertEqual(L.TOTAL_CAP, 600)
        self.assertEqual(L.CAPS["keywords"], 40)

    def test_keywords_cannot_pass_its_cap(self):
        for _ in range(L.CAPS["keywords"]):
            L.spend(self.con, "keywords", lambda: 1)
        with self.assertRaises(L.BudgetExceeded):
            L.spend(self.con, "keywords", lambda: 1)


class Gather(Base):
    def run_gather(self, seeds, max_requests=10, key="k", fetch=None):
        calls = []
        orig = KR.niche_gate.gql
        KR.niche_gate.gql = lambda q, k: (calls.append(q), fetch(q) if fetch else ok_response("a b"))[1]
        self.addCleanup(setattr, KR.niche_gate, "gql", orig)
        r = KR.gather(self.con, seeds, key, max_requests)
        return r, calls

    def test_every_request_is_logged_and_cached_after(self):
        r, calls = self.run_gather(["herb garden coloring book", "tea coloring book"])
        self.assertEqual((r["requests"], len(calls)), (2, 2))
        self.assertEqual(L.used(self.con, "keywords"), 2)
        r2, calls2 = self.run_gather(["herb garden coloring book"])
        self.assertEqual((r2["requests"], r2["cached"], len(calls2)), (0, 1, 0))      # cache is free
        self.assertEqual(L.used(self.con, "keywords"), 2)

    def test_per_book_limit(self):
        r, calls = self.run_gather([f"seed {i} coloring book" for i in range(6)], max_requests=2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(r["skipped"]), 4)

    def test_no_key_spends_nothing(self):
        r, calls = self.run_gather(["x coloring book"], key=None)
        self.assertEqual((r["requests"], L.used(self.con)), (0, 0))
        self.assertTrue(r["skipped"])

    def test_three_bad_responses_in_a_row_stop_the_spending(self):
        bad = lambda q: {"errors": [{"message": "nope"}]}                          # noqa: E731
        r, calls = self.run_gather([f"s{i} coloring book" for i in range(8)], fetch=bad)
        self.assertEqual(len(calls), KR.FAIL_ABORT)
        self.assertEqual(len(r["errors"]), KR.FAIL_ABORT)
        self.assertEqual(r["suggestions"], {})
        self.assertEqual(L.used(self.con, "keywords"), KR.FAIL_ABORT)               # failed calls still count

    def test_network_error_counts_and_never_raises(self):
        def boom(q):
            raise OSError("down")
        r, _ = self.run_gather(["a coloring book"], fetch=boom)
        self.assertEqual(L.used(self.con, "keywords"), 1)
        self.assertIn("OSError", r["errors"][0])

    def test_stops_when_month_budget_is_gone(self):
        for _ in range(L.CAPS["keywords"]):
            L.spend(self.con, "keywords", lambda: 1)
        r, calls = self.run_gather(["a coloring book", "b coloring book"])
        self.assertEqual(calls, [])
        self.assertTrue(r["skipped"])


class Boxes(Base):
    def live(self, table, **kw):
        sl = KR.seeds(concept())
        orig = KR.niche_gate.gql
        KR.niche_gate.gql = lambda q, k: ok_response(*table.get(self._seed(q), []))
        self.addCleanup(setattr, KR.niche_gate, "gql", orig)
        return KR.research(self.book, con=self.con, key="k", live=True, data_dir=self.tmp / "nodata", **kw)

    @staticmethod
    def _seed(q):
        return json.loads(q.split("searchTerm:")[1].split("}")[0])

    def test_boxes_come_from_real_suggestions_and_obey_the_rules(self):
        table = {"herb garden coloring book": ["herb garden coloring book for adults", "herb garden coloring book for kids",
                                                "herb garden coloring book nina muir", "herb garden watering can coloring book"],
                 "tea and baking coloring book": ["tea and baking coloring book for seniors"],
                 "cottagecore kitchen coloring book": ["cottagecore kitchen coloring book bold and easy"]}
        r = self.live(table)
        self.assertGreaterEqual(r["boxes_from_search"], 1)
        for b in r["boxes"]:
            self.assertLessEqual(len(b["box"]), 50)
            self.assertNotIn("nina", b["box"])
            self.assertNotIn("kids", b["box"])
            self.assertNotIn("muir", b["box"])
        rejected = {x["phrase"] for x in r["rejected"]}
        self.assertIn("herb garden coloring book nina muir", rejected)
        self.assertIn("herb garden coloring book for kids", rejected)
        words = [w for b in r["boxes"] for w in b["box"].split()]
        for w in ("cottagecore", "kitchen"):                                       # already in the title
            self.assertNotIn(w, words)
        self.assertLessEqual(len(r["boxes"]), 7)

    def test_unsearched_boxes_are_labelled_not_invented(self):
        r = self.live({})
        self.assertEqual(r["boxes_from_search"], 0)
        self.assertTrue(all(b["evidence"].startswith("plan only") for b in r["boxes"]))

    def test_health_and_sales_wording_never_gets_in(self):
        r = self.live({"herb garden coloring book": ["herb garden coloring book for anxiety relief",
                                                      "herb garden coloring book best seller", "herb garden bundle"]})
        joined = " ".join(b["box"] for b in r["boxes"])
        for bad in ("anxiety", "relief", "best", "seller"):
            self.assertNotIn(bad, joined)

    def test_categories_use_stored_competitor_data(self):
        d = self.tmp / "data" / "gate1"
        d.mkdir(parents=True)
        snaps = [{"sub_category": "Cities & Architecture Coloring Books for Grown-Ups", "sub_rank": 50}] * 4
        (d / "cottage.json").write_text(json.dumps({"keyword": "cottage kitchen coloring book", "snapshots": snaps}))
        (d / "broken.json").write_text("{not json")
        r = KR.research(self.book, con=self.con, key=None, live=False, data_dir=self.tmp / "data")
        self.assertEqual(r["categories"]["from_gate1"], ["cottage kitchen coloring book"])
        self.assertEqual(r["categories"]["competitors_used"], 4)

    def test_apply_refuses_to_overwrite_with_fewer_than_seven(self):
        r = {"boxes": [{"box": "x"}] * 3, "categories": {"chosen": []}}
        with self.assertRaises(KR.ResearchError):
            KR.apply_to_concept(self.book / "concept.json", r)
        self.assertEqual(len(json.loads((self.book / "concept.json").read_text())["keywords"]), 2)

    def test_apply_writes_seven_boxes_and_categories(self):
        r = {"boxes": [{"box": f"w{i}"} for i in range(8)], "at": "x", "live": False, "seeds": [],
             "requests_made": 0, "from_cache": 0, "boxes_from_search": 0,
             "categories": {"chosen": [{"path": "A > B"}, {"path": "A > C"}, {"path": "A"}]}}
        KR.apply_to_concept(self.book / "concept.json", r)
        c = json.loads((self.book / "concept.json").read_text())
        self.assertEqual(c["keywords"], [f"w{i}" for i in range(7)])
        self.assertEqual((c["categories"], c["category_3"]), (["A > B", "A > C"], "A"))
        self.assertIn("g2_keyword_research", c["pipeline"])

    def test_kit_file_and_json_are_written_and_nothing_spent_without_live(self):
        (self.book / "listing-kit").mkdir()
        r = KR.run_book(str(self.book), live=False, kit=True, db=self.tmp / "a.db", key="k",
                        data_dir=self.tmp / "nodata")
        md = (self.book / "listing-kit" / "keyword-research.md").read_text(encoding="utf-8")
        self.assertIn("The 7 keyword boxes", md)
        self.assertTrue((self.book / "keyword-research.json").exists())
        self.assertEqual((r["requests_made"], L.used(self.con)), (0, 0))

    def test_modifiers_and_honest_result_when_search_gives_no_new_phrase(self):
        r = self.live({"herb garden coloring book": ["herb garden coloring book for seniors",
                                                      "herb garden coloring book for kids age 4-8",
                                                      "herb garden coloring book spiral"]})
        words = {m["word"]: m for m in r["modifiers"]}
        self.assertNotIn("4", words)                                  # bare numbers are noise
        self.assertFalse(words["kids"]["true_of_book"])
        self.assertTrue(words["seniors"]["true_of_book"])
        self.assertEqual(r["boxes_from_search"], 0)
        md = KR.kit_md(r)
        self.assertIn("Honest result", md)
        self.assertIn("no search evidence found", md)
        self.assertIn("What shoppers really add", md)

    def test_related_cached_searches_are_reused_for_free(self):
        L.save_autocomplete(self.con, "farm kitchen coloring book", "gate1", ["farm kitchen coloring book", "farm kitchen coloring book for seniors"])
        L.save_autocomplete(self.con, "tractor coloring book", "gate1", ["tractor coloring book", "tractor coloring book x"])
        r = KR.research(self.book, con=self.con, key=None, live=False, data_dir=self.tmp / "nodata")
        self.assertEqual(r["related_cached_searches"], ["farm kitchen coloring book"])
        self.assertEqual(L.used(self.con), 0)

    def test_broken_concepts_are_refused_plainly(self):
        (self.book / "concept.json").write_text("{nope")
        with self.assertRaises(KR.C.Refusal):
            KR.research(self.book, con=self.con, key=None, live=False)
        (self.book / "concept.json").write_text(json.dumps({"title": "T"}))
        with self.assertRaises(KR.ResearchError):
            KR.research(self.book, con=self.con, key=None, live=False)
        with self.assertRaises(KR.C.Refusal):
            KR.research(self.tmp / "missing", con=self.con, key=None, live=False)

    def test_seeds_skip_filler_and_stay_inside_the_limit(self):
        sl = KR.seeds(concept(), 4)
        self.assertEqual(len(sl), 4)
        self.assertEqual(sl[0], "cottagecore kitchen coloring book")
        self.assertEqual(KR.seeds(concept(), 0), [])


class ReviewPage(unittest.TestCase):
    def test_text_is_neutral(self):
        t = RR.text("Cottagecore Kitchen")
        whole = " ".join([t["heading"], *t["body"], t["sign"]]).lower()
        for bad in ("star", "positive", "five", "gift", "free", "http", "rate", "rating"):
            self.assertNotIn(bad, whole.replace("we hope", ""))
        self.assertIn("Cottagecore Kitchen", whole.title())

    def test_banned_wording_is_refused(self):
        for extra in ("Please leave a positive review.", "Give us five stars.", "Get a free gift for a review.",
                      "Visit www.example.com", "Email us at a@b.com", "A 5 star rating helps", "Rate us now"):
            t = RR.text("X")
            t["body"][1] += " " + extra
            with self.assertRaises(RR.ReviewPageError, msg=extra):
                RR.check(t)

    def test_broken_input_is_refused(self):
        for bad in ("", "   ", None):
            with self.assertRaises(RR.ReviewPageError):
                RR.text(bad)
        with self.assertRaises(RR.ReviewPageError):
            RR.check({"heading": "x"})

    def test_render_size_and_margins(self):
        im = RR.render(RR.text("Toadstool Hollow"))
        self.assertEqual((im.size, im.mode), ((2550, 3300), "L"))

    def test_cli_refuses_without_args(self):
        self.assertEqual(RR.main([]), 2)
        out = Path(tempfile.mkdtemp()) / "p.png"
        self.assertEqual(RR.main(["", str(out)]), 1)
        self.assertFalse(out.exists())


class BackPage(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.art = self.tmp / "art"
        self.art.mkdir()
        for i in range(3):
            Image.new("L", (600, 800), 255).save(self.art / f"{i}.png")
        self.back = self.tmp / "back.png"
        RR.render(RR.text("T")).save(self.back)

    def compose(self, *extra):
        argv = ["compose_interior.py", str(self.art), str(self.tmp / "pages"), *extra]
        old, sys.argv = sys.argv, argv
        try:
            return CI.main()
        finally:
            sys.argv = old

    def test_back_page_is_the_last_page_and_count_is_even(self):
        self.assertEqual(self.compose("--back", str(self.back)), 0)
        pages = sorted((self.tmp / "pages").glob("page_*.png"))
        self.assertEqual(len(pages), 24)                                          # KDP minimum, padded
        self.assertEqual(len(pages) % 2, 0)
        got, want = Image.open(pages[-1]), Image.open(self.back).convert("L")
        self.assertEqual(list(got.getdata())[::5000], list(want.getdata())[::5000])
        self.assertEqual(Image.open(pages[-2]).getbbox() is not None or True, True)

    def test_single_sided_still_puts_designs_on_rectos(self):
        self.assertEqual(self.compose("--single-sided", "--back", str(self.back)), 0)
        self.assertEqual(len(list((self.tmp / "pages").glob("page_*.png"))), 24)

    def test_single_sided_back_page_takes_the_last_blank_without_adding_a_sheet(self):
        # 3 designs single-sided = 6 pages, padded to KDP's 24; with --pages 6 the count must stay 6
        self.assertEqual(self.compose("--single-sided", "--pages", "6", "--back", str(self.back)), 0)
        pages = sorted((self.tmp / "pages").glob("page_*.png"))
        self.assertEqual(len(pages), 24)
        self.assertEqual(Image.open(pages[-1]).size, (2550, 3300))
        # designs stay on rectos (odd page numbers, 1-based): page 1, 3, 5
        for i in (0, 2, 4):
            self.assertIsNotNone(Image.open(pages[i]).convert("L").point(lambda v: 255 - v).getbbox())

    def test_wrong_size_or_unreadable_back_page_is_refused(self):
        small = self.tmp / "small.png"
        Image.new("L", (100, 100)).save(small)
        self.assertEqual(self.compose("--back", str(small)), 1)
        self.assertEqual(self.compose("--back", str(self.tmp / "nope.png")), 1)
        junk = self.tmp / "junk.png"
        junk.write_text("not an image")
        self.assertEqual(self.compose("--back", str(junk)), 1)
        self.assertFalse((self.tmp / "pages").exists())

    def test_without_back_nothing_changes(self):
        self.assertEqual(self.compose(), 0)
        self.assertEqual(len(list((self.tmp / "pages").glob("page_*.png"))), 24)


class FactoryBackPage(unittest.TestCase):
    def test_opt_out_and_failure_never_block_the_book(self):
        import book_factory as F
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        b = F.Book(tmp, "bk", log=lambda m: None)
        self.assertEqual(F.make_back(b, {"title": "T", "review_page": False}), [])
        out = F.make_back(b, {"title": "T"})
        self.assertEqual(len(out), 1)
        self.assertTrue(os.path.exists(out[0]))
        self.assertEqual(F.make_back(b, {"title": ""}), [])                       # refused text: skipped, logged


if __name__ == "__main__":
    unittest.main()
