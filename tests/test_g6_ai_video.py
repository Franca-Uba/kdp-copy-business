"""Tests for tools/agents/g6_ai_video.py (AK-72 S5). fal.ai is always a fake: no network, no money.

    python -m unittest tests/test_g6_ai_video.py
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

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tools" / "agents"))
import g6_ai_video as V  # noqa: E402
import g6_feels_human as FH  # noqa: E402

HAVE_FFMPEG = shutil.which("ffmpeg") is not None
KEY = "fal-test-key-DO-NOT-LEAK-123"


class FakeFal:
    """Scripted fal queue. Records every call; never lets the key into a response."""

    def __init__(self, status=("IN_QUEUE", "IN_PROGRESS", "COMPLETED"), video="https://v3b.fal.media/files/b/x/out.mp4",
                 submit=None, fail_on=None):
        self.calls, self.status, self.video, self.submit, self.fail_on = [], list(status), video, submit, fail_on
        self.jobs = 0

    def __call__(self, method, url, key, body=None, timeout=60):
        assert key == KEY
        self.calls.append((method, url, body))
        if self.fail_on and self.fail_on in url:
            raise V.AiVideoError("fal answered 500: boom")
        if method == "POST":
            self.jobs += 1
            self._st = list(self.status)
            return self.submit if self.submit is not None else {
                "request_id": "r1", "status_url": V.QUEUE + "fal-ai/kling-video/requests/r1/status",
                "response_url": V.QUEUE + "fal-ai/kling-video/requests/r1"}
        if url.endswith("/status"):
            return {"status": self._st.pop(0) if len(self._st) > 1 else self._st[0]}
        return {"video": {"url": self.video}}


def tiny_mp4(path: Path) -> bytes:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=gray:s=360x640:d=1:r=10",
                    "-pix_fmt", "yuv420p", str(path)], check=True)
    return path.read_bytes()


class Opener:
    def __init__(self, data):
        self.data, self.urls = data, []

    def __call__(self, req, timeout=0):
        self.urls.append(req.full_url)
        return contextlib.closing(io.BytesIO(self.data))


class Money(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_price_and_ceiling(self):
        b = V.budget(self.root, 5, 8)
        self.assertEqual(b["each_usd"], 0.56)
        self.assertEqual((b["asked"], b["allowed"]), (8, 8))
        self.assertLessEqual(b["would_total_cad"], 25.0)
        self.assertLessEqual(V.budget(self.root, 5, 20)["would_total_cad"], 25.0)     # 20 asked: capped
        self.assertLess(V.budget(self.root, 5, 20)["allowed"], 20 + 1)
        self.assertLessEqual(V.budget(self.root, 10, 20)["would_total_cad"], 25.0)

    def test_ceiling_can_be_lowered_but_never_raised(self):
        self.assertEqual(V.budget(self.root, 5, 20, ceiling_cad=1000)["ceiling_cad"], 25.0)
        low = V.budget(self.root, 5, 20, ceiling_cad=2.0)
        self.assertEqual(low["allowed"], 2)                 # 2 x US$0.56 = US$1.12 <= US$1.43
        self.assertLessEqual(low["would_total_cad"], 2.0)

    def test_what_is_already_spent_counts(self):
        for _ in range(30):
            V.record(self.root, usd=0.56, status="submitted")
        b = V.budget(self.root, 5, 5)
        self.assertEqual(b["allowed"], 2)                   # US$16.80 spent of US$17.98: room for 2
        V.record(self.root, usd=0.56)
        V.record(self.root, usd=0.56)
        self.assertEqual(V.budget(self.root, 5, 5)["allowed"], 0)

    def test_damaged_ledger_makes_it_stricter_never_looser(self):
        p = Path(V.spend_path(self.root))
        p.parent.mkdir(parents=True)
        p.write_text('{oops\n{"usd": "lots"}\n{"usd": -5}\n{"nousd": 1}\n\n{"usd": 0.56}\n', encoding="utf-8")
        total, bad = V.spent_usd(self.root)
        self.assertEqual(bad, 4)
        self.assertAlmostEqual(total, 4 * 1.12 + 0.56, places=2)


class OneColour(unittest.TestCase):
    def test_first_frame_is_mostly_coloured_and_only_one_colour_is_left(self):
        import numpy as np
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "a.png"
            im = Image.new("L", (600, 800), 255)
            d = ImageDraw.Draw(im)
            for i, box in enumerate(([40, 40, 280, 280], [320, 40, 560, 280], [40, 320, 280, 560],
                                     [320, 320, 560, 560], [40, 600, 280, 760], [320, 600, 560, 760])):
                d.rectangle(box, outline=0, width=8)
            im.save(p)
            first, last, name = V.frames(str(p), 5, size=(540, 960))
        self.assertIn(name, V.PALETTE_NAMES)
        import marketing_assets as M
        self.assertEqual(len(V.PALETTE_NAMES), len(M.FILL_PALETTE))     # one name per fill colour (AK-102: 12)
        a, b = np.asarray(first, np.float32), np.asarray(last, np.float32)
        changed = (np.abs(a - b).max(-1) > 12).mean()
        self.assertGreater(changed, 0.01)            # something is left to colour
        self.assertLess(changed, 0.35)               # but most of the page is already done
        sat = lambda x: float(((x.max(-1) - x.min(-1)) > 22).mean())    # noqa: E731
        self.assertGreater(sat(a), 0.5 * sat(b))     # the first frame already shows the payoff
        self.assertIn(name, V.prompt_for(name))
        self.assertIn("no eraser", V.prompt_for(name))


class Fal(unittest.TestCase):
    def frames(self):
        return Image.new("RGB", (64, 64), "white"), Image.new("RGB", (64, 64), "pink")

    def test_happy_path_sends_both_our_frames_and_returns_the_video(self):
        fal = FakeFal()
        url = V.generate(KEY, *self.frames(), 5, call=fal, sleep=lambda s: None)
        self.assertEqual(url, fal.video)
        body = fal.calls[0][2]
        self.assertEqual(fal.calls[0][1], V.QUEUE + V.MODEL)
        self.assertTrue(body["start_image_url"].startswith("data:image/jpeg;base64,"))
        self.assertTrue(body["end_image_url"].startswith("data:image/jpeg;base64,"))
        self.assertNotEqual(body["start_image_url"], body["end_image_url"])
        self.assertEqual(body["duration"], "5")
        self.assertNotIn(KEY, json.dumps(fal.calls))

    def test_bad_answers_from_fal_are_refused(self):
        f = self.frames()
        cases = [FakeFal(submit={}), FakeFal(submit={"status_url": "https://evil.example/s", "response_url": "https://evil.example/r"}),
                 FakeFal(status=("FAILED",)), FakeFal(status=("IN_PROGRESS",)),
                 FakeFal(video=None), FakeFal(video="http://v3b.fal.media/x.mp4"), FakeFal(video="https://evil.example/x.mp4"),
                 FakeFal(fail_on="/status")]
        for fal in cases:
            with self.assertRaises(V.AiVideoError):
                V.generate(KEY, *f, 5, call=fal, sleep=lambda s: None, max_wait_s=30)

    def test_error_text_never_contains_the_key(self):
        import urllib.error

        def boom(req, timeout=0):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, io.BytesIO(f"bad key {KEY}".encode()))
        orig = V.urllib.request.urlopen
        V.urllib.request.urlopen = boom
        try:
            with self.assertRaises(V.AiVideoError) as e:
                V.http_json("GET", V.QUEUE + "x", KEY)
        finally:
            V.urllib.request.urlopen = orig
        self.assertNotIn(KEY, str(e.exception))

    def test_download_refuses_anything_that_is_not_an_mp4(self):
        with tempfile.TemporaryDirectory() as t:
            for data in (b"<html>nope</html>", b"", b"x" * 20):
                with self.assertRaises(V.AiVideoError):
                    V.download("https://v3b.fal.media/x.mp4", str(Path(t) / "o.mp4"), Opener(data))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "art").mkdir()
        im = Image.new("L", (600, 800), 255)
        d = ImageDraw.Draw(im)
        d.rectangle([40, 40, 560, 760], outline=0, width=8)
        d.ellipse([120, 120, 480, 480], outline=0, width=8)
        im.save(self.root / "art" / "001-001-jam.png")
        self.mk = self.root / "out" / "b" / "marketing"
        self.mk.mkdir(parents=True)
        self.man = self.mk / "manifest.json"
        self.man.write_text(json.dumps({"book": {"slug": "b", "title": "Test Book"}, "assets": [{"type": "pinterest_pin"}],
                                        "selection": {"candidates": [{"design_id": "001-001-jam", "selected": True, "score": 1}]}}),
                            encoding="utf-8")
        self.mp4 = tiny_mp4(self.root / "src.mp4")

    def tearDown(self):
        self.tmp.cleanup()

    def run_(self, *args, fal=None, key=True):
        if key:
            (self.root / ".env").write_text(f"OTHER=1\nFAL_KEY={KEY}\n", encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = V.main([*args, "--manifest", str(self.man), "--root", str(self.root), "--art-dir", str(self.root / "art")],
                        call=fal or FakeFal(), opener=Opener(self.mp4), sleep=lambda s: None)
        return rc, buf.getvalue()

    def test_plan_and_run_without_yes_spend_nothing(self):
        fal = FakeFal()
        for cmd in (("plan", "--n", "3"), ("run", "--n", "3")):
            rc, out = self.run_(*cmd, fal=fal)
            self.assertEqual(rc, 0)
            self.assertIn("US$0.56", out)                          # the cost is shown before anything is sent
            self.assertIn("Nothing was sent and nothing was spent", out)
        self.assertEqual(fal.calls, [])
        self.assertEqual(V.spent_usd(str(self.root))[0], 0.0)
        self.assertNotIn(KEY, out)

    def test_run_makes_a_labelled_clip_that_ends_on_our_real_page(self):
        rc, out = self.run_("run", "--n", "1", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertNotIn(KEY, out)
        t = json.loads((self.mk / "ai_test" / "manifest.json").read_text(encoding="utf-8"))
        a = t["assets"][0]
        self.assertTrue(a["ai_label_needed"])
        self.assertIn("AI-animated", a["suggested_title"])
        self.assertIn("AI-generated", a["provenance"])
        clip = self.mk / "ai_test" / a["path"]
        self.assertTrue(clip.exists())
        self.assertTrue((self.mk / "ai_test" / (a["path"][:-4] + "_real_page.jpg")).exists())
        self.assertEqual(json.loads(self.man.read_text(encoding="utf-8"))["assets"], [{"type": "pinterest_pin"}])   # live manifest untouched
        self.assertEqual(V.spent_usd(str(self.root))[0], 0.56)
        # the feels-human gate: an AI clip must say it is AI in its words
        self.assertIn("ai_label", {c["id"] for c in FH.check({"text": "Color with me", "platform": "tiktok"},
                                                              str(clip), ai_generated=True)["checks"] if not c["ok"]})
        ok = FH.check({"text": "Color with me. " + V.LABEL, "platform": "tiktok"}, str(clip), ai_generated=True)
        self.assertNotIn("ai_label", {c["id"] for c in ok["checks"] if not c["ok"]})

    def test_a_failed_job_is_still_counted_and_the_ceiling_stops_the_run(self):
        rc, out = self.run_("run", "--n", "3", "--yes", fal=FakeFal(status=("FAILED",)))
        self.assertEqual(rc, 2)
        self.assertEqual(V.spent_usd(str(self.root))[0], round(3 * 0.56, 2))        # counted even though they failed
        for _ in range(40):
            V.record(str(self.root), usd=0.56)
        fal = FakeFal()
        rc, out = self.run_("run", "--n", "3", "--yes", fal=fal)
        self.assertEqual(fal.calls, [])                                              # ceiling reached: nothing sent
        self.assertIn("allows 0", out)

    def test_refusal_before_a_job_exists_is_not_counted_and_stops_the_run(self):
        class Locked(FakeFal):
            def __call__(self, method, url, key, body=None, timeout=60):
                self.calls.append((method, url))
                e = V.AiVideoError('fal answered 403: {"detail":"User is locked. Reason: Exhausted balance."}')
                e.code = 403
                raise e
        fal = Locked()
        rc, out = self.run_("run", "--n", "3", "--yes", fal=fal)
        self.assertEqual(rc, 2)
        self.assertEqual(len(fal.calls), 1)                         # it does not hammer fal with the other clips
        self.assertIn("not charged, not counted", out)
        self.assertEqual(V.spent_usd(str(self.root))[0], 0.0)
        # a server error AFTER submit is different: that one stays counted
        rc, out = self.run_("run", "--n", "1", "--yes", fal=FakeFal(fail_on="/status"))
        self.assertEqual(V.spent_usd(str(self.root))[0], 0.56)

    def test_a_refused_row_can_only_cancel_a_real_submitted_row_once(self):
        root = str(self.root)
        rid = V.record(root, usd=0.56, design="d", status="submitted")
        V.record(root, usd=0.56, design="e", status="submitted")
        for _ in range(3):
            V.record(root, usd=0.0, status="refused", cancels=rid)
        V.record(root, usd=0.0, status="refused", cancels="no-such-row")
        V.record(root, usd=0.0, status="refused")
        self.assertEqual(V.spent_usd(root)[0], 0.56)

    def test_certificate_failure_on_download_falls_back_and_the_address_is_saved_first(self):
        import urllib.error

        class BadCert:
            def __call__(self, req, timeout=0):
                raise urllib.error.URLError("[SSL: CERTIFICATE_VERIFY_FAILED]")
        (self.root / ".env").write_text(f"FAL_KEY={KEY}\n", encoding="utf-8")
        orig = V._curl
        got = []
        try:
            # 1. curl works: the clip is saved
            V.download.__defaults__ = V.download.__defaults__[:-1] + (lambda url, limit: got.append(url) or self.mp4,)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = V.main(["run", "--n", "1", "--yes", "--manifest", str(self.man), "--root", str(self.root),
                             "--art-dir", str(self.root / "art")], call=FakeFal(), opener=BadCert(), sleep=lambda s: None)
            self.assertEqual(rc, 0, buf.getvalue())
            self.assertEqual(len(got), 1)

            # 2. curl fails too: no crash, the clip stays counted, and its address is in the ledger
            def nope(url, limit):
                raise V.AiVideoError("the video could not be downloaded (curl exit 60)")
            V.download.__defaults__ = V.download.__defaults__[:-1] + (nope,)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = V.main(["run", "--n", "1", "--yes", "--manifest", str(self.man), "--root", str(self.root),
                             "--art-dir", str(self.root / "art")], call=FakeFal(), opener=BadCert(), sleep=lambda s: None)
            self.assertIn("FAILED", buf.getvalue())
        finally:
            V.download.__defaults__ = V.download.__defaults__[:-1] + (orig,)
        rows = [json.loads(x) for x in Path(V.spend_path(str(self.root))).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len([r for r in rows if r.get("status") == "generated" and r.get("video_url")]), 2)
        self.assertEqual(V.spent_usd(str(self.root))[0], 1.12)

    def test_an_unexpected_crash_after_submit_is_reported_not_raised(self):
        def explode(url, path, opener=None, **kw):
            raise RuntimeError("disk full")
        orig = V.download
        V.download = explode
        try:
            rc, out = self.run_("run", "--n", "1", "--yes")
        finally:
            V.download = orig
        self.assertEqual(rc, 2)
        self.assertIn("FAILED", out)
        self.assertNotIn(KEY, out)
        self.assertEqual(V.spent_usd(str(self.root))[0], 0.56)

    def test_promote_moves_only_good_clips_once_with_everything_the_coordinator_needs(self):
        import g6_coordinator as C
        for _ in range(3):
            self.assertEqual(self.run_("run", "--n", "1", "--yes")[0], 0)
        tp = self.mk / "ai_test" / "manifest.json"
        t = json.loads(tp.read_text(encoding="utf-8"))
        for a, v in zip(t["assets"], ("good", "fail", None)):
            a["review"] = {"verdict": v} if v else "not a dict"
        tp.write_text(json.dumps(t), encoding="utf-8")
        live = json.loads(self.man.read_text(encoding="utf-8"))
        live["assets"] = [{"path": "pins/p.jpg", "type": "pinterest_pin", "variant_id": "b:pin:1", "dedupe_group": "b:d",
                           "visual_dhash": "0" * 16, "platforms": ["pinterest"]}]
        self.man.write_text(json.dumps(live), encoding="utf-8")
        added, notes = V.promote(str(self.man))
        self.assertEqual(added, 1, notes)
        m, errs = C.load_manifest(str(self.man))                      # the Coordinator accepts it
        self.assertEqual(errs, [])
        a = m["assets"][-1]
        self.assertEqual((a["type"], a["template"]), ("video_ai_hands", "ai_hands"))
        self.assertTrue(a["ai_label_needed"])
        self.assertTrue((self.mk / a["path"]).exists() and (self.mk / a["cover"]).exists())
        self.assertEqual(m["assets"][0]["type"], "pinterest_pin")     # existing assets untouched
        self.assertEqual(V.promote(str(self.man))[0], 0)              # second run adds nothing
        self.assertEqual(len(json.loads(self.man.read_text(encoding="utf-8"))["assets"]), 2)
        rc, out = self.run_("promote")
        self.assertEqual(rc, 0)
        self.assertIn("0 AI-hands clip(s) added", out)

    def test_promote_with_nothing_or_broken_files_fails_cleanly(self):
        with self.assertRaises(V.AiVideoError):
            V.promote(str(self.man))                                  # no test clips yet
        (self.mk / "ai_test").mkdir()
        (self.mk / "ai_test" / "manifest.json").write_text(json.dumps(
            {"assets": [None, 3, {"path": 5}, {"path": "gone.mp4", "review": {"verdict": "good"}}]}), encoding="utf-8")
        added, notes = V.promote(str(self.man))
        self.assertEqual(added, 0)
        self.assertTrue(any("file missing" in n for n in notes))
        self.man.write_text("{broken", encoding="utf-8")
        with self.assertRaises(V.AiVideoError):
            V.promote(str(self.man))

    def test_no_key_or_bad_input_never_spends(self):
        fal = FakeFal()
        rc, out = self.run_("run", "--n", "1", "--yes", fal=fal, key=False)
        self.assertEqual(rc, 2)
        self.assertIn("FAL_KEY is not in .env", out)
        self.man.write_text("{broken", encoding="utf-8")
        self.assertEqual(self.run_("run", "--n", "1", "--yes", fal=fal)[0], 2)
        for bad in (("--n", "0"), ("--n", "999"), ("--ceiling-cad", "-3")):
            self.assertEqual(self.run_("run", *bad, "--yes", fal=fal)[0], 2)
        self.assertEqual(fal.calls, [])
        self.assertEqual(V.spent_usd(str(self.root))[0], 0.0)


if __name__ == "__main__":
    unittest.main()
