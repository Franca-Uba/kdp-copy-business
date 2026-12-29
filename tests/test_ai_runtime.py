"""AK-59: the headless AI runtime and the AI Content Reviewer, against broken input.
The claude CLI is always a fake runner here (except one real-subprocess timeout test that runs
python, not claude), so these tests use no Claude usage."""
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import unittest

import g6_fixtures as F  # noqa: F401  (sets sys.path)
import ai_runtime as AI
import g6_content_reviewer as R

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 10, 17, 0, tzinfo=UTC)     # 12:00 Toronto
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["v"],
          "properties": {"v": {"type": "string", "enum": ["a", "b"]}}}
GOOD_AI = {"what_i_saw": "A bold line-art kitchen page with a teapot and jam jars.",
           "scores": {k: 4 for k in R.RUBRIC} | {"honesty": 5, "no_medical": 5},
           "verdict": "approve", "reasons": ["Clear, cozy, on-brand."], "fixes": [], "escalate_why": ""}


def envelope(answer=None, result=None, cost=0.01, **kw):
    e = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 2, "total_cost_usd": cost,
         "usage": {"input_tokens": 10, "cache_creation_input_tokens": 3000, "cache_read_input_tokens": 2000,
                   "output_tokens": 300},
         "result": result if result is not None else json.dumps(answer)}
    if answer is not None:
        e["structured_output"] = answer
    e.update(kw)
    return json.dumps(e)


class Fake:
    """A stand-in for the claude CLI: returns the queued outputs in order and records each call."""

    def __init__(self, *outs):
        self.outs, self.calls = list(outs), []

    def __call__(self, cmd, stdin, cwd, env, timeout_s):
        self.calls.append({"cmd": cmd, "stdin": stdin, "files": sorted(os.listdir(cwd)), "env": env})
        o = self.outs.pop(0)
        return o if isinstance(o, dict) else {"rc": 0, "stdout": o, "stderr": "", "timed_out": False,
                                              "missing": False}


class Root(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ai-rt-")
        os.makedirs(os.path.join(self.root, "data"))
        self.cfg({"enabled": True})
        self.brief = os.path.join(self.root, "brief.md")
        with open(self.brief, "w") as f:
            f.write("You are a test.")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def cfg(self, d):
        with open(os.path.join(self.root, "data", "ai_config.json"), "w") as f:
            json.dump({"min_gap_s": 0, "min_free_mb": 0, "min_commit_mb": 0, "ram_wait_s": 0} | d, f)

    def usage(self):
        return AI.read_usage(self.root)[0]

    def job(self, runner, **kw):
        return AI.run_job(self.root, "t_agent", "job1", self.brief, "task", SCHEMA, now=NOW, runner=runner,
                          exe=kw.pop("exe", sys.executable), **kw)


class Runtime(Root):
    def test_events_after_the_result_line_broken_stream(self):
        """AK-99: newer CLIs print a system/task_summary line after the result envelope (15 Nov 2026)."""
        stream = "\n".join([json.dumps({"type": "system", "subtype": "init"}), "plain noise",
                            envelope({"v": "a"}), json.dumps({"type": "system", "subtype": "task_summary"})])
        r = self.job(Fake(stream))
        self.assertEqual((r["status"], r["answer"]), ("ok", {"v": "a"}))
        junk = "\n".join([json.dumps({"type": "system"}), json.dumps({"type": "assistant"})])
        r = self.job(Fake(junk, junk))
        self.assertEqual(r["status"], "unavailable")              # no result line at all: still refused

    def test_valid_answer_is_ok_and_usage_logged(self):
        r = self.job(Fake(envelope({"v": "a"}, cost=0.02)))
        self.assertEqual((r["status"], r["answer"]), ("ok", {"v": "a"}))
        u = self.usage()
        self.assertEqual(len(u), 1)
        self.assertEqual((u[0]["status"], u[0]["cost_usd"], u[0]["input_tokens"]), ("ok", 0.02, 5010))

    def test_off_by_default_never_calls(self):
        os.remove(os.path.join(self.root, "data", "ai_config.json"))
        f = Fake()
        self.assertEqual(self.job(f)["status"], "off")
        self.assertEqual(f.calls, [])

    def test_cli_missing(self):
        r = AI.run_job(self.root, "t", "j", self.brief, "task", SCHEMA, now=NOW,
                       exe=os.path.join(self.root, "no-such-claude.exe"))
        self.assertEqual(r["status"], "unavailable")
        self.assertIsNone(r["answer"])
        self.assertIn("failed to start", r["why"])

    def test_cli_not_found_anywhere(self):
        old = os.environ.get("AI_CLAUDE_BIN")
        os.environ["AI_CLAUDE_BIN"] = os.path.join(self.root, "nope.exe")
        try:
            self.assertIsNone(AI.find_claude())
            r = AI.run_job(self.root, "t", "j", self.brief, "task", SCHEMA, now=NOW)
            self.assertEqual(r["status"], "unavailable")
            self.assertIn("not found", r["why"])
        finally:
            os.environ.pop("AI_CLAUDE_BIN") if old is None else os.environ.__setitem__("AI_CLAUDE_BIN", old)

    def test_non_json_twice_is_unavailable_not_a_fake_answer(self):
        f = Fake("I think it's fine!", "<html>oops</html>")
        r = self.job(f)
        self.assertEqual((r["status"], r["answer"], r["attempts"]), ("unavailable", None, 2))
        self.assertEqual([u["status"] for u in self.usage()], ["invalid", "invalid"])
        self.assertIn("rejected", f.calls[1]["stdin"])          # the retry says why

    def test_bad_then_good_is_retried_once(self):
        r = self.job(Fake(envelope(result='{"v": "zzz"}'), envelope({"v": "b"})))
        self.assertEqual((r["status"], r["answer"], r["attempts"]), ("ok", {"v": "b"}, 2))

    def test_schema_violation_and_extra_keys(self):
        f = Fake(envelope(result='{"v": "a", "x": 1}'), envelope(result='{"w": 1}'))
        self.assertEqual(self.job(f)["status"], "unavailable")

    def test_cli_error_envelope(self):
        f = Fake(envelope(result="tool execution failed", is_error=True, subtype="error_during_execution"),
                 {"rc": 1, "stdout": "", "stderr": "boom", "timed_out": False, "missing": False})
        r = self.job(f)
        self.assertEqual(r["status"], "unavailable")

    def test_timeout_is_not_retried(self):
        f = Fake({"rc": None, "stdout": "", "stderr": "", "timed_out": True, "missing": False})
        r = self.job(f)
        self.assertEqual((r["status"], r["attempts"]), ("unavailable", 1))
        self.assertIn("timed out", r["why"])
        self.assertEqual(self.usage()[0]["status"], "timeout")

    def test_low_memory_preflight_never_starts(self):
        self.cfg({"enabled": True, "min_free_mb": 4000})
        f = Fake()
        r = self.job(f, mem=lambda: 900)
        self.assertEqual(r["status"], "unavailable")
        self.assertIn("low memory", r["why"])
        self.assertEqual((f.calls, self.usage()[0]["status"]), ([], "low_memory"))

    def test_waits_for_ram_then_runs(self):
        self.cfg({"enabled": True, "min_free_mb": 1000, "ram_wait_s": 30})
        seq = iter([500, 2000, 2000, 2000])
        slept = []
        orig = AI.time.sleep
        AI.time.sleep = lambda s: slept.append(s)
        try:
            r = self.job(Fake(envelope({"v": "a"})), mem=lambda: next(seq))
        finally:
            AI.time.sleep = orig
        self.assertEqual((r["status"], slept[:1]), ("ok", [15]))

    def test_low_memory_mid_run_is_not_retried(self):
        f = Fake({"rc": None, "stdout": "", "stderr": "", "timed_out": False, "missing": False,
                  "low_memory": True, "peak_mb": 400, "free_mb_min": 300})
        r = self.job(f)
        self.assertEqual((r["status"], r["attempts"]), ("unavailable", 1))
        self.assertEqual(self.usage()[0]["peak_mb"], 400)

    def test_real_subprocess_measures_memory_and_cleans_up_children(self):
        code = ("import subprocess,sys,time; subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']);"
                "x=bytearray(80*2**20); x[::4096]=b'1'*len(x[::4096]); time.sleep(2); print('done')")
        r = AI.subprocess_runner([sys.executable, "-c", code], "", self.root, dict(os.environ), 30)
        self.assertEqual(r["stdout"].strip(), "done")
        if os.name == "nt":
            self.assertGreater(r["peak_mb"], 60)               # the 80 MB buffer was seen
            self.assertGreaterEqual(r["leftovers_killed"], 1)   # the orphaned sleeper (and its launcher) were ours
            self.assertIsNotNone(r["free_mb_min"])

    def test_real_subprocess_timeout_kills_the_child(self):
        r = AI.subprocess_runner([sys.executable, "-c", "import time; time.sleep(30)"], "", self.root,
                                 dict(os.environ), 1)
        self.assertTrue(r["timed_out"])

    def test_daily_cap_runs(self):
        self.cfg({"enabled": True, "daily_cap_runs": 2})
        self.job(Fake(envelope({"v": "a"})))
        self.job(Fake(envelope({"v": "a"})))
        f = Fake()
        r = self.job(f)
        self.assertEqual(r["status"], "capped")
        self.assertEqual(f.calls, [])
        s = AI.summary(self.root, NOW)
        self.assertEqual((s["today"]["runs"], s["today"]["capped"], s["cap"]["reached"]), (2, 1, True))

    def test_daily_cap_usd_and_new_day_resets(self):
        self.cfg({"enabled": True, "daily_cap_usd": 0.05})
        self.job(Fake(envelope({"v": "a"}, cost=0.06)))
        self.assertEqual(self.job(Fake())["status"], "capped")
        tomorrow = NOW + dt.timedelta(days=1)
        r = AI.run_job(self.root, "t", "j", self.brief, "task", SCHEMA, now=tomorrow,
                       runner=Fake(envelope({"v": "a"})), exe=sys.executable)
        self.assertEqual(r["status"], "ok")

    def test_api_key_never_reaches_the_cli_and_tools_are_read_only(self):
        os.environ["ANTHROPIC_API_KEY"] = "sk-test-not-real"
        try:
            f = Fake(envelope({"v": "a"}))
            self.job(f, files={"pic.png": self.brief})
        finally:
            os.environ.pop("ANTHROPIC_API_KEY")
        c = f.calls[0]
        self.assertNotIn("ANTHROPIC_API_KEY", c["env"])
        cmd = c["cmd"]
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read")
        for flag in ("--restricted", "--strict-mcp-config", "--no-session-persistence", "--json-schema"):
            self.assertIn(flag, cmd)
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertEqual(c["files"], ["pic.png"])            # only the files it was given

    def test_missing_input_file_and_brief(self):
        f = Fake()
        r = self.job(f, files={"a.jpg": os.path.join(self.root, "gone.jpg")})
        self.assertEqual(r["status"], "unavailable")
        r = AI.run_job(self.root, "t", "j", os.path.join(self.root, "nobrief.md"), "x", SCHEMA, now=NOW,
                       runner=f, exe=sys.executable)
        self.assertEqual(r["status"], "unavailable")
        self.assertEqual(f.calls, [])

    def test_corrupt_usage_log_and_config(self):
        with open(AI.usage_path(self.root), "w") as f:
            f.write("not json\n[1,2]\n")
        with open(os.path.join(self.root, "data", "ai_config.json"), "w") as f:
            f.write("{broken")
        s = AI.summary(self.root, NOW)
        self.assertEqual(s["today"]["runs"], 0)
        self.assertTrue(s["errors"])
        self.assertFalse(s["cap"]["enabled"])                   # unreadable config = off, fails safe

    def test_stale_lock_is_broken(self):
        p = os.path.join(self.root, "data", "ai_runtime.lock")
        with open(p, "w") as f:
            f.write("999 0")
        os.utime(p, (0, 0))
        self.assertEqual(self.job(Fake(envelope({"v": "a"})))["status"], "ok")
        self.assertFalse(os.path.exists(p))

    def test_validator(self):
        self.assertEqual(AI.validate(GOOD_AI, R.AI_SCHEMA), [])
        self.assertTrue(AI.validate(GOOD_AI | {"verdict": "maybe"}, R.AI_SCHEMA))
        self.assertTrue(AI.validate(GOOD_AI | {"scores": {**GOOD_AI["scores"], "hook": 9}}, R.AI_SCHEMA))
        self.assertTrue(AI.validate(GOOD_AI | {"scores": {**GOOD_AI["scores"], "hook": True}}, R.AI_SCHEMA))

    def test_truth_labels(self):
        self.assertTrue(AI.truth("g6_content_reviewer")["ai"])
        self.assertFalse(AI.truth("g2_concept_writer")["ai"])
        self.assertFalse(AI.truth("unknown_agent")["ai"])


# ------------------------------------------------------------- reviewer ----
def png(path, size=(600, 900)):
    from PIL import Image, ImageDraw
    im = Image.new("RGB", size, "white")
    ImageDraw.Draw(im).ellipse((100, 100, 500, 500), outline="black", width=12)
    im.save(path)


def mp4(path):
    import cv2
    import numpy as np
    w = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), 10, (320, 568))
    for i in range(30):
        fr = np.full((568, 320, 3), 255, np.uint8)
        cv2.circle(fr, (160, 284), 20 + 3 * i, (0, 0, 0), 4)
        w.write(fr)
    w.release()


SEEN_POST = {"schema": R.C.LEDGER_SCHEMA, "event": "sent", "at": "2026-11-01T11:00:00Z",
             "post_id": "old:pinterest:2026-11-01:00", "platform": "pinterest", "angle": "slow_evening",
             "asset_variant_id": "old:pinterest_pin:x", "text": "An older pin.", "due_at": "2026-11-01T12:00:00Z"}


class Reviewer(Root):
    def setUp(self):
        super().setUp()
        self.base = os.path.join(self.root, "out", "b", "marketing")
        os.makedirs(os.path.join(self.base, "pins"))
        os.makedirs(os.path.join(self.base, "video"))
        png(os.path.join(self.base, "pins", "p1.png"))
        mp4(os.path.join(self.base, "video", "v1.mp4"))
        os.makedirs(os.path.join(self.root, "data", "g6"))
        with open(os.path.join(self.root, "data", "g6", "post_ledger.jsonl"), "w") as f:
            f.write(json.dumps(SEEN_POST) + "\n")
        with open(os.path.join(self.root, "data", "g6", "reviewer_config.json"), "w") as f:
            json.dump({"ai_live_days": 30}, f)     # AK-200: these posts are 10 days out; the live default is 3

    def post(self, **kw):
        p = {"post_id": "b:pinterest:2026-11-20:00", "platform": "pinterest", "date": "2026-11-20",
             "angle": "slow_evening", "asset_variant_id": "b:pinterest_pin:t0", "asset_path": "pins/p1.png",
             "title": "Cozy kitchen coloring page", "hook": "Put the kettle on",
             "text": "Put the kettle on and color a cozy kitchen page with bold, easy lines.",
             "hashtags": ["coloringbook"]}
        p.update(kw)
        return p

    def review(self, posts, runner, score=80, mode=None):
        scores = {"posts": [{"post_id": p["post_id"], "score": score, "verdict": "strong",
                             "components": {"hook": 0.8, "legibility": 0.8}} for p in posts]}
        books = [{"slug": "b", "title": "B", "posts": posts, "scores": scores, "base": self.base}]
        return R.review(self.root, books, [], NOW, write=True, ai_mode=mode, ai_runner=runner)

    def test_ai_approve_goes_into_veto_window_and_sees_the_image(self):
        f = Fake(envelope(GOOD_AI))
        out = self.review([self.post()], f)
        rec = out["records"]["b:pinterest:2026-11-20:00"]
        self.assertEqual((rec["verdict"], rec["escalate"], rec["ai"]["status"]), ("approve", [], "ok"))
        self.assertIn("veto window", rec["release"]["why"])
        self.assertEqual(f.calls[0]["files"], ["visual_1.jpg"])
        self.assertIn("visual_1.jpg", f.calls[0]["stdin"])
        st = json.load(open(os.path.join(self.root, "data", "state", "g6_content_reviewer.json")))
        self.assertTrue(st["ai"])
        self.assertIs(st["uses_ai"], True)
        self.assertEqual(st["kind"], "AI")
        self.assertEqual(st["ai_usage"]["today"]["runs"], 1)
        self.assertTrue(os.path.exists(os.path.join(self.root, "data", "ai_usage_summary.json")))

    def test_video_sends_three_frames(self):
        f = Fake(envelope(GOOD_AI))
        import g6_content_reviewer as RV
        from unittest import mock
        # the fixture's video is a stand-in file: AK-102's measured opening/ending check (its own tests
        # in test_ak102_video_quality) would rightly send it back before the AI editor is asked
        with mock.patch.object(RV, "video_shape", return_value=[]):
            self.review([self.post(asset_path="video/v1.mp4", asset_variant_id="b:video_timelapse:t0")], f)
        self.assertEqual(f.calls[0]["files"], ["visual_1.jpg", "visual_2.jpg", "visual_3.jpg"])

    def test_health_claim_guardrail_wins_and_ai_is_not_asked(self):
        f = Fake(envelope(GOOD_AI))                      # the AI would approve; it must never be asked
        out = self.review([self.post(text="Coloring reduces anxiety and is therapeutic.")], f)
        rec = out["records"]["b:pinterest:2026-11-20:00"]
        self.assertEqual(rec["verdict"], "reject")
        self.assertEqual(rec["ai"]["status"], "skipped")
        self.assertEqual(f.calls, [])

    def test_ai_reject_and_revise_reach_the_writer(self):
        rej = GOOD_AI | {"verdict": "reject", "scores": {**GOOD_AI["scores"], "visual": 1},
                         "reasons": ["The page is blank at feed size."]}
        rev = GOOD_AI | {"verdict": "revise", "scores": {**GOOD_AI["scores"], "hook": 2},
                         "fixes": ["Lead with the finished page."]}
        p2 = self.post(post_id="b:pinterest:2026-11-21:00", date="2026-11-21", asset_variant_id="b:pinterest_pin:t1",
                       text="A totally different caption about jam jars and lavender on the windowsill.")
        f = Fake(envelope({"reviews": [rej | {"post_id": "b:pinterest:2026-11-20:00"},
                                        rev | {"post_id": "b:pinterest:2026-11-21:00"}]}))
        out = self.review([self.post(), p2], f)
        self.assertEqual(len(f.calls), 1)               # AK-200: both posts in ONE call, one image each
        self.assertEqual(f.calls[0]["files"], ["post_1.jpg", "post_2.jpg"])
        self.assertIn("This job holds 2 separate posts", f.calls[0]["stdin"])
        a, b = out["records"]["b:pinterest:2026-11-20:00"], out["records"]["b:pinterest:2026-11-21:00"]
        self.assertEqual((a["verdict"], a["rules_verdict"]), ("reject", "approve"))
        self.assertEqual(b["verdict"], "revise")
        req = json.load(open(os.path.join(self.root, "data", "g6", "review_requests.json")))["requests"]
        self.assertIn("AI editor: Lead with the finished page.", [r for q in req for r in q["reasons"]])

    def test_ai_escalate_needs_owner(self):
        esc = GOOD_AI | {"verdict": "escalate", "escalate_why": "New pastel style; your call."}
        with open(os.path.join(self.root, "data", "g6", "reviewer_config.json"), "w") as f:
            json.dump({"owner_ok_gate": True, "ai_live_days": 30}, f)   # the old gate, still supported
        rec = self.review([self.post()], Fake(envelope(esc)))["records"]["b:pinterest:2026-11-20:00"]
        self.assertEqual(rec["verdict"], "approve")
        self.assertIn("AI editor asks you: New pastel style; your call.", rec["escalate"])
        self.assertFalse(rec["release"]["ok"])

    def test_ai_escalate_is_waived_into_the_veto_window_with_the_gate_off(self):
        esc = GOOD_AI | {"verdict": "escalate", "escalate_why": "New pastel style; your call."}
        rec = self.review([self.post()], Fake(envelope(esc)))["records"]["b:pinterest:2026-11-20:00"]
        self.assertEqual((rec["verdict"], rec["escalate"]), ("approve", []))
        self.assertIn("AI editor asks you: New pastel style; your call.", rec["waived"])
        self.assertTrue(rec["queued_at"])
        self.assertIn("veto window", rec["release"]["why"])

    def test_ai_failure_fails_closed(self):
        f = Fake("not json", "still not json")
        rec = self.review([self.post()], f)["records"]["b:pinterest:2026-11-20:00"]
        self.assertEqual(rec["verdict"], "approve")
        # AK-107: not judged yet = the AI editor's queue, held, never the owner's card
        self.assertEqual(rec["escalate"], [])
        self.assertIn("waiting for the AI editor", rec["ai_pending"])
        self.assertFalse(rec["release"]["ok"])

    def test_cli_missing_fails_closed(self):
        miss = {"rc": None, "stdout": "", "stderr": "no exe", "timed_out": False, "missing": True}
        f = Fake(miss, dict(miss))      # AK-185: both installed copies fail (the second is the one retry)
        from unittest import mock
        with mock.patch.object(AI, "claude_candidates", return_value=["C:/a/claude.exe", "C:/b/claude.exe"]):
            rec = self.review([self.post()], f)["records"]["b:pinterest:2026-11-20:00"]
        self.assertEqual(rec["escalate"], [])
        self.assertIn("waiting for the AI editor", rec["ai_pending"])
        self.assertFalse(rec["release"]["ok"])

    def test_image_missing_fails_closed_without_a_call(self):
        f = Fake()
        rec = self.review([self.post(asset_path="pins/gone.png")], f)["records"]["b:pinterest:2026-11-20:00"]
        self.assertIn("file is missing", rec["ai_pending"])
        self.assertFalse(rec["release"]["ok"])
        self.assertEqual(f.calls, [])

    def test_cap_reached_fails_closed(self):
        self.cfg({"enabled": True, "daily_cap_runs": 0})
        f = Fake()
        rec = self.review([self.post()], f)["records"]["b:pinterest:2026-11-20:00"]
        self.assertIn("daily AI cap reached", rec["ai_pending"])
        self.assertEqual(rec["escalate"], [])
        self.assertFalse(rec["release"]["ok"])
        self.assertEqual(f.calls, [])

    def test_self_contradicting_approve_is_retried(self):
        bad = GOOD_AI | {"scores": {**GOOD_AI["scores"], "no_medical": 2}}
        f = Fake(envelope(bad), envelope(GOOD_AI))
        rec = self.review([self.post()], f)["records"]["b:pinterest:2026-11-20:00"]
        self.assertEqual((rec["ai"]["status"], len(f.calls)), ("ok", 2))

    def test_cached_verdict_is_reused_and_a_text_change_asks_again(self):
        self.review([self.post()], Fake(envelope(GOOD_AI)))
        f = Fake()
        rec = self.review([self.post()], f)["records"]["b:pinterest:2026-11-20:00"]
        self.assertEqual((rec["ai"]["status"], f.calls), ("cached", []))
        f = Fake(envelope(GOOD_AI))
        self.review([self.post(text="Brand new words about a sleepy cat by the stove.")], f)
        self.assertEqual(len(f.calls), 1)

    def test_dry_run_never_calls(self):
        f = Fake()
        rec = self.review([self.post()], f, mode="cache")["records"]["b:pinterest:2026-11-20:00"]
        self.assertEqual(f.calls, [])
        self.assertFalse(rec["release"]["ok"])

    def test_ai_off_is_plain_ak57(self):
        os.remove(os.path.join(self.root, "data", "ai_config.json"))
        f = Fake()
        rec = self.review([self.post()], f)["records"]["b:pinterest:2026-11-20:00"]
        self.assertEqual((rec["verdict"], rec["escalate"], rec["ai"]["status"]), ("approve", [], "off"))
        st = json.load(open(os.path.join(self.root, "data", "state", "g6_content_reviewer.json")))
        self.assertFalse(st["ai"])
        self.assertIs(st["uses_ai"], False)

    def test_per_run_limit_defers_the_rest_fail_closed(self):
        self.cfg({"enabled": True, "max_jobs_per_run": 1})
        from unittest import mock
        patch = mock.patch.object(R, "BATCH_SIZE", 1)      # the per-run limit counts calls; one post per call here
        patch.start()
        self.addCleanup(patch.stop)
        p2 = self.post(post_id="b:pinterest:2026-11-21:00", date="2026-11-21", asset_variant_id="b:pinterest_pin:t1",
                       text="A totally different caption about jam jars and lavender on the windowsill.")
        f = Fake(envelope(GOOD_AI))
        out = self.review([self.post(), p2], f)
        self.assertEqual(len(f.calls), 1)
        b = out["records"]["b:pinterest:2026-11-21:00"]
        self.assertIn("next run", b["ai_pending"])
        self.assertFalse(b["release"]["ok"])
        self.assertEqual(out["ai_queue"]["count"], 1)
        f = Fake(envelope(GOOD_AI))                       # the next run judges the deferred post only
        self.review([self.post(), p2], f)
        self.assertEqual(len(f.calls), 1)

    def test_hashtag_cap_still_forces_a_rewrite_even_if_ai_approves(self):
        tags = [f"tag{i}" for i in range(40)]
        rec = self.review([self.post(hashtags=tags)], Fake(envelope(GOOD_AI)))["records"]["b:pinterest:2026-11-20:00"]
        if R.C.RULES["pinterest"].get("max_hashtags"):
            self.assertEqual(rec["verdict"], "revise")


if __name__ == "__main__":
    unittest.main()


class ModelCeiling(unittest.TestCase):
    """the owner, 14 Nov 2026: the highest model for any work is Opus 5.5; never Fable. A hard stop in the runtime."""

    def test_job_on_a_model_above_the_ceiling_never_starts(self):
        import tempfile, shutil, json as _j
        root = tempfile.mkdtemp(prefix="ceiling_")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        os.makedirs(os.path.join(root, "data"), exist_ok=True)
        brief = os.path.join(root, "brief.md")
        open(brief, "w").write("brief")
        started = []
        for model in ("claude-fable-5-2", "claude-mythos-5-2", "claude-opus-6", "opus", "gpt-5"):
            with open(os.path.join(root, "data", "ai_config.json"), "w") as f:
                _j.dump({"enabled": True, "model": "sonnet", "models": {"x": model}}, f)
            res = AI.run_job(root, "x", "j", brief, "t", {"type": "object"}, runner=lambda *a, **k: started.append(1) or {},
                             exe="claude", mem=lambda: {"avail_mb": 9999, "commit_mb": 9999})
            self.assertEqual((res["status"], res["ok"]), ("refused_model", False), model)
        self.assertEqual(started, [])
        rows = [_j.loads(l) for l in open(AI.usage_path(root), encoding="utf-8")]
        self.assertEqual({r["status"] for r in rows}, {"refused_model"})
        self.assertFalse(any(r.get("called") for r in rows))
