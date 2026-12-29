"""AK-202: the plan keeps about 6 posts a day and no day empty; clips past 12; cut peaks repaired.
Broken input first: a too-hot cut, a clip count past the old cap, a day with nothing planned."""
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import g6_fixtures as F  # noqa: F401  (sets sys.path)
import video_sound as VS


class HotCut(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ak202-")
        self.mp4 = os.path.join(self.d, "hot.mp4")
        # a square wave at full scale: AAC re-encoding overshoots its true peak well past -1 dBTP
        subprocess.run([VS.FFMPEG, "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=white:s=270x480:d=4",
                        "-f", "lavfi", "-i", "aevalsrc='if(lt(mod(t*220,1),0.5),1,-1)':s=48000:d=4",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-shortest", self.mp4],
                       check=True, capture_output=True)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_too_hot_cut_is_limited_under_the_gate(self):
        before = VS.analyse(self.mp4)["true_peak_db"]
        self.assertGreater(before, VS.GATE["true_peak_max"])            # the broken input really is too hot
        self.assertEqual(VS.tame_peaks(self.mp4, before - VS.GATE["true_peak_max"]), "")
        after = VS.analyse(self.mp4)
        self.assertLessEqual(after["true_peak_db"], VS.GATE["true_peak_max"])
        self.assertIsNotNone(VS.duration(self.mp4))                     # still a playable video

    def test_unreadable_file_is_reported_not_raised(self):
        bad = os.path.join(self.d, "bad.mp4")
        with open(bad, "w") as f:
            f.write("not a video")
        self.assertTrue(VS.tame_peaks(bad, 1.0))
        self.assertFalse(os.path.exists(bad + ".peak.mp4"))


if __name__ == "__main__":
    unittest.main()


import datetime as dt  # noqa: E402
import json  # noqa: E402
import g6_loop_owner as LO  # noqa: E402
import g6_golive as G  # noqa: E402

TODAY = dt.date(2026, 12, 11)
BANDS = {"pinterest": 14, "instagram": 5, "youtube_shorts": 5, "tiktok": 5}


def row(d, expected=0, pending=0):
    return {"date": d.isoformat(), "expected": expected, "pending": pending}


class TopUp(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ak202-")
        self.books = []
        for slug in ("a", "b"):
            path = os.path.join(self.d, f"{slug}.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"weeks": ["2026-12-10"], "posts": []}, f)
            self.books.append({"slug": slug, "posts": path})

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def days(self, n):
        return [TODAY + dt.timedelta(days=k) for k in range(n + 1)]

    def test_empty_days_get_the_target_spread_over_platforms_and_books(self):
        cov = [row(d) for d in self.days(3)]
        want = LO.plan_top_up(self.d, self.books, cov, 6, BANDS, TODAY, limit=99)
        per_day = {}
        for w in want:
            per_day.setdefault(w["date"], []).append(w)
        self.assertNotIn(TODAY.isoformat(), per_day)                      # today's sends are already decided
        for d, ws in per_day.items():
            self.assertEqual(len(ws), 6)
            self.assertGreaterEqual(len({w["platform"] for w in ws}), 3)   # a day mixes platforms
            self.assertEqual({w["book"] for w in ws}, {"a", "b"})          # and books

    def test_pending_and_expected_count_towards_the_target(self):
        cov = [row(TODAY), row(TODAY + dt.timedelta(days=1), expected=2, pending=3)]
        want = LO.plan_top_up(self.d, self.books, cov, 6, BANDS, TODAY, limit=99)
        self.assertEqual(len(want), 1)

    def test_weekly_band_is_never_exceeded(self):
        cov = [row(d) for d in self.days(6)]
        want = LO.plan_top_up(self.d, self.books, cov, 30, {"pinterest": 3, "instagram": 1}, TODAY, limit=999)
        for slug in ("a", "b"):
            self.assertLessEqual(sum(1 for w in want if w["book"] == slug and w["platform"] == "pinterest"), 3)
            self.assertLessEqual(sum(1 for w in want if w["book"] == slug and w["platform"] == "instagram"), 1)
        self.assertEqual(len(want), 8)                                    # every band full: it stops, no error

    def test_existing_posts_fill_the_band(self):
        with open(self.books[0]["posts"], "w", encoding="utf-8") as f:
            json.dump({"weeks": ["2026-12-10"], "posts": [
                {"post_id": f"a:pinterest:2026-12-12:{i:02d}", "platform": "pinterest", "date": "2026-12-12",
                 "status": "draft"} for i in range(3)] + [
                {"post_id": "a:pinterest:2026-12-12:99", "platform": "pinterest", "date": "2026-12-12",
                 "status": "withdrawn"}]}, f)
        cov = [row(d) for d in self.days(2)]
        want = LO.plan_top_up(self.d, self.books, cov, 6, {"pinterest": 4}, TODAY, limit=99)
        self.assertEqual(sum(1 for w in want if w["book"] == "a"), 1)     # 3 live drafts + 1 = band of 4

    def test_limit_per_run(self):
        cov = [row(d) for d in self.days(5)]
        self.assertEqual(len(LO.plan_top_up(self.d, self.books, cov, 6, BANDS, TODAY, limit=7)), 7)

    def test_broken_config_falls_back_to_six(self):
        os.makedirs(os.path.join(self.d, "data", "g6"))
        for bad in ('{"daily_target": "six"}', '{"daily_target": -1}', '{"daily_target": true}', "not json", "[]"):
            with open(os.path.join(self.d, "data", "g6", "loop_owner_config.json"), "w") as f:
                f.write(bad)
            self.assertEqual(LO.daily_target(self.d), 6)
        with open(os.path.join(self.d, "data", "g6", "loop_owner_config.json"), "w") as f:
            f.write('{"daily_target": 8}')
        self.assertEqual(LO.daily_target(self.d), 8)

    def test_video_slot_without_a_clip_becomes_a_pin(self):
        calls = []

        def fake_draft(root, b, wk, act, slots, tag, runner, wrec):
            calls.append([dict(s) for s in slots])
            if len(calls) == 1:
                wrec["unfilled"] = [dict(s, why="no unused asset left for this platform") for s in slots
                                    if s["platform"] != "pinterest"]
            return wrec
        want = [{"book": "a", "platform": "youtube_shorts", "date": "2026-12-12", "week": "2026-12-10"},
                {"book": "a", "platform": "pinterest", "date": "2026-12-12", "week": "2026-12-10"}]
        old = (LO.plan_top_up, G.draft_slots, G.refresh_final_posts, LO.coverage)
        LO.plan_top_up = lambda *a, **k: want
        G.draft_slots, G.refresh_final_posts = fake_draft, lambda *a, **k: None
        LO.coverage = lambda *a, **k: []
        try:
            out = LO.top_up(self.d, self.books[:1], dt.datetime(2026, 12, 11, 15, tzinfo=dt.timezone.utc))
        finally:
            LO.plan_top_up, G.draft_slots, G.refresh_final_posts, LO.coverage = old
        self.assertNotIn("error", out)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], [{"platform": "pinterest", "date": "2026-12-12"}])
        self.assertEqual(out["fallback_pins"], 1)

    def test_a_crash_inside_never_stops_the_run(self):
        old = LO.coverage
        LO.coverage = lambda *a, **k: 1 / 0
        try:
            out = LO.top_up(self.d, self.books, dt.datetime(2026, 12, 11, 15, tzinfo=dt.timezone.utc))
        finally:
            LO.coverage = old
        self.assertIn("ZeroDivisionError", out["error"])


class ClipCap(unittest.TestCase):
    def test_thirteenth_clip_is_allowed(self):
        import g6_bloom_video as BV
        self.assertGreaterEqual(BV.MAX_CLIPS, 52)          # one per page of a 52-page book
        self.assertEqual(BV.main(["--manifest", os.path.join(tempfile.gettempdir(), "nope.json"), "--n", "13"]), 2)
        self.assertEqual(G._bloom_max(), BV.MAX_CLIPS)

    def test_out_of_range_still_refused(self):
        import g6_bloom_video as BV
        self.assertEqual(BV.main(["--manifest", "x.json", "--n", str(BV.MAX_CLIPS + 1)]), 2)
        self.assertEqual(BV.main(["--manifest", "x.json", "--n", "-1"]), 2)


class PinsRunOut(TopUp):
    def test_no_pin_left_renders_pins_and_retries_the_slot(self):
        calls, renders = [], []

        def fake_draft(root, b, wk, act, slots, tag, runner, wrec):
            calls.append([dict(s) for s in slots])
            if len(calls) == 1:
                wrec["unfilled"] = [dict(s, why="no pinterest asset left that isn't already planned or posted there")
                                    for s in slots]
            return wrec
        want = [{"book": "a", "platform": "pinterest", "date": "2026-12-13", "week": "2026-12-10"}]
        old = (LO.plan_top_up, G.draft_slots, G.refresh_final_posts, LO.coverage, LO.more_pins)
        LO.plan_top_up = lambda *a, **k: want
        G.draft_slots, G.refresh_final_posts = fake_draft, lambda *a, **k: None
        LO.coverage = lambda *a, **k: []
        LO.more_pins = lambda root, b, k, runner=None: renders.append(k) or {"ok": True, "made": k}
        try:
            out = LO.top_up(self.d, self.books[:1], dt.datetime(2026, 12, 11, 15, tzinfo=dt.timezone.utc))
        finally:
            LO.plan_top_up, G.draft_slots, G.refresh_final_posts, LO.coverage, LO.more_pins = old
        self.assertEqual(renders, [1])
        self.assertEqual(calls[1], [{"platform": "pinterest", "date": "2026-12-13"}])
        self.assertEqual(out["unfilled"], [])

    def test_more_pins_survives_a_broken_renderer(self):
        b = dict(self.books[0], manifest=os.path.join(self.d, "missing_manifest.json"))
        r = LO.more_pins(self.d, b, 3, runner=lambda *a, **k: 1 / 0)
        self.assertFalse(r["ok"])
        self.assertIn("ZeroDivisionError", r["why"])


for _name in [n for n in dir(PinsRunOut) if n.startswith("test_") and n not in PinsRunOut.__dict__]:
    setattr(PinsRunOut, _name, None)
del _name


class RepeatedWordsStayADraft(unittest.TestCase):
    def test_only_word_repeats_count(self):
        import g6_content_writer as CW
        self.assertTrue(CW.words_repeat("repeats an earlier pinterest post: same hook as a:pinterest:2026-12-02:r1107; "
                                        "text overlaps 0.60 with an earlier post"))
        self.assertTrue(CW.words_repeat("repeats an earlier instagram post: same hook as x; same hook as y"))
        # broken / other problems: still blocked
        self.assertFalse(CW.words_repeat("repeats an earlier tiktok post: same asset already used on tiktok by x"))
        self.assertFalse(CW.words_repeat("repeats an earlier tiktok post: same hook as x; same asset already used on tiktok by y"))
        self.assertFalse(CW.words_repeat("repeats an earlier post"))
        self.assertFalse(CW.words_repeat("asset not in manifest"))
        self.assertFalse(CW.words_repeat(None))
        self.assertFalse(CW.words_repeat("repeats an earlier pinterest post: "))


class VideoMeasureCache(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, self.d, True)
        self.v = os.path.join(self.d, "a.mp4")
        with open(self.v, "wb") as fh:
            fh.write(b"x" * 10)

    def test_measured_once_while_unchanged(self):
        import g6_feels_human as FH
        n = []
        f = lambda: n.append(1) or {"v": len(n)}
        self.assertEqual(FH.cached(self.v, "k", f), {"v": 1})
        self.assertEqual(FH.cached(self.v, "k", f), {"v": 1})
        self.assertEqual(len(n), 1)
        self.assertEqual(FH.cached(self.v, "other", f), {"v": 2})     # another kind is measured on its own

    def test_changed_file_is_measured_again(self):
        import g6_feels_human as FH
        n = []
        f = lambda: n.append(1) or len(n)
        FH.cached(self.v, "k", f)
        with open(self.v, "ab") as fh:
            fh.write(b"more")
        self.assertEqual(FH.cached(self.v, "k", f), 2)

    def test_failure_not_cached_and_broken_cache_ignored(self):
        import g6_feels_human as FH
        self.assertIsNone(FH.cached(self.v, "k", lambda: None))
        self.assertFalse(os.path.exists(self.v + FH.MEASURE_SIDECAR))
        with open(self.v + FH.MEASURE_SIDECAR, "w") as fh:
            fh.write("{not json")
        self.assertEqual(FH.cached(self.v, "k", lambda: 7), 7)
        self.assertEqual(FH.cached(self.v, "k", lambda: 8), 7)
        self.assertEqual(FH.cached(os.path.join(self.d, "missing.mp4"), "k", lambda: 9), 9)


class TomorrowShortIsAFailure(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 12, 15, tzinfo=dt.timezone.utc)

    def _f(self, **row):
        import g0_supervisor_posts as SP
        from pathlib import Path
        base = {"date": "2026-12-13", "expected": 0, "pending": 0}
        return SP.check_tomorrow(Path("."), self.NOW, coverage=lambda *a, **k: [dict(base, **row)], target=6)[0]

    def test_short_day_fails(self):
        f = self._f(expected=2, pending=1)
        self.assertEqual((f["status"], f["severity"]), ("fail", "high"))
        self.assertIn("only 2 of 6", f["what"])

    def test_short_now_but_pending_could_fill_it(self):
        f = self._f(expected=3, pending=4)
        self.assertEqual((f["status"], f["severity"]), ("fail", "medium"))

    def test_full_day_passes(self):
        self.assertEqual(self._f(expected=6)["status"], "pass")

    def test_unreadable_plan_is_unknown_not_pass(self):
        import g0_supervisor_posts as SP
        from pathlib import Path
        f = SP.check_tomorrow(Path("."), self.NOW, coverage=lambda *a, **k: 1 / 0, target=6)[0]
        self.assertEqual(f["status"], "unknown")
        f = SP.check_tomorrow(Path("."), self.NOW, coverage=lambda *a, **k: [], target=6)[0]
        self.assertEqual(f["status"], "unknown")

    def test_self_repair_answers_it_with_fill_and_coordinator(self):
        import g0_self_repair as SR
        pb = next(p for p in SR.PLAYBOOK if p["id"] == "posts-tomorrow")
        self.assertIs(pb["fix"], SR.fix_posts_expired)
        self.assertTrue(pb["match"]({"check": "posts-tomorrow", "status": "fail", "what": "", "subject": ""}))
        self.assertFalse(pb["match"]({"check": "posts-tomorrow", "status": "pass", "what": "", "subject": ""}))


class TomorrowNoLiveBook(unittest.TestCase):
    def test_no_live_book_says_nothing(self):
        import tempfile, g0_supervisor_posts as SP
        from pathlib import Path
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d, True)
        self.assertEqual(SP.check_tomorrow(Path(d), TomorrowShortIsAFailure.NOW), [])


class Backpressure(unittest.TestCase):
    def _run(self, pending_per_day):
        now = dt.datetime(2026, 12, 12, 15, tzinfo=dt.timezone.utc)
        today = dt.date(2026, 12, 12)
        cov = [{"date": (today + dt.timedelta(days=k)).isoformat(), "expected": 0, "pending": p}
               for k, p in enumerate(pending_per_day)]
        calls = []
        old = (LO.coverage, LO.plan_top_up)
        LO.coverage = lambda *a, **k: cov
        LO.plan_top_up = lambda *a, **k: calls.append(1) or []
        try:
            return LO.top_up(tempfile.gettempdir(), [], now), calls
        finally:
            LO.coverage, LO.plan_top_up = old

    def test_too_many_waiting_means_no_new_drafts(self):
        out, calls = self._run([0] + [11] * 7)          # 77 waiting in the window
        self.assertEqual(calls, [])
        self.assertEqual(out["waiting"], 77)
        self.assertIn("still waiting for the AI editor", out["skipped"])

    def test_today_and_a_normal_queue_do_not_stop_it(self):
        out, calls = self._run([99] + [5] * 7)          # today's pending is not the window's
        self.assertEqual(calls, [1])
        self.assertNotIn("skipped", out)


class PostMediaChecksWhatWasScheduled(unittest.TestCase):
    """AK-202, 12 Dec: the Supervisor said 5 queued posts would 404. Their drafts named each post's finished cut
    (video/cuts/...), but the coordinator had handed Buffer the base clip, which was live. The check must test the
    URL that was really scheduled, and still fail for a file that really is missing."""

    def setUp(self):
        import tempfile, json as _j
        from pathlib import Path
        import g0_supervisor_posts as pm
        self.pm, self.j = pm, _j
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / ".env").write_text("G6_SITE_BASE_URL=https://www.example.test\n", encoding="utf-8")
        (self.root / "data" / "g6").mkdir(parents=True)
        posts = self.root / "out" / "toadstool-hollow" / "marketing" / "posts"
        posts.mkdir(parents=True)
        self.today = dt.date(2026, 12, 12)
        self.pid = "toadstool-hollow:tiktok:2026-12-12:r1900"
        (posts / "posts.json").write_text(_j.dumps({"posts": [{"post_id": self.pid, "platform": "tiktok", "date": "2026-12-12",
            "text": "x", "asset_path": "video\\cuts\\toadstool-hollow-tiktok-2026-12-12-r1900.mp4"}]}), encoding="utf-8")
        self.sent = "media/toadstool-hollow/video/calm_01_013-bird-bath.mp4"
        self.ledger([{"post_id": self.pid, "event": "planned", "at": "2026-12-12T11:21:53Z", "media_path": self.sent},
                     {"post_id": self.pid, "event": "scheduled", "at": "2026-12-12T11:21:54Z", "remote_id": "b1"}])

    def ledger(self, rows):
        (self.root / "data" / "g6" / "post_ledger.jsonl").write_text("".join(self.j.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def run_check(self, on_site):
        asked = []
        def fetch(url):
            asked.append(url)
            return 200 if url in on_site else 404
        now = dt.datetime(2026, 12, 12, 20, 33, tzinfo=dt.timezone.utc)
        posts = self.pm.load_posts(self.root)[0]
        return {f["status"] for f in self.pm.check_media(self.root, posts, {}, now, fetch=fetch)}, asked

    def test_the_scheduled_file_is_live_so_no_false_404(self):
        st, asked = self.run_check({"https://www.example.test/" + self.sent})
        self.assertEqual(st, {"pass"})
        self.assertEqual(asked, ["https://www.example.test/" + self.sent])     # the cut path is never the one tested

    def test_a_deliberately_missing_scheduled_file_still_fails(self):
        st, asked = self.run_check(set())                                       # nothing on the site
        self.assertEqual(st, {"fail"})
        self.assertEqual(asked, ["https://www.example.test/" + self.sent])

    def test_no_media_path_in_the_ledger_falls_back_to_the_draft_path(self):
        self.ledger([{"post_id": self.pid, "event": "scheduled", "at": "2026-12-12T11:21:54Z"}])
        st, asked = self.run_check(set())
        self.assertEqual(st, {"fail"})
        self.assertTrue(asked[0].endswith("/media/toadstool-hollow/video/cuts/toadstool-hollow-tiktok-2026-12-12-r1900.mp4"))

    def test_self_repair_has_a_scripted_fix_for_it(self):
        import g0_self_repair as SR
        f = {"check": "post-media", "status": "fail", "subject": self.pid, "what": "needs a file that is not on our website (HTTP 404)"}
        p = SR.playbook_for(f)
        self.assertEqual(p["id"], "post-media")
        self.assertEqual(SR.fix_post_media(self.root, f, live=False)[0], False)  # never from a work folder
        self.assertIsNone(SR.playbook_for({**f, "status": "pass"}))


class PerfRunFitsItsTimeLimit(unittest.TestCase):
    """AK-202: the perf run was killed by its 30 min limit during the last, optional calm render."""

    def test_calm_render_starts_only_when_it_can_finish(self):
        import g6_golive as G
        self.assertTrue(G.calm_has_time(5 * 60))
        self.assertFalse(G.calm_has_time(20 * 60))          # 12 Dec: about 20 min used before the render started
        self.assertFalse(G.calm_has_time(G.PERF_LIMIT_S))


class VideoPostsSendTheFinishedCut(unittest.TestCase):
    """AK-202, 12 Dec: no video post had ever gone out as its finished cut (hook, sound, ending), the file the AI
    editor judged; the coordinator always sent the base clip. Now the cut is sent when the website serves it, and
    a cut that 404s falls back to the base clip, so the switch can never make a post fail or expire."""

    def setUp(self):
        import tempfile, json as _j
        from pathlib import Path
        import g6_coordinator as C, g6_publishers as P
        self.C, self.P, self.j = C, P, _j
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.manifest = F.make_book(self.root)
        self.now = dt.datetime(2026, 11, 16, 13, 0, tzinfo=dt.timezone.utc)
        self.book = self.root / "out" / "cottage-kitchen"
        (self.book / "video" / "cuts").mkdir(parents=True, exist_ok=True)

    def doc(self, make_cut_files=True):
        d = F.copy_doc(self.manifest)
        for p in d["posts"]:
            if p["asset_variant_id"].split(":")[1].startswith("video_"):
                cut = "video\\cuts\\" + p["slot_id"].replace(":", "-") + ".mp4"
                p.update(asset_path=cut, finish={"hook": "x"})
                if make_cut_files:
                    (self.book / cut.replace("\\", "/")).write_bytes(b"finishedcut")
        return d

    def run_(self, doc, cuts_on_site=True):
        P = self.P
        class Buf(P.MockBuffer):
            def create_post(s, inp):
                if not cuts_on_site and "/cuts/" in self.j.dumps(inp):
                    s.requests += 1
                    raise P.PublishError("media", "media URL returned 404: .../video/cuts/x.mp4")
                return super().create_post(inp)
        pubs = P.Publishers({}, mock=True, channels=F.CHANNELS, buffer=Buf())
        rep = self.C.run(str(self.root), [str(self.manifest)], [doc], self.now, pubs, sleep=lambda s: None)
        led, _ = self.C.read_ledger(str(self.root / "data" / "g6" / "post_ledger.jsonl"))
        vids = {pid: r for pid, r in led.items() if str(r.get("asset_type", "")).startswith("video")
                and r.get("route") == "buffer" and r.get("status") == "scheduled"}
        return rep, led, vids

    def test_a_present_cut_is_sent(self):
        rep, led, vids = self.run_(self.doc())
        self.assertTrue(vids)
        for r in vids.values():
            self.assertIn("/cuts/", r["media_path"])
            self.assertTrue(r["base_media_path"].startswith("media/cottage-kitchen/video/"))
            self.assertNotIn("cut_fallback", r)
        self.assertFalse(rep.get("cut_fallback"))

    def test_a_deliberately_missing_cut_falls_back_to_the_base_clip(self):
        rep, led, vids = self.run_(self.doc(), cuts_on_site=False)
        self.assertTrue(vids)                                   # every one still went out: nothing failed or waits
        for r in vids.values():
            self.assertNotIn("/cuts/", r["media_path"])         # the ledger records the file really sent
            self.assertEqual(r["media_path"], r["base_media_path"])
            self.assertIn("cut not on the website", r["cut_fallback"])
        self.assertEqual(len(rep["cut_fallback"]), len(vids))
        self.assertFalse(rep.get("media_wait"))
        self.assertFalse(rep["failed"])

    def test_a_cut_not_on_disk_is_planned_with_the_base_clip(self):
        rep, led, vids = self.run_(self.doc(make_cut_files=False))
        self.assertTrue(vids)
        for r in vids.values():
            self.assertNotIn("/cuts/", r["media_path"])
            self.assertNotIn("base_media_path", r)

    def test_the_site_deploy_carries_both_the_cut_and_its_base_clip(self):
        import g6_brand_site as S
        self.run_(self.doc())
        media, _ = S.g6_rss_items(str(self.root))
        urls = {m for _, m in media}
        self.assertTrue(any("/cuts/" in u for u in urls))
        led, _ = self.C.read_ledger(str(self.root / "data" / "g6" / "post_ledger.jsonl"))
        for r in led.values():
            if r.get("base_media_path"):
                self.assertIn(r["base_media_path"], urls)
                self.assertIn(r["media_path"], urls)


class PreSendCheckKnowsTheFallback(unittest.TestCase):
    def test_a_missing_cut_triggers_a_deploy_but_is_not_missing_if_its_base_is_live(self):
        import g6_golive as G, g6_publishers as P
        live = {"https://s.test/media/b/video/base.mp4"}
        class Pubs:
            t = None
            def site_base(self):
                return "https://s.test"
        due = [{"post_id": "p1", "media_path": "media/b/video/cuts/p1.mp4", "base_media_path": "media/b/video/base.mp4", "want": "video"},
               {"post_id": "p2", "media_path": "media/b/video/cuts/p2.mp4", "base_media_path": "media/b/video/gone.mp4", "want": "video"}]
        def check(t, url, want):
            if url not in live:
                raise P.PublishError("media", f"media URL returned 404: {url}")
        with mock.patch.object(P, "check_media_url", check):
            strict = G.media_missing(Pubs(), due)
            lenient = G.media_missing(Pubs(), due, allow_base=True)
        self.assertEqual([m["post_id"] for m in strict], ["p1", "p2"])     # strict: any missing cut -> redeploy
        self.assertEqual([m["post_id"] for m in lenient], ["p2"])          # only both missing is really missing
