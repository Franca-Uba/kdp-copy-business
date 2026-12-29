"""G4 Art Generator tests. Offline: placeholder route and synthetic pages only.

Run: python -m unittest tests/test_g4_art_generator.py
"""
import json
import os
import sys
import tempfile
import unittest

import numpy as np
from PIL import Image, ImageDraw

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools", "agents"))
import g4_art_generator as g4  # noqa: E402
import image_backends as ib  # noqa: E402


def line_page(w=768, h=1024, stroke=8, seed=0):
    """A clean bold-line drawing: what a good page looks like."""
    rnd = np.random.RandomState(seed)
    im = Image.new("L", (w, h), 255)
    d = ImageDraw.Draw(im)
    for _ in range(7):
        x0, y0 = rnd.randint(60, w // 2), rnd.randint(60, h // 2)
        d.ellipse([x0, y0, x0 + rnd.randint(120, 300), y0 + rnd.randint(120, 300)], outline=0, width=stroke)
    d.line([80, h - 200, w - 80, h - 220], fill=0, width=stroke)
    return im


class Preflight(unittest.TestCase):
    def test_good_page_passes(self):
        m = g4.preflight(line_page())
        self.assertEqual(m["problems"], [], m)

    def test_blank_page(self):
        m = g4.preflight(Image.new("L", (768, 1024), 255))
        self.assertTrue(any("blank" in p for p in m["problems"]))

    def test_black_page(self):
        m = g4.preflight(Image.new("L", (768, 1024), 0))
        self.assertTrue(any("too much ink" in p for p in m["problems"]))
        self.assertTrue(any("fills" in p for p in m["problems"]))

    def test_grey_shading(self):
        a = np.asarray(line_page()).copy()
        a[a > 200] = 150
        m = g4.preflight(Image.fromarray(a))
        self.assertTrue(any("shading" in p for p in m["problems"]))

    def test_solid_fill(self):
        im = line_page()
        ImageDraw.Draw(im).ellipse([200, 300, 520, 650], fill=0)
        m = g4.preflight(im)
        self.assertTrue(any("fills" in p for p in m["problems"]))

    def test_self_drawn_frame(self):
        im = line_page()
        ImageDraw.Draw(im).rectangle([5, 5, 762, 1018], outline=0, width=10)
        m = g4.preflight(im)
        self.assertTrue(any("frame" in p for p in m["problems"]))

    def test_tiny_and_wrong_shape(self):
        m = g4.preflight(line_page(300, 300, 3))
        self.assertTrue(any("too small" in p for p in m["problems"]))
        self.assertTrue(any("not 3:4" in p for p in m["problems"]))

    def test_specks(self):
        a = np.asarray(line_page()).copy()
        rnd = np.random.RandomState(1)
        ys, xs = rnd.randint(0, 1024, 600), rnd.randint(0, 768, 600)
        a[ys, xs] = 0
        m = g4.preflight(Image.fromarray(a))
        self.assertTrue(any("specks" in p for p in m["problems"]))

    def test_thin_hairlines(self):
        m = g4.preflight(line_page(stroke=1))
        self.assertTrue(any("line weight" in p or "blank" in p for p in m["problems"]))


class Duplicates(unittest.TestCase):
    def test_copy_and_mirror_are_duplicates(self):
        a, b = g4.preflight(line_page(seed=3)), g4.preflight(line_page(seed=3).transpose(Image.FLIP_LEFT_RIGHT))
        self.assertIsNotNone(g4.nearest_duplicate(a, {"p1": a["dhash"]}))
        self.assertIsNotNone(g4.nearest_duplicate(b, {"p1": a["dhash"]}))

    def test_different_pages_are_not(self):
        a, b = g4.preflight(line_page(seed=3)), g4.preflight(line_page(seed=9))
        self.assertIsNone(g4.nearest_duplicate(b, {"p1": a["dhash"]}))


class Clean(unittest.TestCase):
    def test_print_size_and_never_cropped(self):
        im = Image.new("L", (1024, 1024), 255)              # square, e.g. Cloudflare
        ImageDraw.Draw(im).rectangle([0, 400, 1023, 600], outline=0, width=12)
        out = g4.clean(im)
        self.assertEqual(out.size, (g4.ART_W, g4.ART_H))
        a = np.asarray(out)
        # the shape reached both side edges: letterboxed top/bottom, not cropped
        self.assertLess(a[:, :20].min(), 128)
        self.assertLess(a[:, -20:].min(), 128)
        self.assertEqual(a[:200].min(), 255)               # padding is paper white

    def test_specks_removed(self):
        im = line_page(960, 1280)
        a = np.asarray(im).copy()
        a[50, 50] = 0
        out = np.asarray(g4.clean(Image.fromarray(a)))
        self.assertEqual(out[100:130, 100:130].min(), 255)


class Scenes(unittest.TestCase):
    def test_empty(self):
        with self.assertRaises(ValueError):
            g4.load_scenes({}, None)

    def test_duplicates(self):
        with self.assertRaises(ValueError):
            g4.load_scenes({"scenes": ["A teapot", "a  teapot!"]}, None)

    def test_ip_and_health_words(self):
        with self.assertRaises(ValueError):
            g4.load_scenes({"scenes": ["Mickey in a kitchen"]}, None)
        with self.assertRaises(ValueError):
            g4.load_scenes({"scenes": ["a kitchen that heals"]}, None)

    def test_real_scene_list(self):
        s = g4.load_scenes({}, os.path.join(ROOT, "examples", "scenes_cottagecore.txt"))
        self.assertGreaterEqual(len(s), 50)


class Run(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.concept = os.path.join(self.d, "c.json")
        with open(self.concept, "w") as fh:
            json.dump({"title": "Test Book", "scenes": ["a teapot", "a loaf of bread", "a cat on a rug"]}, fh)

    def tearDown(self):
        self.tmp.cleanup()

    def args(self, *extra):
        return ["run", "--concept", self.concept, "--book-id", "t", "--out",
                os.path.join(self.d, "art"), "--state-dir", os.path.join(self.d, "state"), *extra]

    def state(self):
        with open(os.path.join(self.d, "state", "g4_art_generator.json")) as fh:
            return json.load(fh)

    def test_placeholder_run_is_labelled_simulated(self):
        rc = g4.main(self.args("--route", "placeholder"))
        st = self.state()
        self.assertEqual(st["honesty"], "simulated")
        self.assertNotEqual(st["status"], "LIVE")
        with open(os.path.join(self.d, "art", "provenance.jsonl")) as fh:
            prov = [json.loads(x) for x in fh]
        self.assertTrue(all(p["placeholder"] and not p["ai_generated"] for p in prov))
        self.assertEqual(rc, 0 if st["metrics"]["pages_failed"] == 0 else 1)
        self.assertTrue(os.path.exists(os.path.join(self.d, "art", "contact-sheet.png")))
        self.assertFalse([f for f in os.listdir(os.path.join(self.d, "state")) if ".tmp" in f])

    def test_route_down_fails_honestly(self):
        orig = ib.load_env
        ib.load_env = lambda path=None: {}
        try:
            rc = g4.main(self.args("--route", "cloudflare"))
        finally:
            ib.load_env = orig
        st = self.state()
        self.assertEqual(rc, 1)
        self.assertEqual(st["last_result"], "FAILED")
        self.assertEqual(st["metrics"]["pages_ok"], 0)
        self.assertFalse([f for f in os.listdir(os.path.join(self.d, "art")) if f.endswith(".png")
                          and f != "contact-sheet.png"])

    def test_corrupt_concept_refused(self):
        with open(self.concept, "w") as fh:
            fh.write("{not json")
        self.assertEqual(g4.main(self.args("--route", "placeholder")), 2)
        self.assertEqual(self.state()["status"], "WAITING")

    def test_check_reports_unreadable_file(self):
        art = os.path.join(self.d, "chk")
        os.makedirs(art)
        line_page().save(os.path.join(art, "001.png"))
        with open(os.path.join(art, "002.png"), "wb") as fh:
            fh.write(b"not an image")
        self.assertEqual(g4.main(["check", art]), 1)

    def test_blocked_prompt_never_reaches_a_route(self):
        with self.assertRaises(ib.BackendError):
            ib.generate("placeholder", "a cat in the style of Disney", 1, 768, 1024)


class QuotaAndStatus(unittest.TestCase):
    """AK-48: Cloudflare's daily refusal is a quota stop, and status comes from the book folder."""
    CF_429 = ("Cloudflare Workers AI failed: HTTP 429 AiError: AiError: you have used up your daily "
              "free allocation of 10,000 neurons, please upgrade")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_cloudflare_daily_allocation_is_quota(self):
        self.assertTrue(g4.is_quota_error(self.CF_429))
        self.assertFalse(g4.is_quota_error("Cloudflare Workers AI failed: HTTP 500 internal"))
        self.assertFalse(g4.is_quota_error(None))

    def test_quota_wording_names_reset_time(self):
        import datetime as dt
        w = g4.quota_wording(dt.datetime(2026, 11, 9, 23, 0, tzinfo=dt.timezone.utc))
        self.assertEqual(w, "quota used up, resumes after 00:00 UTC (19:00 Toronto)")

    def test_429_during_run_is_waiting_not_route_failure(self):
        concept = os.path.join(self.d, "c.json")
        with open(concept, "w") as fh:
            json.dump({"title": "T", "scenes": ["a teapot", "a cat", "a kettle"]}, fh)
        orig_gen, orig_env = ib.generate, ib.load_env
        ib.load_env = lambda path=None: {}

        def refuse(*a, **k):
            raise ib.BackendError(self.CF_429)
        ib.generate = refuse
        try:
            g4.main(["run", "--concept", concept, "--book-id", "t", "--out", os.path.join(self.d, "art"),
                     "--state-dir", os.path.join(self.d, "state"), "--route", "cloudflare"])
        finally:
            ib.generate, ib.load_env = orig_gen, orig_env
        with open(os.path.join(self.d, "state", "g4_art_generator.json")) as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "WAITING")
        self.assertIn("quota used up, resumes after 00:00 UTC", st["reason"])
        with open(os.path.join(self.d, "art", "report.json")) as fh:
            self.assertTrue(json.load(fh)["stopped_by_quota"])

    def _book(self, report, used=0, handoff=False):
        book = os.path.join(self.d, "book")
        os.makedirs(os.path.join(book, "art"), exist_ok=True)
        with open(os.path.join(book, "art", "report.json"), "w") as fh:
            fh.write(report if isinstance(report, str) else json.dumps(report))
        with open(os.path.join(book, "concept.json"), "w") as fh:
            json.dump({"title": "Cottagecore Kitchen"}, fh)
        if used:
            os.makedirs(os.path.join(book, "final-art"), exist_ok=True)
            for i in range(used):
                open(os.path.join(book, "final-art", f"{i:03d}.png"), "wb").close()
        if handoff:
            os.makedirs(os.path.join(book, "handoff"), exist_ok=True)
            open(os.path.join(book, "handoff", "interior.pdf"), "wb").close()
        return book

    def _status(self, book):
        rc = g4.main(["status", "--book-dir", book, "--state-dir", os.path.join(self.d, "state")])
        with open(os.path.join(self.d, "state", "g4_art_generator.json")) as fh:
            return rc, json.load(fh)

    def test_finished_book_is_live_with_pages_used(self):
        rc, st = self._status(self._book({"requested": 55, "ok": 54, "failed": 1, "route": "cloudflare"},
                                         used=52, handoff=True))
        self.assertEqual((rc, st["status"]), (0, "LIVE"))
        self.assertIn("art done, 52 designs used", st["reason"])
        self.assertEqual(st["metrics"]["pages_used_in_book"], 52)

    def test_unfinished_quota_stop_is_waiting(self):
        rc, st = self._status(self._book({"requested": 55, "ok": 30, "stopped_by_quota": True}))
        self.assertEqual(st["status"], "WAITING")
        self.assertIn("resumes after 00:00 UTC", st["reason"])

    def test_missing_report_is_not_live(self):
        book = os.path.join(self.d, "empty")
        os.makedirs(book)
        rc, st = self._status(book)
        self.assertEqual((rc, st["status"]), (2, "WAITING"))

    def test_corrupt_report_is_not_live(self):
        rc, st = self._status(self._book("{broken", used=52, handoff=True))
        self.assertEqual((rc, st["status"]), (2, "WAITING"))
        rc, st = self._status(self._book("[1, 2]", used=52, handoff=True))
        self.assertEqual((rc, st["status"]), (2, "WAITING"))


if __name__ == "__main__":
    unittest.main()
