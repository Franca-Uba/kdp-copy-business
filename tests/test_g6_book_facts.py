"""Tests for the book-facts check (AK-72): a post may only say the book is what the book says it is.

    python -m unittest discover -s tests -p "test_g6_book_facts.py"
The herb-garden and canning cases are the real ones that reached the owner's approved week-1 pins.
"""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

import g6_fixtures as F  # noqa: F401  (sets sys.path)
import g6_book_facts as BF
import g6_content_reviewer as R

UTC = dt.timezone.utc
CONCEPT = {
    "title": "Cottagecore Kitchen",
    "subtitle": "A Year of Cozy Scenes - Bold and Easy Coloring Book for Adults and Seniors with 52 Single-Sided Designs",
    "niche_keyword": "cottagecore coloring book for adults",
    "theme": "cottagecore kitchen",
    "description": "Spend a year in one cottage kitchen. These 52 cozy scenes follow a single stone kitchen "
                   "from spring seed trays to a snowy midwinter night. A little tabby cat keeps you company. "
                   "Inside you'll find strawberry jam bubbling in a copper pan and a gingerbread cottage.",
    "world": "One stone cottage kitchen with a door to the vegetable garden.",
    "keywords": ["spring summer fall winter coloring", "tea and baking coloring", "herb garden coloring book",
                 "canning and preserving coloring book", "relaxing coloring book for beginners",
                 "vegetable garden coloring", "cottage kitchen coloring book"],
}
FACTS = BF.facts_from_concept(CONCEPT)


class Claims(unittest.TestCase):
    def bad(self, text):
        r = BF.check(text, FACTS)
        self.assertIs(r["ok"], False, text)
        return r["problems"][0]

    def good(self, text):
        r = BF.check(text, FACTS)
        self.assertIs(r["ok"], True, (text, r))

    def test_the_two_real_cases_are_caught_and_named_as_backend_keywords(self):
        why = self.bad("Made for an apple-pie afternoon. Cottagecore Kitchen is a herb garden coloring book. Save it.")
        self.assertIn("herb garden", why)
        self.assertIn("hidden Amazon search keyword", why)
        why = self.bad("Cottagecore Kitchen is a canning and preserving coloring book.")
        self.assertIn("canning", why)
        self.assertIn("hidden Amazon search keyword", why)

    def test_other_wrong_descriptions(self):
        for t in ("Cottagecore Kitchen is a vegetable garden coloring book",       # in 'world', not the identity
                  "This is a dinosaur coloring book.",
                  "Cottagecore Kitchen: a mandala colouring book for adults",
                  "COTTAGECORE KITCHEN IS A HERB GARDEN COLORING BOOK",
                  "Cottagecore Kitchen is the tea and baking coloring book you wanted"):
            self.bad(t)

    def test_true_descriptions_pass(self):
        for t in ("Cottagecore Kitchen is a cozy cottage kitchen coloring book for adults.",
                  "Cottagecore Kitchen is a cottagecore coloring book for adults.",
                  "Cottagecore Kitchen is a cottage kitchen coloring book.",            # a backend keyword that is TRUE
                  "Cottagecore Kitchen is a relaxing coloring book for beginners.",     # generic words claim nothing
                  "Cottagecore Kitchen: a bold and easy coloring book for adults and seniors",
                  "Cottagecore Kitchen is a cosy kitchen colouring book",
                  "It is a gingerbread cottage coloring book in winter and a jam one in summer."):
            self.good(t)

    def test_text_that_makes_no_claim_about_the_book_passes(self):
        for t in ("", "Who would you color this page with?", "Cottagecore Kitchen is 52 kitchen scenes to color.",
                  "A herb garden page from the book.", "Would you live in this kitchen?", None, 7):
            self.good(t)

    def test_no_facts_is_unknown_never_fine(self):
        for facts in (None, {}, {"identity": 5}):
            r = BF.check("Cottagecore Kitchen is a herb garden coloring book.", facts)
            self.assertIsNone(r["ok"], facts)
            self.assertTrue(r["problems"])
        self.assertIs(BF.check("Would you live in this kitchen?", None)["ok"], True)     # no claim: nothing to check

    def test_broken_concepts_give_no_facts(self):
        for c in (None, [], "x", {}, {"title": ""}, {"title": None, "description": "x" * 50}, {"title": "T"}):
            self.assertIsNone(BF.facts_from_concept(c), c)
        f = BF.facts_from_concept({"title": "Tea Time", "description": "A book of teapots and cups to color.",
                                   "keywords": [None, 3, " Herb Garden Coloring Book "]})
        self.assertEqual(f["keywords"], ["herb garden coloring book"])


class InReviewer(unittest.TestCase):
    def j(self):
        return {"verdict": "approve", "reasons": ["passes every check"], "escalate": [], "_esc_all": []}

    def test_wrong_fact_is_a_hard_reject_the_ai_cannot_override(self):
        j = R.apply_facts(self.j(), {"title": "Cozy Coloring Pages",
                                     "text": "Cottagecore Kitchen is a herb garden coloring book."}, FACTS)
        self.assertEqual(j["verdict"], "reject")
        self.assertTrue(j["reasons"][0].startswith("wrong fact about the book"))
        ai = {"status": "ok", "answer": {"verdict": "approve", "scores": {}, "what_i_saw": "x",
                                         "reasons": ["fine"], "fixes": [], "escalate_why": ""}}
        self.assertEqual(R.combine(j, ai)["verdict"], "reject")

    def test_unreadable_facts_send_a_claim_to_owner(self):
        j = R.apply_facts(self.j(), {"text": "Cottagecore Kitchen is a herb garden coloring book."}, None)
        self.assertEqual(j["verdict"], "approve")
        self.assertTrue(any("book facts not checked" in e for e in j["escalate"]))

    def test_checker_crash_is_unknown_not_a_pass(self):
        orig = BF.check
        BF.check = lambda *a, **k: 1 / 0
        try:
            j = R.apply_facts(self.j(), {"text": "x"}, FACTS)
        finally:
            BF.check = orig
        self.assertIsNone(j["facts"]["ok"])
        self.assertTrue(j["escalate"])

    def test_end_to_end_even_an_approved_week_one_post_is_stopped(self):
        import g6_golive as G
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            base = root / "out" / "b" / "marketing"
            (base / "posts").mkdir(parents=True)
            (root / "out" / "b" / "concept.json").write_text(json.dumps(CONCEPT), encoding="utf-8")
            mk = lambda pid, text: {  # noqa: E731
                "post_id": pid, "platform": "pinterest", "date": "2026-11-13", "angle": "cosy_season",
                "asset_variant_id": f"b:pinterest_pin:{pid}", "title": "Cozy Coloring Pages", "text": text,
                "hashtags": []}
            posts = [mk("b:p:1", "Made for a rainy day. Cottagecore Kitchen is a herb garden coloring book."),
                     mk("b:p:2", "Made for a rainy day. Cottagecore Kitchen is a cozy cottage kitchen coloring book for adults.")]
            books = [{"slug": "b", "title": "Cottagecore Kitchen", "posts": posts, "base": str(base), "scores": {}}]
            now = dt.datetime(2026, 11, 12, 23, 0, tzinfo=UTC)
            out = R.review(str(root), books, [], now, write=True)
            self.assertEqual(out["records"]["b:p:1"]["verdict"], "reject")        # dated before 20 Nov: still checked
            self.assertIs(out["records"]["b:p:1"]["facts"]["ok"], False)
            self.assertIs(out["records"]["b:p:2"]["facts"]["ok"], True)
            reqs = json.loads((root / "data" / "g6" / "review_requests.json").read_text(encoding="utf-8"))
            self.assertIn("b:p:1", [r["post_id"] for r in reqs["requests"]])      # goes to the writer side
            doc = json.loads((base / "posts" / "decisions.json").read_text(encoding="utf-8"))
            card = {p["post_id"]: p for p in doc["posts"]}["b:p:1"]
            self.assertEqual(card["checks"]["verdict"], "blocked")
            # the go-live gate: the owner's approval does not let a wrong fact out
            src = open(G.__file__, encoding="utf-8").read()
            self.assertIn('(rec.get("facts") or {}).get("ok") is False', src)


if __name__ == "__main__":
    unittest.main()
