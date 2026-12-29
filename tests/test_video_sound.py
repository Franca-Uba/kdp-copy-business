"""AK-61/AK-109: licensed sound for marketing videos, and the reviewer's audio guard, against broken input.

Run: python -m unittest tests/test_video_sound.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tools", "agents"))
import video_sound as VS  # noqa: E402

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def tiny_video(path: str, seconds: float = 3.0) -> None:
    """A small video with a silent track, like VideoWriter makes."""
    subprocess.run([VS.FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", f"color=c=0xf4ede0:s=160x288:r=30:d={seconds}",
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", path],
                   check=True, capture_output=True)


def lib_copy(d: str, mutate=None) -> str:
    """A copy of the real library in `d`; `mutate(tracks, d)` breaks it on purpose."""
    lib = os.path.join(d, "lib")
    os.makedirs(lib)
    with open(os.path.join(VS.LIB_DIR, "library.json"), encoding="utf-8") as f:
        raw = json.load(f)
    raw["tracks"] = [t for t in raw["tracks"] if not t.get("retired")]
    for t in raw["tracks"]:
        shutil.copy(os.path.join(VS.LIB_DIR, t["file"]), lib)
    if mutate:
        mutate(raw["tracks"], lib)
    with open(os.path.join(lib, "library.json"), "w", encoding="utf-8") as f:
        json.dump(raw, f)
    return lib


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class Library(unittest.TestCase):
    def test_real_library_is_complete_and_licensed(self):
        lib, problems = VS.load_library()
        self.assertEqual(problems, [])
        self.assertTrue({"foley_pencil_scratchings", "foley_turning_a_page"} <= set(lib))
        self.assertNotIn("music_ambient_piano_wilfredor", lib)               # AK-109: retired
        self.assertFalse(os.path.exists(os.path.join(VS.LIB_DIR, "music_ambient_piano_wilfredor.ogg")))
        for t in lib.values():
            self.assertIn(t["licence"], VS.ALLOWED_LICENCES)
            self.assertTrue(t["source_page"].startswith("https://commons.wikimedia.org/wiki/File:"))
        with open(os.path.join(VS.LIB_DIR, "LICENSES.md"), encoding="utf-8") as f:
            text = f.read()
        for t in lib.values():                       # every track's evidence is written down
            self.assertIn(t["file"], text)

    def test_broken_tracks_are_refused(self):
        def mutate(tracks, lib):
            by = {t["id"]: t for t in tracks}
            by["music_lofi_luisalvaz_001"]["licence"] = "CC-BY-4.0"           # not allowed
            tracks.append({"id": "nolicence", "file": by["music_lofi_luisalvaz_001"]["file"]})  # unknown
            for t in tracks:                                                   # every other track: wrong hash
                if t["id"] in by and t["id"] not in ("foley_turning_a_page", "foley_pencil_scratchings",
                                                     "music_lofi_luisalvaz_001"):
                    t["sha256"] = "0" * 64
            os.remove(os.path.join(lib, by["foley_turning_a_page"]["file"]))   # missing
            p = os.path.join(lib, by["foley_pencil_scratchings"]["file"])      # corrupt, hash "fixed"
            with open(p, "wb") as f:
                f.write(b"OggS" + os.urandom(4000))
            by["foley_pencil_scratchings"]["sha256"] = VS.sha256_file(p)
            tracks.append({"id": "nofile"})                                    # malformed
        with tempfile.TemporaryDirectory() as d:
            lib, problems = VS.load_library(lib_copy(d, mutate))
        self.assertEqual(lib, {})
        joined = " | ".join(problems)
        for why in ("not on the allowed list", "no licence recorded", "file missing",
                    "can't be decoded", "malformed"):
            self.assertIn(why, joined)

    def test_changed_file_fails_its_hash(self):
        def mutate(tracks, lib):
            with open(os.path.join(lib, tracks[0]["file"]), "ab") as f:
                f.write(b"x")
        with tempfile.TemporaryDirectory() as d:
            lib, problems = VS.load_library(lib_copy(d, mutate))
        self.assertNotIn("music_lofi_luisalvaz_001", lib)
        self.assertIn("sha256", " ".join(problems))

    def test_unreadable_library_file(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "library.json"), "w") as f:
                f.write("{not json")
            lib, problems = VS.load_library(d)
        self.assertEqual(lib, {})
        self.assertIn("unreadable", problems[0])


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class Mix(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="vs_test_")
        self.v = os.path.join(self.d, "flipthrough.mp4")
        tiny_video(self.v)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_mixes_licensed_sound_near_minus_14(self):
        side = VS.apply_sound(self.v, "video_flipthrough", [0.8, 1.9], scores={})
        self.assertIn(side["status"], ("mixed", "held"), side["problems"])
        ids = [t["id"] for t in side["tracks"]]
        self.assertIn("foley_turning_a_page", ids)
        self.assertTrue(all(t["licence"] in VS.ALLOWED_LICENCES for t in side["tracks"]))
        self.assertIn(side["sound_recipe"]["key"], ("asmr_only",) + tuple(
            f"bed:{m}" for m in ("warm", "gentle", "bright", "lively")))
        self.assertTrue(side["choice"]["reason"])
        loud = side["loudness"]
        self.assertGreater(loud["mean_volume_db"], VS.SILENT_DB)            # not silent
        self.assertLess(abs(loud["lufs"] - VS.TARGET_LUFS), 3.0)
        self.assertLessEqual(loud["true_peak_db"], -1.0)
        facts = VS.audio_facts(self.v)                                      # sidecar matches file
        self.assertEqual(facts["status"], side["status"])
        self.assertEqual(VS.licence_findings(facts), ([], []))
        self.assertEqual(VS.duration(self.v) is not None, True)

    def test_no_usable_track_falls_back_to_silent(self):
        with open(os.path.join(self.d, "library.json"), "w") as f:
            json.dump({"tracks": [{"id": "x", "file": "x.ogg", "licence": "royalty-free",
                                   "licence_url": "u", "source_page": "s"}]}, f)
        side = VS.apply_sound(self.v, "video_kenburns", lib_dir=self.d)
        self.assertEqual(side["status"], "silent_fallback")
        self.assertLessEqual(side["loudness"]["mean_volume_db"] or -91, VS.SILENT_DB)
        self.assertIn("not on the allowed list", " ".join(side["problems"]))
        self.assertIsNotNone(VS.duration(self.v))                           # video still plays
        rej, esc = VS.licence_findings(VS.audio_facts(self.v))
        self.assertEqual(rej, [])
        self.assertIn("no sound", esc[0])

    def test_unknown_video_type_stays_silent(self):
        side = VS.apply_sound(self.v, "video_mystery")
        self.assertEqual(side["status"], "silent_fallback")

    def test_corrupt_video_raises(self):
        bad = os.path.join(self.d, "bad.mp4")
        with open(bad, "wb") as f:
            f.write(b"\x00" * 500)
        with self.assertRaises(RuntimeError):
            VS.apply_sound(bad, "video_kenburns")

    def test_stale_missing_and_corrupt_sidecars_are_unknown(self):
        self.assertEqual(VS.audio_facts(self.v)["status"], "unknown")       # no sidecar yet
        VS.apply_sound(self.v, "video_kenburns")
        with open(self.v, "ab") as f:                                       # video changed after
            f.write(b"\0")
        self.assertIn("different version", VS.audio_facts(self.v)["problem"])
        with open(VS.sidecar_path(self.v), "w") as f:
            f.write("{oops")
        self.assertIn("unreadable", VS.audio_facts(self.v)["problem"])


class Guard(unittest.TestCase):
    def facts(self, **kw):
        f = {"status": "mixed", "tracks": [{"title": "t", "licence": "CC0-1.0", "licence_url": "u",
                                            "source_page": "s"}], "mean_volume_db": -18}
        f.update(kw)
        return f

    def test_unlicensed_or_unknown_licence_rejects(self):
        for lic in (None, "", "CC-BY-4.0", "royalty-free", "unknown"):
            rej, _ = VS.licence_findings(self.facts(tracks=[{"title": "t", "licence": lic,
                                                              "licence_url": "u", "source_page": "s"}]))
            self.assertTrue(rej, lic)

    def test_licence_without_source_rejects(self):
        rej, _ = VS.licence_findings(self.facts(tracks=[{"title": "t", "licence": "CC0-1.0"}]))
        self.assertTrue(rej)

    def test_unknown_silent_or_trackless_escalates(self):
        for f in ({"status": "unknown", "problem": "p"}, {"status": "silent_fallback"},
                  self.facts(tracks=[]), self.facts(mean_volume_db=-80)):
            rej, esc = VS.licence_findings(f)
            self.assertEqual(rej, [])
            self.assertTrue(esc, f)


class Reviewer(unittest.TestCase):
    """The Content Reviewer never approves a video whose sound licence is missing or unknown."""
    def setUp(self):
        import g6_content_reviewer as R
        self.R = R

    def approved(self):
        return {"verdict": "approve", "reasons": ["passes every check"], "escalate": [], "_esc_all": []}

    def test_images_are_untouched(self):
        self.assertIsNone(self.R.audio_facts("x/pin.png"))
        self.assertEqual(self.R.apply_audio(self.approved(), None)["verdict"], "approve")

    def test_missing_sidecar_escalates_never_silently_approves(self):
        with tempfile.TemporaryDirectory() as d:
            v = os.path.join(d, "v.mp4")
            open(v, "wb").close()
            j = self.R.apply_audio(self.approved(), self.R.audio_facts(v))
        self.assertEqual(j["verdict"], "approve")
        self.assertTrue(any("sound not checked" in e for e in j["escalate"]))
        self.assertTrue(any("sound not checked" in e for e in j["_esc_all"]))

    def test_bad_licence_rejects(self):
        facts = {"status": "mixed", "tracks": [{"title": "Hit song", "licence": "all rights reserved"}]}
        j = self.R.apply_audio(self.approved(), facts)
        self.assertEqual(j["verdict"], "reject")
        self.assertIn("sound licence problem", j["reasons"][0])
        self.assertEqual(j["escalate"], [])

    def test_escalation_survives_ai_approve(self):
        j = self.R.apply_audio(self.approved(), {"status": "silent_fallback"})
        ai = {"status": "ok", "answer": {"verdict": "approve", "scores": {}, "what_i_saw": "x",
                                         "reasons": ["fine"], "fixes": [], "escalate_why": ""}}
        out = self.R.combine(j, ai)
        self.assertEqual(out["verdict"], "approve")
        self.assertTrue(any("no sound" in e for e in out["escalate"]))     # the owner still sees it

    def test_ai_task_carries_audio_facts(self):
        task = self.R.ai_task({"platform": "tiktok"}, {"reasons": [], "escalate": []}, None, [],
                              ["visual_1.jpg"], {"status": "mixed", "mood": "cozy lo-fi"})
        self.assertIn('"audio"', task)
        self.assertIn("cozy lo-fi", task)
        self.assertNotIn('"audio"', self.R.ai_task({"platform": "pinterest"}, {"reasons": [], "escalate": []},
                                                   None, [], ["visual_1.jpg"]))

    def test_checklist_items_all_sourced_and_in_the_brief(self):
        with open(os.path.join(ROOT, "docs", "agents", "video-review-checklist.md"), encoding="utf-8") as f:
            checklist = f.read()
        with open(self.R.AI_BRIEF, encoding="utf-8") as f:
            brief = f.read()
        for n in range(1, 10):
            row = [ln for ln in checklist.splitlines() if ln.startswith(f"| V{n} |")]
            self.assertEqual(len(row), 1, f"V{n}")
            self.assertTrue("http" in row[0] or "CLAUDE.md" in row[0], f"V{n} has no source")
        for n in range(1, 9):
            self.assertIn(f"**V{n} ", brief)

    def test_ai_task_carries_video_format(self):
        fmt = {"duration_s": 9.3, "width": 1080, "height": 1920}
        task = self.R.ai_task({"platform": "tiktok"}, {"reasons": [], "escalate": []}, None, [],
                              ["visual_1.jpg"], None, fmt)
        self.assertIn('"video_format"', task)
        self.assertIsNone(self.R._video_format("pin.png"))

    def test_brief_tells_the_ai_to_judge_sound(self):
        with open(self.R.AI_BRIEF, encoding="utf-8") as f:
            brief = f.read()
        for must in ("Sound (videos only)", "CC0-1.0", "public-domain", "silent_fallback", "-14 LUFS"):
            self.assertIn(must, brief)


if __name__ == "__main__":
    unittest.main()
