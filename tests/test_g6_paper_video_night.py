"""Tests for tools/agents/g6_paper_video_night.py (AK-72): it renders only when it is safe.

    python -m unittest tests/test_g6_paper_video_night.py
Nothing is rendered here: the render command, the clock and the memory probe are fakes.
"""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "agents"))
import ai_runtime as AI  # noqa: E402
import g6_paper_video_night as N  # noqa: E402


class Night(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mk = self.root / "out" / "b" / "marketing"
        (self.mk / "video").mkdir(parents=True)
        self.man = self.mk / "manifest.json"
        self.man.write_text(json.dumps({"assets": []}), encoding="utf-8")
        self.clock = dt.datetime(2026, 11, 13, 5, 15)
        self.calls, self.logs = [], []
        os.environ.pop("AI_LOCK_PATH", None)

    def tearDown(self):
        self.tmp.cleanup()

    def tick(self, s):
        self.clock += dt.timedelta(seconds=s)

    def render_ok(self, cmd, **kw):
        """Fake g6_paper_video: adds one close-up asset with a real file, like the real tool."""
        self.calls.append(cmd)
        self.assertTrue((self.root / "data" / "ai_runtime.lock").exists())      # lock held while rendering
        m = json.loads(self.man.read_text(encoding="utf-8"))
        k = sum(1 for a in m["assets"] if a.get("type") == N.KIND) + 1
        (self.mk / "video" / f"c{k}.mp4").write_bytes(b"x")
        m["assets"].append({"type": N.KIND, "path": f"video/c{k}.mp4"})
        self.man.write_text(json.dumps(m), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="close-up video made", stderr="")

    def go(self, mem, runner=None, n=2, until="07:30"):
        return N.run(str(self.root), n, 700, until, None, mem=mem, runner=runner or self.render_ok,
                     now=lambda: self.clock, sleep=self.tick, log=self.logs.append)

    def test_renders_one_at_a_time_and_stops_when_done(self):
        rc = self.go(lambda: {"avail_mb": 900})
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual([c[c.index("--n") + 1] for c in self.calls], ["1", "2"])
        self.assertFalse((self.root / "data" / "ai_runtime.lock").exists())     # lock given back

    def test_low_memory_never_renders_and_gives_up_at_the_deadline(self):
        for mem in (lambda: {"avail_mb": 699}, lambda: None, lambda: (_ for _ in ()).throw(OSError("x"))):
            self.clock = dt.datetime(2026, 11, 13, 5, 15)
            self.calls.clear()
            self.assertEqual(self.go(mem), 3)
            self.assertEqual(self.calls, [])
            self.assertGreaterEqual(self.clock, dt.datetime(2026, 11, 13, 7, 30))

    def test_memory_is_rechecked_before_every_video(self):
        seq = iter([900] + [100] * 500)
        rc = self.go(lambda: {"avail_mb": next(seq)})
        self.assertEqual(rc, 3)
        self.assertEqual(len(self.calls), 1)          # the second one never started

    def test_waits_while_an_ai_job_holds_the_lock(self):
        self.assertTrue(AI.acquire(str(self.root), 0, 1500))       # an AI job is running
        rc = self.go(lambda: {"avail_mb": 900})
        self.assertEqual(rc, 3)
        self.assertEqual(self.calls, [])
        self.assertTrue((self.root / "data" / "ai_runtime.lock").exists())      # not stolen, not removed

    def test_failed_render_stops_and_releases_the_lock(self):
        bad = lambda cmd, **kw: SimpleNamespace(returncode=2, stdout="", stderr="FAILED: art not found")  # noqa: E731
        self.assertEqual(self.go(lambda: {"avail_mb": 900}, bad), 2)
        self.assertFalse((self.root / "data" / "ai_runtime.lock").exists())

        def hang(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 1500)
        self.assertEqual(self.go(lambda: {"avail_mb": 900}, hang), 2)
        self.assertFalse((self.root / "data" / "ai_runtime.lock").exists())

    def test_already_done_or_unreadable_manifest_renders_nothing(self):
        self.man.write_text("{broken", encoding="utf-8")
        self.assertEqual(self.go(lambda: {"avail_mb": 900}), 0)
        self.man.write_text(json.dumps({"assets": [None, 3, {"type": N.KIND, "path": "video/gone.mp4"}]}),
                            encoding="utf-8")
        self.assertEqual(N.missing(str(self.man), 2), 2)        # a listed file that isn't there doesn't count
        self.assertEqual(self.calls, [])

    def test_deadline_rolls_to_tomorrow_and_bad_time_is_refused(self):
        now = dt.datetime(2026, 11, 12, 20, 0)
        self.assertEqual(N.deadline("07:30", now), dt.datetime(2026, 11, 13, 7, 30))
        self.assertEqual(N.deadline("21:00", now), dt.datetime(2026, 11, 12, 21, 0))
        self.assertEqual(N.main(["--root", str(self.root), "--until", "soon"]), 2)


if __name__ == "__main__":
    unittest.main()
