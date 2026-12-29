"""AK-30 Differentiator: good input and deliberately broken input.

    python -m unittest tests/test_g2_differentiator.py -v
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


class Base(G2Case):
    def setUp(self):
        super().setUp()
        rc, self.concept = self.run_concept()
        assert rc == 0
        self.cat = self.d / "catalogue.jsonl"

    def diff(self, concept=None, gate1=None, register=False, catalogue_text=None):
        if catalogue_text is not None:
            self.cat.write_text(catalogue_text, encoding="utf-8")
        out = self.d / "c2.json"
        args = ["--concept", self.put("cin.json", concept or self.concept),
                "--gate1", self.put("g.json", gate1 or self.gate1),
                "--catalogue", str(self.cat), "--out", str(out)]
        if register:
            args.append("--register")
        rc = C.run_cli(D.META, D.main, args)
        return rc, (json.loads(out.read_text()) if out.exists() else None)


class Good(Base):
    def test_cottagecore_passes_with_open_angles(self):
        rc, c = self.diff()
        self.assertEqual(rc, 0)
        d = c["differentiation"]
        self.assertEqual(d["verdict"], "PASS")
        self.assertGreaterEqual(len(d["angle_open"]), 2)
        self.assertLess(d["nearest_competitor"]["overlap"], 0.5)
        self.assertEqual(d["competitors_compared"], 8)
        self.assertEqual(self.state("g2_differentiator")["last_result"], "OK")
        self.assertFalse(any("intricate" in s for s in d["suggestions"]))

    def test_register_then_rerun_same_concept_is_not_a_clash_with_itself(self):
        self.assertEqual(self.diff(register=True)[0], 0)
        self.assertEqual(len(self.cat.read_text().splitlines()), 1)
        rc, c = self.diff(register=True)
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.cat.read_text().splitlines()), 1)   # replaced, not duplicated


class Broken(Base):
    def test_batch_clone_of_our_own_book_is_blocked(self):
        self.diff(register=True)
        twin = copy.deepcopy(self.concept)
        twin["concept_id"] = "AK-C002-cottage-kitchen-again"
        twin["theme"] = "Cottage Kitchen Seasons"
        rc, c = self.diff(twin)
        self.assertEqual(rc, 4)
        d = c["differentiation"]
        self.assertEqual(d["verdict"], "BLOCK")
        self.assertTrue(any("already drawn" in r for r in d["reasons"]))
        self.assertEqual(self.state("g2_differentiator")["last_result"], "FAILED")

    def test_partial_page_reuse_over_quarter_is_blocked(self):
        self.diff(register=True)
        other = copy.deepcopy(self.concept)
        other["concept_id"] = "AK-C003-other"
        other["theme"] = "Lighthouse Harbour"
        other["world"] = "A fishing harbour with boats, nets and a lighthouse."
        for i in range(14, 52):             # keep 14 of 52 pages (27%) identical
            other["page_plan"][i]["subject"] = f"Harbour boat number {i} with ropes and gulls {i}"
        rc, c = self.diff(other)
        self.assertEqual(c["differentiation"]["verdict"], "BLOCK")
        other2 = copy.deepcopy(other)
        for i in range(10, 14):             # now 10 of 52 (19%): allowed
            other2["page_plan"][i]["subject"] = f"Lobster pots stacked on quay {i} at dawn {i}"
        rc, c = self.diff(other2)
        self.assertEqual(c["differentiation"]["verdict"], "PASS")

    def test_copycat_of_competitor_title_is_blocked(self):
        c = copy.deepcopy(self.concept)
        c["title"] = "Woodland Retreat"
        c["subtitle"] = "Tranquil Forest Hideaways"
        c["theme"], c["world"] = "Woodland Retreat", "tranquil forest hideaways"
        rc, out = self.diff(c)
        self.assertEqual(rc, 4)
        self.assertIn("Woodland Retreat", out["differentiation"]["nearest_competitor"]["title"])

    def test_too_few_open_angles_says_sharpen_and_suggests(self):
        c = copy.deepcopy(self.concept)
        c["angle"] = ["bold_easy"]
        rc, out = self.diff(c)
        self.assertEqual(rc, 3)
        d = out["differentiation"]
        self.assertEqual(d["verdict"], "SHARPEN")
        self.assertTrue(d["suggestions"])

    def test_crowded_angle_does_not_count(self):
        g = copy.deepcopy(self.gate1)
        for s in g["snapshots"]:
            s["title"] += " Bold and Easy"
        c = copy.deepcopy(self.concept)
        c["angle"] = ["bold_easy", "seasonal_structure"]
        rc, out = self.diff(c, g)
        self.assertEqual(out["differentiation"]["verdict"], "SHARPEN")
        self.assertIn("bold_easy", out["differentiation"]["angle_crowded"])

    def test_unbacked_angle_is_refused(self):
        c = copy.deepcopy(self.concept)
        c["angle"] = ["intricate", "kids_crossover"]
        rc, _ = self.diff(c)
        self.assertEqual(rc, 2)
        self.assertIn("does not deliver", self.state("g2_differentiator")["reason"])

    def test_unknown_angle_is_dropped_not_fatal_mix(self):
        """17 Nov 2026: 'adult_valentine' from the Concept AI killed a whole book. Now it is a theme note."""
        c = copy.deepcopy(self.concept)
        good = list(c["angle"])
        c["angle"] = good + ["adult_valentine", "Bold and Easy", 7]
        rc, out = self.diff(c)
        self.assertEqual(rc, 0)
        self.assertEqual(out["angle"], good)                           # only checkable claims go downstream
        self.assertIn("adult_valentine", out["theme_notes"])
        self.assertNotIn("Bold and Easy", out["theme_notes"])         # a synonym of bold_easy is mapped, not noted
        self.assertTrue(any("not angles" in r for r in out["differentiation"]["reasons"]))

    def test_only_unknown_angles_broken_input(self):
        c = copy.deepcopy(self.concept)
        c["angle"] = ["vibes", "adult_valentine"]
        rc, out = self.diff(c)
        self.assertEqual(rc, 3)                                        # SHARPEN, fixable in the brief; never a crash
        self.assertEqual(out["differentiation"]["verdict"], "SHARPEN")
        self.assertEqual(out["angle"], [])
        self.assertEqual(out["theme_notes"], ["adult_valentine", "vibes"])

    def test_empty_missing_and_non_list_angle_broken_input(self):
        for bad in ([], None, "bold_easy", {"a": 1}, 42):
            with self.subTest(angle=bad):
                c = copy.deepcopy(self.concept)
                if bad is None:
                    c.pop("angle", None)
                else:
                    c["angle"] = bad
                rc, out = self.diff(c)
                self.assertIn(rc, (0, 3))                              # judged, never refused for the label
                self.assertIsInstance(out["angle"], list)

    def test_alias_still_needs_backing(self):
        c = copy.deepcopy(self.concept)
        c["angle"] = list(c["angle"]) + ["detailed"]                 # maps to intricate: not delivered -> refused
        rc, _ = self.diff(c)
        self.assertEqual(rc, 2)
        self.assertIn("does not deliver", self.state("g2_differentiator")["reason"])

    def test_no_competitors(self):
        for snaps in ([], None, [{"title": "One"}, {"title": "Two"}]):
            g = dict(self.gate1, snapshots=snaps)
            self.assertEqual(self.diff(gate1=g)[0], 2)

    def test_corrupt_catalogue_line_refuses_not_skips(self):
        rc, _ = self.diff(catalogue_text='{"concept_id": "A"}\n{broken\n')
        self.assertEqual(rc, 2)
        self.assertIn("line 2", self.state("g2_differentiator")["reason"])
        rc, _ = self.diff(catalogue_text='{"theme": "no id"}\n')
        self.assertEqual(rc, 2)

    def test_concept_not_from_writer(self):
        self.assertEqual(self.diff({"concept_id": "x"})[0], 2)


if __name__ == "__main__":
    unittest.main()
