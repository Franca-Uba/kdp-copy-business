"""Tests for the G5 Disclosure Checker (AK-35), mostly broken packages.

    python -m unittest tests/test_g5_disclosure_checker.py -v
"""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "tools" / "agents"))
import g5_disclosure_checker as D  # noqa: E402

EXAMPLE = ROOT / "examples" / "handoff_c001"
CONCEPT = json.loads((ROOT / "examples" / "concept_cottagecore.json").read_text(encoding="utf-8"))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self.tmp.name)
        self.pkg = self.dir / "pkg"
        self.pkg.mkdir()
        for f in ("00-CHECKLIST.md", "description.txt"):
            (self.pkg / f).write_text((EXAMPLE / f).read_text(encoding="utf-8"), encoding="utf-8")
        self.concept = copy.deepcopy(CONCEPT)

    def tearDown(self):
        self.tmp.cleanup()

    def run_(self, **changes):
        self.concept.update(changes)
        return D.check(self.pkg, self.concept)

    def set_answer(self, row, new):
        p = self.pkg / "00-CHECKLIST.md"
        t = p.read_text(encoding="utf-8")
        import re
        t2 = re.sub(r"(\| " + re.escape(row) + r"[^|]*\| )\*\*(Yes|No)\*\*", r"\1**" + new + "**", t, count=1)
        self.assertNotEqual(t, t2, f"row {row} not found")
        p.write_text(t2, encoding="utf-8")

    def describe(self, text):
        (self.pkg / "description.txt").write_text(text, encoding="utf-8")


class AiDisclosure(Base):
    def test_real_example_parses_all_four_answers(self):
        r = self.run_()
        self.assertEqual(r["ai_answers"], {"any": "Yes", "text": "No", "images": "Yes", "translations": "No"})

    def test_unknown_text_author_needs_owner(self):
        r = self.run_()
        self.assertEqual(r["verdict"], "NEEDS OWNER")
        self.assertIn("title, subtitle and description", r["needs"][0]["what"])

    def test_owner_wrote_text_passes(self):
        r = self.run_(provenance={"text": "owner", "images": "ai"})
        self.assertEqual(r["verdict"], "PASS", r["problems"])

    def test_ai_wrote_text_but_answer_no_fails(self):
        r = self.run_(provenance={"text": "ai"})
        self.assertEqual(r["verdict"], "FAIL")
        self.assertTrue(any("Text answered No" in p for p in r["problems"]))

    def test_ai_text_answered_yes_passes(self):
        self.set_answer("Text", "Yes")
        r = self.run_(provenance={"text": "ai"})
        self.assertEqual(r["verdict"], "PASS", r["problems"])

    def test_images_answered_no_fails(self):
        self.set_answer("Images", "No")
        r = self.run_(provenance={"text": "owner"})
        self.assertTrue(any("Images answered No" in p for p in r["problems"]))

    def test_top_question_no_fails(self):
        self.set_answer("Does your book contain AI-generated content?", "No")
        r = self.run_(provenance={"text": "owner"})
        self.assertTrue(any("contain AI-generated content" in p for p in r["problems"]))

    def test_missing_ai_section_fails(self):
        p = self.pkg / "00-CHECKLIST.md"
        t = p.read_text(encoding="utf-8")
        p.write_text(t.replace("AI-Generated Content", "Something else"), encoding="utf-8")
        r = self.run_(provenance={"text": "owner"})
        self.assertEqual(r["verdict"], "FAIL")
        self.assertEqual(sum("is missing from the checklist" in x for x in r["problems"]), 4)

    def test_not_a_package(self):
        (self.pkg / "00-CHECKLIST.md").unlink()
        self.assertEqual(D.check(self.pkg, self.concept)["verdict"], "FAIL")


class MedicalClaims(Base):
    def test_allowed_words_pass(self):
        self.describe("Relaxing, cosy scenes to unwind with after a long day.")
        self.assertEqual(self.run_(provenance={"text": "owner"})["verdict"], "PASS")

    def test_claims_fail_everywhere(self):
        for field, val in (("subtitle", "Stress Relief Coloring for Adults"),
                           ("title", "Therapeutic Kitchen"),
                           ("keywords", ["anxiety relief coloring"] + CONCEPT["keywords"][1:])):
            with self.subTest(field=field):
                self.concept = copy.deepcopy(CONCEPT)
                r = self.run_(provenance={"text": "owner"}, **{field: val})
                self.assertTrue(any("medical claim" in p for p in r["problems"]), r["problems"])

    def test_claim_in_description_and_extra_copy(self):
        self.describe("Colouring that reduces stress and helps you de-stress.")
        post = self.dir / "pin.txt"
        post.write_text("Proven to calm the mind", encoding="utf-8")
        r = D.check(self.pkg, {**self.concept, "provenance": {"text": "owner"}}, [post])
        msgs = " ".join(r["problems"])
        self.assertIn("description", msgs)
        self.assertIn("pin.txt", msgs)


class Metadata(Base):
    def test_trademark_in_title_fails(self):
        r = self.run_(title="Disney Princess Kitchen", provenance={"text": "owner"})
        self.assertTrue(any("trademark" in p for p in r["problems"]))

    def test_other_author_in_keyword_fails(self):
        kws = CONCEPT["keywords"][:6] + ["johanna basford style"]
        r = self.run_(keywords=kws, provenance={"text": "owner"})
        self.assertTrue(any("johanna basford" in p for p in r["problems"]))

    def test_ambiguous_word_is_a_warning_only(self):
        r = self.run_(subtitle="Frozen Ponds and Winter Kitchens", provenance={"text": "owner"})
        self.assertEqual(r["verdict"], "PASS", r["problems"])
        self.assertTrue(any("frozen" in w for w in r["warnings"]))

    def test_bestselling_and_free_fail(self):
        r = self.run_(subtitle="The Bestselling Free Coloring Book", provenance={"text": "owner"})
        labels = " ".join(r["problems"])
        self.assertIn("sales rank", labels)
        self.assertIn("promotion", labels)

    def test_description_forbidden_content(self):
        cases = {"visit www.example.com": "URL", "email me at a@b.com": "email",
                 "Please leave a review!": "review request", "Only $9.99 today only": "price",
                 '"Wonderful book" - Jane': "quote"}
        for text, label in cases.items():
            with self.subTest(text=text):
                self.describe("Fifty cosy scenes. " + text)
                r = self.run_(provenance={"text": "owner"})
                self.assertEqual(r["verdict"], "FAIL", text)

    def test_lengths_and_counts(self):
        r = self.run_(subtitle="x" * 190, keywords=CONCEPT["keywords"][:5] + ["y" * 51],
                      provenance={"text": "owner"})
        msgs = " ".join(r["problems"])
        self.assertIn("fewer than 200", msgs)
        self.assertIn("6 keywords", msgs)
        self.assertIn("box limit 50", msgs)
        self.describe("z" * 4001)
        self.assertTrue(any("4000" in p for p in self.run_()["problems"]))

    def test_html_in_title(self):
        r = self.run_(title="<b>Cottagecore</b> Kitchen", provenance={"text": "owner"})
        self.assertTrue(any("HTML" in p for p in r["problems"]))


class Cli(Base):
    def test_exit_codes_and_state_contract(self):
        cpath = self.dir / "c.json"
        cpath.write_text(json.dumps(CONCEPT), encoding="utf-8")
        s, n = self.dir / "s.json", self.dir / "n.json"
        rc = D.main([str(self.pkg), "--concept", str(cpath), "--state", str(s), "--needs", str(n)])
        self.assertEqual(rc, 2)
        st = json.loads(s.read_text(encoding="utf-8"))
        for k in ("agent_id", "name", "group", "kind", "status", "reason", "ticket", "last_run",
                  "last_result", "inputs", "outputs", "metrics", "quality", "honesty"):
            self.assertIn(k, st)
        self.assertEqual(len(json.loads(n.read_text(encoding="utf-8"))), 1)

    def test_broken_concept_json(self):
        bad = self.dir / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        self.assertEqual(D.main([str(self.pkg), "--concept", str(bad), "--no-state"]), 1)
        bad.write_text("[1, 2]", encoding="utf-8")
        self.assertEqual(D.main([str(self.pkg), "--concept", str(bad), "--no-state"]), 1)


if __name__ == "__main__":
    unittest.main()
