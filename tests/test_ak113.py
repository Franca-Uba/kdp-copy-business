"""AK-113: Toadstool Hollow went to print with its subtitle running through the title-page frame.

Broken input on purpose: the 16 Nov layout (fixed-size one-line subtitle), a very long subtitle, a very long
title, a word too long to fit at any size, text touching the frame from inside, a grid page that is not a
frame, a handoff with no keywords, a kit whose interior changed after it was built, a plan with an unknown
angle. One 2550x3300 page in memory at a time.
"""
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "tools"))
sys.path.insert(0, os.path.join(HERE, "..", "tools", "agents"))
import numpy as np                    # noqa: E402
from PIL import Image, ImageDraw      # noqa: E402

import book_factory as bf             # noqa: E402
import g3_cover_generator as g        # noqa: E402
import kdp_compliance as kc           # noqa: E402
import publish_kit as pk              # noqa: E402
from test_g0_book_factory import CHECKLIST, concept   # noqa: E402

TOADSTOOL = {"title": "Toadstool Hollow", "author": "Kettle & Crayon",
             "subtitle": "Tiny Mushroom Houses and Woodland Neighbors - Bold and Easy Coloring Book for Adults"}


def arr(im):
    return np.asarray(im.convert("L"))


def old_layout(subtitle):
    """The title page exactly as the factory drew it before AK-113."""
    W, H = 2550, 3300
    p = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(p)
    d.rounded_rectangle([300, 300, W - 300, H - 300], radius=60, outline=0, width=10)
    d.text((W // 2, 900), "TOADSTOOL HOLLOW", font=g.display_font("rounded", 200), fill=0, anchor="mt")
    d.text((W // 2, 1150), subtitle[:60], font=g.font("serif", 100), fill=0, anchor="mt")
    return p


class TitleLayout(unittest.TestCase):
    def inside(self, boxes):
        left, top = bf.FRAME[0] + bf.FRAME_W + bf.TEXT_PAD, bf.FRAME[1] + bf.FRAME_W + bf.TEXT_PAD
        right, bottom = bf.FRAME[2] - bf.FRAME_W - bf.TEXT_PAD, bf.FRAME[3] - bf.FRAME_W - bf.TEXT_PAD
        for b in boxes:
            x0, y0, x1, y1 = b["box"]
            self.assertTrue(left <= x0 and x1 <= right and top <= y0 and y1 <= bottom, b)

    def test_toadstool_subtitle_now_fits_and_is_whole(self):
        p, boxes = bf.draw_title_page(TOADSTOOL)
        self.inside(boxes)
        text = " ".join(b["text"] for b in boxes)
        self.assertIn("Neighbors", text)                       # not cut at 60 characters any more
        self.assertEqual(kc.check_frame(arr(p)), [])

    def test_very_long_subtitle_wraps_inside_the_frame(self):
        c = dict(TOADSTOOL, subtitle="An Exceptionally Long Subtitle About Tiny Mushroom Houses, Snail Post "
                                     "Offices, Beetle Bakeries and Every Woodland Neighbor in the Hollow")
        p, boxes = bf.draw_title_page(c)
        self.inside(boxes)
        self.assertGreater(sum(1 for b in boxes if "Snail" in b["text"] or "Neighbor" in b["text"]), 0)
        self.assertEqual(kc.check_frame(arr(p)), [])

    def test_long_title_wraps_inside_the_frame(self):
        p, boxes = bf.draw_title_page(dict(TOADSTOOL, title="The Grand Midsummer Toadstool Hollow Village Fair"))
        self.inside(boxes)
        self.assertEqual(kc.check_frame(arr(p)), [])

    def test_text_that_cannot_fit_is_refused_not_drawn(self):
        with self.assertRaises(bf.FrontLayoutError):
            bf.draw_title_page(dict(TOADSTOOL, title="Supercalifragilisticexpialidociousmushroomhouses"))
        with self.assertRaises(bf.FrontLayoutError):     # more lines than the page has room for
            bf.draw_title_page(dict(TOADSTOOL, subtitle=" ".join(["Woodland"] * 60)))


class FrameCheck(unittest.TestCase):
    def test_the_published_defect_is_caught(self):
        msgs = kc.check_frame(arr(old_layout("Tiny Mushroom Houses and Woodland Neighbors")))
        self.assertTrue(any("outside the frame" in m for m in msgs), msgs)

    def test_text_touching_the_frame_from_inside_is_caught(self):
        p, _ = bf.draw_title_page(TOADSTOOL)
        ImageDraw.Draw(p).text((320, 2000), "touching", font=g.font("serif", 60), fill=0, anchor="lt")
        msgs = kc.check_frame(arr(p))
        self.assertTrue(any("inside the frame" in m for m in msgs), msgs)

    def test_a_grid_of_boxes_is_not_a_frame(self):
        p = Image.new("L", (2550, 3300), 255)
        d = ImageDraw.Draw(p)
        for r in range(6):
            for col in range(4):
                x, y = 330 + col * 470, 820 + r * 380
                d.rounded_rectangle([x, y, x + 420, y + 330], radius=40, outline=0, width=8)
        self.assertIsNone(kc.find_frame(arr(p) < 200))
        self.assertEqual(kc.check_frame(arr(p)), [])

    def test_gate3_fails_the_book(self):
        d = tempfile.mkdtemp(prefix="ak113-")
        try:
            old_layout("Tiny Mushroom Houses and Woodland Neighbors").save(os.path.join(d, "page_001.png"))
            p, _ = bf.draw_title_page(TOADSTOOL)
            p.save(os.path.join(d, "page_002.png"))
            for i in range(3, 25):                       # KDP's 24-page minimum, so the page checks run
                ImageDraw.Draw(p).text((1000 + 30 * i, 2200), str(i), font=g.font("serif", 40), fill=0)
                p.save(os.path.join(d, f"page_{i:03d}.png"))
            rep = kc.check_pages(d, 8.5, 11)
            hits = [x for x in rep.defects if x.check == "inside frame"]
            self.assertTrue(hits and all(x.page == "page_001.png" for x in hits), rep.defects)
            self.assertFalse(rep.passed)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class Kit(unittest.TestCase):
    def setUp(self):
        self.book = os.path.join(tempfile.mkdtemp(prefix="ak113-kit-"), "out", "test-book")
        h = os.path.join(self.book, "handoff")
        os.makedirs(h)
        open(os.path.join(h, "00-CHECKLIST.md"), "w", encoding="utf-8").write(CHECKLIST)
        open(os.path.join(h, "description.txt"), "w").write("A cozy book.")
        open(os.path.join(h, "interior.pdf"), "wb").write(b"%PDF interior")
        open(os.path.join(h, "cover-wrap-100p.pdf"), "wb").write(b"%PDF cover")

    def tearDown(self):
        shutil.rmtree(os.path.dirname(os.path.dirname(self.book)), ignore_errors=True)

    def test_kit_is_numbered_in_kdp_order_and_steps_name_every_file(self):
        kit = pk.build(self.book)
        names = sorted(os.listdir(kit))
        for n, *_ in pk.FILES:
            self.assertIn(n, names)
        steps = open(os.path.join(kit, "0-STEPS.md"), encoding="utf-8").read()
        pos = [steps.index(n) for n, *_ in pk.FILES]
        self.assertEqual(pos, sorted(pos))                       # the steps meet the files in number order
        self.assertIn("Edit paperback content", steps)
        self.assertEqual(open(os.path.join(kit, "5-interior.pdf"), "rb").read(), b"%PDF interior")
        self.assertIn("cozy coloring book", open(os.path.join(kit, "3-keywords.txt")).read())
        self.assertIn("Entire work", open(os.path.join(kit, "2-ai-disclosure.txt")).read())
        self.assertEqual(pk.check(self.book), [])

    def test_missing_values_refuse_the_kit(self):
        ck = os.path.join(self.book, "handoff", "00-CHECKLIST.md")
        open(ck, "w", encoding="utf-8").write(CHECKLIST.replace("1. `cozy coloring book`\n2. `kitchen coloring pages`", ""))
        os.remove(os.path.join(self.book, "handoff", "cover-wrap-100p.pdf"))
        with self.assertRaises(pk.KitError) as e:
            pk.build(self.book)
        self.assertIn("keywords", str(e.exception))
        self.assertIn("cover-wrap", str(e.exception))
        self.assertFalse(os.path.exists(os.path.join(self.book, pk.KIT)))

    def test_a_changed_interior_makes_the_kit_stale(self):
        pk.build(self.book)
        open(os.path.join(self.book, "handoff", "interior.pdf"), "wb").write(b"%PDF corrected")
        self.assertIn("the handoff changed since the kit was built", pk.check(self.book))


class PublishCard(unittest.TestCase):
    """The card shows once the book is ready, even when a later stage (marketing) failed."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ak113-card-")
        self.bdir = os.path.join(self.root, "out", "test-book")
        os.makedirs(os.path.join(self.bdir, "handoff"))
        json.dump(concept(), open(os.path.join(self.bdir, "concept.json"), "w"))
        h = os.path.join(self.bdir, "handoff")
        open(os.path.join(h, "00-CHECKLIST.md"), "w", encoding="utf-8").write(CHECKLIST)
        open(os.path.join(h, "description.txt"), "w").write("A test.")
        for f in ("interior.pdf", "cover-wrap.pdf"):
            open(os.path.join(h, f), "wb").write(b"%PDF")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def card(self, stages):
        b = bf.Book(self.root, "test-book")
        b.f["stages"] = {k: {"status": v} for k, v in stages.items()}
        b.f["current"] = "marketing"
        return [x for x in bf.book_needs(b) if x["id"].endswith("publish")]

    def test_card_appears_when_marketing_failed(self):
        pk.build(self.bdir)
        c = self.card({"handoff": "done", "disclosure": "done", "marketing": "failed"})
        self.assertEqual(len(c), 1)
        self.assertIn("publish-kit/0-STEPS.md", c[0]["where"])

    def test_no_card_before_disclosure_without_kit_or_after_publish(self):
        self.assertEqual(self.card({"handoff": "done", "disclosure": "done"}), [])        # no kit yet
        pk.build(self.bdir)
        self.assertEqual(self.card({"handoff": "done", "disclosure": "failed"}), [])
        self.assertEqual(self.card({"handoff": "done", "disclosure": "done", "publish": "done"}), [])


class ConceptAngles(unittest.TestCase):
    def test_unknown_angle_never_reaches_the_differentiator(self):
        # Merged with the AK-99 fix (0498ce3): an unknown label is moved to theme_notes, not a stop.
        import g2_concept_ai as CA
        import g2_differentiator as D
        from test_g2_concept_ai import plan
        cleaned = CA.clean_angles(plan(angle=["narrative_thread", "bold_easy", "adult_valentine"]))
        self.assertNotIn("adult_valentine", cleaned["angle"])
        self.assertTrue(all(a in D.AXES for a in cleaned["angle"]), cleaned["angle"])
        self.assertIn("adult_valentine", cleaned.get("theme_notes") or [])

    def test_a_differentiator_refusal_blocks_instead_of_waiting(self):
        import datetime as dt
        import backlog_bridge as BB
        import g2_concept_ai as CA
        import g2_concept_writer as W
        orig = (BB.build_gate1, W.build_concept, W.check_brief)
        BB.build_gate1 = lambda cand, db: {"keyword": "k"}
        W.check_brief = lambda brief: []

        def refuse(*a, **k):
            raise ValueError("unknown angle(s) ['adult_valentine']")
        W.build_concept = refuse
        try:
            d = CA.differentiator(__import__("pathlib").Path(tempfile.gettempdir()), {}, {}, dt.date(2026, 11, 17))
        finally:
            BB.build_gate1, W.build_concept, W.check_brief = orig
        self.assertEqual(d["verdict"], "BLOCK")
        self.assertIn("adult_valentine", d["reasons"][0])


if __name__ == "__main__":
    unittest.main()
