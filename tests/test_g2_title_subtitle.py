"""AK-31 Title & Subtitle: good input and deliberately broken input.

    python -m unittest tests/test_g2_title_subtitle.py -v
"""
import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from g2_helpers import G2Case, ROOT  # noqa: E402
import g2_common as C  # noqa: E402
import g2_differentiator as D  # noqa: E402
import g2_title_subtitle as T  # noqa: E402


class Base(G2Case):
    def setUp(self):
        super().setUp()
        rc, c = self.run_concept()
        assert rc == 0
        self.cat = self.d / "catalogue.jsonl"
        out = self.d / "diffed.json"
        rc = C.run_cli(D.META, D.main, ["--concept", self.put("c.json", c),
                                        "--gate1", self.put("g.json", self.gate1),
                                        "--catalogue", str(self.cat), "--out", str(out)])
        assert rc == 0
        self.concept = json.loads(out.read_text())

    def title(self, brief=None, concept=None, register=False):
        out = self.d / "titled.json"
        if out.exists():
            out.unlink()
        args = ["--concept", self.put("cin.json", concept or self.concept),
                "--brief", self.put("bin.json", brief or self.brief),
                "--catalogue", str(self.cat), "--out", str(out)]
        if register:
            args.append("--register")
        rc = C.run_cli(T.META, T.main, args)
        return rc, (json.loads(out.read_text()) if out.exists() else None)

    def bad(self, says, **brief_changes):
        b = self.b()
        b.update(brief_changes)
        rc, out = self.title(b)
        self.assertEqual(rc, 2, says)
        self.assertIsNone(out)
        reason = self.state("g2_title_subtitle")["reason"]
        self.assertIn(says, reason)


class Good(Base):
    def test_cottagecore_title_and_description(self):
        rc, c = self.title(register=True)
        self.assertEqual(rc, 0)
        self.assertEqual(c["title"], "Cottagecore Kitchen")
        self.assertLess(len(c["title"]) + len(c["subtitle"]), 200)
        self.assertTrue(c["text_ai_note"] and c["author"])
        self.assertEqual(c["title_checks"]["description_source"], "brief")
        rows = D.load_catalogue(self.cat)
        self.assertEqual(rows[0]["title"], "Cottagecore Kitchen")

    def test_fallback_description_passes_its_own_checks(self):
        b = self.b()
        del b["description"]
        rc, c = self.title(b)
        self.assertEqual(rc, 0)
        self.assertEqual(c["title_checks"]["description_source"], "assembled from concept facts")
        self.assertIn("52", c["description"])
        self.assertIn("single-sided", c["description"])


class Broken(Base):
    def test_original_worked_example_subtitle_is_caught(self):
        # examples/concept_cottagecore.json (AK-11) had UK "Cosy" and "50" scenes.
        old = json.loads((ROOT / "examples" / "concept_cottagecore.json").read_text())
        self.bad("UK spelling", subtitle=old["subtitle"])
        self.bad("but the book has 52", subtitle=old["subtitle"].replace("Cosy", "Cozy"))

    def test_length_limit_199_vs_200(self):
        t = "Cottagecore Kitchen"
        ok = "A Year of Cozy Scenes - Bold and Easy Coloring Book for Adults and Seniors"
        sub = ok + " " + "x" * (199 - len(t) - len(ok) - 1)
        self.assertEqual(len(t) + len(sub), 199)
        b = self.b()
        b["subtitle"] = sub
        self.assertEqual(self.title(b)[0], 0)
        self.bad("fewer than 200", subtitle=sub + "x")

    def test_keyword_stuffing(self):
        self.bad("generic word(s) repeated",
                 subtitle="Coloring Book for Adults, Coloring Book for Seniors, Cozy Coloring Pages")
        self.bad("3+ times", subtitle="Cozy Kitchen Cozy Cottage Cozy Scenes Coloring Book")

    def test_health_sales_brand_wording(self):
        for sub, word in (("Stress Relief Coloring Book for Adults", "Stress"),
                          ("Bestselling Coloring Book for Adults", "Bestselling"),
                          ("A Relaxing Anxiety Coloring Book", "anxiety"),
                          ("Free Bonus Coloring Book for Adults", "Free"),
                          ("Disney Style Coloring Book for Adults", "Disney"),
                          ("Coloring Book for Adults #1", "#1")):
            self.bad("banned wording", subtitle=sub)

    def test_empty_placeholder_punctuation_html(self):
        self.bad("title is empty", title="  ")
        self.bad("placeholder", title="N/A")
        self.bad("punctuation only", subtitle="!!! ---")
        self.bad("HTML", subtitle="<b>Bold</b> Coloring Book for Adults")

    def test_claims_the_book_does_not_deliver(self):
        self.bad("kids", subtitle="Coloring Book for Kids and Adults with 52 Designs")
        c = copy.deepcopy(self.concept)
        c["audience"] = ["adults"]
        rc, _ = self.title(concept=c)
        self.assertEqual(rc, 2)
        self.assertIn("seniors", self.state("g2_title_subtitle")["reason"])

    def test_description_rule_breaks(self):
        base = self.brief["description"]
        for extra, says in (("\nVisit www.example.com for more.", "URL"),
                            ("\nEmail me at a@b.co", "email"),
                            ("\nRated 5 stars by readers!", "reviews"),
                            ("\nPlease leave a review.", "review"),
                            ("\nOnly $9.99 this week.", "price"),
                            ("\nNew for 2026.", "time-sensitive"),
                            ("\nKeywords: cozy, kitchen", "keyword"),
                            ("\n<br>", "HTML"),
                            ("\nA calming, stress-free escape.", "banned"),
                            ("\nThe colour of autumn.", "UK spelling"),
                            ("\nAlso includes 50 bonus pages.", "mentions")):
            self.bad(says, description=base + extra)
        self.bad("never states the design count",
                 description=base.replace("52", "fifty-two"))
        self.bad("single-sided", description=base.replace("single-sided", "on one side"))
        self.bad("under 300", description="52 single-sided cozy kitchen scenes.")
        self.bad("allows 4000", description=base + "\n" + "Cozy pages. " * 400)

    def test_all_problems_listed_not_just_first(self):
        b = self.b()
        b["subtitle"] = "Stress Relief Colouring Book for Adults with 50 Designs"
        rc, _ = self.title(b)
        r = self.state("g2_title_subtitle")["reason"]
        self.assertIn("problem(s)", r)
        self.assertGreaterEqual(int(r.split("REFUSED: ")[1].split(" ")[0]), 3)

    def test_refuses_without_differentiation_pass(self):
        for v in (None, "SHARPEN", "BLOCK"):
            c = copy.deepcopy(self.concept)
            if v is None:
                del c["differentiation"]
            else:
                c["differentiation"]["verdict"] = v
            rc, _ = self.title(concept=c)
            self.assertEqual(rc, 2)

    def test_title_clash_with_competitor_and_own_catalogue(self):
        self.bad("too close to competitor", title="Woodland Retreat",
                 subtitle="Tranquil Forest Hideaways Coloring Book for Adults")
        self.assertEqual(self.title(register=True)[0], 0)
        c = copy.deepcopy(self.concept)
        c["concept_id"] = "AK-C009-other"
        rc, _ = self.title(concept=c)
        self.assertEqual(rc, 2)
        self.assertIn("our own", self.state("g2_title_subtitle")["reason"])


if __name__ == "__main__":
    unittest.main()
