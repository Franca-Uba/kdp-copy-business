"""AK-107: the AI editor spends its daily checks by need, and "not judged yet" is its own queue.

- Only posts that can go out get a new AI check: live book, a real date, not about to be rewritten.
- Soonest first; nothing past the horizon (ai_horizon_days, default 7) while a sooner post is unjudged.
- An unjudged post is held (never released by the reviewer) but is NOT on the owner's card.
- The state says how many checks a day the queue needs against the shared cap.
Broken and hostile input: no live.json, corrupt reviews.jsonl, a cap of 0, every post overdue, AI off,
a garbage date, two books where only one is live, a corrupt live.json.
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_ai_runtime as T  # noqa: E402
from test_ai_runtime import GOOD_AI, NOW, Fake, envelope  # noqa: E402
import ai_night_window as N  # noqa: E402
import g6_content_reviewer as R  # noqa: E402

BRAND_ESC = "names an art-supply brand"


class Base(T.Root):
    """The reviewer fixture of test_ai_runtime, without re-running its tests."""
    post = T.Reviewer.post

    def setUp(self):
        T.Root.setUp(self)
        # AK-200: these tests pin the order and horizon rules one call at a time (single-post answers);
        # batching (several posts per call) is tested in test_ak200_batching
        self._batch, R.BATCH_SIZE = R.BATCH_SIZE, 1
        self.addCleanup(setattr, R, "BATCH_SIZE", self._batch)
        self.base = os.path.join(self.root, "out", "b", "marketing")
        os.makedirs(os.path.join(self.base, "pins"))
        T.png(os.path.join(self.base, "pins", "p1.png"))
        os.makedirs(os.path.join(self.root, "data", "g6"))
        with open(os.path.join(self.root, "data", "g6", "post_ledger.jsonl"), "w") as f:
            f.write(json.dumps(T.SEEN_POST) + "\n")


class Queue(Base):
    def p(self, day, n=0, **kw):
        txt = {0: "Put the kettle on and color a cozy kitchen page with bold, easy lines.",
               1: "A totally different caption about jam jars and lavender on the windowsill.",
               2: "Sleepy cat by the stove, a teapot humming, and a page waiting for your pencils.",
               3: "Bread rising under a cloth while you shade the gingham curtains one stripe at a time."}
        p = self.post(post_id=f"b:pinterest:{day}:{n:02d}", date=day, asset_variant_id=f"b:pinterest_pin:{day}{n}",
                      text=txt[n % 4])
        p.update(kw)
        return p

    def run_books(self, books, runner, mode=None):
        return R.review(self.root, books, [], NOW, write=True, ai_mode=mode, ai_runner=runner)

    def book(self, posts, slug="b", live=True):
        scores = {"posts": [{"post_id": p["post_id"], "score": 80, "verdict": "strong",
                             "components": {"hook": 0.8, "legibility": 0.8}} for p in posts]}
        return {"slug": slug, "title": slug.upper(), "posts": posts, "scores": scores, "base": self.base, "live": live}

    @staticmethod
    def judged_dates(f):
        dec = json.JSONDecoder()
        return [dec.raw_decode(c["stdin"].split("\n\n", 1)[1])[0]["post"]["date"] for c in f.calls]

    def state(self):
        with open(os.path.join(self.root, "data", "state", "g6_content_reviewer.json"), encoding="utf-8") as fh:
            return json.load(fh)

    # ---------------------------------------------------------------- order ----
    def test_two_books_only_the_live_one_gets_checks(self):
        dead = self.book([self.p("2026-11-11", 0, post_id="t:pinterest:2026-11-11:00")], slug="t", live=False)
        live = self.book([self.p("2026-11-14", 1)])
        f = Fake(envelope(GOOD_AI))
        out = self.run_books([dead, live], f)
        self.assertEqual(self.judged_dates(f), ["2026-11-14"])        # the dead book's sooner post is skipped
        t = out["records"]["t:pinterest:2026-11-11:00"]
        self.assertEqual((t["ai"]["status"], t["ai_wanted"], t["escalate"]), ("queued", False, []))
        self.assertIn("not live", t["ai_pending"])
        self.assertFalse(t["release"]["ok"])
        self.assertIn("not live", t["release"]["why"])             # held by the reviewer too, not "cleared"
        q = out["ai_queue"]
        self.assertEqual((q["count"], q["not_needed_now"]), (0, 1))
        self.assertEqual(self.state()["metrics"]["escalated"], 0)

    def test_soonest_first(self):
        self.cfg({"enabled": True, "max_jobs_per_run": 1})
        f = Fake(envelope(GOOD_AI))
        out = self.run_books([self.book([self.p("2026-11-16", 0), self.p("2026-11-12", 1), self.p("2026-11-11", 2)])], f)
        self.assertEqual(self.judged_dates(f), ["2026-11-11"])
        self.assertEqual([i["date"] for i in out["ai_queue"]["items"]], ["2026-11-12", "2026-11-16"])

    def test_soonest_first_across_books(self):
        # the business's real failure: one book's posts listed first ate the day's checks
        self.cfg({"enabled": True, "max_jobs_per_run": 1})
        later = self.book([self.p("2026-11-15", 0, post_id="a:pinterest:2026-11-15:00")], slug="a")
        sooner = self.book([self.p("2026-11-11", 1)])
        f = Fake(envelope(GOOD_AI))
        self.run_books([later, sooner], f)
        self.assertEqual(self.judged_dates(f), ["2026-11-11"])

    def gate(self, on):
        with open(os.path.join(self.root, "data", "g6", "reviewer_config.json"), "w") as fh:
            json.dump({"owner_ok_gate": on}, fh)

    def unjudged_after_approval(self, breaker=False):
        import datetime as dt
        bk = self.book([self.p("2026-11-12", 0)])
        rec = self.run_books([bk], Fake(envelope(GOOD_AI)))["records"]["b:pinterest:2026-11-12:00"]
        self.assertTrue(rec["queued_at"])                         # approved, in the veto window
        os.remove(os.path.join(self.root, "data", "g6", "ai_reviews.jsonl"))   # e.g. the brief changed
        self.cfg({"enabled": True, "daily_cap_runs": 0})
        late = dt.datetime(2026, 11, 12, 4, 0, tzinfo=dt.timezone.utc)        # past the veto deadline
        if breaker:
            with open(os.path.join(self.root, "data", "g6", "reviewer_calibration.json"), "w") as fh:
                json.dump({"breaker": "circuit breaker: you stopped 2 of the last 10"}, fh)
        return R.review(self.root, [bk], [], late, write=True, ai_runner=Fake())["records"][rec["post_id"]]

    def test_gate_on_unjudged_version_is_never_released(self):
        self.gate(True)
        rec = self.unjudged_after_approval()
        self.assertTrue(rec["queued_at"])
        self.assertIn("waiting for the AI editor", rec["ai_pending"])
        self.assertFalse(rec["release"]["ok"])

    def test_gate_off_unjudged_goes_out_on_code_checks_after_the_window(self):
        rec = self.unjudged_after_approval()                    # default: owner_ok_gate off
        self.assertIn("waiting for the AI editor", rec["ai_pending"])
        self.assertTrue(rec["released_without_ai"])
        self.assertTrue(rec["release"]["ok"])

    def test_gate_off_but_breaker_on_holds_unjudged_posts(self):
        rec = self.unjudged_after_approval(breaker=True)
        self.assertFalse(rec["release"]["ok"])
        self.assertIn("waiting for the AI editor", rec["release"]["why"])

    def test_nothing_past_the_horizon_while_a_sooner_post_is_unjudged(self):
        f = Fake("not json", "still not json")        # the near post fails: the far one must not be tried
        out = self.run_books([self.book([self.p("2026-11-12", 0), self.p("2026-11-25", 1)])], f)
        self.assertEqual(self.judged_dates(f), ["2026-11-12", "2026-11-12"])
        self.assertEqual(out["records"]["b:pinterest:2026-11-25:01"]["ai"]["status"], "unavailable")
        f = Fake(envelope(GOOD_AI), envelope(GOOD_AI))   # once the near one is judged, the far one may go
        self.run_books([self.book([self.p("2026-11-12", 0), self.p("2026-11-25", 1)])], f)
        self.assertEqual(self.judged_dates(f), ["2026-11-12", "2026-11-25"])

    def test_horizon_is_a_config_key(self):
        with open(os.path.join(self.root, "data", "g6", "reviewer_config.json"), "w") as fh:
            json.dump({"ai_horizon_days": 1}, fh)
        f = Fake("x", "y")
        self.run_books([self.book([self.p("2026-11-11", 0), self.p("2026-11-13", 1)])], f)
        self.assertEqual(self.judged_dates(f), ["2026-11-11", "2026-11-11"])

    def test_every_post_overdue(self):
        f = Fake(envelope(GOOD_AI), envelope(GOOD_AI))
        self.cfg({"enabled": True, "daily_cap_runs": 0})
        out = self.run_books([self.book([self.p("2026-11-05", 0), self.p("2026-11-01", 1)])], f)
        self.assertEqual(f.calls, [])
        q = out["ai_queue"]
        self.assertEqual([i["date"] for i in q["items"]], ["2026-11-01", "2026-11-05"])
        self.assertEqual(q["need_edf"], 2)                     # both due "today": 2 checks needed now

    # ------------------------------------------------------- hostile input ----
    def test_cap_of_zero_calls_nothing_and_logs_one_capped_row(self):
        self.cfg({"enabled": True, "daily_cap_runs": 0})
        f = Fake()
        out = self.run_books([self.book([self.p("2026-11-11", 0), self.p("2026-11-12", 1), self.p("2026-11-13", 2)])], f)
        self.assertEqual(f.calls, [])
        with open(os.path.join(self.root, "data", "ai_usage.jsonl"), encoding="utf-8") as fh:
            rows = [json.loads(x) for x in fh if x.strip()]
        self.assertEqual(sum(1 for r in rows if r.get("status") == "capped"), 1)   # not one per post
        q = out["ai_queue"]
        self.assertEqual((q["count"], q["enough"], q["cap_runs"]), (3, False, 0))
        self.assertGreaterEqual(q["recommended_cap_runs"], 1)
        st = self.state()
        self.assertEqual((st["metrics"]["escalated"], st["metrics"]["ai_queue"]), (0, 3))
        self.assertIn("NOT enough", st["reason"])
        self.assertFalse(any(r["release"]["ok"] for r in out["records"].values()))

    def test_garbage_due_date_is_never_checked_or_released(self):
        f = Fake(envelope(GOOD_AI))
        out = self.run_books([self.book([self.p("soon-ish", 0, post_id="b:pinterest:bad:00"), self.p("2026-11-12", 1)])], f)
        self.assertEqual(self.judged_dates(f), ["2026-11-12"])
        bad = out["records"]["b:pinterest:bad:00"]
        self.assertEqual((bad["ai_wanted"], bad["escalate"]), (False, []))
        self.assertIn("no usable post date", bad["ai_pending"])
        self.assertFalse(bad["release"]["ok"])

    def test_corrupt_reviews_log_still_runs(self):
        with open(os.path.join(self.root, "data", "g6", "reviews.jsonl"), "w", encoding="utf-8") as fh:
            fh.write("{not json\n\x00\x01garbage\n[1,2,3]\n")
        f = Fake(envelope(GOOD_AI))
        out = self.run_books([self.book([self.p("2026-11-12", 0)])], f)
        self.assertEqual(len(f.calls), 1)
        self.assertTrue(any("unreadable" in e for e in out["errors"]))

    def test_ai_off_has_no_queue_and_rules_behaviour(self):
        os.remove(os.path.join(self.root, "data", "ai_config.json"))
        out = self.run_books([self.book([self.p("2026-11-12", 0)])], Fake())
        rec = out["records"]["b:pinterest:2026-11-12:00"]
        self.assertEqual((rec["ai"]["status"], rec.get("ai_pending"), out["ai_queue"]["count"]), ("off", None, 0))

    def test_hard_revise_waits_for_the_rewrite_soft_one_is_judged(self):
        hard = {"verdict": "revise", "reasons": ["too many hashtags for tiktok (9 > 5)"]}
        soft = {"verdict": "revise", "reasons": ["weak hook (0.20): lead with a question"]}
        day = NOW.date()
        self.assertIn("rewrites it first", R.ai_skip_why(hard, True, day))
        self.assertIsNone(R.ai_skip_why(soft, True, day))      # the AI decides soft findings
        f = Fake(envelope(GOOD_AI), envelope(GOOD_AI))           # end to end: a near-duplicate is soft
        out = self.run_books([self.book([self.p("2026-11-12", 0), self.p("2026-11-13", 0)])], f)
        rec = out["records"]["b:pinterest:2026-11-13:00"]
        self.assertTrue(rec["ai_wanted"])
        self.assertEqual(len(f.calls), 2)

    def test_locked_media_file_does_not_stop_the_run(self):
        real = R._file_sha
        R._file_sha = lambda path: (_ for _ in ()).throw(PermissionError(13, "locked"))
        try:
            out = self.run_books([self.book([self.p("2026-11-12", 0)])], Fake())
        finally:
            R._file_sha = real
        rec = out["records"]["b:pinterest:2026-11-12:00"]
        self.assertIn("can't be read yet", rec["ai_pending"])
        self.assertFalse(rec["release"]["ok"])

    # -------------------------------------------------------- the owner's card ----
    def test_gate_off_nothing_on_her_card_risky_words_go_back_to_the_writer(self):
        brand = self.p("2026-11-12", 1, text="Try it with Crayola pencils on a slow evening by the kettle.")
        plain = self.p("2026-11-13", 2)
        f = Fake(envelope(GOOD_AI))
        out = self.run_books([self.book([brand, plain])], f)
        b, p = out["records"][brand["post_id"]], out["records"][plain["post_id"]]
        self.assertEqual(self.judged_dates(f), ["2026-11-13"])   # no AI check on words about to change
        self.assertEqual((b["verdict"], b["escalate"]), ("revise", []))
        self.assertTrue(any("brand" in r for r in b["reasons"]))
        self.assertEqual((p["verdict"], p["escalate"]), ("approve", []))
        self.assertTrue(p["queued_at"])                          # in the veto window, no question asked
        st = self.state()
        self.assertEqual(st["metrics"]["escalated"], 0)
        with open(os.path.join(self.root, "data", "needs", "g6_content_reviewer.json"), encoding="utf-8") as fh:
            self.assertFalse(any(n["id"] == R.ESCALATE_NEED for n in json.load(fh)))

    def test_gate_on_card_has_only_real_human_cases(self):
        self.gate(True)
        brand = self.p("2026-11-12", 1, text="Try it with Crayola pencils on a slow evening by the kettle.")
        plain = self.p("2026-11-13", 2)
        self.cfg({"enabled": True, "daily_cap_runs": 0})          # nothing judged: nothing on her card
        self.run_books([self.book([brand, plain])], Fake())
        st = self.state()
        self.assertEqual((st["metrics"]["escalated"], st["metrics"]["ai_queue"]), (0, 2))
        with open(os.path.join(self.root, "data", "needs", "g6_content_reviewer.json"), encoding="utf-8") as fh:
            self.assertFalse(any(n["id"] == R.ESCALATE_NEED for n in json.load(fh)))
        self.cfg({"enabled": True})                                # judged: only the brand post asks her
        out = self.run_books([self.book([brand, plain])], Fake(envelope(GOOD_AI), envelope(GOOD_AI)))
        b, p = out["records"][brand["post_id"]], out["records"][plain["post_id"]]
        self.assertTrue(any("brand" in e for e in b["escalate"]))
        self.assertEqual(p["escalate"], [])
        self.assertEqual(self.state()["metrics"]["escalated"], 1)

    def test_gate_off_check_not_run_holds_silence_is_waived(self):
        base = {"verdict": "approve", "reasons": ["passes every check"], "score": 80, "queued_at": None,
                "deadline": None}
        j = R.no_owner_gate(base | {"escalate": ["sound not checked: no sound record", "first post on tiktok"]}, False)
        self.assertEqual((j["verdict"], j["escalate"], j["held"]), ("approve", [], ["sound not checked: no sound record"]))
        self.assertEqual(j["waived"], ["first post on tiktok"])
        self.assertIn("code check did not run", R.release(j, dict(R.DEFAULTS), NOW, False)["why"])
        j = R.no_owner_gate(base | {"escalate": ["video sound measures as silent"]}, False)
        self.assertNotIn("held", j)
        self.assertEqual(j["waived"], ["video sound measures as silent"])
        j = R.no_owner_gate(base | {"escalate": ["feels-human check not done: unknown"]}, False)
        self.assertTrue(j["held"])

    def test_night_window_ignores_posts_that_need_no_check(self):
        recs = {"a": {"post_id": "a", "date": "2026-11-11", "ai": {"status": "queued"}, "ai_wanted": False},
                "b": {"post_id": "b", "date": "2026-11-11", "ai": {"status": "unavailable"}, "ai_wanted": True}}
        self.assertEqual([r["post_id"] for r in N.due_posts(recs, NOW)], ["b"])


class LiveGate(Base):
    def make(self, slug, live_doc=None):
        mdir = os.path.join(self.root, "out", slug, "marketing")
        os.makedirs(os.path.join(mdir, "posts"), exist_ok=True)
        with open(os.path.join(mdir, "manifest.json"), "w") as fh:
            json.dump({"book": {"slug": slug, "title": slug}}, fh)
        with open(os.path.join(mdir, "posts", "posts.json"), "w") as fh:
            json.dump({"posts": []}, fh)
        if live_doc is not None:
            with open(os.path.join(self.root, "out", slug, "live.json"), "w") as fh:
                fh.write(live_doc if isinstance(live_doc, str) else json.dumps(live_doc))

    def test_load_books_marks_live(self):
        self.make("nolive")
        self.make("corrupt", "{not json")
        self.make("good", {"asin": "B0HRDMV7R6", "url": "https://www.amazon.com/dp/B0HRDMV7R6"})
        got = {b["slug"]: b["live"] for b in R.load_books(self.root, [])}
        self.assertEqual(got, {"nolive": False, "corrupt": False, "good": True})


if __name__ == "__main__":
    unittest.main()
