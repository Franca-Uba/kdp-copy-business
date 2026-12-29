"""AK-70: the right-sized memory guard and the 03:30-07:00 AI night window, with a mocked memory probe.
Broken input: the probe failing or returning nonsense, memory dropping mid-job, the laptop asleep
through the window, the cap running out, a crashing step. No Claude usage."""
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import unittest

import g6_fixtures as F  # noqa: F401  (sets sys.path)
import ai_runtime as AI
import ai_night_window as N
from test_ai_runtime import Fake, Root, envelope, SCHEMA, NOW

UTC = dt.timezone.utc
TZ = AI.TZ


def at(h, m=0, day=13):
    """A UTC time for h:m Toronto time on Nov <day> 2026."""
    return dt.datetime(2026, 11, day, h, m, tzinfo=TZ).astimezone(UTC)


class Clock:
    """Fake wall clock: sleep() moves it forward."""

    def __init__(self, t):
        self.t, self.slept = t, []

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += dt.timedelta(seconds=s)


def mem(avail, commit=9000):
    return lambda: {"avail_mb": avail, "commit_mb": commit}


# ------------------------------------------------------------- runtime ----
class Guard(Root):
    def setUp(self):
        super().setUp()
        self.cfg({"enabled": True, "min_free_mb": 750, "min_commit_mb": 1500})

    def test_defaults_fit_the_measured_job(self):
        d = AI.DEFAULTS
        # a job lowers Available by ~400 MB: start floor minus that must stay above the kill line
        self.assertLess(d["min_free_mb"], 1000)
        self.assertGreater(d["min_free_mb"] - 400, d["kill_below_mb"])
        self.assertGreater(d["min_commit_mb"], d["kill_commit_mb"])

    def test_typical_daytime_memory_now_runs(self):
        # 2026-11-12 the log showed 475-810 MB available: 800 MB now runs (it was skipped at 1500)
        r = self.job(Fake(envelope({"v": "a"})), mem=mem(800))
        self.assertEqual(r["status"], "ok")

    def test_too_little_available_is_skipped_with_reason(self):
        f = Fake()
        r = self.job(f, mem=mem(600))
        self.assertEqual((r["status"], f.calls), ("unavailable", []))
        u = self.usage()[0]
        self.assertEqual((u["status"], u["called"], u["free_mb_before"], u["commit_mb_before"]),
                         ("low_memory", False, 600, 9000))
        self.assertIn("600 MB available", u["why"])

    def test_commit_headroom_too_low_is_skipped(self):
        f = Fake()
        r = self.job(f, mem=mem(3000, commit=900))
        self.assertEqual((r["status"], f.calls), ("unavailable", []))
        self.assertIn("commit headroom 900 MB", r["why"])

    def test_probe_raising_never_starts_a_job(self):
        def boom():
            raise OSError("GlobalMemoryStatusEx failed")
        f = Fake()
        r = self.job(f, mem=boom)
        self.assertEqual((r["status"], f.calls), ("unavailable", []))
        self.assertIn("memory check failed", r["why"])

    def test_probe_nonsense_never_starts_a_job(self):
        for bad in ("lots", {"avail_mb": -5}, {"avail_mb": "x"}, True, {"avail_mb": 900, "commit_mb": "?"}):
            f = Fake()
            r = self.job(f, mem=lambda b=bad: b)
            self.assertEqual((r["status"], f.calls), ("unavailable", []), bad)

    def test_no_probe_on_this_os_runs(self):
        r = self.job(Fake(envelope({"v": "a"})), mem=lambda: None)
        self.assertEqual(r["status"], "ok")

    def test_bare_int_probe_still_works(self):
        self.assertEqual(self.job(Fake(envelope({"v": "a"})), mem=lambda: 900)["status"], "ok")

    def test_ram_drop_mid_job_kills_and_logs_why(self):
        f = Fake({"rc": None, "stdout": "", "stderr": "", "timed_out": False, "missing": False,
                  "low_memory": True, "low_memory_why": "available memory fell to 150 MB (kill line 200 MB); job killed",
                  "peak_mb": 380, "free_mb_min": 150, "commit_mb_min": 8000})
        r = self.job(f, mem=mem(900))
        self.assertEqual((r["status"], r["attempts"], len(f.calls)), ("unavailable", 1, 1))
        u = self.usage()[0]
        self.assertEqual((u["status"], u["free_mb_min"], u["commit_mb_min"]), ("low_memory", 150, 8000))
        self.assertIn("fell to 150 MB", u["why"])

    def test_watch_check_kill_lines(self):
        class P:
            pid = 0

            def poll(self):
                return 0
        seq = iter([{"avail_mb": 900, "commit_mb": 9000}, {"avail_mb": 500, "commit_mb": 9000},
                    {"avail_mb": 150, "commit_mb": 9000}])
        w = AI._Watch.__new__(AI._Watch)
        w.kill_below, w.kill_commit, w.probe = 200, 500, lambda: next(seq)
        w.free_min = w.commit_min = None
        w.why, w.low_memory = "", False
        self.assertFalse(w.check())
        self.assertFalse(w.check())
        self.assertTrue(w.check())                       # Available fell under 200 MB
        self.assertEqual(w.free_min, 150)
        w.why, w.probe = "", lambda: {"avail_mb": 900, "commit_mb": 300}
        self.assertTrue(w.check())                       # commit headroom fell under 500 MB
        self.assertIn("commit headroom", w.why)
        w.why, w.low_memory = "", False

        def boom():
            raise OSError("probe down")
        w.probe = boom
        self.assertFalse(w.check())                      # a failed sample never kills a running job

    def test_one_low_memory_moment_is_one_skip_row_not_one_per_post(self):
        slept = []
        orig = AI.time.sleep
        AI.time.sleep = lambda s: slept.append(s)
        try:
            self.cfg({"enabled": True, "min_free_mb": 750, "min_commit_mb": 1500, "ram_wait_s": 120})
            f = Fake()
            rs = [self.job(f, mem=mem(500)) for _ in range(5)]
        finally:
            AI.time.sleep = orig
        self.assertEqual({r["status"] for r in rs}, {"unavailable"})
        self.assertEqual(len(self.usage()), 1)                        # one row, not five
        self.assertEqual(sum(slept), 120)                             # waited once, not 5 x 2 min
        self.assertIn("not retried in this run", rs[-1]["why"])
        self.assertEqual(f.calls, [])

    def test_memory_coming_back_mid_run_is_used(self):
        self.job(Fake(), mem=mem(500))
        r = self.job(Fake(envelope({"v": "a"})), mem=mem(900))
        self.assertEqual(r["status"], "ok")
        self.assertEqual(AI.recent_mem_skip(self.root, "t_agent"), "")

    def test_broken_probe_is_not_remembered_as_a_shortage(self):
        def boom():
            raise OSError("down")
        self.job(Fake(), mem=boom)
        self.assertEqual(AI.recent_mem_skip(self.root, "t_agent"), "")
        self.job(Fake(), mem=boom)
        self.assertEqual(len(self.usage()), 2)                        # each failed probe is reported

    def test_skip_memory_is_per_root(self):
        self.job(Fake(), mem=mem(500))
        self.assertTrue(AI.recent_mem_skip(self.root, "t_agent"))
        self.assertEqual(AI.recent_mem_skip(self.root + "-other", "t_agent"), "")

    def test_skips_are_not_failures_in_the_summary(self):
        self.job(Fake(), mem=mem(500))
        self.job(Fake(envelope({"v": "a"})), mem=mem(900))
        s = AI.summary(self.root, NOW)
        self.assertEqual((s["today"]["runs"], s["today"]["failed"], s["today"]["skipped_low_memory"]), (1, 0, 1))
        self.assertEqual(s["by_agent_today"]["t_agent"]["skipped_low_memory"], 1)
        self.assertIn("500 MB available", s["memory"]["last_skip"]["why"])
        self.assertEqual(s["memory"]["start_needs_mb"], 750)

    def test_lock_path_override_is_shared(self):
        other = tempfile.mkdtemp(prefix="ai-lock-")
        try:
            os.environ["AI_LOCK_PATH"] = os.path.join(self.root, "data", "ai_runtime.lock")
            self.assertTrue(AI.acquire(other, 0, 300))
            self.assertTrue(os.path.exists(os.path.join(self.root, "data", "ai_runtime.lock")))
            self.assertFalse(AI.acquire(self.root + "-nope", 0, 300))   # one claude at a time, any root
            AI.release(other)
        finally:
            os.environ.pop("AI_LOCK_PATH", None)
            shutil.rmtree(other, ignore_errors=True)


# --------------------------------------------------------- night window ----
def recs(*items):
    """records like the reviewer's: (post_id, date, ai_status)"""
    return {p: {"post_id": p, "date": d, "ai": {"status": s, "why": "w"}} for p, d, s in items}


class Night(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ai-night-")
        os.makedirs(os.path.join(self.root, "data"))
        with open(os.path.join(self.root, "data", "ai_config.json"), "w") as f:
            json.dump({"enabled": True, "min_free_mb": 750, "min_commit_mb": 1500}, f)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def state(self):
        with open(N.state_path(self.root), encoding="utf-8") as f:
            return json.load(f)

    def go(self, clock, probe, review, pilot=None, **kw):
        pilot = pilot or (lambda root, now: {"status": "ok", "detail": "fine", "changed": False})
        return N.run(self.root, now_fn=clock.now, sleep=clock.sleep, probe=probe, review_fn=review,
                     pilot_fn=pilot, **kw)

    def test_coverage_counts_only_the_next_48h(self):
        now = at(3, 30)
        r = recs(("a", "2026-11-13", "cached"), ("b", "2026-11-15", "unavailable"),
                 ("c", "2026-11-16", "unavailable"), ("d", "2026-11-14", "skipped"))
        c = N.coverage(r, now)
        self.assertEqual((c["due_48h"], c["judged"], [w["post_id"] for w in c["waiting"]]), (2, 1, ["b"]))

    def test_happy_night_reviews_then_runs_pilot_once(self):
        clock = Clock(at(3, 30))
        calls = []

        def review(root, now):
            calls.append("review")
            return {"due_48h": 3, "judged": 3, "waiting": []}

        def pilot(root, now):
            calls.append("pilot")
            return {"status": "ok", "detail": "4 posts", "changed": True}
        st = self.go(clock, mem(900), review, pilot)
        self.assertEqual(calls, ["review", "pilot", "review"])       # rewritten posts judged again
        self.assertEqual((st["last_result"], st["writer_pilot"]["done"]), ("OK", True))
        # second wake the same night: nothing re-run
        st2 = self.go(clock, mem(900), review, pilot)
        self.assertEqual(calls, ["review", "pilot", "review"])
        # next night: the pilot is not run again
        clock.t = at(3, 30, day=14)
        self.go(clock, mem(900), review, pilot)
        self.assertEqual(calls[3:], ["review"])
        s = AI.summary(self.root, clock.now())
        self.assertEqual(s["night_window"]["last_result"], "OK")
        self.assertTrue(s["night_window"]["next_window"].startswith("2026-11-15T03:30"))

    def test_waits_for_memory_then_runs(self):
        clock = Clock(at(3, 30))
        seq = iter([500] * 5 + [900] * 50)
        st = self.go(clock, lambda: {"avail_mb": next(seq), "commit_mb": 9000},
                     lambda root, now: {"due_48h": 1, "judged": 1, "waiting": []})
        self.assertEqual((st["last_result"], st["memory_waits"]), ("OK", 5))
        self.assertTrue(any("waiting: low memory" in x for x in st["log"]))

    def test_probe_failing_all_night_never_runs_and_says_why(self):
        clock = Clock(at(3, 30))

        def boom():
            raise OSError("down")
        called = []
        st = self.go(clock, boom, lambda root, now: called.append(1))
        self.assertEqual(called, [])
        self.assertLessEqual(clock.now(), at(7, 1))                  # stops at the 07:00 deadline
        self.assertIn("memory check failed", st["reason"])
        self.assertIn("window ended", st["errors"][0])
        self.assertNotEqual(st["last_result"], "OK")

    def test_skipped_posts_are_retried_within_the_window(self):
        clock = Clock(at(3, 30))
        passes = iter([{"due_48h": 2, "judged": 0, "waiting": [{"post_id": "a", "status": "unavailable", "why": "low memory"},
                                                               {"post_id": "b", "status": "unavailable", "why": "low memory"}]},
                       {"due_48h": 2, "judged": 1, "waiting": [{"post_id": "b", "status": "unavailable", "why": "low memory"}]},
                       {"due_48h": 2, "judged": 2, "waiting": []}])
        st = self.go(clock, mem(900), lambda root, now: next(passes))
        self.assertEqual((st["passes"], st["last_result"], st["coverage"]["judged"]), (3, "OK", 2))
        self.assertIn(N.RETRY_S, clock.slept)                         # paused before the retry

    def test_cap_stops_cleanly(self):
        clock = Clock(at(3, 30))
        st = self.go(clock, mem(900), lambda root, now: {"due_48h": 1, "judged": 0, "waiting": [
            {"post_id": "a", "status": "capped", "why": "daily AI cap reached"}]})
        self.assertEqual(st["passes"], 1)
        self.assertIn("cap", st["errors"][0])
        self.assertEqual(st["last_result"], "FAILED")

    def test_asleep_through_window_runs_on_wake_before_7(self):
        clock = Clock(at(6, 40))                                      # task fired on wake at 06:40
        st = self.go(clock, mem(900), lambda root, now: {"due_48h": 1, "judged": 1, "waiting": []})
        self.assertEqual(st["last_result"], "OK")

    # ------------------------------------------------ AK-92: catch-up on wake / hourly ----
    def test_woke_after_7_catches_up_reviewer_only(self):
        clock = Clock(at(7, 26, day=14))                              # 14 Nov: the laptop woke at 07:26
        calls = []
        st = self.go(clock, mem(900), lambda root, now: calls.append("review") or
                     {"due_48h": 2, "judged": 2, "waiting": []},
                     pilot=lambda root, now: calls.append("pilot"))
        self.assertEqual(calls, ["review"])                           # the pilot stays a night job
        self.assertEqual((st["mode"], st["last_result"]), ("catchup", "OK"))
        self.assertIn("Catch-up 07:26", self.state()["reason"])

    def test_catchup_low_memory_starts_nothing_and_logs_no_failed_check(self):
        clock = Clock(at(12, 0))
        called = []
        st = self.go(clock, mem(500), lambda root, now: called.append(1))
        self.assertEqual(called, [])
        self.assertEqual((st["last_result"], st["memory_waits"]), ("WAITING", N.CATCHUP_MEM_CHECKS))
        self.assertLess(clock.now() - at(12, 0), dt.timedelta(minutes=5))   # gives up quickly; next run retries
        self.assertEqual(AI.read_usage(self.root)[0], [])             # no low_memory rows: nothing was tried
        self.assertIn("within the hour", st["reason"])

    def test_catchup_broken_probe_never_starts(self):
        def boom():
            raise OSError("down")
        called = []
        for bad in (boom, lambda: "lots", lambda: {"avail_mb": -5}, lambda: True):
            st = self.go(Clock(at(14, 0)), bad, lambda root, now: called.append(1))
            self.assertEqual(st["last_result"], "WAITING")
        self.assertEqual(called, [])

    def test_catchup_retries_skipped_posts_later_the_same_day(self):
        # 03:30: memory short all night -> nothing judged. 10:00 catch-up: memory back, posts judged.
        clock = Clock(at(3, 30))
        st = self.go(clock, mem(500), lambda root, now: {"due_48h": 2, "judged": 0, "waiting": []})
        self.assertNotEqual(st["last_result"], "OK")
        clock.t = at(10, 0)
        passes = iter([{"due_48h": 2, "judged": 1, "waiting": [{"post_id": "b", "status": "unavailable",
                                                                "why": "low memory"}]},
                       {"due_48h": 2, "judged": 2, "waiting": []}])
        st = self.go(clock, mem(900), lambda root, now: next(passes))
        self.assertEqual((st["mode"], st["last_result"], st["passes"]), ("catchup", "OK", 2))
        self.assertEqual(st["last_night"]["day"], "2026-11-13")      # the night's own result is kept

    def test_catchup_stops_within_its_time_budget(self):
        clock = Clock(at(15, 0))
        st = self.go(clock, mem(900), lambda root, now: {"due_48h": 1, "judged": 0, "waiting": [
            {"post_id": "a", "status": "unavailable", "why": "model timed out"}]})
        self.assertLessEqual(clock.now(), at(15, 0) + dt.timedelta(minutes=N.CATCHUP_MIN + 3))
        self.assertIn("catch-up stopped", st["errors"][0])

    def test_governor_deferral_stops_after_one_pass(self):
        st = self.go(Clock(at(16, 0)), mem(900), lambda root, now: {"due_48h": 2, "judged": 0, "waiting": [
            {"post_id": "a", "status": "deferred", "why": "keeping headroom"},
            {"post_id": "b", "status": "deferred", "why": "keeping headroom"}]})
        self.assertEqual(st["passes"], 1)
        self.assertIn("usage governor", st["errors"][0])

    def test_garbage_from_the_reviewer_is_an_error_not_a_crash(self):
        for bad in (None, {}, {"due_48h": 1}, "text"):
            st = self.go(Clock(at(11, 0)), mem(900), lambda root, now, b=bad: b)
            self.assertNotEqual(st["last_result"], "OK")
            self.assertTrue(st["errors"])

    def test_catchup_ok_does_not_cancel_the_night_or_its_pilot(self):
        clock = Clock(at(1, 15))
        ok = lambda root, now: {"due_48h": 1, "judged": 1, "waiting": []}  # noqa: E731
        self.assertEqual(self.go(clock, mem(900), ok)["last_result"], "OK")
        tries = []
        clock.t = at(3, 30)
        st = self.go(clock, mem(900), ok, pilot=lambda root, now: tries.append(1) or
                     {"status": "ok", "detail": "d", "changed": False})
        self.assertEqual((st["mode"], tries), ("night", [1]))

    def test_window_closes_mid_work(self):
        clock = Clock(at(6, 55))
        seq = iter([900] + [500] * 100)
        st = self.go(clock, lambda: {"avail_mb": next(seq), "commit_mb": 9000},
                     lambda root, now: {"due_48h": 2, "judged": 1, "waiting": [
                         {"post_id": "b", "status": "unavailable", "why": "low memory"}]})
        self.assertLessEqual(clock.now(), at(7, 1))
        self.assertEqual(st["last_result"], "PARTLY")
        self.assertIn("1 not judged yet stay in the AI editor's queue", st["reason"])   # AK-180: never "your OK"
        self.assertNotIn("your OK", st["reason"])

    def test_crashing_pilot_is_recorded_and_retried_on_later_nights_only_3_times(self):
        clock = Clock(at(3, 30))
        tries = []

        def pilot(root, now):
            tries.append(1)
            raise RuntimeError("pilot broke")
        ok = lambda root, now: {"due_48h": 0, "judged": 0, "waiting": []}  # noqa: E731
        for day in (13, 14, 15, 16, 17):
            clock.t = at(3, 30, day=day)
            st = self.go(clock, mem(900), ok, pilot)
        self.assertEqual(len(tries), N.PILOT_TRIES)
        self.assertEqual(st["writer_pilot"]["status"], "failed")

    def test_ai_off_runs_nothing(self):
        with open(os.path.join(self.root, "data", "ai_config.json"), "w") as f:
            json.dump({"enabled": False}, f)
        called = []
        st = self.go(Clock(at(3, 30)), mem(900), lambda root, now: called.append(1))
        self.assertEqual((called, st["last_result"]), ([], "SKIPPED"))

    def test_corrupt_previous_state_is_ignored(self):
        os.makedirs(os.path.dirname(N.state_path(self.root)), exist_ok=True)
        with open(N.state_path(self.root), "w") as f:
            f.write("{not json")
        st = self.go(Clock(at(3, 30)), mem(900), lambda root, now: {"due_48h": 0, "judged": 0, "waiting": []})
        self.assertEqual(st["last_result"], "OK")

    def test_pilot_never_starts_past_the_live_cap(self):
        AI.log_usage(self.root, {"agent_id": "x", "day": "2026-11-13", "status": "ok", "called": True,
                                 "cost_usd": 3.5})
        r = N.default_pilot(self.root, at(3, 30))
        self.assertEqual((r["status"], r["detail"]), ("blocked", "daily AI cap already used up"))

if __name__ == "__main__":
    unittest.main()
