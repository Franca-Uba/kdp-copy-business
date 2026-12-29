"""AK-60: the AI Content Writer and its redraft loop with the independent AI reviewer, against broken
input. The claude CLI is always a fake here (no usage): it answers as the writer or as the reviewer
depending on which role brief it was given."""
import copy
import json
import os

import g6_fixtures as F  # noqa: F401  (sets sys.path)
import ai_runtime as AI
import g6_content_reviewer as R
import g6_content_writer as CW
import g6_content_writer_ai as W
import g6_golive as G
from test_ai_runtime import GOOD_AI, NOW, Reviewer, envelope

PID = "b:pinterest:2026-11-20:00"
V1 = {"what_i_see": "A china hutch full of teacups, an open door and a cat.", "hook": "A hutch of teacups and a curious cat",
      "title": "Cozy Cottage Coloring Page: Teacup Hutch and a Curious Cat",
      "text": "A hutch of teacups, an open door and a curious cat to color. Bold, easy lines.\n\n#coloringbook #cottagecore",
      "hashtags": ["coloringbook", "cottagecore"], "alt_text": "Line art of a teacup hutch, an open door and a cat.",
      "on_screen_text": None, "changes": ["Matched the words to the hutch and the cat."]}
REVISE = GOOD_AI | {"verdict": "revise", "scores": {**GOOD_AI["scores"], "hook": 2}, "fixes": ["Name the season in the hook."]}


class Router:
    """One fake CLI for both roles: writer answers come from `writer`, reviewer answers from `reviewer`."""

    def __init__(self, writer=(), reviewer=()):
        self.w, self.r = list(writer), list(reviewer)
        self.calls = []

    def __call__(self, cmd, stdin, cwd, env, timeout_s):
        brief = cmd[cmd.index("--system-prompt") + 1]
        role = "writer" if "social copywriter" in brief else "reviewer"
        self.calls.append({"role": role, "stdin": stdin, "files": sorted(os.listdir(cwd))})
        q = self.w if role == "writer" else self.r
        o = q.pop(0)
        return o if isinstance(o, dict) else {"rc": 0, "stdout": o, "stderr": "", "timed_out": False, "missing": False}

    def n(self, role):
        return sum(1 for c in self.calls if c["role"] == role)


class Loop(Reviewer):
    def setUp(self):
        super().setUp()
        self.revs = os.path.join(self.base, "posts", "revisions.json")
        os.makedirs(os.path.dirname(self.revs))
        self.rows = []

    def books(self, posts):
        ps = copy.deepcopy(posts)
        G.apply_revisions(ps, W._read(self.revs, {}) or {})
        return [{"slug": "b", "title": "B", "tagline": "Cozy pages", "posts": ps, "base": self.base,
                 "revisions": self.revs}]

    def day(self, posts, router):
        """One 07:30 run: the writer first, then the reviewer on the new words."""
        w = W.run(self.root, self.books(posts), self.rows, NOW, runner=router)
        bs = self.books(posts)
        scores = {"posts": [{"post_id": p["post_id"], "score": 80, "verdict": "strong",
                             "components": {"hook": 0.8, "legibility": 0.8}} for p in bs[0]["posts"]]}
        bs[0]["scores"] = scores
        rv = R.review(self.root, bs, self.rows, NOW, write=True, ai_runner=router)
        return w, rv

    def rd(self):
        return json.load(open(W.redrafts_path(self.root), encoding="utf-8"))

    def test_past_the_deadline_no_ai_job_starts_and_nothing_is_approved_blind(self):
        # AK-78: on 12 Nov the AI stage outlasted the task's time limit and the run sent nothing
        import time
        r = Router([envelope(V1)], [envelope(GOOD_AI)])
        gone = time.monotonic() - 1
        w = W.run(self.root, self.books([self.post()]), self.rows, NOW, runner=r, deadline=gone)
        bs = self.books([self.post()])
        bs[0]["scores"] = {"posts": [{"post_id": PID, "score": 80, "verdict": "strong",
                                      "components": {"hook": 0.8, "legibility": 0.8}}]}
        rv = R.review(self.root, bs, self.rows, NOW, write=True, ai_runner=r, ai_deadline=gone)
        self.assertEqual(r.calls, [])                                   # neither the writer nor the reviewer ran
        self.assertEqual(w["stats"]["written"], 0)
        rec = rv["records"][PID]
        self.assertFalse(rec["release"]["ok"])                          # no AI verdict: it waits, it is not waved through

    def test_with_time_left_the_ai_runs_as_before(self):
        import time
        r = Router([envelope(V1)], [envelope(GOOD_AI)])
        later = time.monotonic() + 600
        w = W.run(self.root, self.books([self.post()]), self.rows, NOW, runner=r, deadline=later)
        self.assertEqual((r.n("writer"), w["stats"]["written"]), (1, 1))
        bs = self.books([self.post()])
        bs[0]["scores"] = {"posts": [{"post_id": PID, "score": 80, "verdict": "strong",
                                      "components": {"hook": 0.8, "legibility": 0.8}}]}
        R.review(self.root, bs, self.rows, NOW, write=True, ai_runner=r, ai_deadline=later)
        self.assertEqual(r.n("reviewer"), 1)

    def test_page_aware_first_draft_then_approved_stays_in_veto_window(self):
        r = Router([envelope(V1)], [envelope(GOOD_AI)])
        w, rv = self.day([self.post()], r)
        self.assertEqual(w["stats"]["written"], 1)
        self.assertEqual(r.calls[0]["role"], "writer")
        self.assertEqual(r.calls[0]["files"], ["visual_1.jpg"])            # it looked at the pin
        rec = rv["records"][PID]
        self.assertEqual(rec["sha"], self.rd()[PID]["versions"][0]["sha"])   # the reviewer judged v1's words
        self.assertEqual((rec["verdict"], rec["escalate"]), ("approve", []))
        self.assertIn("veto window", rec["release"]["why"])
        self.assertNotIn("social copywriter", r.calls[1]["stdin"])           # separate context, separate brief
        st = json.load(open(os.path.join(self.root, "data", "state", "g6_content_writer.json")))
        self.assertIs(st["uses_ai"], True)
        # next run: approved words are left alone
        r2 = Router()
        self.day([self.post()], r2)
        self.assertEqual(r2.calls, [])
        self.assertEqual(self.rd()[PID]["status"], "approved")

    def test_two_rounds_then_escalate_with_both_versions(self):
        v2 = V1 | {"hook": "November teacups and a curious cat", "text": V1["text"].replace("A hutch", "November: a hutch")}
        r = Router([envelope(V1), envelope(v2)], [envelope(REVISE), envelope(REVISE)])
        self.day([self.post()], r)
        self.day([self.post()], r)
        self.assertIn("Name the season in the hook.", self.rd()[PID]["versions"][1]["notes"])
        r3 = Router([], [envelope(GOOD_AI)])                                 # round 3: no third AI version
        w, _ = self.day([self.post()], r3)
        self.assertEqual(r3.n("writer"), 0)
        # AK-138: never escalated to the owner and never left held: the template writer drafts fresh words
        # (this fixture has no manifest or concept: a broken book, so the post is kept and that is said)
        self.assertNotEqual(self.rd()[PID]["status"], "escalated")
        self.assertEqual(w["results"][0]["status"], "kept")
        self.assertIn("cannot draft", w["results"][0]["why"])
        needs = W._read(os.path.join(self.root, "data", "needs", "g6_content_writer.json"), []) or []
        self.assertEqual([n for n in needs if n.get("id") == W.esc_need_id(PID)], [])

    def test_owner_change_gets_a_new_version_even_after_the_cap(self):
        r = Router([envelope(V1), envelope(V1 | {"hook": "x" * 3 + " teacups"})], [envelope(REVISE), envelope(REVISE)])
        self.day([self.post()], r)
        self.day([self.post()], r)
        self.day([self.post()], Router())
        self.rows = [{"need_id": R.WEEK_NEED, "at": "2026-11-10T18:00:00Z", "done": False,
                      "text": f"[{PID}] Change: say it's for a rainy afternoon"}]
        v3 = V1 | {"hook": "A rainy afternoon, a teacup hutch, a cat"}
        r4 = Router([envelope(v3)], [envelope(GOOD_AI)])
        self.day([self.post()], r4)
        self.assertEqual(r4.n("writer"), 1)
        self.assertIn("the owner asked: say it's for a rainy afternoon", r4.calls[0]["stdin"])

    def test_cli_down_keeps_the_old_words(self):
        miss = {"rc": None, "stdout": "", "stderr": "no exe", "timed_out": False, "missing": True}
        r = Router([miss, dict(miss)], [envelope(GOOD_AI)])     # AK-185: both installed copies fail (one retry)
        from unittest import mock
        import ai_runtime as AIRT
        with mock.patch.object(AIRT, "claude_candidates", return_value=["C:/a/claude.exe", "C:/b/claude.exe"]):
            w, rv = self.day([self.post()], r)
        self.assertEqual(w["stats"]["unavailable"], 1)
        self.assertFalse(os.path.exists(self.revs) and W._read(self.revs, {}))
        self.assertEqual(rv["records"][PID]["sha"], R.post_sha(self.post()))  # the template words were reviewed

    def test_cap_reached_writes_nothing(self):
        self.cfg({"enabled": True, "daily_cap_runs": 0})
        r = Router()
        w, _ = W.run(self.root, self.books([self.post()]), [], NOW, runner=r), None
        self.assertEqual((w["stats"]["capped"], r.calls), (1, []))

    def test_health_claim_in_a_redraft_is_never_stored(self):
        bad = V1 | {"text": "Coloring that reduces anxiety.\n\n#coloringbook #cottagecore"}
        r = Router([envelope(bad), envelope(bad)])
        w = W.run(self.root, self.books([self.post()]), [], NOW, runner=r)
        self.assertEqual((w["stats"]["written"], r.n("writer")), (0, 2))       # retried once with the problem
        self.assertIn("health", r.calls[1]["stdin"])
        self.assertFalse(W._read(self.revs, {}))

    def test_tiktok_amazon_and_hashtag_mismatch_are_refused(self):
        p = self.post(post_id="b:tiktok:2026-11-20:00", platform="tiktok", asset_path="video/v1.mp4",
                      asset_variant_id="b:video_timelapse:t0", title=None)
        bad1 = V1 | {"title": None, "text": "Get it on Amazon!\n\n#coloringbook #cottagecore"}
        r = Router([envelope(bad1), envelope(bad1)])
        w = W.run(self.root, self.books([p]), [], NOW, runner=r)
        self.assertEqual(w["stats"]["written"], 0)          # a rule code can't fix: refused
        self.assertEqual(r.calls[0]["files"], ["visual_1.jpg", "visual_2.jpg", "visual_3.jpg"])

    def test_hashtag_list_mismatch_is_fixed_in_code_not_retried(self):
        """AK-196: the list disagreeing with the text's #tags is mechanical: code fixes it, one model call."""
        p = self.post(post_id="b:tiktok:2026-11-20:00", platform="tiktok", asset_path="video/v1.mp4",
                      asset_variant_id="b:video_timelapse:t0", title=None)
        bad2 = V1 | {"title": None, "hashtags": ["coloringbook"]}
        r = Router([envelope(bad2)])
        w = W.run(self.root, self.books([p]), [], NOW, runner=r)
        self.assertEqual(w["stats"]["written"], 1)
        self.assertEqual(len(r.calls), 1)

    def test_missing_frame_never_calls(self):
        r = Router()
        w = W.run(self.root, self.books([self.post(asset_path="pins/gone.png")]), [], NOW, runner=r)
        self.assertEqual((w["stats"]["unavailable"], r.calls), (1, []))
        self.assertIn("missing", self.rd()[PID]["last_error"]["why"])

    def test_rules_reject_is_never_rewritten(self):
        r = Router([], [])
        p = self.post(text="Coloring is therapeutic.")
        R.review(self.root, [dict(self.books([p])[0], scores={})], [], NOW, write=True, ai_runner=r)
        w = W.run(self.root, self.books([p]), [], NOW, runner=r)
        self.assertEqual((r.calls, w["results"]), ([], []))

    def test_ai_off_writes_nothing(self):
        os.remove(os.path.join(self.root, "data", "ai_config.json"))
        r = Router()
        w = W.run(self.root, self.books([self.post()]), [], NOW, runner=r)
        self.assertEqual((w["stats"]["off"], r.calls), (1, []))

    def test_apply_revisions_carries_hook_alt_and_on_screen_text(self):
        p = self.post(copy={"alt_text": "old", "on_screen_text": None})
        G.apply_revisions([p], {PID: {"text": "t", "hook": "New hook", "alt_text": "new alt", "on_screen_text": "Hi"}})
        self.assertEqual((p["hook"], p["copy"]["alt_text"], p["copy"]["on_screen_text"]), ("New hook", "new alt", "Hi"))

    def test_template_writer_keeps_the_ai_needs_and_fields(self):
        nd = os.path.join(self.root, "data", "needs")
        os.makedirs(nd, exist_ok=True)
        with open(os.path.join(nd, "g6_content_writer.json"), "w") as f:
            json.dump([{"id": W.ESC_NEED, "what": "x"}, {"id": "g6_content_writer-old", "what": "y"}], f)
        CW.write_needs_settled(self.root, nd, [{"id": "g6_content_writer-approve-week-1", "what": "z"}])
        ids = [i["id"] for i in json.load(open(os.path.join(nd, "g6_content_writer.json")))]
        self.assertEqual(ids, ["g6_content_writer-approve-week-1", W.ESC_NEED])


if __name__ == "__main__":
    import unittest
    unittest.main()
