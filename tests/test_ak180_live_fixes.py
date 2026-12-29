"""AK-180 (lead, 7 Dec live failures):
(a) model calls that failed before using any tokens (expired sign-in, no network) must not use up the daily AI
    cap, and posting-critical (P1) work keeps a reserve past the cap;
(b) the AI night window has a hard wall clock: a run stuck in a child (ffmpeg) is killed with everything it
    started and recorded as a failure, so the next hourly run can start.
No Claude usage: the CLI is always a fake runner."""
import datetime as dt
import json
import os
import subprocess
import sys
import time
import unittest

import g6_fixtures as F  # noqa: F401  (sets sys.path)
import ai_runtime as AI
import ai_night_window as N
from test_ai_runtime import Fake, Root, envelope, NOW, SCHEMA

AUTH = {"rc": 1, "stdout": json.dumps({"type": "result", "subtype": "success", "is_error": True,
                                        "total_cost_usd": 0, "usage": {"input_tokens": 0, "output_tokens": 0},
                                        "result": "Failed to authenticate: OAuth session expired"}),
        "stderr": "", "timed_out": False, "missing": False}


class NoSpend(Root):
    def row(self, **kw):
        return {"called": True, "status": "invalid", "input_tokens": 0, "output_tokens": 0, "cost_usd": 0} | kw

    def test_classifier(self):
        self.assertTrue(AI.no_spend_failure(self.row(why="claude reported success: Failed to authenticate: OAuth session expired")))
        self.assertTrue(AI.no_spend_failure(self.row(why="claude exited 1 (rc=1, stderr: getaddrinfo ENOTFOUND api.anthropic.com)")))
        # used tokens, or a real model answer that was wrong: counts
        self.assertFalse(AI.no_spend_failure(self.row(why="OAuth session expired", input_tokens=5)))
        self.assertFalse(AI.no_spend_failure(self.row(why="schema: v must be one of a, b")))
        # a timeout may have used tokens before the kill: counts
        self.assertFalse(AI.no_spend_failure(self.row(status="timeout", why="no answer within 240 s (oauth)")))
        self.assertFalse(AI.no_spend_failure(self.row(status="ok", why="")))
        self.assertFalse(AI.no_spend_failure(self.row(called=False, why="OAuth session expired")))

    def test_sign_in_outage_does_not_use_up_the_cap(self):
        """7 Dec replay: 32 sign-in failures then a recovery; the job after recovery runs."""
        self.cfg({"enabled": True, "daily_cap_runs": 4})
        for _ in range(3):                            # each job tries twice: 6 failed calls
            self.assertEqual(self.job(Fake(AUTH, AUTH))["status"], "unavailable")
        s = AI.summary(self.root, NOW)
        self.assertEqual((s["today"]["runs"], s["today"]["failed_no_spend"], s["cap"]["reached"]), (0, 6, False))
        self.assertEqual(self.job(Fake(envelope({"v": "a"})))["status"], "ok")   # sign-in fixed: it runs
        self.assertEqual(AI.summary(self.root, NOW)["today"]["runs"], 1)

    def test_a_real_failure_still_counts(self):
        self.cfg({"enabled": True, "daily_cap_runs": 2})
        self.job(Fake("not json", "not json"))       # reached the model twice, answer unusable
        self.assertEqual(AI.summary(self.root, NOW)["today"]["runs"], 2)
        self.assertEqual(self.job(Fake())["status"], "capped")


class P1Reserve(Root):
    def test_p1_keeps_a_reserve_past_the_cap_p2_does_not(self):
        self.cfg({"enabled": True, "daily_cap_runs": 4, "p1_reserve_share": 0.5, "max_agent_share": 1.0})
        for _ in range(4):
            self.assertEqual(self.job(Fake(envelope({"v": "a"})), priority=2)["status"], "ok")
        cap = AI.summary(self.root, NOW)["cap"]
        self.assertEqual((cap["reached"], cap["reached_p1"], cap["p1_runs"]), (True, False, 6))
        f = Fake()
        self.assertEqual(self.job(f, priority=2)["status"], "capped")
        self.assertEqual(f.calls, [])
        self.assertEqual(self.job(Fake(envelope({"v": "a"})), priority=1)["status"], "ok")
        self.assertEqual(self.job(Fake(envelope({"v": "a"})), priority=1)["status"], "ok")
        r = self.job(Fake(), priority=1)               # the reserve is bounded too
        self.assertEqual(r["status"], "capped")
        self.assertIn("posting-critical reserve", r["why"])

    def test_night_window_reviewer_runs_on_the_reserve(self):
        self.cfg({"enabled": True, "daily_cap_runs": 1, "p1_reserve_share": 1.0})
        self.job(Fake(envelope({"v": "a"})), priority=2)
        self.assertTrue(AI.summary(self.root, NOW)["cap"]["reached"])
        calls = []

        def review(root, now):
            calls.append(now)
            return {"due_48h": 1, "judged": 1, "waiting": []}
        st = N.run(self.root, now_fn=lambda: NOW, sleep=lambda s: None, probe=lambda: {"avail_mb": 4000, "commit_mb": 4000},
                   review_fn=review, rewrite_fn=lambda r, n: {"written": 0}, pilot_fn=lambda r, n: {"status": "ok"})
        self.assertEqual(len(calls), 1, st.get("log"))
        self.assertNotIn("daily AI cap reached before the work was done", st["errors"])


class HardLimit(Root):
    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.root, "data", "state"), exist_ok=True)

    def test_limits(self):
        night = dt.datetime(2026, 12, 7, 9, 0, tzinfo=dt.timezone.utc)      # 04:00 Toronto
        day = dt.datetime(2026, 12, 8, 0, 48, tzinfo=dt.timezone.utc)       # 19:48 Toronto (the 7 Dec hang)
        self.assertEqual(N.hard_limit_s(day), (N.CATCHUP_MIN + N.HARD_GRACE_MIN) * 60)
        self.assertEqual(N.hard_limit_s(night), (3 * 60 + N.HARD_GRACE_MIN) * 60)
        self.assertGreater(N.hard_limit_s(day, force=True), 3 * 3600)

    def test_stuck_child_is_killed_with_its_tree_and_recorded(self):
        """A real stuck child (a python that sleeps, standing in for ffmpeg) is killed past the limit."""
        killed = []
        sleeper = [sys.executable, "-c", "import time; time.sleep(120)"]

        def popen(cmd, **kw):
            self.assertIn("work", cmd)
            self.assertIs(kw["stdin"], subprocess.DEVNULL)
            return subprocess.Popen(sleeper, **kw)

        def kill(pid):
            killed.append(pid)
            N._kill_tree(pid)
        t0 = time.monotonic()
        st = N.supervise(self.root, now_fn=lambda: NOW, popen=popen, kill=kill, limit_s=2)
        self.assertLess(time.monotonic() - t0, 60)
        self.assertEqual(len(killed), 1)
        self.assertEqual(st["last_result"], "FAILED")
        self.assertIn("hard time limit", st["reason"])
        with open(N.state_path(self.root), encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual((saved["last_result"], saved["hard_limit_min"]), ("FAILED", 0))
        self.assertTrue(saved["killed_at"])

    def test_child_that_finishes_keeps_its_own_result(self):
        AI._write(N.state_path(self.root), {"last_run": AI._iso(NOW + dt.timedelta(seconds=5)), "last_result": "OK"})
        st = N.supervise(self.root, now_fn=lambda: NOW, limit_s=30,
                         popen=lambda cmd, **kw: subprocess.Popen([sys.executable, "-c", "pass"], **kw))
        self.assertEqual(st["last_result"], "OK")
        self.assertNotIn("killed_at", st)

    def test_child_that_crashes_without_state_is_a_failure(self):
        st = N.supervise(self.root, now_fn=lambda: NOW, limit_s=30,
                         popen=lambda cmd, **kw: subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"], **kw))
        self.assertEqual(st["last_result"], "FAILED")
        self.assertIn("exit 3", st["reason"])


# ------------------------------------------------- 8 Dec: empty brief, "wait for your OK" -----
import contextlib  # noqa: E402
import io  # noqa: E402
import tempfile  # noqa: E402
import g6_copy_common as CC  # noqa: E402
import g6_creative_director as D  # noqa: E402
import g6_content_writer as W  # noqa: E402
import g6_golive as G  # noqa: E402

CONCEPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples", "concept_cottagecore.json")


class EmptyBrief(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, obj):
        p = os.path.join(self.d, name)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        return p

    def state(self, agent):
        with open(os.path.join(self.d, "state", f"{agent}.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_writer_skips_an_empty_brief_instead_of_failing(self):
        b = self.put("b.json", {"schema": CC.BRIEF_SCHEMA, "book_id": "x", "slots": []})
        args = ["--brief", b, "--manifest", self.put("m.json", {"assets": []}), "--concept", CONCEPT,
                "--out-dir", os.path.join(self.d, "out"), "--state-dir", os.path.join(self.d, "state"),
                "--needs-dir", os.path.join(self.d, "needs")]
        with contextlib.redirect_stdout(io.StringIO()):
            rc = W.main(args)
        st = self.state(W.AGENT_ID)
        self.assertEqual((rc, st["last_result"]), (0, "OK"))
        self.assertIn("nothing to draft", st["reason"])
        # a broken brief still fails
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(W.main(["--brief", self.put("bad.json", {"schema": "x"})] + args[2:]), 2)

    def test_director_writes_no_slotless_week_brief(self):
        man = {"book": {"slug": "t", "spelling": "us"},
               "assets": [{"path": "p.jpg", "type": "pinterest_pin", "platforms": ["pinterest"], "template": "zzz",
                           "variant_id": "t:pin:zzz:0", "alt_text": "a"}]}      # no angle fits: nothing to plan
        out = os.path.join(self.d, "brief.json")
        args = ["--manifest", self.put("m.json", man), "--concept", CONCEPT, "--out", out, "--start", "2026-12-11",
                "--state-dir", os.path.join(self.d, "state"), "--needs-dir", os.path.join(self.d, "needs"),
                "--metrics", os.path.join(self.d, "none.jsonl"), "--root", os.path.join(self.d, "root")]
        with contextlib.redirect_stdout(io.StringIO()):
            rc = D.main(args)
        self.assertEqual(rc, 4)
        self.assertFalse(os.path.exists(out))
        self.assertEqual(self.state(D.AGENT_ID)["last_result"], "NOTHING TO PLAN")

    def test_golive_never_runs_the_writer_on_an_empty_brief(self):
        calls = []
        b = {"slug": "t", "posts": os.path.join(self.d, "posts", "posts.json"), "manifest": "m"}
        r = G.draft_next_week(self.d, b, self.put("e.json", {"schema": CC.BRIEF_SCHEMA, "slots": []}),
                              dt.date(2026, 12, 11), runner=lambda *a, **k: calls.append(a))
        self.assertEqual((r["ok"], r.get("skipped"), calls), (False, True, []))


class NightWording(unittest.TestCase):
    def test_unjudged_posts_never_wait_for_owner(self):
        released = [{"post_id": "a", "status": "unavailable", "why": "no AI verdict for this version yet", "goes_out": True}] * 29
        w = N.waiting_words(released)
        self.assertNotIn("your OK", w)
        self.assertIn("29 not judged yet", w)
        self.assertIn("go out on the code checks after the veto window", w)
        held = N.waiting_words([{"post_id": "b", "status": "unavailable", "why": "", "goes_out": False}])
        self.assertIn("1 wait for the AI editor", held)
        self.assertNotIn("your OK", held)
        self.assertEqual(N.waiting_words([]), "")

    def test_coverage_marks_what_goes_out(self):
        now = dt.datetime(2026, 12, 8, 17, 0, tzinfo=dt.timezone.utc)
        recs = {"a": {"post_id": "a", "date": "2026-12-08", "ai": {"status": "unavailable"}, "ai_required": False,
                      "released_without_ai": "x"},
                "b": {"post_id": "b", "date": "2026-12-08", "ai": {"status": "unavailable"}, "ai_required": True}}
        w = {x["post_id"]: x["goes_out"] for x in N.coverage(recs, now)["waiting"]}
        self.assertEqual(w, {"a": True, "b": False})


if __name__ == "__main__":
    unittest.main()
