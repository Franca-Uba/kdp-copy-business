"""Dashboard speed (AK-82): pages come from one snapshot built in the background; pictures come as thumbnails.

Broken input on purpose: a picture that isn't one, a thumbnail folder that can't be written, Jira that hangs.

    python -m unittest tests/test_dash_speed.py -v
"""
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
import dashboard as D  # noqa: E402


def write(p: Path, text) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    (p.write_bytes if isinstance(text, bytes) else lambda x: p.write_text(x, encoding="utf-8"))(text)
    return p


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "tools").mkdir()
        D.invalidate()
        D._snap["id"] = 0

    def tearDown(self):
        D.invalidate()
        self.tmp.cleanup()


class Snapshot(Base):
    def test_fresh_snapshot_is_reused_and_old_one_is_rebuilt_in_the_background(self):
        a = D.snapshot(self.root, False)
        self.assertIs(D.snapshot(self.root, False), a, "within 20 s the same snapshot answers")
        write(self.root / "data/state/g0_new.json", json.dumps({"agent_id": "g0_new", "name": "New One", "status": "LIVE"}))
        D._snap["at"] = time.time() - D.SNAP_FRESH_S - 1
        b = D.snapshot(self.root, False)
        self.assertIs(b, a, "an old snapshot still answers at once")
        for _ in range(100):
            if D._snap["s"] is not a and not D._snap["busy"]:
                break
            time.sleep(0.05)
        self.assertIsNot(D._snap["s"], a, "a new one was built in the background")
        self.assertIn("New One", D.render("agents", D.snapshot(self.root, False)))

    def test_very_old_or_invalidated_snapshot_is_rebuilt_before_answering(self):
        a = D.snapshot(self.root, False)
        D._snap["at"] = time.time() - D.SNAP_MAX_S - 1
        self.assertIsNot(D.snapshot(self.root, False), a)
        b = D.snapshot(self.root, False)
        D.invalidate()
        self.assertIsNot(D.snapshot(self.root, False), b, "after an answer is saved, the next page is fresh")

    def test_rendered_page_is_cached_per_snapshot_and_per_filter(self):
        D.snapshot(self.root, False)
        calls = []
        make = lambda: calls.append(1) or "<p>x</p>"
        D.cached_page("today", "", {}, make)
        D.cached_page("today", "", {}, make)
        D.cached_page("today", "", {"cl": ["posted"]}, make)
        self.assertEqual(len(calls), 2)
        D.invalidate()
        D.snapshot(self.root, False)
        D.cached_page("today", "", {}, make)
        self.assertEqual(len(calls), 3, "a new snapshot renders again")

    def test_a_failing_background_rebuild_keeps_the_old_snapshot(self):
        a = D.snapshot(self.root, False)
        orig = D.collect
        D.collect = lambda *x, **k: 1 / 0
        try:
            D._snap["at"] = time.time() - D.SNAP_FRESH_S - 1
            self.assertIs(D.snapshot(self.root, False), a)
            for _ in range(100):
                if not D._snap["busy"]:
                    break
                time.sleep(0.05)
            self.assertIs(D._snap["s"], a)
            self.assertFalse(D._snap["busy"], "the next click may try again")
        finally:
            D.collect = orig


class Thumbnails(Base):
    def test_thumbnail_is_small_made_once_and_never_breaks_the_picture(self):
        from PIL import Image
        src = self.root / "out/book/pin.jpg"
        src.parent.mkdir(parents=True)
        Image.new("RGB", (1000, 1500), (200, 120, 90)).save(src, "JPEG", quality=95)
        th = D.thumb_file(self.root, src, "360")
        self.assertNotEqual(th, src)
        with Image.open(th) as im:
            self.assertLessEqual(im.size[0], 360)
        self.assertLess(th.stat().st_size, src.stat().st_size)
        self.assertEqual(D.thumb_file(self.root, src, "360"), th, "made once")
        self.assertEqual(D.thumb_file(self.root, src, "9999").name != th.name, True)
        bad = write(self.root / "out/book/not-a-picture.png", b"this is text")
        self.assertEqual(D.thumb_file(self.root, bad, "360"), bad, "a broken picture is served as it is")
        self.assertEqual(D.thumb_file(self.root, src, "abc"), src)
        vid = write(self.root / "out/book/v.mp4", b"x")
        self.assertEqual(D.thumb_file(self.root, vid, "360"), vid)

    def test_cards_ask_for_thumbnails_and_the_link_keeps_the_full_picture(self):
        self.assertTrue(D.thumb_url("out/b/p.jpg").startswith("/thumb?p=out%2Fb%2Fp.jpg&w="))


class Server(Base):
    def test_pages_answer_fast_and_thumb_stays_inside_book_folders(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), D.make_handler(self.root, False))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            urllib.request.urlopen(base + "/today", timeout=30).read()          # first: builds the snapshot
            t0 = time.time()
            for pg in ("today", "needs", "agents", "books", "marketing", "cost"):
                urllib.request.urlopen(f"{base}/{pg}", timeout=30).read()
            self.assertLess((time.time() - t0) / 6, 0.3, "under 300 ms a page once the snapshot exists")
            for bad in ("/thumb?p=../../etc/passwd", "/thumb?p=data/state/x.json", "/thumb?p="):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.urlopen(base + bad, timeout=10)
                self.assertEqual(cm.exception.code, 404)
        finally:
            srv.shutdown()
            srv.server_close()


class JiraNeverBlocks(Base):
    def test_old_jira_answer_is_shown_while_jira_is_asked_again(self):
        D._jira_cache.update(at=0.0, data={"issues": {"AK-1": {"summary": "x", "status": "Done"}}, "label": "LIVE"}, busy=False)
        gate = threading.Event()
        orig = urllib.request.urlopen
        urllib.request.urlopen = lambda *a, **k: gate.wait(5) or (_ for _ in ()).throw(OSError("slow"))
        try:
            t0 = time.time()
            got = D.read_jira(self.root, {"_jira_creds": ("a", "b")}, True)
            self.assertLess(time.time() - t0, 0.5, "a click never waits for Jira")
            self.assertIn("AK-1", got["issues"])
        finally:
            gate.set()
            urllib.request.urlopen = orig
            for _ in range(100):
                if not D._jira_cache.get("busy"):
                    break
                time.sleep(0.05)
            self.assertIn("AK-1", (D._jira_cache["data"] or {}).get("issues", {}), "Jira down: the old answer is kept")
            D._jira_cache.update(at=0.0, data=None, busy=False)


if __name__ == "__main__":
    unittest.main()
