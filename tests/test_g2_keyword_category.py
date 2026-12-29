"""AK-32 Keyword & Category Picker, plus the whole G2 chain into build_handoff.

    python -m unittest tests/test_g2_keyword_category.py -v
"""
import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from g2_helpers import G2Case  # noqa: E402
import g2_common as C  # noqa: E402
import g2_differentiator as D  # noqa: E402
import g2_keyword_category as K  # noqa: E402
import g2_title_subtitle as T  # noqa: E402
import build_handoff  # noqa: E402


class Base(G2Case):
    def setUp(self):
        super().setUp()
        rc, c = self.run_concept()
        assert rc == 0
        cat = str(self.d / "catalogue.jsonl")
        p = self.d / "chain.json"
        assert C.run_cli(D.META, D.main, ["--concept", self.put("c.json", c), "--gate1",
                                          self.put("g.json", self.gate1), "--catalogue", cat,
                                          "--out", str(p)]) == 0
        assert C.run_cli(T.META, T.main, ["--concept", str(p), "--brief",
                                          self.put("b.json", self.brief), "--catalogue", cat,
                                          "--out", str(p)]) == 0
        self.concept = json.loads(p.read_text())

    def pick(self, concept=None, gate1=None, brief=None, no_brief=False):
        out = self.d / "kw.json"
        if out.exists():
            out.unlink()
        args = ["--concept", self.put("kin.json", concept or self.concept),
                "--gate1", self.put("kg.json", gate1 or self.gate1), "--out", str(out)]
        if not no_brief:
            args += ["--brief", self.put("kb.json", brief or self.brief)]
        rc = C.run_cli(K.META, K.main, args)
        return rc, (json.loads(out.read_text()) if out.exists() else None)


class Good(Base):
    def test_seven_keywords_all_rules(self):
        rc, c = self.pick()
        self.assertEqual(rc, 0)
        kws = c["keywords"]
        self.assertEqual(len(kws), 7)
        covered = K.kw_tokens(c["title"] + " " + c["subtitle"])
        for k in kws:
            self.assertLessEqual(len(k), 50)
            self.assertNotIn('"', k)
            self.assertEqual(C.banned_wording(k), [])
        for a in c["keyword_report"]["picked"]:
            self.assertTrue(set(a["adds"]) - covered)
        token_sets = [K.kw_tokens(k) for k in kws]
        for i, a in enumerate(token_sets):
            for b in token_sets[i + 1:]:
                self.assertFalse(a <= b or b <= a, "variant keywords")

    def test_truth_guard_rejects_cat_seed(self):
        rc, c = self.pick()
        rej = {r["phrase"]: r["why"] for r in c["keyword_report"]["rejected"]}
        self.assertIn("cat coloring book for adults", rej)
        self.assertIn("not true", rej["cat coloring book for adults"])
        self.assertNotIn("cat coloring book for adults", c["keywords"])

    def test_three_relevant_categories_and_need(self):
        rc, c = self.pick()
        self.assertEqual(len(c["categories"]), 2)
        self.assertTrue(c["category_3"].startswith("Books > "))
        self.assertTrue(all(x.startswith(K.BASE) for x in c["categories"]))
        self.assertNotIn("Comics & Manga", " ".join(c["categories"] + [c["category_3"]]))
        self.assertEqual(self.needs("g2_keyword_category"), [])     # AK-108: folded into the handoff steps

    def test_end_to_end_into_build_handoff(self):
        rc, c = self.pick()
        out = self.d / "handoff"
        files = build_handoff.build(c, str(out), {"compliance": "not run (test)"})
        md = (out / "00-CHECKLIST.md").read_text()
        for k in c["keywords"]:
            self.assertIn(k, md)
        self.assertIn(c["subtitle"], md)
        self.assertIn("$3.15", md)                  # 106 pages: flat band royalty
        self.assertNotIn("TBD", md)
        self.assertIn("category_3", (out / "metadata.yaml").read_text())
        # AK-48: all three KDP category slots reach the checklist
        for cat in c["categories"] + [c["category_3"]]:
            self.assertIn(f"- `{cat}`", md)
        self.assertIn("choose exactly these three", md)
        self.assertEqual((out / "description.txt").read_text(), c["description"])
        self.assertTrue(files)


class Broken(Base):
    def test_too_few_true_keywords(self):
        b = self.b()
        b["keyword_seeds"] = []
        b["keyword_terms"] = {}
        rc, _ = self.pick(brief=b)
        self.assertEqual(rc, 2)
        self.assertIn("only", self.state("g2_keyword_category")["reason"])

    def test_bad_seeds_filtered_not_used(self):
        b = self.b()
        b["keyword_seeds"] = ["\"quoted kitchen\" coloring", "stress relief kitchen coloring",
                              "kindle kitchen coloring book", "best kitchen coloring book",
                              "a" * 51, "colouring cottage kitchen", "Disney kitchen coloring"
                              ] + b["keyword_seeds"]
        rc, c = self.pick(brief=b)
        self.assertEqual(rc, 0)
        for k in c["keywords"]:
            for bad in ("stress", "kindle", "best", "disney", "colouring", '"'):
                self.assertNotIn(bad, k)
            self.assertLessEqual(len(k), 50)

    def test_plural_variants_get_one_box(self):
        b = self.b()
        b["keyword_seeds"] = ["herb gardens coloring book", "herb garden coloring books"] + \
            b["keyword_seeds"]
        rc, c = self.pick(brief=b)
        herb = [k for k in c["keywords"] if "herb" in k]
        self.assertEqual(len(herb), 1)

    def test_terms_with_too_few_or_bad_pages(self):
        b = self.b()
        b["keyword_terms"] = {"baking": [7, 12]}           # 2 pages: not enough
        b["keyword_seeds"] = ["baking coloring pages for adults"]
        rc, _ = self.pick(brief=b)
        self.assertEqual(rc, 2)                             # can't fill 7 honestly
        b["keyword_terms"] = {"baking": [7, 12, 99]}
        rc, _ = self.pick(brief=b)
        self.assertEqual(rc, 2)
        self.assertIn("outside", self.state("g2_keyword_category")["reason"])
        b["keyword_terms"] = {"baking": "7,12,27"}
        self.assertEqual(self.pick(brief=b)[0], 2)

    def test_requires_title_and_differentiation(self):
        c = copy.deepcopy(self.concept)
        del c["subtitle"]
        self.assertEqual(self.pick(concept=c)[0], 2)
        c = copy.deepcopy(self.concept)
        c["differentiation"]["verdict"] = "BLOCK"
        self.assertEqual(self.pick(concept=c)[0], 2)

    def test_gate1_without_snapshots(self):
        g = dict(self.gate1)
        del g["snapshots"]
        self.assertEqual(self.pick(gate1=g)[0], 2)

    def test_too_few_true_topic_words_refuses_rather_than_pad(self):
        c = copy.deepcopy(self.concept)
        c["theme"], c["world"], c["title"] = "Robots", "A robot factory.", "Robot Factory"
        for p in c["page_plan"]:
            p["subject"] = f"Robot arm {p['n']} welding a steel panel {p['n']}"
        b = self.b()
        b["keyword_seeds"] = ["robot arm coloring", "steel panel welding coloring",
                              "relaxing coloring book for beginners"]
        b["keyword_terms"] = {}
        rc, _ = self.pick(concept=c, brief=b)
        self.assertEqual(rc, 2)

    def test_no_relevant_subcategory_refuses(self):
        c = copy.deepcopy(self.concept)
        c["theme"], c["world"], c["title"] = "Robots", "A robot factory.", "Robot Factory"
        for p in c["page_plan"]:
            p["subject"] = f"Robot arm {p['n']} welding a steel panel {p['n']}"
        rc, _ = self.pick(concept=c)
        self.assertEqual(rc, 2)
        self.assertIn("no relevant subcategory", self.state("g2_keyword_category")["reason"])

    def test_one_relevant_leaf_gives_two_plus_explicit_leave_empty(self):
        c = copy.deepcopy(self.concept)
        c["world"] = "One stone cottage kitchen with a range and a pine table."
        for p in c["page_plan"]:
            p["subject"] = p["subject"].replace("garden", "yard")
            for w in ("Lavender", "Daffodils", "foxgloves", "primrose"):
                p["subject"] = p["subject"].replace(w, "Jars")
        cats, _ = K.pick_categories(c, self.gate1)
        self.assertEqual(len(cats), 2)
        self.assertTrue(cats[0]["path"].endswith("Cities & Architecture"))


if __name__ == "__main__":
    unittest.main()


class Hedgewitch(unittest.TestCase):
    """AK-181: 'The Hedgewitch's Cottage' failed Concept for 10 nights: the possessive in "witch's" hid the
    word "witch", "witchy" was never linked to it, and the autocomplete pool was too thin for 7 boxes."""

    def concept(self, pages=None, world="One cottage, home to a gentle witch's cat, owl and toad."):
        pages = pages or (["The witch's cat asleep by the kettle"] * 3 + ["An owl and a toad by the herb shelf"] * 3
                          + ["The tall stone chimney at night"] * 3)
        return {"theme": "Cozy Hedgewitch Cottage", "world": world, "title": "The Hedgewitch's Cottage",
                "subtitle": "A Bold and Easy Coloring Book", "sections": ["Inside"], "audience": ["adults"],
                "style": {"line": "thick"}, "page_plan": [{"n": i + 1, "subject": s} for i, s in enumerate(pages)]}

    def test_possessive_is_the_word(self):
        self.assertIn("witch", K.kw_tokens("the witch's broom"))
        self.assertNotIn("witch's", K.kw_tokens("the witch's broom"))

    def test_witchy_is_true_of_a_witch_book(self):
        t = K.Truth(self.concept(), {})
        self.assertEqual(t.why_not("witchy coloring book for adults"), [])

    def test_untrue_words_still_refused(self):
        t = K.Truth(self.concept(), {})
        self.assertEqual(t.why_not("gothic witchcraft tarot"), ["gothic", "tarot", "witchcraft"])
        self.assertEqual(t.why_not("spooky witch"), ["spooky"])        # spook is not a book word
        self.assertEqual(t.why_not("lovely witch"), ["lovely"])        # -ly is not the -y adjective
        self.assertEqual(t.why_not("chimney coloring book"), [])       # a real noun ending in y, 3 pages

    def test_named_features_drawn_on_3_pages_become_candidates(self):
        got = {p for p, src in K.candidates(self.concept(), {}, {}) if src == "feature"}
        self.assertIn("cat coloring book", got)
        self.assertIn("owl coloring book", got)
        self.assertNotIn("chimney coloring book", got)                 # drawn, but the concept never names it

    def test_feature_candidates_survive_broken_concept_fields(self):
        c = self.concept()
        c["world"], c["thread"] = None, 5
        c["page_plan"].append({"n": 99})                                # no subject
        self.assertEqual([p for p, src in K.candidates(c, {}, {}) if src == "feature"], [])
