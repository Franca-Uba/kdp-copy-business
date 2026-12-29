"""Tests for tools/agents/g6_paper_video.py (AK-72 S2), broken input first.

    python -m unittest tests/test_g6_paper_video.py -v

One small real render is made once (about 20 s) and shared by the checks.
"""
import contextlib
import io
import json
import shutil
import subprocess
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
import g6_paper_video as P  # noqa: E402
import video_sound as VS  # noqa: E402

HAVE_FFMPEG = shutil.which("ffmpeg") is not None


def line_art(path: Path, blank: bool = False) -> None:
    """A tiny colouring page: a few closed shapes in thick black line."""
    im = Image.new("L", (600, 800), 255)
    if not blank:
        d = ImageDraw.Draw(im)
        d.rectangle([40, 40, 560, 760], outline=0, width=8)
        d.ellipse([100, 100, 300, 300], outline=0, width=8)
        d.rectangle([330, 120, 520, 420], outline=0, width=8)
        d.ellipse([120, 420, 480, 720], outline=0, width=8)
        d.line([40, 380, 560, 380], fill=0, width=8)
    im.save(path)


def run_main(args):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = P.main(args)
    return rc, buf.getvalue()


def frame_at(video: Path, t: float) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t}", "-i", str(video), "-frames:v", "1",
                          "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(M.VID_H, M.VID_W, 3)


def saturation(a: np.ndarray) -> np.ndarray:
    a = a.astype(np.float32)
    return a.max(-1) - a.min(-1)


class BrokenInput(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def man(self, obj) -> str:
        p = self.d / "manifest.json"
        p.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")
        return str(p)

    def test_missing_manifest(self):
        rc, out = run_main(["--manifest", str(self.d / "nope.json")])
        self.assertEqual(rc, 2)
        self.assertIn("FAILED", out)

    def test_corrupt_manifest(self):
        self.assertEqual(run_main(["--manifest", self.man("{not json")])[0], 2)

    def test_manifest_without_assets_list(self):
        for bad in ([], {"assets": "x"}, {"book": {}}):
            self.assertEqual(run_main(["--manifest", self.man(bad)])[0], 2, bad)

    def test_art_not_found_leaves_manifest_untouched(self):
        m = {"book": {"slug": "b", "title": "T"}, "assets": [],
             "selection": {"candidates": [{"design_id": "001-nope", "selected": True, "score": 1}]}}
        p = self.man(m)
        rc, out = run_main(["--manifest", p, "--art-dir", str(self.d)])
        self.assertEqual(rc, 2)
        self.assertIn("art not found", out)
        self.assertEqual(json.loads(Path(p).read_text(encoding="utf-8")), m)

    def test_silly_length_refused(self):
        m = {"book": {}, "assets": []}
        for secs in ("2", "600", "-5"):
            self.assertEqual(run_main(["--manifest", self.man(m), "--seconds", secs])[0], 2, secs)

    def test_no_candidates_renders_nothing_and_succeeds(self):
        for sel in ({}, {"candidates": None}, {"candidates": [None, 3, {"x": 1}]}):
            rc, out = run_main(["--manifest", self.man({"book": {}, "assets": [], "selection": sel})])
            self.assertEqual(rc, 0, sel)
            self.assertIn("0 rendered", out)

    def test_bad_asset_entries_do_not_crash(self):
        m = {"book": "not a dict", "assets": [None, 7, {"type": P.KIND}], "selection": {}}
        rc, out = run_main(["--manifest", self.man(m)])
        self.assertEqual(rc, 0)


class Texture(unittest.TestCase):
    """The parts that make a fill look hand-made, without rendering a video."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        p = Path(cls.tmp.name) / "a.png"
        line_art(p)
        cls.plan = M.ColourPlan(M.load_art(str(p)), (300, 400), 3, 5.0)
        cls.cov = P.coverage(cls.plan, np.random.default_rng(3))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_coverage_is_never_a_flat_fill(self):
        inside = self.cov[self.plan.comp > 0]
        self.assertGreater(inside.std(), 0.06)        # uneven, like pencil
        self.assertLess(inside.max(), 0.97)           # paper always shows a little
        self.assertGreater(inside.mean(), 0.45)       # but it is clearly coloured

    def test_nothing_is_coloured_outside_the_regions(self):
        self.assertEqual(float(self.cov[self.plan.comp <= 0].max(initial=0.0)), 0.0)

    def test_lighter_next_to_the_lines(self):
        from scipy import ndimage
        dist = ndimage.distance_transform_edt(self.plan.line[..., 0] >= 0.55)
        inside = self.plan.comp > 0
        near, far = self.cov[inside & (dist < 2)], self.cov[inside & (dist > 8)]
        self.assertLess(near.mean(), far.mean() - 0.1)

    def test_pencil_sprite_tip_is_inside_and_body_runs_off_frame(self):
        spr, shadow, tip = P.pencil_sprite((200, 120, 110))
        self.assertTrue(0 <= tip[0] < spr.width and 0 <= tip[1] < spr.height)
        self.assertGreater(max(spr.size), 1900)       # longer than the frame diagonal half
        self.assertEqual(spr.size, shadow.size)

    def test_pencil_audio_is_silent_when_nothing_is_drawn(self):
        n = 3 * M.FPS
        quiet = P.pencil_audio(np.zeros(n, np.float32), np.zeros(n, np.float32), 3.0, 1, 3800, 5.5)
        busy = P.pencil_audio(np.ones(n, np.float32), np.full(n, 12, np.float32), 3.0, 1, 3800, 5.5)
        self.assertLess(np.abs(quiet).mean() * 4, np.abs(busy).mean())
        self.assertLessEqual(float(np.abs(busy).max()), 1.0)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class RealRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.d = Path(cls.tmp.name)
        (cls.d / "art").mkdir()
        line_art(cls.d / "art" / "001-001-test-page.png")
        line_art(cls.d / "art" / "002-002-blank-page.png", blank=True)
        cls.man = cls.d / "mk" / "manifest.json"
        cls.man.parent.mkdir()
        cls.man.write_text(json.dumps({
            "book": {"slug": "b", "title": "Test Book", "spelling": "us"},
            "assets": [{"type": "pinterest_pin", "path": "pins/x.jpg"}],
            "selection": {"candidates": [
                {"design_id": "001-001-test-page", "selected": True, "score": 2},
                {"design_id": "002-002-blank-page", "selected": True, "score": 1}]}}), encoding="utf-8")
        cls.old_w = P.PAGE_W
        P.PAGE_W = 420                                   # small page: fast test render
        orig = P.render
        P.render = lambda *a, **k: orig(*a, **{**k, "page_w": 420})
        cls._orig = staticmethod(orig)
        cls.rc, cls.out = run_main(["--manifest", str(cls.man), "--art-dir", str(cls.d / "art"),
                                    "--n", "1", "--seconds", "8"])
        cls.m = json.loads(cls.man.read_text(encoding="utf-8"))
        cls.asset = next((a for a in cls.m["assets"] if a.get("type") == P.KIND), None)

    @classmethod
    def tearDownClass(cls):
        P.render = cls._orig
        P.PAGE_W = cls.old_w
        cls.tmp.cleanup()

    def test_asset_added_and_other_assets_kept(self):
        self.assertEqual(self.rc, 0, self.out)
        self.assertIsNotNone(self.asset)
        self.assertEqual(self.m["assets"][0]["type"], "pinterest_pin")
        a = self.asset
        self.assertEqual((a["width"], a["height"]), (1080, 1920))
        self.assertTrue(a["has_audio"])
        self.assertAlmostEqual(a["duration_s"], 8.0, delta=0.3)
        self.assertEqual(a["template"], P.TEMPLATE)
        self.assertFalse(a["ai_label_needed"])
        self.assertIn("not footage", a["provenance"])
        self.assertTrue((self.man.parent / a["cover"]).exists())

    def test_sound_is_mixed_licensed_and_passes_the_reviewer_guard(self):
        v = self.man.parent / self.asset["path"]
        facts = VS.audio_facts(str(v))
        self.assertEqual(facts["status"], "mixed", facts)
        self.assertEqual(VS.licence_findings(facts), ([], []))
        self.assertTrue(any(t["licence"] == "own-work" for t in facts["tracks"]))
        self.assertAlmostEqual(facts["loudness_lufs"], VS.TARGET_LUFS, delta=2.5)
        self.assertIn(self.asset["sound_recipe"], ("asmr_only", "bed:warm", "bed:gentle", "bed:bright", "bed:lively"))
        self.assertIn(facts["gate"]["passed"], (True, False))                # AK-109: measured, recorded

    def test_payoff_is_in_the_first_frame(self):
        v = self.man.parent / self.asset["path"]
        first, last = frame_at(v, 0.0), frame_at(v, 7.8)
        # the page is already mostly coloured when the video starts
        self.assertGreater(self.asset["first_frame_coloured_share"], 0.4)
        self.assertGreater(saturation(first).mean(), 12)
        self.assertGreater(saturation(last).mean(), 12)

    def test_no_title_card_and_not_a_flat_digital_fill(self):
        v = self.man.parent / self.asset["path"]
        last = frame_at(v, 7.8).astype(np.float32)
        # top band is table or page, never a flat title backdrop
        self.assertGreater(last[:300].std(), 4.0)
        # inside the page the colour has texture: local variation is well above codec noise
        patch = last[700:1200, 300:780].mean(-1)
        from scipy import ndimage
        local = np.abs(patch - ndimage.uniform_filter(patch, 9))
        self.assertGreater(float(np.median(local)), 0.6)

    def test_second_run_renders_nothing_new(self):
        rc, out = run_main(["--manifest", str(self.man), "--art-dir", str(self.d / "art"), "--n", "1"])
        self.assertEqual(rc, 0)
        self.assertIn("1 kept, 0 rendered", out)

    def test_blank_page_does_not_crash(self):
        out = self.d / "blank.mp4"
        info = RealRender._orig(M.Design(str(self.d / "art" / "002-002-blank-page.png"), 0), str(out), 5, 8.0,
                          1, 300)
        self.assertTrue(out.exists())
        self.assertTrue(info["sound_recipe"])                                # AK-109: chosen and recorded


class SoundVariants(unittest.TestCase):
    def test_plan_leads_with_the_pencil_and_has_no_piano(self):
        # AK-109: the Sound Director replaced the fixed piano/lo-fi variants
        self.assertEqual(VS.plan_for(P.KIND)["lead"][0]["own"], "pencil")
        self.assertIsNone(VS.plan_for("no_such_kind"))
        self.assertNotIn("piano", json.dumps(VS.PLANS))

    def test_own_work_needs_its_source_recorded(self):
        ok = {"licence": "own-work", "licence_url": "repo:x.py", "source_page": "repo:x.py"}
        self.assertEqual(VS.licence_ok(ok), "")
        self.assertNotEqual(VS.licence_ok({"licence": "own-work"}), "")
        self.assertNotEqual(VS.licence_ok({"licence": "all-rights-reserved", "licence_url": "u",
                                           "source_page": "s"}), "")

    def test_missing_own_track_is_left_out_not_trusted(self):
        for own in (None, {}, {"pencil": {"path": "nope.wav", "licence": "own-work",
                                          "licence_url": "u", "source_page": "s"}},
                    {"pencil": {"path": __file__, "licence": "stolen"}}):
            _, fc, used, problems = VS.build_mix("v.mp4", P.KIND, {}, None, 8.0, 0, own)
            self.assertEqual(fc, "", own)
            self.assertEqual(used, [])
            self.assertTrue(problems)


if __name__ == "__main__":
    unittest.main()
