"""AK-48: build_handoff fills all 3 of KDP's category slots, and refuses bad category input.

Run: python -m unittest tests/test_build_handoff.py
"""
import os
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import json  # noqa: E402
import tempfile  # noqa: E402
from build_handoff import handoff_categories, ai_level, author_entry, build, AI_LEVELS  # noqa: E402
sys.path.insert(0, os.path.join(ROOT, "tools", "agents"))
import g5_disclosure_checker as G5  # noqa: E402

A = "Books > Crafts, Hobbies & Home > Crafts & Hobbies > Coloring Books for Grown-Ups > Flowers & Landscapes"
B = "Books > Crafts, Hobbies & Home > Crafts & Hobbies > Coloring Books for Grown-Ups > Animals"
C = "Books > Crafts, Hobbies & Home > Crafts & Hobbies > Coloring Books for Grown-Ups"


class Categories(unittest.TestCase):
    def test_third_category_is_added(self):
        self.assertEqual(handoff_categories({"categories": [A, B], "category_3": C}), [A, B, C])

    def test_three_in_the_list_also_work(self):
        self.assertEqual(handoff_categories({"categories": [A, B, C]}), [A, B, C])

    def test_leave_empty_keeps_two(self):
        c = {"categories": [A, B], "category_3": "Leave empty: no third category is relevant to this book"}
        self.assertEqual(handoff_categories(c), [A, B])
        self.assertEqual(handoff_categories({"categories": [A, B]}), [A, B])
        self.assertEqual(handoff_categories({"categories": [A, B], "category_3": "  "}), [A, B])

    def test_broken_inputs_refused(self):
        for bad in ({"categories": [A]},                                   # too few
                    {"categories": [A, B, C], "category_3": A + " > X"},   # four
                    {"categories": [A, B], "category_3": A.upper()},       # duplicate slot
                    {"categories": "A, B"},                                # not a list
                    {"categories": [A, ""]},                               # blank path
                    {"categories": [A, B], "category_3": ["x"]},           # wrong type
                    {}):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                handoff_categories(bad)



# AK-53: the gaps the owner hit while publishing Book #1.
CONCEPT = {"concept_id": "AK-C9-test", "title": "Toadstool Hollow",
           "subtitle": "Bold and Easy Coloring Book for Adults with 54 Single-Sided Designs",
           "description": "x" * 400, "keywords": ["a", "b", "c", "d", "e", "f", "g"],
           "categories": [A, B], "category_3": C, "list_price": 9.99, "page_count": 110,
           "trim": "8.5 x 11 in", "niche_evidence": "n", "author": "Kettle & Crayon",
           "provenance": {"text": "ai", "images": "ai", "translations": "none"}}


def checklist(concept):
    with tempfile.TemporaryDirectory() as d:
        build(concept, d, {"compliance": "PASS"})
        with open(os.path.join(d, "00-CHECKLIST.md"), encoding="utf-8") as fh:
            return fh.read()


class Checklist(unittest.TestCase):
    def test_kdp_dropdown_levels_from_provenance(self):
        ck = checklist(CONCEPT)
        self.assertIn("| Text | **Yes** — dropdown: **Some sections, with minimal or no editing**", ck)
        self.assertIn("| Images | **Yes** — dropdown: **Entire work, with minimal or no editing**", ck)
        self.assertIn("| Translations | **No** — dropdown: **None** |", ck)
        # G5 still reads the answers, and agrees with the provenance
        self.assertEqual(G5.parse_ai_answers(ck), {"any": "Yes", "text": "Yes", "images": "Yes",
                                                   "translations": "No"})

    def test_owner_text_is_none(self):
        c = dict(CONCEPT, provenance={"text": "owner", "images": "ai"})
        self.assertIn("| Text | **No** — dropdown: **None**", checklist(c))

    def test_level_override_and_bad_levels(self):
        self.assertEqual(ai_level({"text": "ai", "text_level": AI_LEVELS[2]}, "text"), ("Yes", AI_LEVELS[2]))
        for bad in ({"text": "ai", "text_level": "Some sections"},          # not KDP's wording
                    {"text": "ai", "text_level": "None"},                   # contradicts provenance
                    {"text": "owner", "text_level": AI_LEVELS[1]}):        # level ignored -> None; fine
            with self.subTest(bad=bad):
                if bad["text"] == "owner":
                    self.assertEqual(ai_level(bad, "text"), ("No", "None"))
                else:
                    with self.assertRaises(ValueError):
                        ai_level(bad, "text")

    def test_author_boxes(self):
        self.assertIn("First name **Kettle**; Middle name **&**; Last name **Crayon**", checklist(CONCEPT))
        self.assertEqual(author_entry("Kettle Crayon").split(";")[:2], ["First name **Kettle**", " Last name **Crayon**"])
        for blank in (None, "", "LEAVE AS YOUR KDP ACCOUNT NAME"):
            self.assertIn("SET THIS ONCE", author_entry(blank))

    def test_no_kindle_ebook_for_coloring_books(self):
        ck = checklist(CONCEPT)
        self.assertIn("Kindle eBook: **don't create one**", ck)
        self.assertIn("can't be colored", ck)
        notebook = dict(CONCEPT, subtitle="A Lined Notebook", title="Plain Pages")
        self.assertNotIn("Kindle eBook", checklist(notebook))

    def test_checklist_is_utf8(self):
        with tempfile.TemporaryDirectory() as d:
            build(CONCEPT, d, {})
            with open(os.path.join(d, "00-CHECKLIST.md"), "rb") as fh:
                raw = fh.read()
        raw.decode("utf-8")                                   # was cp1252 on Windows before AK-53
        self.assertIn("—".encode("utf-8"), raw)


if __name__ == "__main__":
    unittest.main()
