"""AK-8 fix: covers must be coloured. Broken input first: plain line art, the way FLUX returned
all three Love Letters options.

    cd tests && python -m unittest test_cover_colour -v
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tools" / "agents"))
import flat_colour as fc  # noqa: E402
import cover_gate as CG  # noqa: E402
import cover_wrap as CW  # noqa: E402
import kdp_compliance as KC  # noqa: E402
import recolour_cover as RC  # noqa: E402

CREAM_LINEART = ROOT / "examples" / "covers" / "full-res" / "A_cream_lineart_2550.png"
RECIPE = ROOT / "tools" / "cover_recipes" / "love-letters-at-hearthside-post-C.json"


def line_art(w=2550, h=3300, title=True):
    """Uncoloured cover: black outlines on white, a coloured title like the series band."""
    im = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(im)
    s = w / 2550
    d.rectangle([300 * s, 1500 * s, 1100 * s, 2600 * s], outline="black", width=int(14 * s))      # house
    d.polygon([(250 * s, 1500 * s), (700 * s, 1000 * s), (1150 * s, 1500 * s)], outline="black", width=int(14 * s))
    d.ellipse([1500 * s, 1900 * s, 2200 * s, 2600 * s], outline="black", width=int(14 * s))      # mouse
    d.line([0, 2700 * s, w, 2700 * s], fill="black", width=int(14 * s))                              # snow line
    if title:
        d.rectangle([400 * s, 150 * s, 2150 * s, 260 * s], fill=(40, 88, 60))                        # "title"
    return im


class Colourfulness(unittest.TestCase):
    def test_line_art_is_uncoloured(self):
        self.assertLess(fc.colourfulness(line_art()), fc.MIN_COLOURFULNESS)
        self.assertTrue(fc.is_uncoloured(Image.open(CREAM_LINEART)))

    def test_grey_photo_is_uncoloured_but_has_contrast(self):
        # the old colour_spread number was brightness spread; a grey gradient scored high there
        a = np.tile(np.linspace(0, 255, 2550, dtype=np.uint8), (3300, 1))
        im = Image.fromarray(np.stack([a] * 3, axis=2))
        self.assertLess(fc.colourfulness(im), 1.0)

    def test_flat_colour_makes_it_coloured(self):
        self.assertGreater(fc.colourfulness(fc.flat_colour(line_art(), palette=fc.COSY)), fc.MIN_COLOURFULNESS)


class FlatColour(unittest.TestCase):
    def test_lines_stay_dark_and_title_letters_untouched(self):
        src = line_art()
        out = fc.flat_colour(src, palette=fc.WINTER_VALENTINE, top=400, band_tint=(240, 200, 190))
        a, b = np.asarray(src), np.asarray(out)
        ink = a.mean(axis=2) < 60
        self.assertLess(b[ink].mean(), 60)                         # outlines still black
        title = (a[:400].min(axis=2) < 200)
        self.assertTrue(np.array_equal(a[:400][title], b[:400][title]))   # letters exactly as they were
        self.assertEqual(tuple(b[50, 50]), (240, 200, 190))       # band paper tinted, no seam

    def test_seed_fills_its_area_only(self):
        src = line_art(1275, 1650, title=False)
        out = np.asarray(fc.flat_colour(src, seeds=[(0.27, 0.6, (200, 40, 40))]))
        self.assertEqual(tuple(out[990, 344]), (200, 40, 40))      # inside the house
        self.assertEqual(tuple(out[1100, 900]), (255, 255, 255))   # mouse untouched (no seed, no default)

    def test_seed_on_a_line_snaps_but_exact_seed_wins(self):
        src = line_art(1275, 1650, title=False)
        # point on the house's left wall line snaps to an area; an exact point in the house beats it
        out = np.asarray(fc.flat_colour(src, seeds=[(150 / 1275, 1000 / 1650, (10, 200, 10)),
                                                    (0.27, 0.6, (200, 40, 40))]))
        self.assertEqual(tuple(out[990, 344]), (200, 40, 40))

    def test_cut_closes_an_open_gap(self):
        im = Image.new("RGB", (400, 400), "white")
        d = ImageDraw.Draw(im)
        d.line([0, 200, 360, 200], fill="black", width=8)          # stops 40 px short of the edge
        no_cut = np.asarray(fc.flat_colour(im, seeds=[(0.5, 0.25, (200, 40, 40))]))
        self.assertEqual(tuple(no_cut[300, 200]), (200, 40, 40))   # leaks below the line
        cut = np.asarray(fc.flat_colour(im, seeds=[(0.5, 0.25, (200, 40, 40))], cuts=[(0.88, 0.5, 1.0, 0.5)]))
        self.assertEqual(tuple(cut[300, 200]), (255, 255, 255))    # gap closed

    def test_love_letters_recipe_is_valid(self):
        r = json.loads(RECIPE.read_text(encoding="utf-8"))
        self.assertGreater(len(r["seeds"]), 20)
        for x, y, col in r["seeds"]:
            self.assertTrue(0 <= x <= 1 and 0 <= y <= 1)
            self.assertEqual(len(col), 3)


class Gates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.bw = self.d / "bw.png"
        line_art().save(self.bw)
        self.col = self.d / "col.png"
        fc.flat_colour(line_art(), palette=fc.COSY).save(self.col)

    def tearDown(self):
        self.tmp.cleanup()

    def test_gate2_rejects_uncoloured(self):
        m = CG.measure(str(self.bw))
        self.assertEqual(m["auto_verdict"], "NO-COLOUR")
        self.assertTrue(any("colourfulness" in f for f in m["auto_flags"]))
        self.assertNotEqual(CG.measure(str(self.col))["auto_verdict"], "NO-COLOUR")

    def test_committed_cream_lineart_is_no_colour(self):
        self.assertEqual(CG.measure(str(CREAM_LINEART))["auto_verdict"], "NO-COLOUR")

    def test_wrap_build_refuses_uncoloured_front(self):
        probs, warns = [], []
        self.assertIsNone(CW.load_front(str(self.bw), probs, warns))
        self.assertTrue(any("no colour" in p for p in probs), probs)
        probs = []
        self.assertIsNotNone(CW.load_front(str(self.col), probs, []))
        self.assertEqual(probs, [])

    def _wrap_pdf(self, front: Image.Image, name: str) -> str:
        """A wrap-sized PDF at low resolution (the size check passes, DPI fails: we only read colour)."""
        g = CW.geometry(100)
        W, H = round(g["width"] * 30), round(g["height"] * 30)
        canvas = Image.new("RGB", (W, H), "white")
        fw = round(W * 8.5 / g["width"])
        canvas.paste(front.resize((fw, H)), (W - fw, 0))
        p = str(self.d / name)
        canvas.convert("CMYK").save(p, resolution=30)
        return p

    def test_wrap_check_fails_uncoloured_pdf(self):
        ok, msgs = CW.check_pdf(self._wrap_pdf(line_art(), "bw.pdf"), 100)
        self.assertFalse(ok)
        self.assertTrue(any(m.startswith("FAIL front colourfulness") for m in msgs), msgs)
        ok, msgs = CW.check_pdf(self._wrap_pdf(Image.open(self.col), "col.pdf"), 100)
        self.assertTrue(any(m.startswith("ok   front colourfulness") for m in msgs), msgs)

    def test_gate3_flags_uncoloured_cover(self):
        for path, bad in ((str(self.bw), True), (str(self.col), False),
                          (self._wrap_pdf(line_art(), "bw.pdf"), True)):
            rep = KC.Report(pages_dir="x", trim="8.5x11")
            KC.check_cover(rep, path)
            self.assertEqual(any(d.check == "colour" for d in rep.defects), bad, path)

    def test_gate3_unreadable_cover_is_a_defect(self):
        rep = KC.Report(pages_dir="x", trim="8.5x11")
        KC.check_cover(rep, str(self.d / "missing.png"))
        self.assertTrue(rep.defects)

    def test_factory_ranks_no_colour_last(self):
        import book_factory as BF
        self.assertGreater(BF.VERDICT_RANK["NO-COLOUR"], max(v for k, v in BF.VERDICT_RANK.items() if k != "NO-COLOUR"))


class RecolourCli(unittest.TestCase):
    def test_refuses_to_overwrite_and_writes_compare(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "front.png")
            line_art().save(src)
            with self.assertRaises(SystemExit):
                RC.main([src, "--out", src])
            out, cmp_ = os.path.join(d, "new.png"), os.path.join(d, "cmp.png")
            self.assertEqual(RC.main([src, "--out", out, "--compare", cmp_]), 0)
            self.assertGreater(fc.colourfulness(Image.open(out)), fc.MIN_COLOURFULNESS)
            self.assertTrue(os.path.exists(cmp_))
            self.assertEqual(Image.open(src).size, (2550, 3300))   # original unchanged

    def test_finds_title_band(self):
        top = RC.find_top(line_art())
        self.assertTrue(260 < top < 1000, top)


class GeneratorFallback(unittest.TestCase):
    """The model ignores 'coloured in' and returns plain line art: G3 must not pass it on uncoloured."""

    def test_uncoloured_model_output_is_coloured(self):
        import g3_cover_generator as g3
        import image_backends as ib
        real = ib.generate

        def fake(route, prompt, seed, w, h, **kw):
            return line_art(w, h, title=False), {"route": "fake", "prompt": prompt, "placeholder": False}
        ib.generate = fake
        try:
            with tempfile.TemporaryDirectory() as d:
                concept = os.path.join(d, "c.json")
                with open(concept, "w") as fh:
                    json.dump({"title": "Love Letters", "subtitle": "Bold and Easy - 50 Designs",
                               "cover_scenes": ["a snowy lane"]}, fh)
                rc = g3.main(["run", "--concept", concept, "--book-id", "t", "--out", os.path.join(d, "c"),
                              "--state-dir", os.path.join(d, "s"), "--route", "hf_space", "--options", "1",
                              "--look", "series"])
                self.assertEqual(rc, 0)
                with open(os.path.join(d, "c", "covers.json")) as fh:
                    opt = json.load(fh)["options"][0]
                self.assertNotEqual(opt["auto_verdict"], "NO-COLOUR")
                self.assertIn("flat-coloured", opt["recoloured"])
                self.assertGreaterEqual(opt["colourfulness"], fc.MIN_COLOURFULNESS)
                self.assertTrue(os.path.exists(os.path.join(d, "c", "raw", "cover-1-coloured.png")))
                self.assertTrue(os.path.exists(os.path.join(d, "c", "raw", "cover-1.png")))   # original kept
        finally:
            ib.generate = real


if __name__ == "__main__":
    unittest.main()
