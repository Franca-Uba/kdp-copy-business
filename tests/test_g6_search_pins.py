"""Tests for tools/agents/g6_search_pins.py (AK-72 S4), broken input first.

    python -m unittest tests/test_g6_search_pins.py
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tools" / "agents"))
import marketing_assets as M  # noqa: E402
import g6_search_pins as S  # noqa: E402
import g6_creative_director as D  # noqa: E402

CONCEPT = {"title": "Cottagecore Kitchen", "niche_keyword": "cottagecore coloring book for adults",
           "keywords": ["herb garden coloring book"], "world": "a cottage kitchen"}


def line_art(path: Path) -> None:
    im = Image.new("L", (600, 800), 255)
    d = ImageDraw.Draw(im)
    d.rectangle([40, 40, 560, 760], outline=0, width=8)
    d.ellipse([100, 100, 300, 300], outline=0, width=8)
    d.rectangle([330, 120, 520, 420], outline=0, width=8)
    d.ellipse([120, 420, 480, 720], outline=0, width=8)
    im.save(path)


def run_main(args):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = S.main(args)
    return rc, buf.getvalue()


class Headlines(unittest.TestCase):
    def test_search_phrases_not_the_book_title(self):
        hs = S.headlines({"aesthetic": "cottagecore"}, False)
        self.assertEqual(hs[0], "Cottagecore coloring page")
        self.assertTrue(all("coloring" in h.lower() for h in hs))
        self.assertTrue(all(len(h.split()) <= S.MAX_WORDS for h in hs))
        self.assertEqual(len(hs), len({h.lower() for h in hs}))

    def test_free_is_only_claimed_when_there_is_a_free_page(self):
        self.assertFalse(any("free" in h.lower() for h in S.headlines({"aesthetic": "cozy"}, False)))
        self.assertTrue(S.headlines({"aesthetic": "cozy"}, True)[0].lower().startswith("free"))

    def test_odd_profiles_and_health_words(self):
        for prof in ({}, {"aesthetic": None}, {"aesthetic": ""}, {"aesthetic": "  "}):
            self.assertTrue(S.headlines(prof, False), prof)
        hs = S.headlines({"aesthetic": "anxiety relief therapy"}, True)
        self.assertFalse(any("anxiety" in h.lower() or "therapy" in h.lower() for h in hs))
        self.assertTrue(hs)                        # the generic, true ones remain


class FreePageDetection(unittest.TestCase):
    def test_free_only_when_the_site_really_has_the_pdf(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            self.assertFalse(S.site_has_free_page(str(root), "b"))                  # no site at all
            (root / "site" / "static" / "free").mkdir(parents=True)
            bj = root / "site" / "books.json"
            for bad in ("{oops", "[]", json.dumps({"books": [None, {"slug": "other"}]}),
                        json.dumps({"books": [{"slug": "b"}]}),
                        json.dumps({"books": [{"slug": "b", "free_page": "yes"}]}),
                        json.dumps({"books": [{"slug": "b", "free_page": {"pdf": "free/b.pdf"}}]})):  # no file
                bj.write_text(bad, encoding="utf-8")
                self.assertFalse(S.site_has_free_page(str(root), "b"), bad)
            (root / "site" / "static" / "free" / "b.pdf").write_bytes(b"%PDF-")
            self.assertTrue(S.site_has_free_page(str(root), "b"))


class Broken(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        (self.d / "c.json").write_text(json.dumps(CONCEPT), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, obj):
        p = self.d / name
        p.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")
        return str(p)

    def test_bad_manifest_or_concept(self):
        good = self.put("m.json", {"book": {}, "assets": []})
        c = str(self.d / "c.json")
        for man, con in ((str(self.d / "none.json"), c), (self.put("x.json", "{oops"), c),
                         (self.put("y.json", {"assets": 3}), c), (good, str(self.d / "none.json")),
                         (good, self.put("bc.json", "[]"))):
            self.assertEqual(run_main(["--manifest", man, "--concept", con])[0], 2)

    def test_art_missing_leaves_manifest_untouched(self):
        m = {"book": {"slug": "b"}, "assets": [],
             "selection": {"candidates": [{"design_id": "001-gone", "selected": True, "score": 1}]}}
        p = self.put("m.json", m)
        rc, out = run_main(["--manifest", p, "--concept", str(self.d / "c.json"), "--art-dir", str(self.d)])
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(Path(p).read_text(encoding="utf-8")), m)

    def test_nothing_to_choose_from_is_fine(self):
        for m in ({"book": "x", "assets": [None, 4], "selection": None},
                  {"book": {}, "assets": [], "selection": {"candidates": [None, {"x": 1}]}}):
            rc, out = run_main(["--manifest", self.put("m.json", m), "--concept", str(self.d / "c.json")])
            self.assertEqual(rc, 0, m)
            self.assertIn("0 made", out)


class Render(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.d = Path(cls.tmp.name)
        (cls.d / "art").mkdir()
        for n in ("001-001-jam-jars", "002-002-tea-pot", "003-003-bread"):
            line_art(cls.d / "art" / f"{n}.png")
        (cls.d / "c.json").write_text(json.dumps(CONCEPT), encoding="utf-8")
        cls.man = cls.d / "mk" / "manifest.json"
        cls.man.parent.mkdir()
        cls.man.write_text(json.dumps({
            "book": {"slug": "b", "title": "Cottagecore Kitchen"},
            "assets": [{"type": "video_timelapse", "template": "timelapse", "path": "video/t.mp4"}],
            "selection": {"candidates": [{"design_id": n, "selected": True, "score": 3 - i} for i, n in
                                         enumerate(("001-001-jam-jars", "002-002-tea-pot", "003-003-bread"))]}}),
            encoding="utf-8")
        cls.args = ["--manifest", str(cls.man), "--concept", str(cls.d / "c.json"),
                    "--art-dir", str(cls.d / "art"), "--n", "2"]
        cls.rc, cls.out = run_main(cls.args)
        cls.m = json.loads(cls.man.read_text(encoding="utf-8"))
        cls.pins = [a for a in cls.m["assets"] if a.get("template") == S.TEMPLATE]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_two_distinct_pins_added_other_assets_kept(self):
        self.assertEqual(self.rc, 0, self.out)
        self.assertEqual(len(self.pins), 2)
        self.assertEqual(self.m["assets"][0]["template"], "timelapse")
        self.assertEqual(len({p["search_phrase"] for p in self.pins}), 2)      # different search phrases
        self.assertEqual(len({p["design_ids"][0] for p in self.pins}), 2)      # different pages
        self.assertEqual(len({p["variant_id"] for p in self.pins}), 2)
        self.assertNotEqual(self.pins[0]["visual_dhash"], self.pins[1]["visual_dhash"])  # Pinterest spam rule

    def test_pin_is_2_to_3_titled_by_search_phrase_and_honest(self):
        for p in self.pins:
            self.assertEqual((p["width"], p["height"]), (1000, 1500))
            self.assertTrue(p["suggested_title"].startswith(p["search_phrase"]))
            self.assertNotIn("free", p["search_phrase"].lower())
            self.assertNotIn("Text reads", p["alt_text"])                     # AK-140: no words on the picture
            self.assertLessEqual(len(p["suggested_title"]), 100)
            self.assertLessEqual(len(p["alt_text"]), 500)
            self.assertIn("not a photo", p["provenance"])
            self.assertTrue((self.man.parent / p["path"]).exists())

    def test_no_title_band_the_coloured_page_fills_the_pin(self):
        """AK-140: the AI editor withdrew pins for a slide-style band and a table mockup."""
        import brand_palette as BP
        im = np.asarray(Image.open(self.man.parent / self.pins[0]["path"]).convert("RGB")).astype(np.float32)
        sat = im.max(-1) - im.min(-1)
        rows = ((sat > 22) | (im.mean(-1) < 110)).mean(1)    # the drawing: colour or ink
        top, bottom = int(np.argmax(rows > 0.02)), len(rows) - int(np.argmax(rows[::-1] > 0.02))
        self.assertLess(top, 150)                         # the page starts near the top: no band over it
        band = im[:max(1, top - 2)]
        self.assertLess(float(np.ptp(band.mean(-1))), 60)  # above it only paper: no text, no coloured strip
        self.assertGreater(bottom - top, 1200)            # the page fills the pin height
        self.assertGreater(float((sat > 22).mean()), 0.3)
        self.assertTrue(all(BP.look_ok(p) for p in self.pins))

    def test_second_run_makes_nothing_new_and_free_adds_a_free_headline(self):
        rc, out = run_main(self.args)
        self.assertEqual(rc, 0)
        self.assertIn("2 in the current look kept, 0 made", out)
        rc, out = run_main(self.args[:-1] + ["3", "--free-page"])
        self.assertEqual(rc, 0)
        self.assertIn("Free cottagecore coloring page", out)

    def test_director_plans_search_pins_and_survives_them(self):
        import datetime as dt
        b = D.build_brief(self.m, CONCEPT, dt.date(2026, 11, 20), {}, 7)
        used = [s for s in b["slots"] if s["asset_template"] == S.TEMPLATE]
        self.assertEqual(len(used), 2)
        self.assertTrue(all(s["platform"] == "pinterest" for s in used))


if __name__ == "__main__":
    unittest.main()
