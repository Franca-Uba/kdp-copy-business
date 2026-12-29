"""AK-131 follow-up (lead, 23 Nov): posts expired instead of going out because rewrites never ran.

Causes covered here: the writer acted on yesterday's review log (a 16 Nov reject hid six posts the
reviewer had just sent back for a rewrite); a rules-only "revise" of an AI version waited for an AI
editor that never came; rounds happened once a day; and nothing re-planned a post whose video, not its
words, was the problem. Good input and broken input.

    python -m unittest tests/test_ak131_no_expiry.py -v
"""
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tools" / "agents"))
sys.path.insert(0, str(ROOT / "tools"))
import ai_night_window as N  # noqa: E402
import g6_content_reviewer as R  # noqa: E402
import g6_content_writer_ai as W  # noqa: E402
import g6_creative_director as D  # noqa: E402
import g6_golive as G  # noqa: E402
from test_ai_night_window import Clock, at, mem  # noqa: E402
from test_ak91_format_mix import Replan  # noqa: E402

NOW23 = dt.datetime(2026, 11, 23, 15, 0, tzinfo=dt.timezone.utc)   # the tests were written on 23 Nov
PID = "b:pinterest:2026-11-25:00"
POST = {"post_id": PID, "platform": "pinterest", "date": "2026-11-25", "angle": "cosy_season",
        "title": "Cozy coloring: a page", "text": "Words.", "hashtags": [], "asset_variant_id": "b:pin:x:1"}
VIDEO = ["V1: opens on a still or uncoloured frame; motion and colour must start in the first half second",
         "V5: no ending; the last 1.5 s must show the finished page, the real cover and the ask",
         "feels like AI or a template: a flat slide-style band sits across the top of the first frame"]
WORDS = ["5 hashtags; tiktok allows 4", "near-duplicate of b:pinterest:2026-11-20:00 (0.85 word overlap)",
         "feels like AI or a template: 5 hashtags; more than 4 reads as a bot"]


class WordsFixable(unittest.TestCase):
    def test_video_reasons_are_not_the_writers(self):
        self.assertEqual(W.words_fixable(VIDEO), [])
        self.assertEqual(W.words_fixable(WORDS), WORDS)
        self.assertEqual(W.words_fixable(VIDEO + WORDS[:1]), WORDS[:1])

    def test_broken_input(self):
        for bad in (None, [], [None, 3, ""], "not a list", {"V1": 1}):
            self.assertEqual(W.words_fixable(bad), [])


class PlanUsesTodaysVerdict(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ak131-plan-")
        os.makedirs(os.path.join(self.root, "data", "g6"))
        self.saved = W.latest_reviews
        self.sha = R.post_sha(POST)

    def tearDown(self):
        W.latest_reviews = self.saved
        shutil.rmtree(self.root, ignore_errors=True)

    def books(self):
        return [{"slug": "b", "title": "B", "posts": [dict(POST)], "base": self.root}]

    def log(self, rec):
        W.latest_reviews = lambda root: {(PID, self.sha): rec}

    def redrafts(self, n):
        with open(W.redrafts_path(self.root), "w", encoding="utf-8") as f:
            json.dump({PID: {"versions": [{"sha": self.sha}] * n, "status": "revise"}}, f)

    def test_yesterdays_reject_no_longer_hides_todays_revise(self):
        # AK-138: a reject on repeated WORDS is now rewritten, so the old verdict here is one the rules keep final
        self.log({"verdict": "reject", "reasons": ["health claim: 'reduces anxiety'"]})
        self.assertEqual(W.plan(self.root, self.books(), [], None, now=NOW23), [])                 # 23 Nov: nothing to do
        fresh = {PID: {"verdict": "revise", "sha": self.sha, "reasons": ["AI editor: Name the season."]}}
        jobs = W.plan(self.root, self.books(), [], fresh, now=NOW23)
        self.assertEqual([(j["why"], j["notes"]) for j in jobs], [("reviewer_revise", ["Name the season."])])

    def test_a_fresh_verdict_on_other_words_is_ignored(self):
        self.log({"verdict": "reject", "reasons": ["rules"]})
        fresh = {PID: {"verdict": "revise", "sha": "someoldsha", "reasons": ["AI editor: x"]}}
        self.assertEqual(W.plan(self.root, self.books(), [], fresh, now=NOW23), [])

    def test_rules_only_revise_of_an_ai_version_is_rewritten_when_words_can_fix_it(self):
        self.redrafts(1)
        self.log({"verdict": "revise", "reasons": WORDS[:1] + VIDEO[:1]})
        jobs = W.plan(self.root, self.books(), [], None, now=NOW23)
        self.assertEqual(jobs[0]["notes"], WORDS[:1])
        self.log({"verdict": "revise", "reasons": VIDEO})
        self.assertEqual(W.plan(self.root, self.books(), [], None, now=NOW23), [])                 # the clip is wrong: re-plan

    def test_damaged_fresh_records_change_nothing(self):
        self.log({"verdict": "reject", "reasons": ["rules"]})
        for fresh in ({PID: "x"}, {PID: {"sha": self.sha}}, {"other": {}}, {}):
            self.assertEqual(W.plan(self.root, self.books(), [], fresh, now=NOW23), [])


class OneWriterAtATime(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ak131-lock-")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_second_run_is_skipped_and_stale_lock_is_reclaimed(self):
        held = W._lock(self.root)
        self.assertTrue(held and os.path.exists(held))
        out = W.run(self.root, [], [], dt.datetime(2026, 11, 23, 13, tzinfo=dt.timezone.utc), fresh={})
        self.assertEqual(out["skipped"], "another writer run is in progress")
        old = time.time() - W.LOCK_STALE_S - 5
        os.utime(held, (old, old))
        again = W._lock(self.root)
        self.assertEqual(again, held)
        os.remove(again)

    def test_a_run_always_releases_its_lock(self):
        W.run(self.root, [], [], dt.datetime(2026, 11, 23, 13, tzinfo=dt.timezone.utc), fresh={})
        self.assertFalse(os.path.exists(os.path.join(self.root, "data", "g6", "ai_writer.lock")))


class HourlyRunRewrites(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ak131-night-")
        os.makedirs(os.path.join(self.root, "data"))
        with open(os.path.join(self.root, "data", "ai_config.json"), "w") as f:
            json.dump({"enabled": True, "min_free_mb": 750, "min_commit_mb": 1500}, f)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def go(self, rewrite, clock):
        order = []
        review = lambda root, now: (order.append("review") or {"due_48h": 0, "judged": 0, "waiting": []})  # noqa: E731
        st = N.run(self.root, now_fn=clock.now, sleep=clock.sleep, probe=mem(900), review_fn=review,
                   pilot_fn=lambda root, now: {"status": "ok", "detail": "", "changed": False},
                   rewrite_fn=lambda root, now: (order.append("rewrite") or rewrite(root, now)))
        return st, order

    def test_catchup_rewrites_first_then_reviews(self):
        st, order = self.go(lambda r, n: {"written": 3}, Clock(at(14, 10)))
        self.assertEqual(order, ["rewrite", "review"])
        self.assertEqual(st["rewrite"]["written"], 3)
        self.assertTrue(any("3 post(s) rewritten" in x for x in st["log"]))

    def test_a_crashing_writer_does_not_stop_the_reviewer(self):
        def boom(root, now):
            raise RuntimeError("writer broke")
        st, order = self.go(boom, Clock(at(14, 10)))
        self.assertEqual(order, ["rewrite", "review"])
        self.assertTrue(any("rewrite" in e for e in [st.get("reason", "")] + st["log"]))

    def test_garbage_from_the_writer_is_tolerated(self):
        st, order = self.go(lambda r, n: "nonsense", Clock(at(14, 10)))
        self.assertEqual(order, ["rewrite", "review"])
        self.assertIsNone(st["rewrite"]["written"])


class StuckWhy(unittest.TestCase):
    TODAY = dt.date(2026, 11, 23)

    def why(self, date="2026-11-24", verdict="revise", reasons=VIDEO, redraft=None):
        rv = {PID: {"verdict": verdict, "reasons": reasons}} if verdict else {}
        return G.stuck_why({"post_id": PID, "date": date}, rv, {PID: redraft} if redraft else {}, self.TODAY)

    def test_video_problem_due_soon_is_replanned(self):
        self.assertIn("video or picture", self.why())
        self.assertIn("video or picture", self.why(date="2026-11-23"))          # today's slot too

    def test_rewritable_or_far_away_or_fine_is_left(self):
        self.assertIsNone(self.why(reasons=WORDS))                               # the writer fixes words
        self.assertIsNone(self.why(reasons=VIDEO + ["AI editor: Recut it."]))    # the editor asked: writer's job
        self.assertIsNone(self.why(date="2026-11-27"))                           # time left to fix it
        self.assertIsNone(self.why(date="2026-11-22"))                           # gone already
        self.assertIsNone(self.why(verdict="approve"))
        self.assertIsNone(self.why(verdict=None))

    def test_rules_reject_and_spent_rounds_are_replanned(self):
        self.assertIn("rejected by the rules", self.why(verdict="reject", reasons=["trademark: 'Prismacolor'"]))
        self.assertIn("two rewrites", self.why(reasons=WORDS, redraft={"status": "escalated"}))

    def test_broken_input(self):
        for date in (None, "soon", 20261124, ""):
            self.assertIsNone(self.why(date=date))
        self.assertIsNone(G.stuck_why({"post_id": PID, "date": "2026-11-24"}, {PID: "x"}, {PID: "y"}, self.TODAY))
        self.assertIn("video", self.why(reasons=VIDEO + [None, 7]))


class StuckIsReplanned(Replan):
    """End to end on the AK-91 fixture: a post due tomorrow whose clip the reviewer sent back."""

    def setUp(self):
        super().setUp()
        posts = self.posts()
        self.vid = next(a["variant_id"] for a in self.m["assets"] if a["type"] == "video_bloom")
        posts.append(self.post("tiktok", "2026-11-16", self.vid, 97))
        doc = json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))
        doc["posts"] = posts
        (self.mdir / "posts" / "posts.json").write_text(json.dumps(doc), encoding="utf-8")
        with open(self.root / "data" / "g6" / "reviews.jsonl", "w", encoding="utf-8") as f:
            f.write(json.dumps({"post_id": "ck:tiktok:2026-11-16:97", "sha": "s1", "verdict": "revise",
                                "reasons": VIDEO, "at": "2026-11-15T11:00:00Z"}) + "\n")
            f.write("{broken line\n")

    def test_stuck_post_is_withdrawn_its_clip_is_never_reused(self):
        G.replan_formats(str(self.root), dt.datetime(2026, 11, 15, 12, tzinfo=dt.timezone.utc), runner=self.runner)
        p = next(x for x in self.posts() if x["post_id"] == "ck:tiktok:2026-11-16:97")
        self.assertEqual((p["status"], p["withdrawn_by"], p.get("withdrawn_asset_bad")), ("withdrawn", "AK-131", True))
        self.assertIn("video or picture", p["withdrawn_why"])
        self.assertIn(self.vid, D.posted_assets(str(self.root)).get("tiktok", set()))

    test_withdraws_ai_drafts_and_replans_the_week_within_the_rules = None
    test_nothing_is_withdrawn_while_bloom_videos_cannot_be_made = None
    test_renderer_timeout_is_a_wait_not_a_crash = None
    test_dry_run_changes_nothing = None
    test_planned_but_never_sent_is_withdrawn_and_unplanned_sent_is_not = None


if __name__ == "__main__":
    unittest.main()
