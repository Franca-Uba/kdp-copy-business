"""AK-196: a planned post never expires unsent (the owner, 10 Dec: "a post failing never happens again").

Every test feeds deliberately broken input: a writer answer with too many hashtags, a capped AI, a post the
reviewer pulls back after it was planned, a missing media file, an expired day the fallback "fixed".
"""
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import g6_fixtures as F  # noqa: F401  (sets sys.path)

import ai_runtime as AI
import g0_self_repair as SR
import g0_supervisor_posts as SP
import g6_canary as CAN
import g6_content_reviewer as R
import g6_content_writer_ai as W
import g6_coordinator as C
import g6_loop_owner as LO
import g6_publishers as P

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 9, 11, 0, tzinfo=UTC)   # 06:00 Toronto, Monday


def envelope(answer):
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 2,
                       "total_cost_usd": 0.01, "usage": {"input_tokens": 10, "output_tokens": 30},
                       "result": json.dumps(answer), "structured_output": answer})


class Fake:
    def __init__(self, *outs):
        self.outs, self.calls = list(outs), 0

    def __call__(self, cmd, stdin, cwd, env, timeout_s):
        self.calls += 1
        return {"rc": 0, "stdout": self.outs.pop(0), "stderr": "", "timed_out": False, "missing": False}


class WriterFixesMechanicalSlipsInCode(unittest.TestCase):
    """Broken input: the AI writer gives 6 hashtags (2 too many), with '#' in the list, and an overlong title."""

    BAD = {"title": "A " + "very " * 30 + "long title", "hook": "", "alt_text": "", "on_screen_text": "",
           "text": "A cosy page to colour tonight. #coloring #cozy\n\n#cottagecore #relax #art #kitchen",
           "hashtags": ["#coloring", "cozy", "cottagecore", "relax", "art", "kitchen"]}

    def test_tidy_keeps_four_tags_text_and_list_agree_and_title_fits(self):
        a = W.tidy({"platform": "pinterest"}, self.BAD)
        self.assertEqual(a["hashtags"], ["coloring", "cozy", "cottagecore", "relax"])
        self.assertNotIn("#art", a["text"])
        self.assertNotIn("#kitchen", a["text"])
        self.assertLessEqual(len(a["title"]), C.RULES["pinterest"]["title_max"])
        self.assertFalse(a["title"].endswith(" "))
        self.assertEqual(W.problems({"platform": "pinterest", "post_id": "x", "angle": "a"}, a), [])

    def test_tidy_adds_listed_tags_missing_from_text(self):
        a = W.tidy({"platform": "instagram"}, {"text": "No tags in here", "hashtags": ["one", "two"]})
        self.assertEqual(sorted(a["hashtags"]), ["one", "two"])
        self.assertIn("#one #two", a["text"])

    def test_untouched_answer_is_unchanged(self):
        good = {"title": "", "text": "Hi there #a #b", "hashtags": ["a", "b"]}
        self.assertEqual(W.tidy({"platform": "instagram"}, good)["text"], good["text"])

    def test_run_job_uses_the_fix_so_one_model_call_is_enough(self):
        root = tempfile.mkdtemp(prefix="ak196-")
        try:
            os.makedirs(os.path.join(root, "data"))
            with open(os.path.join(root, "data", "ai_config.json"), "w") as f:
                json.dump({"enabled": True, "min_gap_s": 0, "min_free_mb": 0, "min_commit_mb": 0, "ram_wait_s": 0}, f)
            brief = os.path.join(root, "brief.md")
            with open(brief, "w") as f:
                f.write("test")
            post = {"platform": "pinterest", "post_id": "x", "angle": "a"}
            fake = Fake(envelope(self.BAD), envelope(self.BAD))
            res = AI.run_job(root, "t_agent", "j1", brief, "task", {"type": "object"}, now=NOW, runner=fake,
                             exe=sys.executable, check=lambda a: W.problems(post, a), fix=lambda a: W.tidy(post, a))
            self.assertEqual(res["status"], "ok", res["why"])
            self.assertEqual(fake.calls, 1)                       # no retry, no second model call
            self.assertEqual(len(res["answer"]["hashtags"]), 4)
            rows = AI.read_usage(root)[0]
            self.assertFalse([r for r in rows if r.get("status") == "invalid"])
            # without the fix the same answer is invalid twice: the AK-196 failure mode
            fake2 = Fake(envelope(self.BAD), envelope(self.BAD))
            res2 = AI.run_job(root, "t_agent", "j2", brief, "task", {"type": "object"}, now=NOW, runner=fake2,
                              exe=sys.executable, check=lambda a: W.problems(post, a))
            self.assertNotEqual(res2["status"], "ok")
            self.assertEqual(fake2.calls, 2)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_broken_fixer_never_loses_the_answer(self):
        root = tempfile.mkdtemp(prefix="ak196-")
        try:
            os.makedirs(os.path.join(root, "data"))
            with open(os.path.join(root, "data", "ai_config.json"), "w") as f:
                json.dump({"enabled": True, "min_gap_s": 0, "min_free_mb": 0, "min_commit_mb": 0, "ram_wait_s": 0}, f)
            brief = os.path.join(root, "brief.md")
            with open(brief, "w") as f:
                f.write("test")

            def boom(a):
                raise KeyError("x")
            res = AI.run_job(root, "t_agent", "j1", brief, "task", {"type": "object"}, now=NOW,
                             runner=Fake(envelope({"v": 1})), exe=sys.executable, fix=boom)
            self.assertEqual(res["status"], "ok")
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_missing_media_file_costs_no_ai_call(self):
        """Broken input: the post's picture is missing. The writer says so; the model is never called."""
        tmp = tempfile.mkdtemp(prefix="ak196-")
        try:
            job = {"post": {"post_id": "b:pinterest:2026-11-10:01", "platform": "pinterest",
                            "asset_path": "pins/gone.jpg", "date": "2026-11-10"},
                   "book": {"base": tmp, "slug": "b"}, "round": 1, "notes": [], "why": "reviewer_revise"}
            calls = []
            r = W.write_one(tmp, job, NOW, runner=lambda *a, **k: calls.append(1))
            self.assertEqual(r["status"], "unavailable")
            self.assertFalse(calls)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class PostingFirst(unittest.TestCase):
    def test_reviewer_priority_by_due_date(self):
        self.assertEqual(R.review_priority({"date": "2026-11-09"}, NOW), 1)
        self.assertEqual(R.review_priority({"date": "2026-11-11"}, NOW), 1)
        self.assertEqual(R.review_priority({"date": "2026-11-16"}, NOW), 2)
        self.assertEqual(R.review_priority({"date": "someday"}, NOW), 2)

    def test_writer_jobs_soonest_first(self):
        tmp = Path(tempfile.mkdtemp(prefix="ak196-"))
        try:
            posts = [{"post_id": f"bk:pinterest:{d}:01", "platform": "pinterest", "date": d, "text": "t"}
                     for d in ("2026-11-20", "2026-11-10", "2026-11-14")]
            books = [{"slug": "bk", "posts": posts, "base": str(tmp), "revisions": str(tmp / "rev.json")}]
            jobs = W.plan(str(tmp), books, [], {}, NOW)
            self.assertEqual([j["post"]["date"] for j in jobs], ["2026-11-10", "2026-11-14", "2026-11-20"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_capped_ai_still_releases_on_code_checks_after_the_veto_deadline(self):
        """Broken input: the AI editor is capped. With the owner-OK gate off and no breaker, the post goes out on
        the code checks once its veto window has passed (row 66 / AK-107), never held for the AI."""
        rules = {"verdict": "approve", "reasons": [], "escalate": [], "_esc_all": []}
        j = R.combine(rules, {"status": "capped", "why": "daily AI cap reached"})
        self.assertTrue(j.get("ai_pending"))
        j = R.no_owner_gate(j, breaker=False)
        self.assertFalse(j["ai_required"])
        cfg = dict(R.DEFAULTS, owner_ok_gate=False)
        dl = NOW - dt.timedelta(hours=1)
        rec = dict(j, deadline=dl.isoformat(), queued_at=(dl - dt.timedelta(days=1)).isoformat())
        self.assertEqual(R.release(rec, cfg, NOW, paused=False), {"ok": True, "why": ""})


class SlotIsGivenBackAndRefilled(unittest.TestCase):
    """Broken input: a post is planned, then the reviewer sends it back. Before AK-196 it sat in its slot until
    it expired; now it gives the slot back and an approved post takes that very slot."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.manifest = F.make_book(self.root)
        self.copy = self.manifest.parent / "post_copy.json"
        self.copy.write_text(json.dumps(F.copy_doc(self.manifest)), encoding="utf-8")
        self.ledger = self.root / "data" / "g6" / "post_ledger.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def run_(self, gate, now=NOW):
        return C.run(str(self.root), [str(self.manifest)], [str(self.copy)], now,
                     P.Publishers({}, mock=True, channels=F.CHANNELS), gate=gate)

    def pins(self):
        return sorted(i["post_id"] for i in C.items_from_copy(json.loads(self.copy.read_text(encoding="utf-8")),
                                                               C.load_manifest(str(self.manifest))[0])[0]
                      if i["platform"] == "pinterest")

    def test_held_after_planning_gives_slot_to_an_approved_post(self):
        pins = self.pins()
        first, spare = pins[0], pins[-1]
        pause = self.root / "data" / "g6" / "PAUSE"
        pause.parent.mkdir(parents=True, exist_ok=True)
        pause.write_text("x")                     # plan only, so the posts stay "planned"
        rep = self.run_(lambda i: "waiting" if i["post_id"] == spare else None)
        due = {p["post_id"]: p["due_at"] for p in rep["planned"]}
        self.assertIn(first, due)
        self.assertNotIn(spare, due)
        pause.unlink()
        # the reviewer now sends `first` back; `spare` is approved
        rep2 = self.run_(lambda i: "reviewer said revise: AI editor: rewrite" if i["post_id"] == first else None)
        freed = [u for u in rep2.get("unplanned", []) if u["post_id"] == first]
        self.assertEqual(len(freed), 1)
        self.assertIn("reviewer said revise", freed[0]["why"])
        new = {p["post_id"]: p["due_at"] for p in rep2["planned"]}
        self.assertEqual(new.get(spare), due[first])           # the very same slot, refilled
        led, _ = C.read_ledger(str(self.ledger))
        self.assertEqual(led[first]["status"], "unplanned")
        self.assertFalse([e for e in self.ledger.read_text(encoding="utf-8").splitlines() if '"expired"' in e])
        # once its gate opens again it is planned at a new slot
        rep3 = self.run_(lambda i: None)
        self.assertIn(first, {p["post_id"] for p in rep3["planned"]})


class CoverageSeesShortDays(unittest.TestCase):
    def test_day_that_lost_slots_is_short(self):
        tmp = Path(tempfile.mkdtemp(prefix="ak196-"))
        try:
            g6 = tmp / "data" / "g6"
            g6.mkdir(parents=True)
            due = "2026-11-10T15:00:00Z"
            ev = [{"schema": C.LEDGER_SCHEMA, "post_id": f"bk:pinterest:2026-11-10:0{i}", "event": "planned",
                   "at": "2026-11-09T10:00:00Z", "due_at": due, "platform": "pinterest"} for i in range(3)]
            ev += [{"schema": C.LEDGER_SCHEMA, "post_id": f"bk:pinterest:2026-11-10:0{i}", "event": "unplanned",
                    "at": "2026-11-09T11:00:00Z"} for i in range(2)]
            (g6 / "post_ledger.jsonl").write_text("\n".join(json.dumps(e) for e in ev) + "\n", encoding="utf-8")
            posts = tmp / "posts.json"
            posts.write_text(json.dumps({"posts": []}), encoding="utf-8")
            cov = LO.coverage(str(tmp), NOW, days=3, books=[{"slug": "bk", "posts": str(posts)}])
            day = [r for r in cov if r["date"] == "2026-11-10"][0]
            self.assertEqual((day["slots"], day["planned"], day["short"]), (3, 1, 2))
            self.assertTrue(day["empty"])          # the old check saw 1 planned and called the day covered
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class ExpiryIsAFailureEverywhere(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ak196-"))
        g6 = self.root / "data" / "g6"
        g6.mkdir(parents=True)
        due = "2026-11-08T15:00:00Z"                 # yesterday (Toronto) for NOW
        ev = []
        for i, last in enumerate(("scheduled", "expired")):
            pid = f"bk:pinterest:2026-11-08:0{i}"
            ev.append({"schema": C.LEDGER_SCHEMA, "post_id": pid, "event": "planned", "at": "2026-11-07T10:00:00Z",
                       "due_at": due, "platform": "pinterest"})
            ev.append({"schema": C.LEDGER_SCHEMA, "post_id": pid, "event": last, "at": "2026-11-08T22:00:00Z"})
        (g6 / "post_ledger.jsonl").write_text("\n".join(json.dumps(e) for e in ev) + "\n", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_canary_fails_and_escalates_even_when_the_fallback_worked(self):
        asked = []
        rec = CAN.run(str(self.root), NOW, jira=lambda t, x: asked.append(t) or ("AK-999", None),
                      publishers=object(), media_fn=lambda *a, **k: {"ok": True, "missing": []},
                      owner_fill=lambda *a, **k: {"ok": True, "filled": [], "unfilled": []})
        self.assertEqual(rec["expired"], 1)
        self.assertTrue(rec["fallback"]["ok"])
        self.assertEqual(rec["verdict"], "fail")           # was "fixed" before AK-196
        self.assertEqual(len(asked), 1)
        self.assertIn("expired", asked[0])
        needs = json.loads((self.root / "data" / "needs" / "g6_canary.json").read_text(encoding="utf-8"))
        items = needs if isinstance(needs, list) else needs.get("items", needs)
        self.assertTrue(any("expired" in str(n.get("what")) for n in items))
        st = json.loads((self.root / "data" / "state" / "g6_canary.json").read_text(encoding="utf-8"))
        self.assertEqual(st["last_result"], "FAILED")

    def test_supervisor_finds_it_and_self_repair_has_a_playbook(self):
        now = dt.datetime(2026, 11, 9, 3, 0, tzinfo=UTC)       # 5 h after the expiry
        f = SP.check_expired(self.root, now)
        self.assertEqual(f[0]["status"], "fail")
        self.assertEqual(f[0]["check"], "posts-expired")
        self.assertIn("1 post(s) expired", f[0]["what"])
        entry = SR.playbook_for(f[0])
        self.assertIsNotNone(entry)
        self.assertEqual(entry["id"], "posts-expired")
        ok, why = entry["fix"](self.root, f[0], live=False)       # never runs live tasks from a work folder
        self.assertFalse(ok)
        later = dt.datetime(2026, 11, 11, 3, 0, tzinfo=UTC)
        self.assertEqual(SP.check_expired(self.root, later)[0]["status"], "pass")


if __name__ == "__main__":
    unittest.main()
