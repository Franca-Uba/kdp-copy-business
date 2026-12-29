"""Broken-input tests for tools/cover_wrap.py and the cover_gate fixes (AK-19).

    python -m unittest tests/test_cover_wrap.py -v

Slow (several minutes): each build writes a real 5243 x 3375 CMYK PDF and reads
it back. Inputs are synthesised here, except the good cover, which is the
committed full-size test cover.
"""
import atexit
import contextlib
import shutil
import io
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import cover_wrap as CW  # noqa: E402
import cover_gate as CG  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

# AK-8 fix: the committed test cover is uncoloured cream line art, which the wrap now refuses
# (test_cover_colour checks that). Geometry tests use a flat-coloured copy of it.
CREAM_LINEART = ROOT / "examples" / "covers" / "full-res" / "A_cream_lineart_2550.png"
_GOOD_DIR = tempfile.mkdtemp(prefix="cover_wrap_good_")
atexit.register(shutil.rmtree, _GOOD_DIR, True)
GOOD = Path(_GOOD_DIR) / "A_cream_lineart_2550_coloured.png"
import flat_colour as FC  # noqa: E402
FC.flat_colour(Image.open(CREAM_LINEART), palette=FC.COSY).save(GOOD, dpi=(300, 300))
THUMB = ROOT / "examples" / "covers" / "thumbnails-149px" / "A_typographic.png"


def run(*argv):
    buf = io.StringIO()
    old = sys.argv
    sys.argv = ["cover_wrap.py", *map(str, argv)]
    try:
        with contextlib.redirect_stdout(buf):
            code = CW.main()
    finally:
        sys.argv = old
    return code, buf.getvalue()


class Spec(unittest.TestCase):
    def test_spine_formula_matches_kdp(self):
        self.assertAlmostEqual(CW.spine_in(100), 0.2252, places=6)
        self.assertAlmostEqual(CW.spine_in(110), 0.24772, places=6)
        g = CW.geometry(100)
        self.assertAlmostEqual(g["width"], 17.4752, places=4)
        self.assertAlmostEqual(g["height"], 11.25, places=6)

    def test_third_party_worked_example(self):
        # 6x9, 200 pages, white: 0.450 in spine, 12.700 x 9.250 in (Inkfluence AI, 2026)
        s = 200 * CW.PAPER["white"]
        self.assertAlmostEqual(s, 0.4504, places=4)
        self.assertAlmostEqual(2 * 0.125 + 2 * 6 + s, 12.7004, places=4)

    def test_page_count_changes_width(self):
        self.assertGreater(CW.geometry(110)["width"] - CW.geometry(100)["width"], 0.02)


class Build(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.d = Path(cls.tmp.name)
        cls.good_pdf = cls.d / "good.pdf"
        cls.code, cls.out = run("build", GOOD, "--pages", 100, "--concept",
                                ROOT / "examples" / "concept_cottagecore.json", "--out", cls.good_pdf)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def save(self, im, name):
        p = self.d / name
        im.save(p)
        return p

    # -- good input
    def test_good_cover_builds_and_checks(self):
        self.assertEqual(self.code, 0, self.out)
        self.assertTrue(self.good_pdf.exists())
        self.assertNotIn("WARNING: front: hard edges", self.out)
        code, out = run("check", self.good_pdf, "--pages", 100)
        self.assertEqual(code, 0, out)
        self.assertIn("300.0 DPI", out)
        self.assertIn("CMYK", out)

    # -- page count
    def test_pdf_checked_against_other_page_count_fails(self):
        code, out = run("check", self.good_pdf, "--pages", 110)
        self.assertEqual(code, 1)
        self.assertIn("fits about 100 pages", out)

    def test_odd_and_out_of_range_page_counts_refused(self):
        for pages in (101, 20, 600):
            code, out = run("build", GOOD, "--pages", pages, "--out", self.d / f"p{pages}.pdf")
            self.assertEqual(code, 1, (pages, out))
            self.assertFalse((self.d / f"p{pages}.pdf").exists())

    def test_thin_book_gets_no_spine_text(self):
        code, out = run("build", GOOD, "--pages", 60, "--title", "X", "--out", self.d / "p60.pdf")
        self.assertEqual(code, 0, out)
        self.assertIn("no spine text: KDP prints it only from 80", out)

    def test_spine_too_thin_for_7pt_text(self):
        # 80 pages: spine 0.180 in, text band 0.055 in = 4 pt < 7 pt
        code, out = run("build", GOOD, "--pages", 80, "--title", "X", "--out", self.d / "p80.pdf")
        self.assertEqual(code, 0, out)
        self.assertIn("KDP's minimum text size is 7 pt", out)

    # -- resolution and shape
    def test_low_resolution_refused(self):
        p = self.save(Image.open(GOOD).resize((1275, 1650)), "half.png")
        code, out = run("build", p, "--pages", 100, "--out", self.d / "half.pdf")
        self.assertEqual(code, 1)
        self.assertIn("only 150 DPI", out)

    def test_enlarged_thumbnail_refused(self):
        t = Image.open(THUMB).convert("RGB")
        t = t.crop((0, 0, 149, round(149 * 11 / 8.5)))            # right shape, still 149 px
        p = self.save(t.resize((2550, 3300), Image.LANCZOS), "blown_up.png")
        code, out = run("build", p, "--pages", 100, "--out", self.d / "blown.pdf")
        self.assertEqual(code, 1, out)
        self.assertIn("real detail", out)

    def test_wrong_aspect_refused_not_cropped(self):
        p = self.save(Image.open(GOOD).resize((2550, 3400)), "three_four.png")   # 3:4
        code, out = run("build", p, "--pages", 100, "--out", self.d / "34.pdf")
        self.assertEqual(code, 1)
        self.assertIn("Not cropping or stretching", out)

    def test_cover_with_bleed_accepted(self):
        p = self.save(Image.open(GOOD).resize((2588, 3375)), "bleed.png")
        code, out = run("build", p, "--pages", 100, "--title", "X", "--out", self.d / "bleed.pdf")
        self.assertEqual(code, 0, out)

    # -- content too near the edges
    def _with_text(self, xy, name):
        im = Image.open(GOOD).convert("RGB")
        f = ImageFont.truetype(CW.FONTS["serif-bold"][0] if Path(CW.FONTS["serif-bold"][0]).exists()
                               else CW.FONTS["serif-bold"][1], 120)
        ImageDraw.Draw(im).text(xy, "COTTAGECORE KITCHEN", font=f, fill=(20, 60, 40))
        return self.save(im, name)

    def test_title_near_outside_trim_warned(self):
        p = self._with_text((1200, 1500), "near_outside.png")    # runs off the right edge
        code, out = run("build", p, "--pages", 100, "--title", "X", "--out", self.d / "o.pdf")
        self.assertIn("of the outside edge", out)

    def test_title_near_top_trim_warned(self):
        p = self._with_text((300, 10), "near_top.png")
        code, out = run("build", p, "--pages", 100, "--title", "X", "--out", self.d / "t.pdf")
        self.assertIn("of the top edge", out)

    def test_title_in_spine_zone_warned(self):
        p = self._with_text((-300, 1500), "into_spine.png")      # starts left of the fold
        code, out = run("build", p, "--pages", 100, "--title", "X", "--out", self.d / "s.pdf")
        self.assertIn("of the spine side edge", out)
        self.assertIn("wrap onto the spine", out)

    def test_title_just_inside_safe_zone_not_warned(self):
        p = self._with_text((100, 1500), "inside_safe.png")       # ~0.33 in from the fold
        code, out = run("build", p, "--pages", 100, "--title", "X", "--out", self.d / "ok.pdf")
        self.assertEqual(code, 0, out)
        self.assertNotIn("of the spine side edge", out)

    # -- copy
    def test_medical_claim_on_back_refused(self):
        code, out = run("build", GOOD, "--pages", 100, "--title", "Calm",
                        "--back-text", "Proven to reduce anxiety.", "--out", self.d / "m.pdf")
        self.assertEqual(code, 1)
        self.assertIn("health-claim", out)

    def test_long_back_text_stops_before_barcode(self):
        code, out = run("build", GOOD, "--pages", 100, "--title", "X",
                        "--back-text", "Cosy kitchen scenes. " * 400, "--out", self.d / "long.pdf")
        self.assertEqual(code, 0, out)
        self.assertIn("would run into the barcode area", out)

    def test_box_checker_catches_barcode_and_spine_overlap(self):
        g = CW.geometry(100)
        bc = g["barcode"]
        probs = CW.check_boxes([("t", bc[0] + 0.1, bc[1] + 0.1, bc[0] + 0.5, bc[1] + 0.3, "back"),
                                ("s", g["spine_x0"], 3, g["spine_x1"], 5, "spine")], g)
        self.assertTrue(any("barcode" in p for p in probs))
        self.assertTrue(any("spine fold zone" in p for p in probs))


class Gate(unittest.TestCase):
    def test_enlarged_thumbnail_not_treated_as_full_size(self):
        t = Image.open(THUMB).convert("RGB").resize((2550, 3405), Image.LANCZOS)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "up.png"
            t.save(p)
            r = CG.measure(str(p))
        self.assertTrue(r["source_too_small"])
        self.assertLess(r["effective_width"], CG.MIN_SOURCE_WIDTH)

    def test_real_cover_is_native(self):
        r = CG.measure(str(GOOD))
        self.assertFalse(r["source_too_small"])
        self.assertEqual(r["auto_verdict"], "REVIEW")

    def test_three_four_flagged_wrong_shape(self):
        self.assertEqual(CG.measure(str(THUMB))["auto_verdict"], "WRONG-SHAPE")


if __name__ == "__main__":
    unittest.main()
