"""AK-200: the AI reviewer and the AI writer handle several posts per call, so the day's run cap covers far more
posts. Tested against broken input: one bad item in a batch, a missing picture, a failed or capped call, and two
posts in one batch given the same hook. The claude CLI is always a fake (no usage)."""
import json
import os

import g6_fixtures as F  # noqa: F401  (sets sys.path)
import g6_content_reviewer as R
import g6_content_writer_ai as W
from test_ai_runtime import GOOD_AI, Fake, Reviewer, envelope
from test_g6_content_writer_ai import V1, Loop, Router
import test_ai_runtime as T


def ids(n):
    return [f"b:pinterest:2026-11-2{i}:00" for i in range(n)]


WORDS = ["A hutch of teacups and a curious cat to color with bold easy lines",
         "Jam jars glowing on a windowsill while the snow falls outside tonight",
         "Fresh bread cooling beside a sleepy dog under the old pine dresser"]
HOOKS = ["Teacups and a curious cat", "Jam jars in the snowy window", "Warm bread and a sleepy dog"]


def v(i, **kw):
    return dict(V1, hook=HOOKS[i], text=WORDS[i] + ".\n\n#coloringbook #cottagecore", **kw)


class WriterBatch(Loop):
    def posts(self, n, missing=()):
        out = []
        for i, pid in enumerate(ids(n)):
            out.append(self.post(post_id=pid, date=f"2026-11-2{i}", hook=f"Old hook {i}",
                                 asset_variant_id=f"b:pinterest_pin:t{i}",
                                 asset_path="pins/missing.png" if i in missing else "pins/p1.png"))
        return out

    def test_three_posts_are_written_in_one_call(self):
        ps = self.posts(3)
        r = Router([envelope({"posts": [dict(v(i), post_id=pid) for i, pid in enumerate(ids(3))]})])
        w = W.run(self.root, self.books(ps), self.rows, T.NOW, runner=r)
        self.assertEqual(r.n("writer"), 1)                                   # one run of the cap, three posts
        self.assertEqual(w["stats"]["written"], 3)
        self.assertIn("This job holds 3 separate posts", r.calls[0]["stdin"])
        self.assertEqual(r.calls[0]["files"], ["post_1.jpg", "post_2.jpg", "post_3.jpg"])
        self.assertIn("on_screen_text_already_used_on_this_platform", r.calls[0]["stdin"])
        self.assertEqual(sorted(self.rd()), sorted(ids(3)))

    def test_one_bad_item_does_not_cost_the_others(self):
        ps = self.posts(3)
        bad = dict(v(2), post_id=ids(3)[2], hashtags=["coloringbook", "cottagecore", "aa", "bb", "cc"],
                   text="Way too many tags #coloringbook #cottagecore #aa #bb #cc and nothing else here.")
        bad["hook"] = HOOKS[0]                            # and the same hook as post 1
        r = Router([envelope({"posts": [dict(v(0), post_id=ids(3)[0]), dict(v(1), post_id=ids(3)[1]), bad]})])
        w = W.run(self.root, self.books(ps), self.rows, T.NOW, runner=r)
        self.assertEqual(r.n("writer"), 1)                                   # no retry of the whole batch
        self.assertEqual(w["stats"]["written"], 2)
        res = {x["post_id"]: x for x in w["results"]}
        self.assertEqual(res[ids(3)[2]]["status"], "invalid")
        self.assertIn("same hook", res[ids(3)[2]]["why"])
        self.assertFalse((self.rd().get(ids(3)[2]) or {}).get("versions"))   # nothing stored for it

    def test_missing_picture_is_left_out_of_the_call(self):
        ps = self.posts(3, missing={1})
        r = Router([envelope({"posts": [dict(v(0), post_id=ids(3)[0]), dict(v(2), post_id=ids(3)[2])]})])
        w = W.run(self.root, self.books(ps), self.rows, T.NOW, runner=r)
        self.assertEqual(r.calls[0]["files"], ["post_1.jpg", "post_2.jpg"])
        self.assertEqual(w["stats"]["written"], 2)
        res = {x["post_id"]: x for x in w["results"]}
        self.assertIn("missing", res[ids(3)[1]]["why"])

    def test_a_failed_call_counts_once_and_fails_every_post_in_it(self):
        ps = self.posts(3)
        broken = {"rc": 1, "stdout": "", "stderr": "boom", "timed_out": False, "missing": False}
        r = Router([broken, broken])
        w = W.run(self.root, self.books(ps), self.rows, T.NOW, runner=r)
        self.assertLessEqual(r.n("writer"), 2)                               # the call and at most its one retry
        self.assertEqual(w["stats"]["written"], 0)
        self.assertEqual({x["status"] for x in w["results"]} - {"unavailable", "error"}, set())

    def test_answer_missing_a_post_is_retried_once_then_given_up(self):
        ps = self.posts(2)
        short = envelope({"posts": [dict(v(0), post_id=ids(2)[0])]})
        r = Router([short, short])
        w = W.run(self.root, self.books(ps), self.rows, T.NOW, runner=r)
        self.assertEqual(w["stats"]["written"], 0)                           # schema minItems refuses half an answer


class ReviewerBatch(Reviewer):
    def posts(self, n):
        return [self.post(post_id=pid, date=f"2026-11-2{i}", hook=f"Put the kettle on {i}",
                          text=f"Put the kettle on and color cozy kitchen page {i} with bold, easy lines.",
                          asset_variant_id=f"b:pinterest_pin:t{i}") for i, pid in enumerate(ids(n))]

    def run_review(self, posts, runner):
        scores = {"posts": [{"post_id": p["post_id"], "score": 80, "verdict": "strong",
                             "components": {"hook": 0.8, "legibility": 0.8}} for p in posts]}
        books = [{"slug": "b", "title": "B", "posts": posts, "scores": scores, "base": self.base}]
        return R.review(self.root, books, [], T.NOW, write=True, ai_runner=runner)

    def test_one_contradictory_verdict_is_dropped_the_rest_kept(self):
        ps = self.posts(3)
        bad = dict(GOOD_AI, scores=dict(GOOD_AI["scores"], hook=1))           # approve with a 1: contradicts itself
        f = Fake(envelope({"reviews": [dict(GOOD_AI, post_id=ids(3)[0]), dict(bad, post_id=ids(3)[1]),
                                       dict(GOOD_AI, post_id=ids(3)[2])]}))
        out = self.run_review(ps, f)
        self.assertEqual(len(f.calls), 1)
        st = {pid: out["records"][pid]["ai"]["status"] for pid in ids(3)}
        self.assertEqual(st, {ids(3)[0]: "ok", ids(3)[1]: "invalid", ids(3)[2]: "ok"})
        self.assertFalse(out["records"][ids(3)[1]]["release"]["ok"])        # no verdict: never waved through
        rows = [json.loads(x) for x in open(R.g6(self.root, "ai_reviews.jsonl"), encoding="utf-8")]
        self.assertEqual(sorted(x["post_id"] for x in rows), [ids(3)[0], ids(3)[2]])

    def test_capped_day_makes_no_call_and_releases_nothing(self):
        self.cfg({"enabled": True, "daily_cap_runs": 0})
        f = Fake()
        out = self.run_review(self.posts(3), f)
        self.assertEqual(f.calls, [])
        self.assertFalse(any(out["records"][pid]["release"]["ok"] for pid in ids(3)))

    def test_missing_picture_is_left_out_of_the_call(self):
        ps = self.posts(3)
        ps[1]["asset_path"] = "pins/missing.png"
        f = Fake(envelope({"reviews": [dict(GOOD_AI, post_id=ids(3)[0]), dict(GOOD_AI, post_id=ids(3)[2])]}))
        out = self.run_review(ps, f)
        self.assertEqual(len(f.calls), 1)
        self.assertEqual(f.calls[0]["files"], ["post_1.jpg", "post_2.jpg"])
        self.assertEqual(out["records"][ids(3)[0]]["ai"]["status"], "ok")
        self.assertNotEqual(out["records"][ids(3)[1]]["ai"]["status"], "ok")


    def test_far_post_waits_while_a_batch_of_sooner_posts_failed(self):
        ps = self.posts(2)
        ps[0]["date"], ps[1]["date"] = "2026-11-12", "2026-11-13"
        far = self.post(post_id="b:pinterest:2026-11-29:00", date="2026-11-29", asset_variant_id="b:pinterest_pin:t9",
                        hook="A far hook", text="Something else entirely about a winter porch and lanterns.")
        f = Fake("not json", "still not json")                    # the sooner batch fails (and its one retry)
        out = self.run_review(ps + [far], f)
        self.assertEqual(len(f.calls), 2)                         # the batch and its retry; the far post never sent
        self.assertTrue(all("This job holds 2 separate posts" in c["stdin"] for c in f.calls))
        self.assertNotEqual(out["records"][far["post_id"]]["ai"]["status"], "ok")


class StaleReading(__import__("unittest").TestCase):
    """AK-200 item 4: the 5-hour figure was 13 days old because an idle account has no open 5-hour window."""

    def test_idle_five_hour_window_is_a_zero_reading(self):
        import usage_governor as UG
        five, week = UG.from_usage_api({"five_hour": None, "seven_day": {"utilization": 2, "resets_at":
                                                                          "2026-12-18T17:00:00Z"}})
        self.assertEqual((five["used_pct"], week["used_pct"]), (0.0, 2.0))
        five, _ = UG.from_usage_api({"five_hour": {"utilization": None}, "seven_day": {"utilization": 2}})
        self.assertEqual(five["used_pct"], 0.0)

    def test_broken_answers_still_refused(self):
        import usage_governor as UG
        self.assertEqual(UG.from_usage_api({}), (None, None))                 # no figures at all: not a reading
        self.assertEqual(UG.from_usage_api({"five_hour": None}), (None, None))
        self.assertEqual(UG.from_usage_api("junk"), (None, None))

# Loop and Reviewer are bases only: their own tests run in their own modules, not again here
for _cls in (WriterBatch, ReviewerBatch):
    for _name in [n for n in dir(_cls) if n.startswith("test_") and n not in _cls.__dict__]:
        setattr(_cls, _name, None)
del Loop, Reviewer, _cls, _name


if __name__ == "__main__":
    import unittest
    unittest.main()
