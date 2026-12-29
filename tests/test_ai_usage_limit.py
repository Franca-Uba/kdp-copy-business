"""AK-80: the Claude plan's usage limit is its own status: no retry, a breaker for every agent, the night
window stops. Fake CLI only (no Claude usage). Includes our own cap/low-memory messages (must NOT match)
and malformed output."""
import datetime as dt
import json
import os

import g6_fixtures as F  # noqa: F401  (sets sys.path)
import ai_runtime as AI
import ai_night_window as N
from test_ai_runtime import Fake, Root, envelope, NOW
from test_ai_night_window import Clock, Night, at, mem

ERR = {"rc": 1, "stdout": "", "timed_out": False, "missing": False}
# 12:00 Toronto on Nov 10 (NOW)


def limited(text, **kw):
    """A refused call as claude -p prints it: the prose in `result`, often with subtype success + exit 0."""
    return envelope(result=text, is_error=True, cost=0, **kw)


class Classify(Root):
    def test_real_world_wordings_match(self):
        for t in ("Claude AI usage limit reached|1762891200", "You've hit your session limit · resets 3:50pm (Asia/Tokyo)",
                  "You're out of extra usage · resets 6:40pm (America/New_York)", "API Error: Rate limit reached",
                  "API Error: 429 Too Many Requests", "5-hour limit reached ∙ resets 7am", "rate_limit_error"):
            self.assertTrue(AI.is_usage_limit(t), t)

    def test_our_own_messages_never_match(self):
        ours = ["daily AI cap reached (40/40 runs, $2.00/$2.00 list-price)",
                "low memory: 600 MB available, a job needs 750 MB (it uses ~400 MB)",
                "low memory: commit headroom 900 MB, a job needs 1500 MB",
                "available memory fell to 150 MB (kill line 200 MB); job killed",
                "another AI job is still running; try the next run", "AI timed out after 240 s",
                "output is not JSON", "claude exited 1", "$.verdict: 'maybe' not one of ['approve']"]
        for t in ours:
            self.assertFalse(AI.is_usage_limit(t), t)

    def test_reset_time_parsing(self):
        now = NOW                                         # Tue 10 Nov 12:00 Toronto
        t = AI.parse_reset("You've hit your session limit · resets 3:50pm (Asia/Tokyo)", now)
        self.assertEqual((t.hour, t.minute, str(t.tzinfo)), (15, 50, "Asia/Tokyo"))
        self.assertGreater(t, now)
        t = AI.parse_reset("limit reached · resets 7am", now)       # local, so tomorrow 07:00 Toronto
        self.assertEqual((t.astimezone(AI.TZ).day, t.astimezone(AI.TZ).hour), (11, 7))
        t = AI.parse_reset("Claude AI usage limit reached|%d" % int((now + dt.timedelta(hours=2)).timestamp()), now)
        self.assertEqual(t, now + dt.timedelta(hours=2))
        for bad in ("usage limit reached", "resets 25pm", "resets 13pm", "|0000000001", "resets 99:99", None):
            self.assertIsNone(AI.parse_reset(bad, now), bad)


class Runtime(Root):
    def test_limit_is_its_own_status_and_never_retried(self):
        f = Fake(limited("You've hit your session limit · resets 3pm", subtype="success"),
                 envelope({"v": "a"}))                   # a second call would have "worked": must not happen
        r = self.job(f)
        self.assertEqual((r["status"], r["ok"], len(f.calls), r["attempts"]), ("usage_limit", False, 1, 1))
        self.assertTrue(r["resets_at"])
        u = self.usage()
        self.assertEqual(len(u), 1)
        self.assertEqual((u[0]["status"], u[0]["called"], u[0]["reached_cli"]), ("usage_limit", False, True))
        self.assertIn("usage limit", u[0]["why"])

    def test_limit_on_stderr_with_exit_code(self):
        f = Fake(ERR | {"stderr": "Error: Claude AI usage limit reached|%d" % int((NOW + dt.timedelta(hours=1)).timestamp())})
        r = self.job(f)
        self.assertEqual((r["status"], len(f.calls)), ("usage_limit", 1))

    def test_malformed_output_naming_429_is_the_limit(self):
        f = Fake({"rc": 1, "stdout": "API Error: 429 {\"type\":\"error\"", "stderr": "", "timed_out": False, "missing": False})
        self.assertEqual(self.job(f)["status"], "usage_limit")

    def test_malformed_output_without_limit_is_still_invalid_and_retried(self):
        f = Fake("garbage <<<", "garbage again")
        r = self.job(f)
        self.assertEqual((r["status"], len(f.calls)), ("unavailable", 2))
        self.assertEqual([x["status"] for x in self.usage()], ["invalid", "invalid"])
        self.assertIsNone(AI.usage_limit_until(self.root, NOW))

    def test_a_good_answer_mentioning_rate_limits_is_ok(self):
        # the model's own answer may talk about limits; only a failed CLI call is classified
        r = self.job(Fake(envelope({"v": "a"}, result='{"v": "a"} (no rate limit or 429 here)')))
        self.assertEqual(r["status"], "ok")

    def test_breaker_stops_every_agent_until_reset(self):
        self.job(Fake(limited("limit reached · resets 3pm")))      # 12:00 -> paused until 15:00
        f = Fake(envelope({"v": "a"}))
        r = AI.run_job(self.root, "other_agent", "j2", self.brief, "t", {"type": "object"}, now=NOW + dt.timedelta(hours=1),
                       runner=f, exe=__import__("sys").executable)
        self.assertEqual((r["status"], f.calls), ("usage_limit", []))      # not even started
        self.assertIn("resets", r["why"])
        later = AI.run_job(self.root, "other_agent", "j3", self.brief, "t", {"type": "object"},
                           now=NOW + dt.timedelta(hours=3, minutes=1), runner=Fake(envelope({"x": 1})),
                           exe=__import__("sys").executable)
        self.assertEqual(later["status"], "ok")                             # after the reset: back to normal

    def test_no_reset_time_pauses_one_hour(self):
        self.job(Fake(limited("API Error: Rate limit reached")))
        lim = AI.usage_limit_until(self.root, NOW + dt.timedelta(minutes=30))
        self.assertIsNotNone(lim)
        self.assertIsNone(lim["resets_at"])
        self.assertIsNone(AI.usage_limit_until(self.root, NOW + dt.timedelta(minutes=61)))

    def test_corrupt_breaker_file_never_blocks(self):
        for bad in ("{oops", json.dumps({"until": "not a date"}), json.dumps({"until": "2026-11-10T20:00:00"}),
                    json.dumps({"until": "2099-01-01T00:00:00Z"}), json.dumps([1])):
            with open(os.path.join(self.root, "data", "ai_usage_limit.json"), "w") as f:
                f.write(bad)
            self.assertEqual(self.job(Fake(envelope({"v": "a"})))["status"], "ok", bad)

    def test_our_cap_is_capped_not_usage_limit(self):
        self.cfg({"enabled": True, "daily_cap_runs": 1})
        self.job(Fake(envelope({"v": "a"})))
        r = self.job(Fake())
        self.assertEqual(r["status"], "capped")
        self.assertIsNone(AI.usage_limit_until(self.root, NOW))

    def test_summary_counts_limit_as_skipped_not_failed(self):
        self.job(Fake(limited("You've hit your usage limit · resets 3pm")))
        self.job(Fake())                                              # blocked by the breaker
        s = AI.summary(self.root, NOW)
        self.assertEqual((s["today"]["failed"], s["today"]["runs"], s["today"]["skipped_usage_limit"]), (0, 0, 2))
        self.assertEqual(s["usage_limit"]["agent_id"], "t_agent")

    def test_shared_lock_dir_trips_the_live_breaker(self):
        import tempfile
        import shutil
        scratch = tempfile.mkdtemp(prefix="ai-scratch-")
        try:
            os.makedirs(os.path.join(scratch, "data"))
            shutil.copy(os.path.join(self.root, "data", "ai_config.json"), os.path.join(scratch, "data"))
            with open(os.path.join(scratch, "b.md"), "w") as f:
                f.write("x")
            os.environ["AI_LOCK_PATH"] = os.path.join(self.root, "data", "ai_runtime.lock")
            AI.run_job(scratch, "g6_content_writer", "p1", os.path.join(scratch, "b.md"), "t", {"type": "object"},
                       now=NOW, runner=Fake(limited("usage limit reached")), exe=__import__("sys").executable)
        finally:
            os.environ.pop("AI_LOCK_PATH", None)
            shutil.rmtree(scratch, ignore_errors=True)
        self.assertIsNotNone(AI.usage_limit_until(self.root, NOW))     # the pilot's refusal stops live jobs


class NightLimit(Night):
    def trip(self, now):
        AI._trip(self.root, AI.config(self.root)[0], "g6_content_reviewer", "You've hit your limit · resets 9am", now)

    def test_limit_mid_night_stops_the_window_and_records_reset(self):
        clock = Clock(at(3, 30))
        calls = []

        def review(root, now):
            calls.append("review")
            self.trip(now)                                    # the first job of the pass was refused
            return {"due_48h": 3, "judged": 0, "waiting": [{"post_id": "a", "status": "usage_limit", "why": "limit"}]}

        def pilot(root, now):
            calls.append("pilot")
            return {"status": "ok"}
        st = self.go(clock, mem(900), review, pilot)
        self.assertEqual(calls, ["review"])                   # nothing after the refusal
        self.assertLess(clock.now(), at(3, 40))               # stopped at once, didn't wait for 07:00
        self.assertEqual(st["usage_limit"]["agent_id"], "g6_content_reviewer")
        self.assertTrue(st["usage_limit"]["resets_at"])
        self.assertIn("usage limit", st["reason"])
        self.assertIn("usage limit", st["errors"][0])
        self.assertEqual(st["writer_pilot"].get("tries", 0), 0)

    def test_limit_already_in_force_runs_nothing(self):
        self.trip(at(3, 0))
        called = []
        st = self.go(Clock(at(3, 30)), mem(900), lambda root, now: called.append(1))
        self.assertEqual(called, [])
        self.assertIn("Stopped: the Claude plan's usage limit", st["reason"])

    def test_pilot_refused_by_the_limit_keeps_its_try(self):
        clock = Clock(at(3, 30))

        def pilot(root, now):
            self.trip(now)
            return {"status": "blocked", "detail": "AI calls by status {'usage_limit': 1}"}
        st = self.go(clock, mem(900), lambda root, now: {"due_48h": 0, "judged": 0, "waiting": []}, pilot)
        self.assertEqual((st["writer_pilot"]["tries"], st["writer_pilot"]["status"]), (0, "usage_limit"))
        self.assertFalse(st["writer_pilot"]["done"])


del Night  # imported as a base class only: its own tests run in test_ai_night_window


if __name__ == "__main__":
    import unittest
    unittest.main()
