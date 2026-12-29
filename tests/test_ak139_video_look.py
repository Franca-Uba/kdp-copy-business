"""AK-139: every marker/bloom post was held for "a pure flat fill" and Toadstool's for "V5: no ending".

Causes fixed, each tried here against broken input:
  * the AK-102 fill texture was too faint to survive H.264 (measured 0.24, floor 0.60);
  * the feels-human check read the V5 ending card (flat ask pill + the book's cover), not the page;
  * g6_video_finish needed cover/*final*.png; Toadstool's cover is named in concept.json only,
    so no Toadstool video was ever cut; one unreadable clip also aborted a whole book's cuts;
  * an uncut post was never cut again; old flat clips were still planned;
  * the writer put #cottagecore on every book.

Run from tests/:  python -m unittest test_ak139_video_look
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import datetime as dt
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tools" / "agents"))
import brand_palette as BP  # noqa: E402
import marketing_assets as M  # noqa: E402
import g6_feels_human as FH  # noqa: E402
import g6_video_finish as F  # noqa: E402
import g6_content_reviewer as R  # noqa: E402
import g6_content_writer as W  # noqa: E402
import g6_creative_director as D  # noqa: E402
import g6_golive as G  # noqa: E402

HAVE_FFMPEG = shutil.which("ffmpeg") is not None
VW, VH = 1080, 1920


def line_page(size=(540, 700)) -> Image.Image:
    """Synthetic line art: a grid of thick closed shapes."""
    im = Image.new("L", size, 255)
    d = ImageDraw.Draw(im)
    w, h = size
    for k in range(4):
        for j in range(3):
            x0, y0 = 20 + j * (w - 40) // 3, 20 + k * (h - 40) // 4
            d.rectangle((x0, y0, x0 + (w - 40) // 3 - 8, y0 + (h - 40) // 4 - 8), outline=0, width=6)
            d.ellipse((x0 + 25, y0 + 25, x0 + 90, y0 + 90), outline=0, width=6)
    return im


def page_frames(textured: bool) -> np.ndarray:
    """The finished page (as the renderers make it) on a 1080x1920 frame."""
    art = line_page()
    plan = M.ColourPlan(art, (980, 1270), 7, 4.0)
    fin = plan.final() if textured else (plan.colour_of[plan.comp] * plan.line).astype(np.uint8)
    frame = np.full((VH, VW, 3), 250, np.uint8)
    frame[300:300 + 1270, 50:50 + 980] = fin
    return frame


def encode(path: Path, frames: list[np.ndarray], fps: int = 5) -> None:
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
                          "-s", f"{VW}x{VH}", "-r", str(fps), "-i", "-", "-pix_fmt", "yuv420p",
                          "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", str(path)],
                         stdin=subprocess.PIPE)
    for f in frames:
        p.stdin.write(np.ascontiguousarray(f, np.uint8).tobytes())
    p.stdin.close()
    p.wait()


def flat_cover() -> Image.Image:
    im = Image.new("RGB", (510, 660), (240, 236, 220))
    d = ImageDraw.Draw(im)
    d.rectangle((0, 380, 510, 660), fill=(70, 150, 100))          # a big flat green hill
    d.ellipse((120, 120, 390, 360), fill=(229, 72, 56))           # a big flat red cap
    return im


class Texture(unittest.TestCase):
    def test_fill_has_marker_texture_and_unfilled_stays_white(self):
        comp = np.zeros((200, 300), np.int32)
        comp[20:180, 20:140], comp[20:180, 160:280] = 1, 2
        line = np.full((200, 300), 255.0)
        colours = np.array([[255, 255, 255], [66, 124, 214], [247, 171, 32]], np.float32)
        f = M.textured_fill(colours, comp, line, np.array([0, 0.3, 1.2]), 8.0, 1)
        inside = f[40:160, 40:120].mean(-1)
        self.assertGreater(inside.std(), 6.0)              # AK-102's version: about 2
        self.assertTrue((f[comp == 0] == 255).all())       # paper is not textured into grey
        self.assertLessEqual(f.max(), 255)

    def test_textures_differ_between_seeds_but_repeat_for_one_seed(self):
        comp = np.ones((60, 80), np.int32)
        a = M.marker_texture(comp, np.full((60, 80), 255.0), np.array([0, 0.5]), 6.0, 3)
        b = M.marker_texture(comp, np.full((60, 80), 255.0), np.array([0, 0.5]), 6.0, 3)
        c = M.marker_texture(comp, np.full((60, 80), 255.0), np.array([0, 0.5]), 6.0, 4)
        self.assertTrue(np.array_equal(a, b))
        self.assertFalse(np.array_equal(a, c))

    def test_ending_seconds_agree(self):
        self.assertEqual(FH.ENDING_S, F.END_SECONDS)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class FlatFillAndEnding(unittest.TestCase):
    """Real renders' fill, real ending card, real encoder settings."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.d = Path(cls.tmp.name)
        tex, flat = page_frames(True), page_frames(False)
        card = np.asarray(F.end_card(Image.fromarray(tex), flat_cover(), "Link in profile", VW, VH).convert("RGB"))
        flat_card = np.asarray(F.end_card(Image.fromarray(flat), flat_cover(), "Link in profile", VW, VH).convert("RGB"))
        encode(cls.d / "textured_end.mp4", [tex] * 15 + [card] * 8)
        encode(cls.d / "flat_end.mp4", [flat] * 15 + [flat_card] * 8)
        encode(cls.d / "flat.mp4", [flat] * 15)
        encode(cls.d / "textured.mp4", [tex] * 15)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def fh(self, name, ending=True):
        post = {"text": "ok", "platform": "pinterest"} | ({"finish": {"ending": "finished page + real cover"}}
                                                         if ending else {})
        return FH.check(post, str(self.d / name))

    def test_flat_fill_clip_is_blocked(self):
        r = self.fh("flat.mp4", ending=False)
        self.assertEqual(r["verdict"], "blocked")
        self.assertTrue(any("flat fill" in w for w in r["failed"]), r)

    def test_flat_fill_clip_with_an_ending_is_still_blocked(self):
        """The fix reads the page before the ending card; that must not let a flat clip through."""
        r = self.fh("flat_end.mp4")
        self.assertTrue(any("flat fill" in w for w in r["failed"]), r)

    def test_textured_fill_passes_with_and_without_ending(self):
        self.assertNotIn("flat_fill", {c["id"] for c in self.fh("textured.mp4", False)["checks"] if not c["ok"]})
        r = self.fh("textured_end.mp4")
        self.assertNotIn("flat_fill", {c["id"] for c in r["checks"] if not c["ok"]}, r)

    def test_the_ending_card_itself_reads_flat(self):
        """Why the check must skip it: pill + cover are flat graphics by design (V5)."""
        m = FH.measure_video(str(self.d / "textured_end.mp4"))
        self.assertLess(m["fill_texture"], FH.FLAT_FILL)
        m = FH.measure_video(str(self.d / "textured_end.mp4"), FH.ENDING_S)
        self.assertGreaterEqual(m["fill_texture"], FH.FLAT_FILL)

    def test_clip_with_no_ending_is_sent_back_v5(self):
        why = R.video_shape({"date": "2026-11-26"}, str(self.d / "textured.mp4"))
        self.assertTrue(any(w.startswith("V5: no ending") for w in why), why)
        why = R.video_shape({"date": "2026-11-26", "finish": {"ending": "finished page + real cover"}},
                            str(self.d / "textured_end.mp4"))
        self.assertFalse(any(w.startswith("V5") for w in why), why)


class Cover(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.b = Path(self.tmp.name)
        (self.b / "cover").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_concept_cover_file_is_used(self):
        flat_cover().save(self.b / "cover" / "cover-option-B.png")
        flat_cover().save(self.b / "cover" / "cover-option-A.png")
        (self.b / "concept.json").write_text(json.dumps({"cover_file": "cover/cover-option-B.png"}))
        self.assertTrue(F.find_cover(str(self.b)).endswith("cover-option-B.png"))

    def test_final_file_still_works_without_concept(self):
        flat_cover().save(self.b / "cover" / "cover-final-option-C.png")
        self.assertTrue(F.find_cover(str(self.b)).endswith("cover-final-option-C.png"))

    def test_broken_inputs_raise_finish_error(self):
        (self.b / "concept.json").write_text("{not json")
        with self.assertRaises(F.FinishError):
            F.find_cover(str(self.b))
        (self.b / "concept.json").write_text(json.dumps({"cover_file": "cover/gone.png"}))
        with self.assertRaises(F.FinishError):
            F.find_cover(str(self.b))
        (self.b / "concept.json").write_text(json.dumps({"cover_file": "cover/c.png"}))
        (self.b / "cover" / "c.png").write_bytes(b"not an image")
        with self.assertRaises(F.FinishError):
            F.find_cover(str(self.b))


class FinishKeepsGoing(unittest.TestCase):
    def test_one_unreadable_clip_does_not_stop_the_others_and_is_not_withdrawn(self):
        with tempfile.TemporaryDirectory() as t:
            b = Path(t)
            (b / "cover").mkdir()
            flat_cover().save(b / "cover" / "cover-final.png")
            mk = b / "marketing"
            (mk / "video").mkdir(parents=True)
            (mk / "video" / "bad.mp4").write_bytes(b"not a video")
            man = {"assets": [{"variant_id": "v-bad", "type": "video_marker", "path": "video/bad.mp4",
                               **BP.look_stamp("video_marker")}]}
            (mk / "manifest.json").write_text(json.dumps(man))
            posts = {"posts": [
                {"post_id": "a", "platform": "tiktok", "date": "2026-11-26", "asset_variant_id": "v-bad",
                 "hook": "Color with me"},
                {"post_id": "old", "platform": "tiktok", "date": "2026-11-20", "asset_variant_id": "v-bad",
                 "hook": "Color with me"}]}
            (mk / "posts.json").write_text(json.dumps(posts))
            orig = F.finish_clip
            F.finish_clip = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ffprobe could not read"))
            orig_rs = F.VS.needs_resound
            F.VS.needs_resound = lambda clip: ""
            try:
                r = F.finish_posts(str(mk / "posts.json"), str(mk / "manifest.json"), only_from="2026-11-24")
            finally:
                F.finish_clip, F.VS.needs_resound = orig, orig_rs
            doc = json.loads((mk / "posts.json").read_text())
            a = next(p for p in doc["posts"] if p["post_id"] == "a")
            self.assertEqual([x["post_id"] for x in r["not_cut"]], ["a"])     # the past day is skipped
            self.assertNotEqual(a.get("status"), "withdrawn")
            self.assertIn("finish_error", a["checks"])
            self.assertNotIn("finish", a)


class CutOpeningMustPassTheReviewer(unittest.TestCase):
    """Dry run 23 Nov: 2 new marker cuts opened on mostly uncoloured paper / a cream strip and were sent
    back. The cutter now tries later start points until the reviewer's first-frame checks pass."""

    def run_cut(self, verdicts):
        seen = []
        saved = (F.M.probe, F.first_motion, F.first_motion_at, F._cut, F.opening_feels_human, F.VS.cut_sound)
        F.M.probe = lambda p: {"width": 1080, "height": 1920, "duration": 32.0, "has_audio": True}
        F.first_motion = lambda p: 0.5
        F.first_motion_at = lambda p, at: at
        F._cut = lambda base, out, plat, hook, fin, cov, cut, ss, span, W, H, a, segs=None: (
            seen.append(ss) or {"path": out, "opening": {"ok": True}})
        F.opening_feels_human = lambda p, plat: verdicts[min(len(seen), len(verdicts)) - 1]
        F.VS.cut_sound = lambda *a, **k: {"status": "mixed", "gate": {"passed": True, "failed": []}}
        try:
            with tempfile.TemporaryDirectory() as t:
                cov = os.path.join(t, "c.png")
                flat_cover().save(cov)
                base = os.path.join(t, "b.mp4")
                Path(base).write_bytes(b"x")
                return F.finish_clip(base, os.path.join(t, "o.mp4"), "instagram", "Color with me",
                                     flat_cover(), cov), seen
        finally:
            (F.M.probe, F.first_motion, F.first_motion_at, F._cut, F.opening_feels_human, F.VS.cut_sound) = saved

    def test_band_on_first_try_is_recut_later(self):
        info, seen = self.run_cut([["a flat slide-style band"], []])
        self.assertEqual(info["tries"], 2)
        self.assertGreater(seen[1], seen[0])

    def test_never_passing_is_a_failed_cut_not_a_bad_post(self):
        with self.assertRaises(F.FinishError):
            self.run_cut([["opens on an uncoloured page"]])


class Looks(unittest.TestCase):
    def test_fill_formats_need_the_textured_look(self):
        self.assertFalse(BP.look_ok({"type": "video_marker", "look": "ak102/1"}))
        self.assertFalse(BP.look_ok({"type": "video_bloom", "look": None, "fill_look": BP.FILL_LOOK}))
        self.assertTrue(BP.look_ok({"type": "video_bloom", **BP.look_stamp("video_bloom")}))
        self.assertEqual(BP.look_stamp("video_marker")["look"], "ak102/1")   # code before AK-139 still plans it
        self.assertTrue(BP.look_ok({"type": "video_flipthrough", "look": BP.LOOK}))   # line art: unchanged
        self.assertFalse(BP.look_ok(None))

    def test_planner_skips_old_flat_marker_clips(self):
        old = {"variant_id": "m1", "type": "video_marker", "template": "marker_closeup", "look": "ak102/1"}
        new = {"variant_id": "m2", "type": "video_marker", "template": "marker_closeup", **BP.look_stamp("video_marker")}
        keep, skipped = D.format_rules([old, new], dt.date(2026, 11, 25))
        self.assertEqual([a["variant_id"] for a in keep], ["m2"])
        self.assertIn("AK-139", skipped[0]["why"])


class GoLiveRetriesCuts(unittest.TestCase):
    def run_with(self, posts, look=BP.FILL_LOOK):
        stamp = {"look": "ak102/1", "fill_look": look}
        with tempfile.TemporaryDirectory() as t:
            pp, mp = os.path.join(t, "posts.json"), os.path.join(t, "manifest.json")
            Path(pp).write_text(json.dumps({"posts": posts}))
            Path(mp).write_text(json.dumps({"assets": [{"variant_id": "v", "type": "video_bloom", **stamp}]}))
            calls = []

            def runner(cmd, **kw):
                calls.append(cmd)
                return type("R", (), {"returncode": 0, "stdout": "video cuts: 1 finished", "stderr": ""})()
            rec = G.cut_missing(t, {"posts": pp, "manifest": mp}, dt.date(2026, 11, 24), runner)
            return rec, calls

    def test_uncut_upcoming_post_is_cut(self):
        rec, calls = self.run_with([{"post_id": "x", "date": "2026-11-25", "asset_variant_id": "v"}])
        self.assertEqual(rec["needed"], 1)
        self.assertIn("--from", calls[0])
        self.assertEqual(calls[0][calls[0].index("--from") + 1], "2026-11-24")

    def test_nothing_to_do(self):
        for posts, look in (([{"post_id": "x", "date": "2026-11-25", "asset_variant_id": "v", "finish": {"ending": 1}}], BP.FILL_LOOK),
                            ([{"post_id": "x", "date": "2026-11-20", "asset_variant_id": "v"}], BP.FILL_LOOK),
                            ([{"post_id": "x", "date": "2026-11-25", "asset_variant_id": "v", "status": "withdrawn"}], BP.FILL_LOOK),
                            ([{"post_id": "x", "date": "2026-11-25", "asset_variant_id": "v"}], "ak102/1"),
                            ([None, 3, {"post_id": "y"}], BP.FILL_LOOK)):
            rec, calls = self.run_with(posts, look)
            self.assertEqual((rec["needed"], calls), (0, []), posts)

    def test_runner_failure_is_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as t:
            pp, mp = os.path.join(t, "posts.json"), os.path.join(t, "manifest.json")
            Path(pp).write_text(json.dumps({"posts": [{"post_id": "x", "date": "2026-11-25", "asset_variant_id": "v"}]}))
            Path(mp).write_text(json.dumps({"assets": [{"variant_id": "v", "type": "video_bloom", **BP.look_stamp("video_marker")}]}))

            def boom(cmd, **kw):
                raise subprocess.TimeoutExpired(cmd, 900)
            rec = G.cut_missing(t, {"posts": pp, "manifest": mp}, dt.date(2026, 11, 24), boom)
            self.assertIsNone(rec["rc"])
            self.assertIn("TimeoutExpired", rec["said"][0])


class BloomFileNames(unittest.TestCase):
    def test_a_new_bloom_never_overwrites_an_older_clips_file(self):
        """23 Nov live re-render: bloom_03_019... was reused, so an old manifest entry pointed at the new
        file. The new clip must get a free name."""
        import g6_bloom_video as B
        with tempfile.TemporaryDirectory() as t:
            base = Path(t) / "marketing"
            (base / "video").mkdir(parents=True)
            art = Path(t) / "final-art"
            art.mkdir()
            line_page().save(art / "019-019-zucchini.png")
            (base / "video" / "bloom_01_019-019-zucchini.mp4").write_bytes(b"old clip, posts point at it")
            (base / "pins").mkdir()
            man = {"book": {"slug": "ck", "art_dir": str(art)}, "assets": [
                {"path": os.path.join("video", "bloom_01_019-019-zucchini.mp4"), "type": "video_bloom", "template": "colour_bloom",
                 "design_ids": ["019-019-zucchini"], "variant_id": "old", "look": "ak102/1"}]}
            (base / "manifest.json").write_text(json.dumps(man))

            def fake_render(design, out, seed, seconds, variant=0):
                Path(out).write_bytes(b"new")
                Image.new("RGB", (60, 100), (200, 100, 50)).save(out[:-4] + "_cover.jpg")
                return {"finished_page": Image.new("RGB", (60, 100), (200, 100, 50)), "regions": 3,
                        "sound_recipe": "x", "sound": {"status": "mixed"}}
            saved = B.render, B.render_pin, B.M.probe
            B.render = fake_render
            B.render_pin = lambda fin, path, *seed: fin.save(path)
            B.M.probe = lambda p: {"width": 1080, "height": 1920, "duration": 12.0, "has_audio": True,
                                   "codec": "h264", "pix_fmt": "yuv420p"}
            try:
                rc = B.main(["--manifest", str(base / "manifest.json"), "--design", "019-019-zucchini"])
            finally:
                B.render, B.render_pin, B.M.probe = saved
            self.assertEqual(rc, 0)
            kept = json.loads((base / "manifest.json").read_text())["assets"]
            self.assertIn("old", [a.get("variant_id") for a in kept])        # the old entry is still there
            self.assertEqual((base / "video" / "bloom_01_019-019-zucchini.mp4").read_bytes(),
                             b"old clip, posts point at it")
            new = [a for a in json.loads((base / "manifest.json").read_text())["assets"]
                   if a.get("type") == "video_bloom" and a.get("variant_id") != "old"]
            self.assertEqual(len(new), 1)
            self.assertNotEqual(os.path.normcase(new[0]["path"]), os.path.normcase(os.path.join("video", "bloom_01_019-019-zucchini.mp4")))
            self.assertTrue(BP.look_ok(new[0]))


class Tags(unittest.TestCase):
    def test_base_tags_name_no_niche(self):
        for plat, tags in W.BASE_TAGS.items():
            self.assertFalse({"cottagecore", "mushroom", "cottagecorekitchen"} & set(tags), plat)


if __name__ == "__main__":
    unittest.main()
