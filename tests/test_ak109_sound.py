"""AK-109: the Sound Director, the stroke sound, the measured gate and the sound dimension,
tested against broken input (missing/corrupt track, checksum mismatch, licence off the list, silent
render, clipped render, a library of one track or none, a video with no strokes).

Run: python tests/test_ak109_sound.py
"""
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tools", "agents"))
import stroke_sound as SS  # noqa: E402
import video_sound as VS  # noqa: E402

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
NOW = dt.datetime(2026, 11, 18, 12, 0, tzinfo=dt.timezone.utc)
FPS = 30


def run(*a):
    subprocess.run([VS.FFMPEG, "-nostdin", "-v", "error", "-y", *a], check=True, capture_output=True)


def video(path, seconds=8.0):
    run("-f", "lavfi", "-i", f"testsrc=s=160x288:r=30:d={seconds}", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", path)


def strokes(n=240, seed=3):
    rng = np.random.default_rng(seed)
    act, spd, trn = np.zeros(n, np.float32), np.zeros(n, np.float32), np.zeros(n, np.float32)
    i = 3
    while i < n - 12:
        L = int(rng.integers(15, 45))
        act[i:i + L], spd[i:i + L], trn[min(n - 1, i + L - 1)] = 1, rng.uniform(8, 25), 1
        i += L + int(rng.integers(2, 6))
    return act, spd, trn


def own(d, tool="marker", seconds=8.0, seed=3, act=None):
    a, s, t = strokes(int(seconds * FPS), seed) if act is None else act
    w = os.path.join(d, f"{tool}_{seed}.wav")
    VS.write_wav(w, SS.synth(tool, a, s, t, seconds, seed, FPS))
    return {tool: VS.own_track(w, tool, "tools/stroke_sound.py")}


def bed_file(path, freq=330, seconds=20):
    """A music-like test bed: a few tones that change every half second over soft noise."""
    expr = f"0.2*sin(2*PI*{freq}*(1+0.25*floor(mod(t*2,4)))*t)+0.1*sin(2*PI*{freq * 1.5}*t)"
    run("-f", "lavfi", "-i", f"aevalsrc='{expr}':s=48000:d={seconds}", "-f", "lavfi",
        "-i", f"anoisesrc=c=pink:a=0.03:d={seconds}:r=48000", "-filter_complex", "amix=inputs=2:normalize=0",
        "-ac", "2", "-c:a", "libvorbis", path)


def library(d, n_beds=3, extra=None):
    """A test library in d with n_beds measured CC0 beds plus the real pencil foley."""
    tracks = []
    for i in range(n_beds):
        f = f"bed{i}.ogg"
        bed_file(os.path.join(d, f), 220 + 70 * i)
        tracks.append({"id": f"bed{i}", "file": f, "role": "music", "title": f"Bed {i}", "artist": "test",
                       "licence": "CC0-1.0", "licence_url": "https://creativecommons.org/publicdomain/zero/1.0/",
                       "source_page": f"https://commons.wikimedia.org/wiki/File:Bed{i}.ogg",
                       "mood_tag": ["warm", "gentle", "bright"][i % 3], "lufs": -20.0,
                       "sha256": VS.sha256_file(os.path.join(d, f))})
    src = os.path.join(VS.LIB_DIR, "foley_pencil_scratchings.ogg")
    shutil.copy(src, d)
    with open(os.path.join(VS.LIB_DIR, "library.json"), encoding="utf-8") as fh:
        real = {t["id"]: t for t in json.load(fh)["tracks"]}
    tracks.append(real["foley_pencil_scratchings"])
    for t in extra or []:
        tracks.append(t)
    with open(os.path.join(d, "library.json"), "w", encoding="utf-8") as fh:
        json.dump({"tracks": tracks}, fh)
    return d


class StrokeSound(unittest.TestCase):
    def centroid(self, x):
        P = np.abs(np.fft.rfft(x)) ** 2
        f = np.fft.rfftfreq(len(x), 1 / SS.SR)
        return float((P * f).sum() / P.sum())

    def test_marker_and_pencil_sound_different(self):
        a, s, t = strokes()
        mk = SS.synth("marker", a, s, t, 8, 1, FPS)
        pc = SS.synth("pencil", a, s, t, 8, 1, FPS)
        self.assertLess(self.centroid(mk) + 700, self.centroid(pc))       # felt tip lower than graphite
        self.assertEqual(len(mk), 8 * SS.SR)
        self.assertLessEqual(float(np.abs(mk).max()), 1.0)

    def test_strokes_vary_and_seeds_differ(self):
        a = np.zeros(240, np.float32)
        a[10:60] = 1
        a[100:150] = 1                       # two identical strokes on screen
        s = a * 15
        x = SS.synth("marker", a, s, None, 8, 5, FPS)
        one, two = x[int(10 / FPS * SS.SR):int(60 / FPS * SS.SR)], x[int(100 / FPS * SS.SR):int(150 / FPS * SS.SR)]
        self.assertLess(abs(np.corrcoef(one[:len(two)], two[:len(one)])[0, 1]), 0.3)   # not a copy
        self.assertFalse(np.allclose(x, SS.synth("marker", a, s, None, 8, 6, FPS)))

    def test_cap_click_at_the_start_and_end(self):
        a = np.zeros(240, np.float32)
        a[30:200] = 1
        x = SS.synth("marker", a, a * 10, None, 8, 2, FPS)
        early = np.abs(x[:int(0.95 * SS.SR)]).max()
        self.assertGreater(early, 0.1)                                     # cap off before the first stroke
        tail = np.abs(x[int(200 / FPS * SS.SR):int((200 / FPS + 0.6) * SS.SR)]).max()
        self.assertGreater(tail, 0.1)                                      # cap back on after the last

    def test_no_strokes_is_room_tone_not_an_error(self):
        x = SS.synth("pencil", np.zeros(240), np.zeros(240), None, 8, 1, FPS)
        rms = float(np.sqrt((x ** 2).mean()))
        self.assertGreater(rms, 1e-4)
        self.assertLess(rms, 0.01)
        self.assertEqual(len(SS.synth("wash", [], [], None, 2, 1, FPS)), 2 * SS.SR)
        with self.assertRaises(ValueError):
            SS.synth("crayon", [1], [1], None, 1, 1, FPS)

    def test_bloom_and_motion_signals(self):
        T = np.full((50, 50), np.inf)
        T[:25] = np.linspace(2, 5, 25)[:, None]
        act, spd = SS.activity_from_growth(T, 8, FPS, 0.2)
        self.assertEqual(len(act), 240)
        self.assertTrue(act[int(3 * FPS)] and not act[int(7 * FPS)])
        a, s, t = SS.activity_from_motion(np.concatenate([np.zeros(30), np.ones(60) * 3, np.zeros(30)]))
        self.assertTrue(a[40] and not a[5])
        self.assertEqual(len(SS.activity_from_motion(np.zeros(0))[0]), 0)


class Director(unittest.TestCase):
    def lib(self, n):
        return {f"b{i}": {"id": f"b{i}", "role": "music", "title": f"B{i}", "mood_tag": ["warm", "gentle", "bright"][i % 3]}
                for i in range(n)}

    def test_no_bed_twice_in_a_week_then_asmr_only(self):
        lib, hist, beds = self.lib(3), [], []
        for i in range(30):
            c = VS.direct("video_marker", f"v{i}.mp4", lib, True, None, hist, NOW, {})
            self.assertTrue(c["reason"])
            if c["bed"]:
                beds.append(c["bed"])
                hist.append({"video": f"v{i}.mp4", "bed": c["bed"]})
        self.assertEqual(len(beds), len(set(beds)))                         # never repeats
        self.assertEqual(len(beds), 3)                                     # all used once, then ASMR-only
        c = VS.direct("video_marker", "late.mp4", lib, True, None, hist, NOW, {})
        self.assertEqual(c["recipe"], "asmr_only")

    def test_seeded_and_recorded(self):
        a = VS.direct("video_closeup", "x.mp4", self.lib(4), True, {"angle": "gift", "platforms": ["tiktok"]}, [], NOW, {})
        b = VS.direct("video_closeup", "x.mp4", self.lib(4), True, {"angle": "gift", "platforms": ["tiktok"]}, [], NOW, {})
        self.assertEqual(a, b)
        self.assertEqual(a["inputs"]["season"], "autumn")
        self.assertEqual(a["inputs"]["angle"], "gift")

    def test_no_data_behaves_exactly_as_default(self):
        for sc in ({}, {"tiktok": {}}, {"tiktok": {"asmr_only": {"score": 0.1, "verdict": "too early to tell"}}}):
            share, why = VS.learned_share(0.6, sc, ["tiktok"])
            self.assertEqual(share, 0.6)
            self.assertIn("default", why)
        share, why = VS.learned_share(0.6, {"tiktok": {"asmr_only": {"score": 0.09, "verdict": "scored"},
                                                       "bed:warm": {"score": 0.01, "verdict": "scored"}}}, ["tiktok"])
        self.assertGreater(share, 0.8)
        self.assertIn("learned", why)

    def test_library_with_one_track_or_none(self):
        c = VS.direct("video_marker", "a.mp4", self.lib(1), True, None, [{"video": "z", "bed": "b0"}], NOW, {})
        self.assertEqual(c["recipe"], "asmr_only")
        c = VS.direct("video_marker", "a.mp4", {}, True, None, [], NOW, {})
        self.assertEqual(c["recipe"], "asmr_only")
        self.assertIn("every usable bed", c["reason"])
        c = VS.direct("video_kenburns", "a.mp4", {}, False, None, [], NOW, {})   # nothing on screen, no bed
        self.assertEqual(c["recipe"], "silent")

    def test_unmeasured_bed_is_never_played(self):
        self.assertEqual(VS.beds({"x": {"role": "music"}}), {})

    def test_no_retired_or_keyboard_clip_in_any_plan(self):
        for kind, plan in VS.PLANS.items():
            for layer in plan["lead"]:
                self.assertNotIn("piano", str(layer.get("track")), kind)
        with open(os.path.join(VS.LIB_DIR, "library.json"), encoding="utf-8") as f:
            t = {x["id"]: x for x in json.load(f)["tracks"]}
        self.assertTrue(t["music_ambient_piano_wilfredor"]["retired"])
        lib, _ = VS.load_library()
        self.assertNotIn("music_ambient_piano_wilfredor", lib)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class Gate(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ak109_")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def clip(self, name, af, seconds=6):
        p = os.path.join(self.d, name)
        run("-f", "lavfi", "-i", f"testsrc=s=160x288:r=30:d={seconds}", "-f", "lavfi", "-i", af,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-t", str(seconds), p)
        return p

    def test_silent_render_fails_and_goes_back(self):
        g = VS.gate(VS.analyse(self.clip("s.mp4", "anullsrc=r=48000:cl=stereo")))
        failed = {c["id"] for c in g["checks"] if not c["ok"]}
        self.assertFalse(g["passed"])
        self.assertTrue({"loudness", "dead_air", "first_second"} <= failed, failed)

    def test_clipped_render_fails(self):
        p = self.clip("c.mp4", "aevalsrc='sin(2*PI*440*t)*4':s=48000:c=stereo")
        g = VS.gate(VS.analyse(p))
        self.assertIn("clipping", {c["id"] for c in g["checks"] if not c["ok"]})

    def test_hiss_fails_spectral_balance(self):
        p = self.clip("h.mp4", "anoisesrc=c=violet:a=0.3:r=48000")
        g = VS.gate(VS.analyse(p))
        self.assertIn("spectral_balance", {c["id"] for c in g["checks"] if not c["ok"]})

    def test_first_second_silent_fails(self):
        p = self.clip("f.mp4", "aevalsrc='if(lt(t,1.2),0,0.3*sin(2*PI*700*t)*sin(2*PI*3*t))':s=48000:c=stereo")
        g = VS.gate(VS.analyse(p))
        self.assertIn("first_second", {c["id"] for c in g["checks"] if not c["ok"]})

    def test_same_sound_twice_in_a_week_fails(self):
        a = VS.analyse(self.clip("a.mp4", "anoisesrc=c=pink:a=0.2:r=48000:seed=7,lowpass=f=3000,"
                                 "volume='0.5+0.5*sin(2*PI*1.3*t)':eval=frame"))
        g = VS.gate(a, [{"video": "earlier.mp4", "fingerprint": a["fingerprint"]}])
        self.assertIn("week_repeat", {c["id"] for c in g["checks"] if not c["ok"]})
        self.assertIn("earlier.mp4", " ".join(g["failed"]))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class Mixing(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ak109m_")
        os.makedirs(os.path.join(self.d, "lib"))
        self.lib = library(os.path.join(self.d, "lib"))
        self.hist = os.path.join(self.d, "hist.jsonl")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def make(self, name="m.mp4", kind="video_marker", own_=True, lib=None, **kw):
        v = os.path.join(self.d, name)
        video(v)
        o = own(self.d, SS_TOOL[kind], seed=abs(hash(name)) % 1000) if own_ else None
        return v, VS.apply_sound(v, kind, own=o, lib_dir=lib or self.lib, now=NOW, history_path=self.hist,
                                 scores={}, **kw)

    def test_marker_mix_passes_and_records_everything(self):
        v, side = self.make()
        self.assertEqual(side["status"], "mixed", side["gate"]["failed"])
        self.assertTrue(side["gate"]["passed"])
        self.assertIn(side["sound_recipe"]["key"], ("asmr_only", "bed:warm", "bed:gentle", "bed:bright"))
        self.assertTrue(side["choice"]["reason"])
        for k in ("lufs", "lra_lu", "true_peak_db", "clipped_samples", "silences", "bands", "dynamic_range_db"):
            self.assertIn(k, side["measurements"])
        self.assertTrue(any(t["licence"] == "own-work" for t in side["tracks"]))
        facts = VS.audio_facts(v)
        self.assertEqual(VS.gate_findings(facts), [])
        with open(self.hist, encoding="utf-8") as f:
            self.assertEqual(json.loads(f.readline())["video"], "m.mp4")

    def test_a_week_of_videos_never_repeats_a_bed(self):
        beds = []
        for i in range(6):
            _, side = self.make(f"w{i}.mp4")
            if side["sound_recipe"]["bed"]:
                beds.append(side["sound_recipe"]["bed"])
        self.assertEqual(len(beds), len(set(beds)), beds)

    def test_checksum_mismatch_or_bad_licence_bed_is_never_mixed(self):
        with open(os.path.join(self.lib, "library.json"), encoding="utf-8") as f:
            j = json.load(f)
        j["tracks"][0]["sha256"] = "0" * 64                       # changed file
        j["tracks"][1]["licence"] = "CC-BY-4.0"                   # licence off the list
        os.remove(os.path.join(self.lib, j["tracks"][2]["file"]))  # missing track
        with open(os.path.join(self.lib, "library.json"), "w", encoding="utf-8") as f:
            json.dump(j, f)
        for i in range(4):
            _, side = self.make(f"x{i}.mp4")
            self.assertEqual(side["sound_recipe"]["key"], "asmr_only")
            self.assertFalse([t for t in side["tracks"] if t["id"].startswith("bed")])
        self.assertTrue(any("sha256" in p for p in side["problems"]))
        self.assertTrue(any("not on the allowed list" in p for p in side["problems"]))

    def test_corrupt_own_track_and_no_library_holds_never_silent_by_accident(self):
        v = os.path.join(self.d, "n.mp4")
        video(v)
        bad = os.path.join(self.d, "bad.wav")
        with open(bad, "wb") as f:
            f.write(b"RIFF" + os.urandom(300))
        o = {"marker": {"path": bad, "licence": "own-work", "licence_url": "repo:x", "source_page": "repo:x", "lufs": -20}}
        empty = os.path.join(self.d, "empty")
        os.makedirs(empty)
        with open(os.path.join(empty, "library.json"), "w") as f:
            json.dump({"tracks": []}, f)
        side = VS.apply_sound(v, "video_marker", own=o, lib_dir=empty, now=NOW, history_path=self.hist, scores={})
        self.assertIn(side["status"], ("silent_fallback", "held"))
        self.assertFalse(side["gate"]["passed"])
        self.assertTrue(VS.gate_findings(VS.audio_facts(v)))           # the reviewer sends it back

    def test_video_with_no_strokes_gets_a_bed_or_is_held(self):
        v, side = self.make("k.mp4", kind="video_kenburns", own_=False)
        self.assertEqual(side["sound_recipe"]["recipe"], "bed")
        self.assertTrue(side["sound_recipe"]["bed"].startswith("bed"))
        v2 = os.path.join(self.d, "still.mp4")
        video(v2)
        flat = (np.zeros(240), np.zeros(240), np.zeros(240))
        side = VS.apply_sound(v2, "video_marker", own=own(self.d, "marker", act=flat, seed=9), lib_dir=self.lib,
                              now=NOW, history_path=self.hist, scores={})
        self.assertIn(side["status"], ("mixed", "held"))                    # room tone + maybe a bed, measured
        self.assertIn("gate", side)

    def test_cut_sidecar_inherits_choice_and_is_measured(self):
        v, side = self.make("base.mp4")
        cut = os.path.join(self.d, "cut.mp4")
        run("-i", v, "-t", "5", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", cut)
        cs = VS.cut_sound(v, cut, "tiktok", now=NOW)
        self.assertEqual(cs["sound_recipe"], side["sound_recipe"])
        self.assertEqual(cs["cut_of"], "base.mp4")
        self.assertIn("gate", cs)
        self.assertEqual(VS.audio_facts(cut)["recipe"], side["sound_recipe"]["key"])
        with open(v, "ab") as f:
            f.write(b"\0")                                                  # base changed after
        self.assertEqual(VS.cut_sound(v, cut, "tiktok", now=NOW)["status"], "unknown")

    def test_old_sidecar_needs_resound_and_is_resounded_from_motion(self):
        v = os.path.join(self.d, "old.mp4")
        video(v)
        VS.write_sidecar(v, {"status": "mixed", "tracks": [{"id": "music_ambient_piano_wilfredor"}],
                             "video_sha256": VS.sha256_file(v)})
        self.assertIn("before AK-109", VS.needs_resound(v))
        side = VS.resound(v, "video_marker", lib_dir=self.lib, now=NOW, history_path=self.hist, scores={})
        self.assertIn("gate", side)
        self.assertEqual(VS.needs_resound(v), "")
        self.assertTrue(any("motion on screen" in (t.get("title") or "") for t in side["tracks"]))


SS_TOOL = {"video_marker": "marker", "video_closeup": "pencil", "video_bloom": "wash", "video_kenburns": "marker"}


class ReviewerRule(unittest.TestCase):
    def setUp(self):
        import g6_content_reviewer as R
        self.R = R

    def j(self):
        return {"verdict": "approve", "reasons": ["passes every check"], "escalate": ["x"]}

    def test_failed_gate_or_silent_is_sent_back(self):
        post = {"date": "2026-11-21"}
        bad = {"status": "held", "tracks": [{}], "gate": {"passed": False, "failed": ["dead air at 2-5 s"]}}
        out = self.R.apply_sound_gate(self.j(), post, bad)
        self.assertEqual(out["verdict"], "revise")
        self.assertIn("dead air", out["reasons"][0])
        self.assertEqual(out["escalate"], [])
        self.assertEqual(self.R.apply_sound_gate(self.j(), post, {"status": "silent_fallback"})["verdict"], "revise")

    def test_passing_old_image_or_earlier_posts_untouched(self):
        post = {"date": "2026-11-21"}
        ok = {"status": "mixed", "gate": {"passed": True, "failed": []}}
        self.assertEqual(self.R.apply_sound_gate(self.j(), post, ok)["verdict"], "approve")
        old = self.R.apply_sound_gate(self.j(), post, {"status": "mixed", "gate": None})
        self.assertEqual(old["verdict"], "approve")
        self.assertIn("before AK-109", old["sound_gate"][0])
        self.assertEqual(self.R.apply_sound_gate(self.j(), post, None)["verdict"], "approve")
        self.assertEqual(self.R.apply_sound_gate(self.j(), {"date": "2026-11-19"},
                                                 {"status": "silent_fallback"})["verdict"], "approve")


class Learning(unittest.TestCase):
    def test_performance_reader_scores_sound(self):
        import g6_performance_reader as PR
        latest = {"p1": {"platform": "tiktok", "impressions": 900, "engagements": 90, "sound_recipe": "asmr_only"},
                  "p2": {"platform": "tiktok", "impressions": 900, "engagements": 9, "sound_recipe": "bed:warm"}}
        agg = PR.score_tags(latest, {})
        self.assertEqual(set(agg["tiktok"]["sound"]), {"asmr_only", "bed:warm"})
        self.assertGreater(agg["tiktok"]["sound"]["asmr_only"]["score"], agg["tiktok"]["sound"]["bed:warm"]["score"])
        self.assertEqual(PR.score_tags({"p": {"platform": "tiktok", "impressions": 5, "engagements": 1}}, {})
                         .get("tiktok", {}).get("sound"), None)                    # no recipe: nothing invented

    def test_creative_intel_uses_sound_only_with_data(self):
        import g6_creative_intel as CI
        post = {"platform": "tiktok", "hook_type": None, "_asset_type": "video_marker", "_sound_recipe": "asmr_only"}
        self.assertEqual(CI.learned_component(post, {"own": {}}), (None, ""))           # cold: default
        intel = {"own": {"tiktok": {"cold": False, "rate": 0.02, "by_hook_type": {}, "by_asset_type": {},
                                    "by_sound": {"asmr_only": {"impressions": 1000, "engagements": 60, "rate": 0.06}}}}}
        v, why = CI.learned_component(post, intel)
        self.assertGreater(v, 0.5)
        self.assertIn("3.00x", why)


class FinishStep(unittest.TestCase):
    """The live path: go-live's finish step re-sounds pre-AK-109 clips (the piano) before cutting,
    at most RESOUND_PER_RUN a run; a clip left over stays uncut until the next run."""
    def test_old_clips_resounded_then_cut_and_capped(self):
        from unittest import mock
        import g6_video_finish as F
        d = tempfile.mkdtemp(prefix="ak109f_")
        try:
            os.makedirs(os.path.join(d, "video"))
            n = F.RESOUND_PER_RUN + 2
            assets, posts = [], []
            for i in range(n):
                open(os.path.join(d, "video", f"c{i}.mp4"), "wb").close()
                assets.append({"variant_id": f"v{i}", "type": "video_marker", "path": f"video/c{i}.mp4"})
                posts.append({"post_id": f"p{i}", "platform": "tiktok", "asset_variant_id": f"v{i}",
                              "copy": {"on_screen_text": "Color with me"}})
            with open(os.path.join(d, "manifest.json"), "w") as f:
                json.dump({"assets": assets}, f)
            with open(os.path.join(d, "posts.json"), "w") as f:
                json.dump({"posts": posts}, f)
            calls = []
            with mock.patch.object(F.VS, "needs_resound", return_value="sound made before AK-109 (not measured)"),                     mock.patch.object(F.VS, "resound", side_effect=lambda c, k, **kw: calls.append(c) or
                                      {"status": "mixed", "sound_recipe": {"key": "asmr_only"}}),                     mock.patch.object(F, "finish_clip", side_effect=lambda b, o, *a, **k: {"path": o, "opening": {"ok": True}}),                     mock.patch.object(F, "finished_page_for", return_value=None),                     mock.patch.object(F, "find_cover", return_value=os.path.join(d, "cover.jpg")):
                r = F.finish_posts(os.path.join(d, "posts.json"), os.path.join(d, "manifest.json"))
            self.assertEqual(len(calls), F.RESOUND_PER_RUN)
            self.assertEqual(r["finished"], F.RESOUND_PER_RUN)
            self.assertEqual(sum(1 for x in r["resounded"] if x["now"] == "next run"), 2)
            with open(os.path.join(d, "posts.json")) as f:
                left = [p for p in json.load(f)["posts"] if not p.get("finish")]
            self.assertEqual(len(left), 2)                       # not cut with the old sound
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
