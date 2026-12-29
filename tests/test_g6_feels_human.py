"""Tests for tools/agents/g6_feels_human.py and its use in the Content Reviewer (AK-72 S3).

    python -m unittest discover -s tests -p "test_g6_feels_human.py"
"""
import datetime as dt
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np

import g6_fixtures as F  # noqa: F401  (sets sys.path)
import g6_feels_human as FH
import g6_content_reviewer as R

HAVE_FFMPEG = shutil.which("ffmpeg") is not None
UTC = dt.timezone.utc


def ids(res, ok=False):
    return {c["id"] for c in res["checks"] if c["ok"] is ok}


def make_video(path: Path, frames: list[np.ndarray], fps: int = 5) -> None:
    """Write small RGB frames (H, W, 3 uint8) as an mp4."""
    h, w = frames[0].shape[:2]
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
                          "-s", f"{w}x{h}", "-r", str(fps), "-i", "-", "-pix_fmt", "yuv420p",
                          "-c:v", "libx264", "-crf", "12", str(path)], stdin=subprocess.PIPE)
    for f in frames:
        p.stdin.write(f.astype(np.uint8).tobytes())
    p.stdin.close()
    p.wait()


def slide(coloured: float, rng) -> np.ndarray:
    """Old style: flat cream band on top, a white page below, `coloured` share of it filled flat."""
    a = np.full((480, 270, 3), (249, 244, 232), np.uint8)
    a[130:440, 30:240] = 255
    rows = int(310 * coloured)
    a[130:130 + rows, 30:240] = (238, 170, 150)
    return a


def paper(coloured: float, rng) -> np.ndarray:
    """New style: textured picture edge to edge, coloured from the start."""
    a = np.full((480, 270, 3), (186, 146, 104), np.float32) + rng.normal(0, 9, (480, 270, 1))
    a[40:440, 20:250] = (250, 247, 240)
    rows = int(400 * coloured)
    a[40:40 + rows, 20:250] = np.array((238, 170, 150)) + rng.normal(0, 10, (rows, 230, 1))
    return np.clip(a, 0, 255).astype(np.uint8)


class Words(unittest.TestCase):
    def test_plain_human_caption_passes(self):
        r = FH.check({"text": "Today's page: lemon curd jars cooling on a marble slab.\n\n"
                              "Book link in bio.\n#cottagecore #coloringpage"}, None)
        self.assertEqual(r["verdict"], "pass", r)

    def test_each_tell_is_caught(self):
        cases = {
            "hashtag_stack": "Nice page #a #b #c #d #e",
            "emoji_stack": "Cozy page \U0001F60D\U0001F3A8 so calm ✨",
            "buzzwords": "Unleash your creativity and dive into a world of calm",
            "shouting": "New page!! Shop now",
        }
        for cid, text in cases.items():
            r = FH.check({"text": text}, None)
            self.assertEqual(r["verdict"], "blocked", cid)
            self.assertIn(cid, ids(r), cid)

    def test_hashtags_field_and_text_are_not_double_counted(self):
        r = FH.check({"text": "Page\n#a #b #c", "hashtags": ["a", "b", "c", "#a"]}, None)
        self.assertNotIn("hashtag_stack", ids(r))

    def test_broken_posts_never_crash(self):
        for post in (None, [], "x", {}, {"text": None}, {"text": 5, "hashtags": "nope"},
                     {"title": ["a"], "hashtags": [None, 3]}):
            r = FH.check(post, None)
            self.assertIn(r["verdict"], ("pass", "blocked", "not_judged"), post)

    def test_one_emoji_and_one_bang_are_fine(self):
        r = FH.check({"text": "Kettle's on! One page tonight ☕"}, None)
        self.assertEqual(r["verdict"], "pass", r)


class Feed(unittest.TestCase):
    def test_third_same_format_in_a_row_is_advice_not_a_block(self):
        recent = [{"asset_type": "video_closeup"}, {"asset_type": "video_closeup"}]
        r = FH.check({"text": "ok", "asset_type": "video_closeup"}, None, recent)
        self.assertEqual(r["verdict"], "pass")
        self.assertTrue(r["advice"])
        r = FH.check({"text": "ok", "asset_type": "video_closeup"}, None,
                     [{"asset_type": "pinterest_pin"}, {"asset_type": "video_closeup"}])
        self.assertFalse(r["advice"])

    def test_broken_history_is_ignored(self):
        r = FH.check({"text": "ok", "asset_type": "x"}, None, [None, 3, {}])
        self.assertEqual(r["verdict"], "pass")


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class Video(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.d = Path(cls.tmp.name)
        rng = np.random.default_rng(1)
        make_video(cls.d / "slide.mp4", [slide(k / 9, rng) for k in range(10)])
        make_video(cls.d / "paper.mp4", [paper(0.6 + k / 25, rng) for k in range(10)])
        make_video(cls.d / "lineart.mp4", [slide(0.0, rng) for _ in range(10)])
        (cls.d / "junk.mp4").write_bytes(b"this is not a video")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_old_slide_style_is_blocked_on_tiktok_for_both_reasons(self):
        r = FH.check({"text": "ok", "platform": "tiktok"}, str(self.d / "slide.mp4"))
        self.assertEqual(r["verdict"], "blocked")
        self.assertLessEqual({"title_band", "blank_start", "flat_fill"}, ids(r))

    def test_title_band_is_only_advice_on_pinterest_and_youtube(self):
        for plat in ("pinterest", "youtube_shorts"):
            r = FH.check({"text": "ok", "platform": plat}, str(self.d / "lineart.mp4"))
            self.assertEqual(r["verdict"], "pass", plat)        # a look-inside video is search content
            self.assertTrue(any("band" in a for a in r["advice"]), plat)
        r = FH.check({"text": "ok", "platform": "instagram"}, str(self.d / "lineart.mp4"))
        self.assertEqual(r["verdict"], "blocked")

    def test_real_paper_style_passes(self):
        r = FH.check({"text": "ok", "platform": "tiktok"}, str(self.d / "paper.mp4"))
        self.assertEqual(r["verdict"], "pass", r)

    def test_unreadable_or_missing_video_is_not_judged_never_a_pass(self):
        for name in ("junk.mp4", "missing.mp4"):
            r = FH.check({"text": "ok"}, str(self.d / name))
            self.assertEqual(r["verdict"], "not_judged", name)
            self.assertTrue(r["not_judged"])

    def test_ai_clip_must_say_it_is_ai(self):
        v = str(self.d / "paper.mp4")
        r = FH.check({"text": "Color with me", "platform": "tiktok"}, v, ai_generated=True)
        self.assertEqual(r["verdict"], "blocked")
        self.assertIn("ai_label", ids(r))
        r = FH.check({"text": "Color with me. AI-animated; the last frame is the real page.",
                      "platform": "tiktok"}, v, ai_generated=True)
        self.assertEqual(r["verdict"], "pass", r)


class InReviewer(unittest.TestCase):
    """How the Content Reviewer uses the result."""

    def j(self):
        return {"verdict": "approve", "reasons": ["passes every check"], "escalate": [], "_esc_all": []}

    def test_blocked_sends_the_post_back_and_cannot_be_waved_through(self):
        fh = {"verdict": "blocked", "failed": ["3 emoji; reads as auto-written"], "checks": []}
        j = R.apply_feels_human(self.j(), fh, {"date": "2026-11-22"})
        self.assertEqual(j["verdict"], "revise")
        self.assertTrue(j["reasons"][0].startswith("feels like AI or a template"))
        ai = {"status": "ok", "answer": {"verdict": "approve", "scores": {}, "what_i_saw": "x",
                                         "reasons": ["fine"], "fixes": [], "escalate_why": ""}}
        self.assertEqual(R.combine(j, ai)["verdict"], "revise")       # the AI editor can't override

    def test_week_one_is_recorded_only(self):
        fh = {"verdict": "blocked", "failed": ["slide band"], "checks": []}
        j = R.apply_feels_human(self.j(), fh, {"date": "2026-11-19"})
        self.assertEqual(j["verdict"], "approve")
        self.assertFalse(j["feels_human"]["applied"])
        self.assertEqual(j["feels_human"]["verdict"], "blocked")

    def test_not_judged_goes_to_owner(self):
        fh = {"verdict": "not_judged", "not_judged": ["video could not be opened"], "checks": []}
        j = R.apply_feels_human(self.j(), fh, {"date": "2026-11-22"})
        self.assertEqual(j["verdict"], "approve")
        self.assertTrue(any("feels-human check not done" in e for e in j["escalate"]))

    def test_a_hard_reject_stays_a_reject(self):
        j = {"verdict": "reject", "reasons": ["health claim"], "escalate": []}
        fh = {"verdict": "blocked", "failed": ["x"], "checks": []}
        self.assertEqual(R.apply_feels_human(j, fh, {"date": "2026-11-22"})["verdict"], "reject")

    def test_checker_crash_is_not_judged(self):
        orig = FH.check
        FH.check = lambda *a, **k: 1 / 0
        try:
            r = R.feels_human({"text": "x"}, None, [])
        finally:
            FH.check = orig
        self.assertEqual(r["verdict"], "not_judged")

    def test_missing_date_is_recorded_only_never_crashes(self):
        for post in ({}, {"date": None}, {"date": 20261122}):
            j = R.apply_feels_human(self.j(), {"verdict": "blocked", "failed": ["x"]}, post)
            self.assertIn(j["verdict"], ("approve", "revise"))

    def test_decision_card_shape(self):
        now = dt.datetime(2026, 11, 18, 8, 0, tzinfo=UTC)
        recs = [{"post_id": "b:tiktok:2026-11-22:01", "book": "b", "platform": "tiktok", "date": "2026-11-22",
                 "verdict": "revise", "reasons": ["feels like AI or a template: slide band"], "escalate": [],
                 "asset_type": "video_timelapse", "angle": "page_story",
                 "feels_human": {"verdict": "blocked", "applied": True, "failed": ["slide band"], "checks": []},
                 "release": {"ok": False, "why": "sent back for a rewrite"}, "owner": None, "ai": {}},
                {"post_id": "b:pinterest:2026-11-20:00", "book": "b", "verdict": "reject",
                 "reasons": ["health claim"]}]
        doc = R.decisions_doc("b", recs, {"b:tiktok:2026-11-22:01": {"score": 61}, "x": None}, now)
        self.assertEqual(doc["schema"], "g6.post_decision/v1")
        json.dumps(doc)                                              # serialisable
        by = {p["post_id"]: p for p in doc["posts"]}
        t = by["b:tiktok:2026-11-22:01"]
        self.assertEqual(t["feels_human"]["verdict"], "blocked")
        self.assertEqual(t["checks"]["verdict"], "pass")
        self.assertEqual((t["guess"]["level"], t["guess"]["label"]), ("medium", "a guess, not a promise"))
        self.assertFalse(t["released"])
        self.assertIsNone(t["result"])
        pin = by["b:pinterest:2026-11-20:00"]
        self.assertEqual(pin["checks"], {"verdict": "blocked", "by": R.AGENT_ID, "failed": ["health claim"]})
        self.assertEqual(pin["feels_human"]["verdict"], "not_judged")   # missing is never "pass"
        self.assertIsNone(pin["guess"]["level"])


class EndToEnd(unittest.TestCase):
    """review() writes one decision card per post, beside the posts."""

    def test_review_writes_decision_cards_and_blocks_from_20_nov(self):
        with tempfile.TemporaryDirectory() as t:
            root, base = Path(t), Path(t) / "out" / "b" / "marketing"
            (base / "posts").mkdir(parents=True)
            (base / "manifest.json").write_text("{broken", encoding="utf-8")     # must not matter
            mk = lambda pid, date, text: {  # noqa: E731
                "post_id": pid, "platform": "pinterest", "date": date, "angle": "page_story",
                "asset_variant_id": f"b:pinterest_pin:{pid}", "title": "Cozy coloring page",
                "text": text, "hashtags": []}
            posts = [mk("b:p:1", "2026-11-19", "Unleash your creativity!! Shop now"),
                     mk("b:p:2", "2026-11-22", "Unleash your creativity!! Shop now"),
                     mk("b:p:3", "2026-11-23", "Today's page: lemon curd jars cooling on a marble slab.")]
            books = [{"slug": "b", "title": "B", "posts": posts, "base": str(base), "scores": {}}]
            now = dt.datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
            out = R.review(str(root), books, [], now, write=True)
            recs = out["records"]
            self.assertNotEqual(recs["b:p:1"]["verdict"], "revise")          # week 1: recorded only
            self.assertFalse(recs["b:p:1"]["feels_human"]["applied"])
            self.assertEqual(recs["b:p:2"]["verdict"], "revise")             # same words, after 20 Nov
            self.assertFalse(recs["b:p:2"]["release"]["ok"])
            self.assertEqual(recs["b:p:3"]["feels_human"]["verdict"], "pass")
            doc = json.loads((base / "posts" / "decisions.json").read_text(encoding="utf-8"))
            self.assertEqual([p["post_id"] for p in doc["posts"]], ["b:p:1", "b:p:2", "b:p:3"])
            self.assertEqual(doc["posts"][1]["feels_human"]["verdict"], "blocked")
            self.assertFalse(doc["posts"][1]["released"])
            st = json.loads((root / "data" / "state" / "g6_content_reviewer.json").read_text(encoding="utf-8"))
            self.assertEqual(st["metrics"]["feels_human_blocked"], 1)
            self.assertEqual(st["metrics"]["feels_human_recorded_only"], 1)
            self.assertTrue(st["feels_human_reasons"])


if __name__ == "__main__":
    unittest.main()
