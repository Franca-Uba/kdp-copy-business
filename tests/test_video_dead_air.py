"""12 Dec, the "2-second rule": no video stretch stays frozen longer than 2.5 s; longer still stretches are
jump-cut down to 0.6 s, the hook's opening is never cut, and the calm colour-along is left alone."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tools" / "agents"))
import marketing_assets as M  # noqa: E402
import g6_video_finish as F  # noqa: E402

FPS = 30


def frames(pattern):
    """pattern: [(seconds, moving?)] -> synthetic frames (n, 8, 8, 3)."""
    out, v = [], 0
    for sec, moving in pattern:
        for _ in range(int(sec * FPS)):
            if moving:
                v = (v + 40) % 255
            out.append(np.full((8, 8, 3), v, np.uint8))
    return np.array(out)


def total(segs):
    return sum(b - a for a, b in segs)


class KeepSegments(unittest.TestCase):
    def test_all_moving_keeps_everything(self):
        self.assertEqual(len(F.keep_segments(frames([(10, True)]), FPS)), 1)

    def test_short_pause_is_kept(self):
        self.assertEqual(len(F.keep_segments(frames([(4, True), (2, False), (4, True)]), FPS)), 1)

    def test_long_freeze_is_cut_to_keep_still(self):
        segs = F.keep_segments(frames([(4, True), (5, False), (4, True)]), FPS)
        self.assertEqual(len(segs), 2)
        self.assertAlmostEqual(total(segs), 4 + F.KEEP_STILL_S + 4, delta=0.15)

    def test_hook_opening_is_never_cut(self):
        segs = F.keep_segments(frames([(6, False), (6, True)]), FPS)
        self.assertGreaterEqual(segs[0][1], F.HOOK_SECONDS - 0.01)
        self.assertEqual(segs[0][0], 0.0)

    def test_frozen_end_is_trimmed(self):
        segs = F.keep_segments(frames([(6, True), (8, False)]), FPS)
        self.assertAlmostEqual(total(segs), 6 + F.KEEP_STILL_S, delta=0.15)

    def test_tiny_or_empty_input(self):
        self.assertEqual(F.keep_segments(np.zeros((0, 8, 8, 3), np.uint8), FPS), [(0.0, 0.0)])
        self.assertEqual(len(F.keep_segments(frames([(0.05, True)]), FPS)), 1)


class RealClip(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def clip(self):
        """4 s moving colour, 5 s frozen, 4 s moving, with sound."""
        p = os.path.join(self.d, "base.mp4")
        src = "testsrc2=s=216x384:r=30"
        fc = ("[0:v]trim=0:4,setpts=PTS-STARTPTS[a];[0:v]trim=4:4.04,setpts=PTS-STARTPTS,tpad=stop_mode=clone:"
              "stop_duration=5[b];[0:v]trim=9:13,setpts=PTS-STARTPTS[c];[a][b][c]concat=n=3:v=1:a=0,format=yuv420p[v]")
        subprocess.run([M.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"{src}:d=14", "-f", "lavfi", "-i",
                        "sine=f=440:r=48000:d=14", "-filter_complex", fc, "-map", "[v]", "-map", "1:a", "-t", "13",
                        "-c:v", "libx264", "-c:a", "aac", p], check=True)
        return p

    def test_frozen_stretch_is_cut_from_the_real_video(self):
        base = self.clip()
        segs = F.dead_air_segments(base, 0.0, 13.0)
        self.assertEqual(len(segs), 2)
        self.assertEqual(F.dead_air_segments(base, 0.0, 13.0, kind="video_calm"), [(0.0, 13.0)])
        out = os.path.join(self.d, "out.mp4")
        page = Image.new("RGB", (216, 384), (200, 120, 90))
        cover = os.path.join(self.d, "cover.png")
        page.save(cover)
        with Image.open(cover) as im:
            cov = im.copy()
        info = F._cut(base, out, "instagram", "A hook line", page, cov, F.cut_for("instagram"), 0.0, 13.0,
                      216, 384, True, segs=segs)
        self.assertEqual(info["jump_cuts"], 1)
        dur = M.probe(out)["duration"]
        self.assertAlmostEqual(dur, 4 + F.KEEP_STILL_S + 4 + F.END_SECONDS, delta=0.4)
        self.assertTrue(M.probe(out)["has_audio"])


if __name__ == "__main__":
    unittest.main()
