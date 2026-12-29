"""AK-86: the usage governor, against broken input. No Claude usage: the CLI is a fake runner."""
import datetime as dt
import io
import json
import os
import sys
import unittest
from unittest import mock

from test_ai_runtime import NOW, SCHEMA, Fake, Root, envelope  # noqa: F401  (sets sys.path)
import ai_runtime as AI
import usage_governor as UG

UTC = dt.timezone.utc
FIVE_RESET = NOW + dt.timedelta(hours=2)          # 19:00Z
WEEK_RESET = NOW + dt.timedelta(days=3)           # 4 of 7 days gone -> 57 % elapsed


def event(five, week, status="allowed", five_reset=FIVE_RESET, week_reset=WEEK_RESET):
    """A real-shaped rate_limit_event line (captured from claude 2.1.316 on 2026-11-14)."""
    return json.dumps({"type": "rate_limit_event", "rate_limit_info": {
        "status": status, "resetsAt": int(week_reset.timestamp()), "rateLimitType": "seven_day",
        "utilization": week, "overageStatus": "rejected", "isUsingOverage": False,
        "unifiedWindows": {"five_hour": {"utilization": five, "resetsAt": int(five_reset.timestamp()), "status": "allowed"},
                           "seven_day": {"utilization": week, "resetsAt": int(week_reset.timestamp()), "status": "allowed"}}},
        "uuid": "x", "session_id": "y"})


def stream(answer, five, week, **kw):
    init = json.dumps({"type": "system", "subtype": "init"})
    return "\n".join([init, event(five, week, **kw), envelope(answer)])


class Base(Root):
    def rec(self, five, week, at=NOW, **kw):
        UG.record(self.root, UG._window(five, kw.get("fr", FIVE_RESET)) if five is not None else None,
                  UG._window(week, kw.get("wr", WEEK_RESET)) if week is not None else None, "test", at)


class Readings(Base):
    def test_event_from_a_real_stream_is_recorded(self):
        UG.record_stream(self.root, stream({"v": "a"}, 0.27, 0.31), now=NOW)
        v = UG.view(self.root, NOW)
        self.assertEqual((v["five_hour"]["used_pct"], v["seven_day"]["used_pct"]), (27.0, 31.0))
        self.assertEqual(v["five_hour"]["resets_at"], "2026-11-10T19:00:00Z")
        self.assertEqual(v["five_hour"]["label"], "measured")

    def test_garbage_streams_record_nothing_and_never_raise(self):
        for junk in ("", "not json", '{"type": "rate_limit_event"}', '{"type": "rate_limit_event", "rate_limit_info": 5}',
                     event("lots", None), event(float("nan"), -1), '{"type":"rate_limit_event",', None):
            self.assertIsNone(UG.record_stream(self.root, junk, now=NOW), junk)
        self.assertEqual(UG.view(self.root, NOW)["five_hour"]["label"], "unknown")

    def test_old_single_window_event_shape(self):
        ev = json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed_warning", "rateLimitType": "five_hour", "utilization": 0.8,
            "resetsAt": int(FIVE_RESET.timestamp())}})
        UG.record_stream(self.root, ev, now=NOW)
        v = UG.view(self.root, NOW)
        self.assertEqual((v["five_hour"]["used_pct"], v["seven_day"]["label"]), (80.0, "unknown"))

    def test_partial_reading_keeps_the_other_window(self):
        self.rec(40, 50)
        self.rec(60, None)
        v = UG.view(self.root, NOW)
        self.assertEqual((v["five_hour"]["used_pct"], v["seven_day"]["used_pct"]), (60.0, 50.0))

    def test_window_that_reset_since_the_reading_counts_from_zero(self):
        self.rec(95, 50, at=NOW - dt.timedelta(hours=4), fr=NOW - dt.timedelta(minutes=1))
        v = UG.view(self.root, NOW)
        self.assertEqual((v["five_hour"]["used_pct"], v["five_hour"]["label"]), (0.0, "reset since last reading"))
        self.assertTrue(UG.decide(self.root, "g6_content_writer", now=NOW)["allow"])
        # AK-114: the weekly figure is 4 h old: a P3 job waits for a fresh reading instead of trusting it
        self.assertFalse(UG.decide(self.root, "g0_supervisor", now=NOW)["allow"])

    def test_old_reading_is_labelled_not_hidden(self):
        self.rec(30, 40, at=NOW - dt.timedelta(hours=3))
        self.assertIn("may be higher now", UG.view(self.root, NOW)["seven_day"]["label"])

    def test_reading_from_the_future_or_corrupt_file_is_unknown(self):
        self.rec(99, 99, at=NOW + dt.timedelta(hours=1))
        self.assertEqual(UG.view(self.root, NOW)["five_hour"]["label"], "unknown")
        with open(UG.reading_path(self.root), "w") as f:
            f.write("{broken")
        self.assertTrue(UG.decide(self.root, "g6_content_writer", now=NOW)["allow"])
        self.assertFalse(UG.decide(self.root, "g0_supervisor", now=NOW)["allow"])      # AK-114: unknown is not "allowed"
        with open(UG.reading_path(self.root), "w") as f:
            json.dump({"five_hour": {"used_pct": "high", "at": "yesterday"}, "seven_day": [1, 2]}, f)
        self.assertEqual(UG.view(self.root, NOW)["five_hour"]["label"], "unknown")

    def test_percent_is_clamped(self):
        self.rec(250, None)
        self.assertEqual(UG.view(self.root, NOW)["five_hour"]["used_pct"], 100.0)

    def test_statusline_records_and_prints(self):
        d = {"rate_limits": {"five_hour": {"used_percentage": 42, "resets_at": int(FIVE_RESET.timestamp())},
                             "seven_day": {"used_percentage": 12.5, "resets_at": int(WEEK_RESET.timestamp())}}}
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(d))), mock.patch.object(sys, "stdout", out):
            self.assertEqual(UG.main(["statusline", "--root", self.root]), 0)
        self.assertIn("5h 42%", out.getvalue())
        with mock.patch.object(sys, "stdin", io.StringIO("garbage")), mock.patch.object(sys, "stdout", io.StringIO()):
            self.assertEqual(UG.main(["statusline", "--root", self.root]), 0)   # API account / junk: never fails


class Decisions(Base):
    def test_priority_lines(self):
        self.rec(60, 30)
        self.assertTrue(UG.decide(self.root, "g6_content_reviewer", now=NOW)["allow"])      # P1 < 90
        self.assertTrue(UG.decide(self.root, "g6_content_writer", now=NOW)["allow"])        # P2 < 70
        d = UG.decide(self.root, "g0_supervisor", now=NOW)                                  # P3 < 50
        self.assertFalse(d["allow"])
        self.assertEqual(d["next_window"], "2026-11-10T19:00:00Z")
        self.assertIn("5-hour window is 60% used", d["why"])

    def test_posting_critical_still_runs_late_but_never_at_the_wall(self):
        self.rec(89, 94)
        self.assertTrue(UG.decide(self.root, "g6_content_reviewer", now=NOW)["allow"])
        self.rec(90, 50)
        self.assertFalse(UG.decide(self.root, "g6_content_reviewer", now=NOW)["allow"])

    def test_weekly_block_waits_for_the_week(self):
        self.rec(10, 85)
        d = UG.decide(self.root, "g0_ceo", now=NOW)
        self.assertFalse(d["allow"])
        self.assertEqual(d["next_window"], "2026-11-13T17:00:00Z")

    def test_both_blocked_waits_for_the_later_reset(self):
        self.rec(75, 85)
        self.assertEqual(UG.decide(self.root, "g0_ceo", now=NOW)["next_window"], "2026-11-13T17:00:00Z")

    def test_pace_holds_only_the_can_wait_class(self):
        # 57 % of the week gone, 55 % used: on pace and under P3's 60 % line -> runs
        self.rec(10, 55)
        self.assertTrue(UG.decide(self.root, "g0_supervisor", now=NOW)["allow"])
        # 1 day gone (14 %), 40 % used: well ahead of pace -> P3 waits, P2 runs
        self.rec(10, 40, wr=NOW + dt.timedelta(days=6))
        d = UG.decide(self.root, "g0_supervisor", now=NOW)
        self.assertFalse(d["allow"])
        self.assertEqual(d["blocked_by"], ["pace"])
        self.assertTrue(UG.decide(self.root, "g6_content_writer", now=NOW)["allow"])

    def test_caller_priority_and_unknown_agents(self):
        self.rec(60, 30)
        self.assertTrue(UG.decide(self.root, "g0_supervisor", priority=1, now=NOW)["allow"])
        self.assertEqual(UG.priority_of("brand_new_agent"), 2)
        self.assertEqual(UG.priority_of("g0_supervisor", priority=7), 3)       # bad priority ignored

    def test_no_reading_lets_work_run(self):
        # AK-114: posting-critical and daily work still run without a reading; work that can wait does not
        self.assertTrue(UG.decide(self.root, "g6_content_reviewer", now=NOW)["allow"])
        self.assertTrue(UG.decide(self.root, "g6_content_writer", now=NOW)["allow"])
        d = UG.decide(self.root, "g0_supervisor", now=NOW)
        self.assertFalse(d["allow"])
        self.assertIn("no fresh usage reading", d["why"])

    def test_config_override_and_bad_config(self):
        self.cfg({"enabled": True, "usage_governor": {"P3": [80, 90], "P2": ["x"], "P9": [1, 1], "P1": [150, 1]}})
        self.rec(60, 30)
        self.assertTrue(UG.decide(self.root, "g0_supervisor", now=NOW)["allow"])
        self.assertEqual(UG.limits(self.root)[1], UG.LIMITS[1])


class Building(Base):
    def test_go_when_within_share_and_on_pace(self):
        self.rec(20, 50)                                  # 57 % of week gone, 50 % used
        b = UG.building(self.root, NOW)
        self.assertEqual(b["verdict"], "go")
        self.assertEqual((b["five_hour"]["available_for_building_pct"], b["seven_day"]["available_for_building_pct"]),
                         (40.0, 20.0))
        self.assertEqual(b["seven_day"]["reserved_for_business_pct"], 30.0)
        self.assertAlmostEqual(b["seven_day"]["building_per_day_pct"], 6.7, places=1)

    def test_slow_down_ahead_of_pace_or_little_left(self):
        self.rec(20, 32, wr=NOW + dt.timedelta(days=6))   # 14 % gone, 32 % used: today's real case
        self.assertEqual(UG.building(self.root, NOW)["verdict"], "slow down")
        self.rec(50, 50)
        self.assertIn("only 10%", UG.building(self.root, NOW)["why"])

    def test_stop_at_the_reserve_and_say_when(self):
        self.rec(61, 40)
        b = UG.building(self.root, NOW)
        self.assertEqual((b["verdict"], b["next_window"]), ("stop", "2026-11-10T19:00:00Z"))
        self.rec(10, 75)
        self.assertEqual(UG.building(self.root, NOW)["next_window"], "2026-11-13T17:00:00Z")

    def test_build_line_sits_below_the_daily_work_line(self):
        self.assertLess(UG.BUILD_LINE[0], UG.LIMITS[2][0])
        self.assertLess(UG.BUILD_LINE[1], UG.LIMITS[2][1])

    def test_unknown_and_bad_config(self):
        self.assertEqual(UG.building(self.root, NOW)["verdict"], "unknown")
        self.cfg({"enabled": True, "usage_governor": {"build": "lots"}})
        self.assertEqual(UG.build_line(self.root), UG.BUILD_LINE)
        self.cfg({"enabled": True, "usage_governor": {"build": [50, 60]}})
        self.assertEqual(UG.build_line(self.root), (50.0, 60.0))

    def test_on_max_building_is_paced_as_if_on_pro_but_agents_use_the_real_meter(self):
        self.cfg({"enabled": True, "usage_governor": {"plan_factor": 5}})
        self.rec(10, 32, wr=NOW + dt.timedelta(days=6))           # today's real reading on Max
        b = UG.building(self.root, NOW)
        self.assertEqual((b["seven_day"]["used_pct"], b["seven_day"]["real_used_pct"]), (100.0, 32.0))
        self.assertEqual(b["verdict"], "stop")
        self.assertEqual(b["pro_equivalent"]["factor"], 5.0)
        self.assertTrue(UG.decide(self.root, "g6_content_reviewer", now=NOW)["allow"])   # business unaffected
        for bad in ("five", 0.5, 1, 999, None):
            self.cfg({"enabled": True, "usage_governor": {"plan_factor": bad}})
            self.assertIsNone(UG.plan_factor(self.root), bad)

    def test_cli_exit_code_for_sessions(self):
        real = UG._now()
        self.rec(61, 40, at=real, fr=real + dt.timedelta(hours=2), wr=real + dt.timedelta(days=3))
        with mock.patch.object(sys, "stdout", io.StringIO()):
            rc = UG.main(["build", "--root", self.root])
        self.assertEqual(rc, 3)


class InRuntime(Base):
    def test_deferred_job_never_calls_and_is_logged_quietly(self):
        self.rec(60, 30)
        fake = Fake()
        r = AI.run_job(self.root, "g0_supervisor", "j", self.brief, "task", SCHEMA, now=NOW, runner=fake,
                       exe=sys.executable)
        self.assertEqual((r["status"], r["ok"], r["next_window"]), ("deferred", False, "2026-11-10T19:00:00Z"))
        self.assertEqual(fake.calls, [])
        u = self.usage()[-1]
        self.assertEqual((u["status"], u["called"], u["priority"]), ("deferred", False, 3))
        s = AI.summary(self.root, NOW)
        self.assertEqual((s["today"]["failed"], s["today"]["deferred"]), (0, 1))      # not a failure
        st = json.load(open(UG.state_path(self.root), encoding="utf-8"))
        self.assertEqual(len(st["deferred_today"]), 1)
        self.assertFalse(st["classes"]["P3"]["can_start"])
        self.assertTrue(st["classes"]["P1"]["can_start"])

    def test_job_records_the_reading_from_its_own_stream(self):
        r = AI.run_job(self.root, "g6_content_reviewer", "j", self.brief, "task", SCHEMA, now=NOW,
                       runner=Fake(stream({"v": "a"}, 0.66, 0.2)), exe=sys.executable)
        self.assertEqual((r["status"], r["answer"]), ("ok", {"v": "a"}))
        # the next P3 job sees 66 % and waits; the P1 reviewer would still run
        self.assertFalse(UG.decide(self.root, "g0_supervisor", now=NOW)["allow"])
        st = json.load(open(UG.state_path(self.root), encoding="utf-8"))
        self.assertEqual((st["status"], st["metrics"]["five_hour_left_pct"]), ("LIVE", 34.0))

    def test_event_lines_never_trip_the_usage_limit_breaker(self):
        # the CLI failed without an envelope; its stream holds a rate_limit_event (which says "rate_limit")
        bad = {"rc": 1, "stdout": event(0.3, 0.3), "stderr": "", "timed_out": False, "missing": False}
        r = AI.run_job(self.root, "g6_content_reviewer", "j", self.brief, "task", SCHEMA, now=NOW,
                       runner=Fake(bad, bad), exe=sys.executable)
        self.assertNotEqual(r["status"], "usage_limit")
        self.assertIsNone(AI.usage_limit_until(self.root, NOW))

    def test_assistant_words_in_a_broken_stream_never_trip_the_breaker(self):
        said = json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "This email says you hit your usage limit; rate limit reached."}]}})
        bad = {"rc": 1, "stdout": said, "stderr": "", "timed_out": False, "missing": False}
        r = AI.run_job(self.root, "g8_email_agent", "j", self.brief, "task", SCHEMA, now=NOW,
                       runner=Fake(bad, bad), exe=sys.executable)
        self.assertNotEqual(r["status"], "usage_limit")
        self.assertIsNone(AI.usage_limit_until(self.root, NOW))

    def test_a_real_refusal_still_trips_the_breaker(self):
        refused = {"rc": 1, "stdout": "", "stderr": "Claude usage limit reached. Your limit will reset at 3pm",
                   "timed_out": False, "missing": False}
        r = AI.run_job(self.root, "g6_content_reviewer", "j", self.brief, "task", SCHEMA, now=NOW,
                       runner=Fake(refused), exe=sys.executable)
        self.assertEqual(r["status"], "usage_limit")

    def test_governor_crash_fails_open(self):
        with mock.patch.object(UG, "decide", side_effect=RuntimeError("boom")):
            r = AI.run_job(self.root, "g0_supervisor", "j", self.brief, "task", SCHEMA, now=NOW,
                           runner=Fake(envelope({"v": "b"})), exe=sys.executable)
        self.assertEqual(r["status"], "ok")

    def test_command_uses_stream_json(self):
        cmd = AI.build_cmd("claude", "b", SCHEMA, "sonnet", 3, False)
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", cmd)

    def test_state_without_any_reading_is_honest(self):
        st = UG.write_state(self.root, NOW)
        self.assertEqual((st["status"], st["honesty"]), ("WAITING", "not yet checked"))


if __name__ == "__main__":
    unittest.main()
