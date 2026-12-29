"""AK-29 Concept Writer: good input and deliberately broken input.

    python -m unittest tests/test_g2_concept_writer.py -v
"""
import itertools
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from g2_helpers import G2Case
import g2_common as C


class Good(G2Case):
    def test_cottagecore_brief_becomes_concept(self):
        rc, c = self.run_concept()
        self.assertEqual(rc, 0)
        self.assertEqual(c["design_count"], 52)
        self.assertEqual(c["page_count"], 106)          # 52*2 + 2 front, flat band
        self.assertEqual(len(c["page_plan"]), 52)
        for k in ("concept_id", "niche_evidence", "why_slot", "list_price", "trim",
                  "author", "reading_age", "expanded_distribution", "expanded_why"):
            self.assertTrue(c.get(k), k)
        s = self.state("g2_concept_writer")
        self.assertEqual((s["status"], s["last_result"], s["honesty"]), ("LIVE", "OK", "delayed"))
        self.assertEqual(self.needs("g2_concept_writer"), [])

    def test_invented_angle_becomes_theme_note_broken_input(self):
        import copy
        for raw, want in ((["bold_easy", "adult_valentine", "Single-Sided"], ["bold_easy", "single_sided"]),
                          ("narrative_thread", ["narrative_thread"]), ({"x": 1}, []), (None, [])):
            with self.subTest(angle=raw):
                b = copy.deepcopy(self.brief)
                b["angle"] = raw
                rc, c = self.run_concept(b)
                self.assertEqual(rc, 0)
                self.assertEqual(c["angle"], want)
        self.assertIn("adult_valentine", self.run_concept(dict(self.brief, angle=["adult_valentine"]))[1]["theme_notes"])

    def test_example_plan_has_real_margin_below_near_dup(self):
        toks = [C.content_tokens(p) for s in self.brief["sections"] for p in s["pages"]]
        worst = max(C.jaccard(a, b) for a, b in itertools.combinations(toks, 2))
        self.assertLess(worst, 0.5)

    def test_55_designs_without_front_matter_fits_110(self):
        b = self.b()
        b["front_matter_pages"] = 0
        extra = ["Copper kettle whistling beside a stack of plates",
                 "Butter churn and wooden paddles near the dairy shelf",
                 "Honeycomb dripping into a wide stoneware crock"]
        b["sections"][1]["pages"] += extra
        rc, c = self.run_concept(b)
        self.assertEqual(rc, 0)
        self.assertEqual(c["page_count"], 110)


class Broken(G2Case):
    def refused(self, brief=None, gate1=None, says=""):
        rc, c = self.run_concept(brief, gate1)
        self.assertEqual(rc, 2)
        s = self.state("g2_concept_writer")
        self.assertEqual(s["last_result"], "FAILED")
        self.assertIn("REFUSED", s["reason"])
        if says:
            self.assertIn(says, s["reason"])
        return s

    def test_gate1_fail_or_insufficient(self):
        for v in ("FAIL", "INSUFFICIENT-DATA", None):
            g = dict(self.gate1, verdict=v)
            self.refused(gate1=g, says="not PASS")

    def test_gate1_missing_evidence(self):
        g = dict(self.gate1, evidence={"best_rank": 1})
        self.refused(gate1=g, says="missing")

    def test_corrupt_json(self):
        import g2_concept_writer as W
        rc = C.run_cli(W.META, W.main, ["--gate1", self.put("g.json", "{not json"),
                                        "--brief", self.put("b.json", self.brief),
                                        "--out", str(self.d / "c.json")])
        self.assertEqual(rc, 2)
        rc = C.run_cli(W.META, W.main, ["--gate1", self.put("g.json", "[1,2]"),
                                        "--brief", self.put("b.json", self.brief),
                                        "--out", str(self.d / "c.json")])
        self.assertEqual(rc, 2)
        self.assertFalse((self.d / "c.json").exists())

    def test_missing_file(self):
        import g2_concept_writer as W
        rc = C.run_cli(W.META, W.main, ["--gate1", str(self.d / "nope.json"),
                                        "--brief", self.put("b.json", self.brief),
                                        "--out", str(self.d / "c.json")])
        self.assertEqual(rc, 2)

    def test_too_few_and_too_many_designs(self):
        b = self.b()
        b["sections"][0]["pages"] = b["sections"][0]["pages"][:10]   # 49
        self.refused(b, says="49 designs")
        b = self.b()
        b["sections"][0]["pages"] += [f"Extra scene number {w} with a jug and bowl"
                                      for w in ("one", "two", "three", "four")]  # 56
        self.refused(b, says="56 designs")

    def test_55_with_front_matter_breaks_flat_band(self):
        b = self.b()
        b["sections"][1]["pages"] += ["Copper kettle whistling beside a stack of plates",
                                      "Butter churn and wooden paddles near the dairy shelf",
                                      "Honeycomb dripping into a wide stoneware crock"]
        self.refused(b, says="flat print price")

    def test_exact_duplicate_page(self):
        b = self.b()
        b["sections"][3]["pages"][0] = b["sections"][0]["pages"][0]
        self.refused(b, says="repeats page")

    def test_near_duplicate_page(self):
        b = self.b()
        b["sections"][3]["pages"][0] = "Seed trays and terracotta pots on a sunny windowsill"
        self.refused(b, says="near-duplicates")

    def test_thin_page_line(self):
        b = self.b()
        b["sections"][0]["pages"][0] = "A kettle"
        self.refused(b, says="too thin")

    def test_lopsided_sections(self):
        b = self.b()
        moved = b["sections"][3]["pages"][:7]
        b["sections"][3]["pages"] = b["sections"][3]["pages"][7:]   # 6 of 52 = 12%
        b["sections"][0]["pages"] += moved
        self.refused(b, says="at least 15%")

    def test_health_claim_in_brief(self):
        for bad in ("stress relief", "anxiety", "therapeutic", "mindfulness"):
            b = self.b()
            b["world"] += f" A {bad} retreat."
            self.refused(b, says="banned wording")

    def test_brand_in_brief(self):
        b = self.b()
        b["sections"][2]["pages"][0] = "Disney style castle kitchen with a teapot"
        self.refused(b, says="banned wording")

    def test_missing_fields(self):
        for k in ("theme", "world", "thread", "audience", "style", "sections"):
            b = self.b()
            del b[k]
            self.refused(b, says=k)
        b = self.b()
        b["style"] = {"line_weight": "thick"}
        self.refused(b, says="style needs")
        b = self.b()
        b["audience"] = "adults"
        self.refused(b, says="list of strings")

    def test_failed_run_does_not_leave_stale_ok_state(self):
        self.assertEqual(self.run_concept()[0], 0)
        b = self.b()
        b["sections"] = []
        self.refused(b)


if __name__ == "__main__":
    unittest.main()
