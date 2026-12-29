"""AK-201 print-size line-art check and safe thickening. Synthetic pages at print size (300 DPI).

Run: python -m unittest tests/test_line_art_quality.py
"""
import os
import sys
import tempfile
import unittest

import numpy as np
from PIL import Image, ImageDraw

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import line_art_quality as q  # noqa: E402

W, H = 2142, 2856
MM = 300 / 25.4


def page(stroke_mm=2.0, shapes=6, seed=0, bg=255):
    """Large simple shapes with an even outline: a bold-easy page."""
    rnd = np.random.RandomState(seed)
    im = Image.new("L", (W, H), bg)
    d = ImageDraw.Draw(im)
    sw = max(1, round(stroke_mm * MM))
    for _ in range(shapes):
        x0, y0 = rnd.randint(150, W - 900), rnd.randint(150, H - 900)
        d.ellipse([x0, y0, x0 + rnd.randint(450, 750), y0 + rnd.randint(450, 750)], outline=0, width=sw)
    d.line([200, H - 300, W - 200, H - 340], fill=0, width=sw)
    return im


def busy(stroke_mm=1.6):
    """Hundreds of small flowers: the AI 'busy' look (Toadstool Hollow p8)."""
    im = page(stroke_mm)
    d = ImageDraw.Draw(im)
    sw = max(1, round(stroke_mm * MM))
    for x in range(250, W - 250, 70):
        for y in range(1500, 2400, 70):
            d.ellipse([x, y, x + 45, y + 45], outline=0, width=sw)
    return im


class Measure(unittest.TestCase):
    def test_bold_page_passes(self):
        m = q.measure(page(2.0))
        self.assertEqual(q.problems(m), [], m)
        self.assertAlmostEqual(m["line_mm"], 2.0, delta=0.35)

    def test_line_width_is_measured_in_mm(self):
        self.assertAlmostEqual(q.measure(page(1.0))["line_mm"], 1.0, delta=0.25)
        self.assertAlmostEqual(q.measure(page(3.0))["line_mm"], 3.0, delta=0.4)

    def test_thin_lines_fail(self):
        m = q.measure(page(0.4))
        self.assertTrue(any("too thin" in p for p in q.problems(m)), m)
        self.assertTrue(any("scratchy" in p for p in q.problems(m)), m)

    def test_busy_page_fails_on_tiny_spaces(self):
        m = q.measure(busy())
        self.assertTrue(any("too small to colour" in p for p in q.problems(m)), m)

    def test_specks_fail(self):
        im = page(2.0)
        a = np.asarray(im).copy()
        rnd = np.random.RandomState(1)
        for _ in range(300):
            y, x = rnd.randint(10, H - 10), rnd.randint(10, W - 10)
            a[y:y + 4, x:x + 4] = 0
        m = q.measure(Image.fromarray(a))
        self.assertTrue(any("specks" in p for p in q.problems(m)), m)

    def test_grey_wash_fails(self):
        m = q.measure(page(2.0, bg=205))
        self.assertTrue(any("grey wash" in p for p in q.problems(m)), m)

    def test_solid_black_fails(self):
        im = page(2.0)
        ImageDraw.Draw(im).rectangle([600, 600, 1300, 1300], fill=0)
        m = q.measure(im)
        self.assertTrue(any("solid black" in p for p in q.problems(m)), m)

    def test_blank_page(self):
        self.assertEqual(q.problems(q.measure(Image.new("L", (W, H), 255))), ["blank page"])

    def test_kids_limits_are_stricter(self):
        m = q.measure(page(1.2))
        self.assertEqual(q.problems(m, "bold-easy"), [])
        self.assertTrue(q.problems(m, "kids-bold"))

    def test_unknown_style_uses_bold_easy(self):
        self.assertEqual(q.limits("nonsense"), q.LIMITS["bold-easy"])


class Redraw(unittest.TestCase):
    """AK-201: only clear faults cost another free image call; softer misses are flags."""
    def test_clear_faults_are_redrawn(self):
        self.assertTrue(any("far too thin" in p for p in q.redraw(q.measure(page(0.4)))))
        self.assertTrue(any("grey wash" in p for p in q.redraw(q.measure(page(2.0, bg=205)))))
        im = page(2.0)
        ImageDraw.Draw(im).rectangle([600, 600, 1300, 1300], fill=0)
        self.assertTrue(any("solid black" in p for p in q.redraw(q.measure(im))))
        self.assertEqual(q.redraw(q.measure(Image.new("L", (W, H), 255))), ["blank page"])

    def test_softer_misses_are_flags_not_redraws(self):
        m = q.measure(page(0.9))                      # a little under 1.0 mm: flagged, kept
        self.assertTrue(q.problems(m))
        self.assertEqual(q.redraw(m), [], m)
        m = q.measure(busy())                         # many small spaces: flagged, kept
        self.assertTrue(any("too small" in p for p in q.problems(m)))
        self.assertEqual(q.redraw(m), [], m)

    def test_good_page_is_neither(self):
        m = q.measure(page(2.0))
        self.assertEqual((q.problems(m), q.redraw(m)), ([], []))


class Thicken(unittest.TestCase):
    def test_thin_simple_page_reaches_bold_weight(self):
        out, add = q.thicken(page(0.6))
        self.assertGreater(add, 0.6)
        m = q.measure(out)
        self.assertGreaterEqual(m["line_mm"], 1.2, m)
        self.assertEqual(out.size, (W, H))

    def test_bold_page_left_alone(self):
        src = page(2.0)
        out, add = q.thicken(src)
        self.assertEqual(add, 0.0)
        self.assertTrue(np.array_equal(np.asarray(out), np.asarray(src)))

    def test_busy_page_is_not_turned_into_a_blob(self):
        src = busy(0.5)
        before = q._ink_metrics(q._analyse(src) < 128)
        out, add = q.thicken(src)
        after = q._ink_metrics(q._analyse(out) < 128)
        # the space rule caps the thickening: colourable spaces kept, no new solid black
        self.assertGreaterEqual(after["usable_spaces"], 0.85 * before["usable_spaces"], (add, before, after))
        self.assertLessEqual(after["fill_share"], before["fill_share"] + 0.005)
        self.assertLess(add, 1.0)

    def test_striped_detail_is_not_merged_into_a_blob(self):
        # Cottagecore p5: +0.93 mm turned a tabby's striped ear solid black. Stripes 0.5 mm wide, 1 mm apart.
        src = page(0.6)
        d = ImageDraw.Draw(src)
        for k in range(12):
            y = 1500 + k * round(1.5 * MM)
            d.line([900, y, 1100, y], fill=0, width=round(0.5 * MM))
        before = q._ink_metrics(q._analyse(src) < 128)
        out, add = q.thicken(src)
        after = q._ink_metrics(q._analyse(out) < 128)
        self.assertLessEqual(after["blob_share"], before["blob_share"] + q.MAX_NEW_BLOB + 0.0001, (add, after))

    def test_thicken_is_idempotent(self):
        once, _ = q.thicken(page(0.6))
        _, add2 = q.thicken(once)
        self.assertLessEqual(add2, 0.15)


class Cli(unittest.TestCase):
    def test_check_folder_reports_and_fails_bad_pages(self):
        with tempfile.TemporaryDirectory() as d:
            page(2.0).save(os.path.join(d, "001-good.png"), dpi=(300, 300))
            page(0.4).save(os.path.join(d, "002-thin.png"), dpi=(300, 300))
            with open(os.path.join(d, "003-broken.png"), "wb") as fh:
                fh.write(b"not a png")
            rows = {r["file"]: r for r in q.check_dir(d)}
            self.assertEqual(rows["001-good.png"]["problems"], [])
            self.assertTrue(rows["002-thin.png"]["problems"])
            self.assertTrue(rows["003-broken.png"]["problems"][0].startswith("unreadable"))
            self.assertEqual(q.main(["check", d]), 1)

    def test_empty_or_missing_folder(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(q.main(["check", d]), 1)
            self.assertEqual(q.main(["check", os.path.join(d, "nope")]), 1)


if __name__ == "__main__":
    unittest.main()
