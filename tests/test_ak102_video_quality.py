"""AK-102 video quality: brand palette, page picker, marker video, finish step, copy and reviewer
rules, each tried against broken input.

Run from tests/:  python -m unittest test_ak102_video_quality
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tools" / "agents"))
import brand_palette as BP  # noqa: E402
import marketing_assets as M  # noqa: E402
import page_picker as PP  # noqa: E402
import g6_marker_video as MV  # noqa: E402
import g6_video_finish as F  # noqa: E402
import g6_content_writer as W  # noqa: E402
import g6_content_reviewer as R  # noqa: E402


def page(path, kind="good", size=(510, 660)):
    """A synthetic line-art page. good: thick closed shapes filling the page; open: lines only,
    nothing enclosed; blank: white."""
    im = Image.new("L", size, 255)
    d = ImageDraw.Draw(im)
    w, h = size
    if kind == "good":
        for k in range(4):
            for j in range(3):
                x0, y0 = 40 + j * 150, 60 + k * 140
                d.rectangle((x0, y0, x0 + 130, y0 + 120), outline=0, width=6)
                d.ellipse((x0 + 30, y0 + 25, x0 + 100, y0 + 95), outline=0, width=6)
    elif kind == "open":
        for k in range(12):
            d.line((20, 40 + k * 50, w - 20, 60 + k * 50), fill=0, width=5)
    im.save(path)
    return path


def still_clip(path, seconds=5, colour="white"):
    subprocess.run([M.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={colour}:s=108x192:r=30:d={seconds}",
                    "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo", "-t", str(seconds),
                    "-pix_fmt", "yuv420p", "-c:v", "libx264", "-c:a", "aac", path], check=True)
    return path


class Tmp(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="ak102_"))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)


class Palette(unittest.TestCase):
    def test_brand_palette_is_twelve_saturated_marker_colours(self):
        self.assertEqual(BP.problems(), [])
        self.assertEqual(M.FILL_PALETTE, BP.FILLS)       # every fill in every format uses it

    def test_a_pastel_would_be_caught(self):
        old = dict(BP.MARKER)
        try:
            BP.MARKER["pale"] = (230, 220, 215)
            BP.FILLS.append((230, 220, 215))
            self.assertTrue(any("pale" in p for p in BP.problems()))
        finally:
            BP.MARKER.clear()
            BP.MARKER.update(old)
            BP.FILLS.pop()


class PagePicker(Tmp):
    def test_scores_rank_a_good_page_above_open_lines_and_blank(self):
        page(self.d / "001-good.png")
        page(self.d / "002-open.png", "open")
        page(self.d / "003-blank.png", "blank")
        rows = PP.score_book(str(self.d))
        by = {r["design_id"]: r for r in rows}
        self.assertEqual(rows[0]["design_id"], "001-good")
        self.assertFalse(by["002-open"]["eligible"])            # nothing enclosed: no video
        self.assertFalse(by["003-blank"]["eligible"])
        self.assertIn("score", PP.table(rows))

    def test_missing_art_dir_and_zero_pages(self):
        self.assertEqual(PP.score_book(str(self.d / "nope")), [])
        self.assertEqual(PP.score_book(str(self.d)), [])        # empty folder
        self.assertEqual(PP.pick([], 4, "ck"), [])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(PP.main([str(self.d)]), 2)

    def test_corrupt_art_is_listed_not_fatal(self):
        page(self.d / "001-good.png")
        (self.d / "002-broken.png").write_bytes(b"not a png")
        rows = PP.score_book(str(self.d))
        bad = next(r for r in rows if r["design_id"] == "002-broken")
        self.assertFalse(bad["eligible"])
        self.assertIn("unreadable", bad["error"])

    def test_rotation_takes_least_recently_used_and_survives_a_corrupt_ledger(self):
        rows = [{"design_id": f"p{i}", "score": 0.9 - i / 10, "eligible": True} for i in range(4)]
        rot = {"ck": {"p0": ["2026-11-20"], "p1": ["2026-11-13"]}}
        self.assertEqual([r["design_id"] for r in PP.pick(rows, 3, "ck", rot)], ["p2", "p3", "p1"])
        root = self.d / "root"
        (root / "data" / "g6").mkdir(parents=True)
        (root / PP.ROTATION).write_text("{broken", encoding="utf-8")
        self.assertEqual(PP.load_rotation(str(root)), {})
        PP.record_use("ck", "p2", "2026-11-27", str(root))
        self.assertEqual(PP.load_rotation(str(root)), {"ck": {"p2": ["2026-11-27"]}})


class MarkerVideo(Tmp):
    def test_page_with_no_enclosed_regions_is_refused(self):
        p = page(self.d / "open.png", "open")
        with self.assertRaises(ValueError):
            MV.render(M.Design(str(p), 0), str(self.d / "x.mp4"), 1, 30, scale=0.2)

    def test_render_info_can_be_saved_in_the_manifest(self):
        """AK-133: speedup came back as numpy float32, so from 20 Nov every marker video rendered but the manifest
        write crashed ('float32 is not JSON serializable') and Toadstool ran out of posts."""
        p = page(self.d / "good.png")
        info = MV.render(M.Design(str(p), 0), str(self.d / "x.mp4"), 1, 30, scale=0.2)
        json.dumps(info)                                    # raises TypeError on any numpy scalar
        self.assertIs(type(info["speedup"]), float)

    def test_numpy_numbers_in_render_info_become_plain_numbers(self):
        import numpy as np
        info = {"speedup": np.float32(2.25), "sound": {"tracks": [np.int64(3)], "ok": np.bool_(True)}, "x": "y"}
        with self.assertRaises(TypeError):
            json.dumps(info)                                # the 20 Nov crash, reproduced
        out = MV.plain(info)
        self.assertEqual(json.loads(json.dumps(out)), {"speedup": 2.25, "sound": {"tracks": [3], "ok": True}, "x": "y"})

    def test_length_outside_25_45_is_refused(self):
        p = page(self.d / "good.png")
        for s in (10, 60):
            with self.assertRaises(ValueError):
                MV.render(M.Design(str(p), 0), str(self.d / "x.mp4"), 1, s, scale=0.2)

    def test_plan_starts_part_coloured_and_strokes_stay_inside_regions(self):
        p = page(self.d / "good.png")
        plan = MV.MarkerPlan(M.load_art(str(p)), (255, 330), 3, 20.0)
        self.assertGreater(plan.pre_regions, 0)                           # part-coloured at frame one
        done = plan.page(1e9, 0, 330, 0, 255)
        self.assertLess(float(done[plan.line[..., 0] < 0.05].max()), 15)      # black lines stay black
        x, y, active, colour = plan.tip(float(plan.start[plan.animated[0]]) + 0.1)
        self.assertTrue(active)
        self.assertIn(colour, [tuple(c) for c in BP.FILLS])

    def test_cli_broken_inputs(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(MV.main(["--manifest", str(self.d / "missing.json")]), 2)
            (self.d / "m.json").write_text("{corrupt", encoding="utf-8")
            self.assertEqual(MV.main(["--manifest", str(self.d / "m.json")]), 2)
            art = self.d / "art"
            art.mkdir()
            (self.d / "m.json").write_text(json.dumps({"book": {"slug": "ck", "art_dir": str(art)},
                                                       "assets": []}), encoding="utf-8")
            self.assertEqual(MV.main(["--manifest", str(self.d / "m.json")]), 2)   # zero pages
            self.assertEqual(MV.main(["--manifest", str(self.d / "m.json"), "--seconds", "12"]), 2)
        self.assertIn("FAILED", out.getvalue())


class Finish(Tmp):
    def test_hook_empty_too_long_or_medical_is_sent_back(self):
        for bad in (None, "", "   ", "x" * 61, "Coloring that reduces anxiety"):
            with self.assertRaises(F.FinishError, msg=bad):
                F.check_hook(bad)
        self.assertEqual(F.check_hook("  Color with me:  seed trays "), "Color with me: seed trays")

    def test_missing_or_corrupt_cover_is_refused(self):
        with self.assertRaises(F.FinishError):
            F.find_cover(str(self.d))
        (self.d / "cover").mkdir()
        (self.d / "cover" / "cover-final.png").write_bytes(b"junk")
        with self.assertRaises(F.FinishError):
            F.find_cover(str(self.d))

    def test_a_clip_that_never_moves_is_refused(self):
        clip = still_clip(str(self.d / "still.mp4"))
        self.assertIsNone(F.first_motion(clip))
        rep = F.opening_report(clip)
        self.assertFalse(rep["in_motion"] or rep["coloured"])
        self.assertTrue(rep["mostly_flat"])                      # a flat card is caught
        cover = self.d / "c.png"
        Image.new("RGB", (60, 80), (200, 50, 50)).save(cover)
        with self.assertRaises(F.FinishError):
            F.finish_clip(clip, str(self.d / "o.mp4"), "tiktok", "Color with me", Image.new("RGB", (50, 60)), str(cover))

    def test_unknown_platform_and_missing_base_clip(self):
        with self.assertRaises(F.FinishError):
            F.finish_clip("x.mp4", "o.mp4", "myspace", "Color with me", None, "c.png")
        with self.assertRaises(F.FinishError):
            F.finish_clip(str(self.d / "gone.mp4"), "o.mp4", "tiktok", "Color with me", None, "c.png")

    def test_every_platform_has_its_own_cut_and_tiktok_never_asks_for_a_link(self):
        self.assertEqual(set(F.CUTS), {"tiktok", "instagram", "youtube_shorts", "pinterest"})
        self.assertEqual(len({(c["skip"], c["max_len"]) for c in F.CUTS.values()}), 4)
        self.assertNotRegex(F.CUTS["tiktok"]["cta"].lower(), r"link|amazon")
        self.assertIn("Kettle", F.CUTS["tiktok"]["cta"])

    def test_end_card_has_the_cover_and_the_ask(self):
        card = F.end_card(Image.new("RGB", (400, 520), (90, 170, 80)), Image.new("RGB", (300, 390), (220, 60, 50)),
                          "Link in profile", 540, 960)
        a = np.asarray(card)
        self.assertTrue(((a == (220, 60, 50)).all(-1)).mean() > 0.01)          # real cover pixels
        self.assertTrue(((a == BP.ACCENT).all(-1)).mean() > 0.003)             # the ask pill

    def test_a_cut_that_cannot_open_on_moving_colour_is_withdrawn_for_replanning(self):
        mk = self.d / "marketing"
        (mk / "video").mkdir(parents=True)
        (self.d / "cover").mkdir()
        Image.new("RGB", (60, 80), (200, 50, 50)).save(self.d / "cover" / "cover-final.png")
        still_clip(str(mk / "video" / "still.mp4"))
        (mk / "manifest.json").write_text(json.dumps({"assets": [
            {"variant_id": "ck:video_marker:marker_closeup:p1:1", "type": "video_marker", "path": "video/still.mp4"}]}),
            encoding="utf-8")
        (mk / "posts.json").write_text(json.dumps({"posts": [
            {"post_id": "ck:tiktok:2026-11-21:00", "platform": "tiktok", "status": "draft", "hook": "Color with me",
             "asset_variant_id": "ck:video_marker:marker_closeup:p1:1", "copy": {"on_screen_text": "Color with me"}}]}),
            encoding="utf-8")
        r = F.finish_posts(str(mk / "posts.json"), str(mk / "manifest.json"))
        self.assertEqual(r["finished"], 0)
        p = json.loads((mk / "posts.json").read_text(encoding="utf-8"))["posts"][0]
        self.assertEqual((p["status"], p["withdrawn_by"]), ("withdrawn", "AK-102"))   # go-live re-plans the day
        self.assertIn("video cut failed", p["withdrawn_why"])
        again = F.finish_posts(str(mk / "posts.json"), str(mk / "manifest.json"))
        self.assertEqual((again["finished"], again["sent_back"]), (0, []))            # never cut twice

    def test_finish_posts_with_a_corrupt_manifest(self):
        (self.d / "p.json").write_text(json.dumps({"posts": []}), encoding="utf-8")
        (self.d / "m.json").write_text(json.dumps({"assets": "nope"}), encoding="utf-8")
        with self.assertRaises(F.FinishError):
            F.finish_posts(str(self.d / "p.json"), str(self.d / "m.json"))


class Copy(unittest.TestCase):
    def post(self, plat, title, text, alt="Color with me: a page"):
        return {"platform": plat, "copy": {"title": title, "text": text, "alt_text": alt, "hashtags": []},
                "commercial_disclosure": "your_brand"}

    def test_titles_and_captions_must_lead_with_a_plain_phrase(self):
        bad = W.check_post(self.post("pinterest", "Bold And Easy Coloring Book: x", "Some text."))[0]
        self.assertTrue(any("plain search phrase" in p for p in bad))
        ok = W.check_post(self.post("pinterest", "Cozy coloring: a page", "Some text."))[0]
        self.assertFalse(any("plain search phrase" in p for p in ok))
        alt = W.check_post(self.post("pinterest", "Cozy coloring: x", "Some text.", alt="A page"))[0]
        self.assertTrue(any("alt text" in p for p in alt))

    def test_tiktok_never_points_at_a_profile_link(self):
        bad = W.check_post(self.post("tiktok", None, "Color with me: hi.\n\nLink in bio."))[0]
        self.assertTrue(any("profile link" in p for p in bad))

    def test_asmr_only_when_the_clip_has_sound(self):
        silent = {"type": "video_marker", "has_audio": False}
        self.assertTrue(all("ASMR" not in W.plain_phrase("tiktok", silent, i) for i in range(8)))
        self.assertIn("Colouring ASMR", [W.plain_phrase("tiktok", {"type": "video_marker"}, i) for i in range(4)])
        self.assertIn(W.plain_phrase("pinterest", {"type": "pinterest_pin"}, 0), W.PLAIN_PIN)


class Reviewer(Tmp):
    def test_video_with_still_flat_opening_and_no_ending_is_sent_back(self):
        clip = still_clip(str(self.d / "still.mp4"))
        why = R.video_shape({"platform": "tiktok"}, clip)
        self.assertTrue(any(w.startswith("V1: opens on a still or uncoloured") for w in why))
        self.assertTrue(any("mostly one flat colour" in w for w in why))
        self.assertTrue(any(w.startswith("V5") for w in why))
        j = R.apply_video_shape({"verdict": "approve", "reasons": ["passes every check"], "escalate": ["x"]},
                                {"date": "2026-11-21"}, clip)
        self.assertEqual(j["verdict"], "revise")
        self.assertEqual(j["escalate"], [])

    def test_missing_video_file_and_images_and_old_posts(self):
        self.assertTrue(R.video_shape({}, str(self.d / "gone.mp4")))
        self.assertEqual(R.video_shape({}, str(self.d / "pin.jpg")), [])
        self.assertEqual(R.video_shape({}, None), [])
        j = {"verdict": "approve", "reasons": ["passes every check"], "escalate": []}
        self.assertEqual(R.apply_video_shape(dict(j), {"date": "2026-11-13"}, str(self.d / "gone.mp4"))["verdict"],
                         "approve")                      # approved before the rule existed


if __name__ == "__main__":
    unittest.main()
