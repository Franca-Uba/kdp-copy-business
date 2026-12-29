"""Tests for AK-55: g6_creative_intel, the niche-generic Creative Director, g6_hands_video.

Broken input first: API down, no data yet (cold start), a duplicate-looking post,
a weak hook, a missing video asset, a corrupt intel file, another niche.

    python -m unittest tests/test_g6_creative_intel.py -v
"""
import contextlib
import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "agents"))
sys.path.insert(0, str(ROOT / "tools"))
import g6_copy_common as C  # noqa: E402
import g6_creative_intel as I  # noqa: E402
import g6_creative_director as D  # noqa: E402

NOW = dt.datetime(2026, 11, 10, 12, 0, tzinfo=dt.timezone.utc)
COTTAGE = json.loads((ROOT / "examples" / "concept_cottagecore.json").read_text(encoding="utf-8"))
TOADSTOOL = {
    "title": "Toadstool Hollow", "theme": "Toadstool Hollow",
    "niche_keyword": "mushroom coloring book for adults",
    "keywords": ["fairy house coloring book", "woodland mushroom coloring"],
    "world": "A hollow under an old oak where mushroom cottages lean together",
    "page_plan": [{"subject": "A red-capped toadstool cottage with a round door, beside a stream"},
                  {"subject": "Snails carrying lanterns along a mossy log"},
                  {"subject": "Fern fronds unfurling over a ring of mushrooms"}],
    "design_count": 40,
}


def quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


def png(path: Path, size=(1000, 1500), stripes=True):
    from PIL import Image, ImageDraw
    im = Image.new("RGB", size, (250, 245, 235))
    if stripes:
        d = ImageDraw.Draw(im)
        for x in range(0, size[0], 40):
            d.rectangle([x, 0, x + 12, size[1]], fill=(30, 30, 30))
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path)


def post(pid, plat, hook, asset, text=None, hook_id="h1", hook_type="question"):
    return {"schema": C.POST_COPY_SCHEMA, "post_id": pid, "platform": plat, "date": "2026-11-17",
            "asset_variant_id": asset, "hook": hook, "hook_id": hook_id, "hook_type": hook_type,
            "angle": "cosy_season",
            "copy": {"title": hook, "text": text or f"{hook} A page from Toadstool Hollow.",
                     "hashtags": ["mushroom"], "on_screen_text": hook}}


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ci-"))
        (self.root / "data" / "state").mkdir(parents=True)
        (self.root / "data" / "needs").mkdir(parents=True)
        self.mk = self.root / "out" / "toadstool-hollow" / "marketing"
        png(self.mk / "pins" / "p1.jpg")
        png(self.mk / "video" / "hands_01_cover.jpg", (1080, 1920))
        Path(self.mk / "video" / "hands_01.mp4").write_bytes(b"\0")
        self.manifest = {"book": {"slug": "toadstool-hollow", "title": "Toadstool Hollow"}, "assets": [
            {"path": "pins/p1.jpg", "type": "pinterest_pin", "template": "band_top",
             "platforms": ["pinterest"], "variant_id": "th:pin:1"},
            {"path": "video/hands_01.mp4", "type": "video_hands", "template": "hands_colouring",
             "cover": "video/hands_01_cover.jpg", "platforms": ["tiktok", "pinterest"],
             "variant_id": "th:hands:1"}]}
        (self.mk / "manifest.json").write_text(json.dumps(self.manifest))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def intel(self, **kw):
        intel = quiet(I.refresh, str(self.root), TOADSTOOL, NOW, **kw)
        return intel

    def score(self, posts, intel=None):
        return I.score_batch(str(self.root), posts, self.manifest, str(self.mk),
                             intel or self.intel(), NOW)


class TestNiche(Base):
    def test_profile_is_not_cottagecore_for_another_book(self):
        p = I.niche_profile(TOADSTOOL)
        self.assertEqual(p["aesthetic"], "mushroom")
        self.assertEqual(p["place"], "hollow")
        self.assertIn("mushroom", p["hashtags"])
        self.assertNotIn("kitchen", json.dumps(p))
        self.assertTrue(all(len(s.split()) <= 8 for s in p["subjects"]))
        self.assertFalse(p["subjects"][0].endswith((" a", " the", " by", " with")))

    def test_director_brief_for_toadstool_has_no_kitchen_words(self):
        m = {"book": {"slug": "toadstool-hollow"}, "assets": self.manifest["assets"] + [
            {"path": "video/t.mp4", "type": "video_timelapse", "template": "timelapse",
             "platforms": ["tiktok", "instagram_reels", "youtube_shorts"], "variant_id": "th:tl"}]}
        b = D.build_brief(m, TOADSTOOL, dt.date(2026, 11, 17), {}, 7, None, {})
        # the angle key "cottagecore_aesthetic" is kept for metric history; the words are not
        blob = json.dumps([{k: v for k, v in s.items() if k != "angle"} for s in b["slots"]]).lower()
        for bad in ("kitchen", "cottagecore", "shelf", "baking", "pie"):
            self.assertNotIn(bad, blob, bad)
        leftover = {f for s in b["slots"] for t in (s["hook_template"], s["body_template"])
                    for f in __import__("re").findall(r"\{(\w+)\}", t)}
        self.assertLessEqual(leftover, {"title", "colour", "colours", "colouring", "coloured",
                                        "scene", "designs"})
        self.assertIn("hands_colouring", D.ANGLES["colour_with_me"]["fits"])

    def test_director_uses_a_moment_from_intel_and_survives_no_intel(self):
        m = {"book": {"slug": "th"}, "assets": [self.manifest["assets"][0]]}
        intel = {"niche": I.niche_profile(TOADSTOOL),
                 "moments": [{"moment": "Thanksgiving", "days_to_peak": 9, "themes": []}]}
        b = D.build_brief(m, TOADSTOOL, dt.date(2026, 11, 17), {}, 7, intel, {})
        self.assertTrue(all(s["scene"].endswith("before Thanksgiving") for s in b["slots"]))
        b = D.build_brief(m, TOADSTOOL, dt.date(2026, 11, 17), {}, 7, None, {})
        self.assertFalse(any("before" in s["scene"] for s in b["slots"]))
        self.assertIn("no intel file", b["intel"]["honesty"])

    def test_director_avoids_recent_hooks(self):
        m = {"book": {"slug": "th"}, "assets": [self.manifest["assets"][0]]}
        first = D.build_brief(m, TOADSTOOL, dt.date(2026, 11, 17), {}, 7, None, {})["slots"][0]
        again = D.build_brief(m, TOADSTOOL, dt.date(2026, 11, 17), {}, 7, None,
                              {"pinterest": {first["hook_id"]}})["slots"][0]
        if first["angle"] == again["angle"]:
            self.assertNotEqual(first["hook_id"], again["hook_id"])


class TestSources(Base):
    def test_cold_start_is_labelled(self):
        intel = self.intel()
        self.assertEqual(intel["sources"]["youtube"]["status"], "dormant")
        self.assertEqual(intel["sources"]["own"]["status"], "cold")
        self.assertIn("cold start", intel["honesty"])
        self.assertIn("no legitimate free route", intel["sources"]["tiktok_instagram"]["status"])
        r = self.score([post("a", "pinterest", "Would you live in this mushroom hollow?", "th:pin:1")])
        self.assertIn("cold start", r["posts"][0]["weights_source"])
        self.assertIn("audience", r["posts"][0]["excluded"])

    def test_api_down_without_cache_fails_honestly_and_redacts_key(self):
        os.environ["YOUTUBE_API_KEY"] = "SECRET123"
        try:
            def down(url):
                raise urllib.error.URLError(f"timed out for {url}")
            intel = self.intel(get=down)
        finally:
            del os.environ["YOUTUBE_API_KEY"]
        yt = intel["sources"]["youtube"]
        self.assertEqual(yt["status"], "failed")
        self.assertNotIn("SECRET123", json.dumps(intel))
        self.assertEqual(intel["youtube"], {})

    def test_api_down_uses_cache_under_30_days_and_purges_older(self):
        cache = self.root / "data" / "intel" / "youtube_mushroom.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        fresh = {"id": "v1", "title": "Color with me: mushroom house ASMR", "views": 900,
                 "fetched_at": "2026-11-01T00:00:00Z", "seconds": 40, "likes": 1, "comments": 0}
        old = dict(fresh, id="v0", fetched_at="2026-09-01T00:00:00Z")
        cache.write_text(json.dumps({"rows": [fresh, old, dict(fresh, id="v2")]}))
        os.environ["YOUTUBE_API_KEY"] = "k"
        try:
            intel = self.intel(get=lambda url: (_ for _ in ()).throw(OSError("503")))
        finally:
            del os.environ["YOUTUBE_API_KEY"]
        self.assertEqual(intel["sources"]["youtube"]["status"], "stale")
        kept = json.loads(cache.read_text())["rows"]
        self.assertEqual({r["id"] for r in kept}, {"v1", "v2"})          # 30-day rule
        self.assertIn("hands / colour with me", intel["youtube"]["formats_in_top"])

    def test_live_youtube_filters_long_videos(self):
        def fake(url):
            if "search" in url:
                return {"items": [{"id": {"videoId": "s"}}, {"id": {"videoId": "l"}}]}
            return {"items": [
                {"id": "s", "snippet": {"title": "Mushroom coloring asmr", "publishedAt": "x"},
                 "statistics": {"viewCount": "500"}, "contentDetails": {"duration": "PT45S"}},
                {"id": "l", "snippet": {"title": "2 hour colour with me"},
                 "statistics": {"viewCount": "9"}, "contentDetails": {"duration": "PT2H"}}]}
        os.environ["YOUTUBE_API_KEY"] = "k"
        try:
            intel = self.intel(get=fake)
        finally:
            del os.environ["YOUTUBE_API_KEY"]
        self.assertEqual(intel["sources"]["youtube"]["status"], "live")
        self.assertEqual(intel["youtube"]["videos"], 1)

    def test_bad_metrics_lines_are_skipped(self):
        p = self.root / "data" / "performance" / "post_metrics.jsonl"
        p.parent.mkdir(parents=True)
        p.write_text("not json\n" + json.dumps({"schema": C.METRICS_SCHEMA, "post_id": "x",
                     "platform": "tiktok", "impressions": 5, "engagements": 9}) + "\n")
        self.assertEqual(self.intel()["sources"]["own"]["status"], "cold")


class TestScoring(Base):
    def test_weak_hook_scores_low_with_a_fix(self):
        weak = "Here's an amazing beautiful perfect new colouring book you will really love so much today"
        good = "Would you live in this mushroom hollow?"
        r = self.score([post("w", "pinterest", weak, "th:pin:1", hook_id="w"),
                        post("g", "tiktok", good, "th:hands:1", hook_id="g")])
        w, g = r["posts"]
        if w["post_id"] != "w":
            w, g = g, w
        self.assertLess(w["components"]["hook"], 0.3)
        self.assertGreater(g["components"]["hook"], 0.8)
        self.assertTrue(any("hook" in s for s in w["suggestions"]))
        self.assertTrue(any("generic" in n for n in w["reasons"]))

    def test_duplicate_looking_post_is_blocked(self):
        a = post("a", "pinterest", "Would you live in this mushroom hollow?", "th:pin:1")
        b = post("b", "pinterest", "Would you live in this mushroom hollow?", "th:pin:1")
        r = self.score([a, b])
        self.assertEqual(r["posts"][0]["verdict"] != "BLOCKED", True)
        self.assertEqual(r["posts"][1]["verdict"], "BLOCKED")
        self.assertTrue(any("same hook" in x for x in r["posts"][1]["blocked"]))

    def test_duplicate_of_ledger_post_is_blocked(self):
        led = self.root / "data" / "g6" / "post_ledger.jsonl"
        led.parent.mkdir(parents=True)
        led.write_text(json.dumps({"post_id": "old", "platform": "tiktok", "at": "2026-11-05T00:00:00Z",
                                   "hook": "POV: snails with lanterns", "asset_variant_id": "zz"}) + "\n")
        r = self.score([post("n", "tiktok", "POV: snails with lanterns", "th:hands:1")])
        self.assertEqual(r["posts"][0]["verdict"], "BLOCKED")

    def test_missing_video_asset_is_blocked(self):
        os.remove(self.mk / "video" / "hands_01.mp4")
        r = self.score([post("m", "tiktok", "Would you live in this mushroom hollow?", "th:hands:1"),
                        post("u", "tiktok", "Snails with lanterns: which first?", "th:unknown")])
        for p in r["posts"]:
            self.assertEqual(p["verdict"], "BLOCKED")
            self.assertTrue(any("asset missing" in b for b in p["blocked"]))

    def test_still_pin_on_tiktok_is_blocked(self):
        r = self.score([post("x", "tiktok", "Would you live in this mushroom hollow?", "th:pin:1")])
        self.assertEqual(r["posts"][0]["verdict"], "BLOCKED")

    def test_wrong_aspect_and_flat_thumbnail_lower_legibility(self):
        png(self.mk / "pins" / "p1.jpg", (1000, 1000), stripes=False)
        r = self.score([post("f", "pinterest", "Would you live in this mushroom hollow?", "th:pin:1")])
        self.assertLess(r["posts"][0]["components"]["legibility"], 0.3)

    def test_no_live_trend_data_drops_the_component_not_invents_it(self):
        intel = self.intel()
        intel["trend_live"] = False
        r = self.score([post("t", "pinterest", "Would you live in this mushroom hollow?", "th:pin:1")], intel)
        self.assertNotIn("trend", r["posts"][0]["components"])
        self.assertIn("trend", r["posts"][0]["excluded"])

    def test_trend_match_rewards_current_moment(self):
        r = self.score([post("c", "pinterest", "A Christmas gift for mushroom lovers?", "th:pin:1",
                             hook_id="c1"),
                        post("d", "tiktok", "Would you live in this mushroom hollow?", "th:hands:1",
                             hook_id="d1")])
        by = {p["post_id"]: p for p in r["posts"]}
        self.assertGreater(by["c"]["components"]["trend"], by["d"]["components"]["trend"])


class TestLearning(Base):
    def test_weights_move_only_after_enough_measured_posts(self):
        log = self.root / "data" / "intel" / "score_log.jsonl"
        met = self.root / "data" / "performance" / "post_metrics.jsonl"
        log.parent.mkdir(parents=True)
        met.parent.mkdir(parents=True)
        rows, ms = [], []
        for i in range(14):
            hook = i / 13                          # hook predicts engagement; novelty is noise
            rows.append({"post_id": f"p{i}", "platform": "tiktok", "score": int(hook * 100),
                         "components": {"hook": hook, "novelty": (i * 7 % 5) / 4, "format": 0.7,
                                        "legibility": 0.8}})
            ms.append({"schema": C.METRICS_SCHEMA, "post_id": f"p{i}", "platform": "tiktok",
                       "impressions": 1000, "engagements": 10 + i * 5,
                       "measured_at": "2026-11-09T00:00:00Z"})
        log.write_text("\n".join(json.dumps(r) for r in rows[:5]) + "\n")
        met.write_text("\n".join(json.dumps(m) for m in ms) + "\n")
        w = I.learn(str(self.root), NOW)
        self.assertEqual(w["platforms"], {})                      # 5 < MIN_LEARN
        self.assertIn("weights stay at the prior", w["checks"]["tiktok"]["note"])
        log.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        w = I.learn(str(self.root), NOW)
        tk = w["platforms"]["tiktok"]
        self.assertGreater(tk["weights"]["hook"], I.PRIOR_WEIGHTS["hook"])
        self.assertAlmostEqual(sum(tk["weights"].values()), 1.0, places=3)
        intel = self.intel()
        self.assertIn("learned from 14", I.weights_for(intel, "tiktok")[1])


class TestCLI(Base):
    def test_score_cli_with_corrupt_intel_falls_back_and_writes_outputs(self):
        posts = [post("a", "pinterest", "Would you live in this mushroom hollow?", "th:pin:1")]
        (self.mk / "posts").mkdir()
        (self.mk / "posts" / "posts.json").write_text(json.dumps(posts))
        bad = self.root / "bad.json"
        bad.write_text("{nope")
        concept = self.root / "concept.json"
        concept.write_text(json.dumps(TOADSTOOL))
        rc = quiet(I.main, ["--root", str(self.root), "score", "--posts", str(self.mk / "posts" / "posts.json"),
                            "--manifest", str(self.mk / "manifest.json"), "--intel", str(bad),
                            "--concept", str(concept)])
        self.assertEqual(rc, 0)
        self.assertTrue((self.mk / "posts" / "scores.md").exists())
        st = json.loads((self.root / "data" / "state" / "g6_creative_intel.json").read_text())
        self.assertEqual(st["last_result"], "OK")
        self.assertIn("cold start", st["reason"])
        needs = json.loads((self.root / "data" / "needs" / "g6_creative_intel.json").read_text())
        self.assertEqual(needs[0]["check"], {"env": ["YOUTUBE_API_KEY"]})

    def test_score_cli_missing_posts_file_fails_cleanly(self):
        rc = quiet(I.main, ["--root", str(self.root), "score", "--posts", str(self.root / "nope.json"),
                            "--manifest", str(self.mk / "manifest.json")])
        self.assertEqual(rc, 2)
        st = json.loads((self.root / "data" / "state" / "g6_creative_intel.json").read_text())
        self.assertEqual(st["last_result"], "FAILED")
        self.assertNotEqual(st["status"], "LIVE")

    def test_daily_with_no_books(self):
        self.assertEqual(quiet(I.main, ["--root", str(self.root), "daily"]), 0)


class TestHandsVideo(unittest.TestCase):
    def test_plan_and_sprite_on_synthetic_page(self):
        import numpy as np
        from PIL import Image, ImageDraw
        import marketing_assets as M
        import g6_hands_video as H
        im = Image.new("L", (400, 520), 255)
        d = ImageDraw.Draw(im)
        for x in range(0, 400, 80):
            d.line([x, 0, x, 520], fill=0, width=5)
        for y in range(0, 520, 100):
            d.line([0, y, 400, y], fill=0, width=5)
        plan = M.ColourPlan(im, (400, 520), 7, 8.0)
        hp = H.HandsPlan(plan, 8.0)
        self.assertGreater(hp.k, 0)
        self.assertLessEqual(hp.regions[-1]["start"] + hp.regions[-1]["dur"], 8.01)
        first = hp.regions[0]
        tip = hp.tip(first["start"] + first["dur"] / 2)
        self.assertTrue(tip and tip[2])
        before, after = hp.frame(-0.5), hp.frame(9.0)
        self.assertGreater(int((before != after).sum()), 0)       # the hand changes the page
        self.assertTrue((hp.frame(-0.9) == hp.frame(-0.5)).all())  # pre-coloured from frame 0
        spr, off = H.hand_sprite((200, 120, 90))
        self.assertEqual(spr.mode, "RGBA")
        self.assertGreater(np.asarray(spr)[off[1], off[0], 3], 0)  # the tip is drawn
        a = H.scratch_audio(np.ones(30, np.float32), np.ones(30, np.float32), 1.0, 1)
        self.assertLessEqual(float(np.abs(a).max()), 1.0)

    def test_renumbered_art_is_found_by_scene_name(self):
        import g6_hands_video as H
        tmp = Path(tempfile.mkdtemp())
        png(tmp / "022-022-shelling-peas.png", (10, 10))
        png(tmp / "023-023-other.png", (10, 10))
        self.assertTrue(H.find_art(str(tmp), "019-022-shelling-peas").endswith("022-022-shelling-peas.png"))
        self.assertIsNone(H.find_art(str(tmp), "001-001-missing"))
        shutil.rmtree(tmp, ignore_errors=True)

    def test_bad_manifest_fails_cleanly(self):
        import g6_hands_video as H
        tmp = Path(tempfile.mkdtemp())
        (tmp / "m.json").write_text("{bad")
        self.assertEqual(quiet(H.main, ["--manifest", str(tmp / "m.json")]), 2)
        (tmp / "m.json").write_text(json.dumps({"book": {}, "assets": [
            {"type": "video_hands", "path": "video/gone.mp4", "design_ids": ["x"]}],
            "selection": {"candidates": [{"design_id": "x", "score": 1}]}}))
        self.assertEqual(quiet(H.main, ["--manifest", str(tmp / "m.json"), "--art-dir", str(tmp)]), 2)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
