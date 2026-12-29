"""AK-57: the independent Content Reviewer and the owner's veto window, against broken input.
Buffer is always the in-memory mock; nothing reaches a platform."""
import datetime as dt
import json
import unittest

import g6_fixtures as F  # noqa: F401  (sets sys.path)
import g6_content_reviewer as R
import g6_coordinator as C
from test_g6_golive import Base

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 11, 15, 12, 0, tzinfo=UTC)     # Sun 07:00 Toronto: first review
T1 = dt.datetime(2026, 11, 17, 12, 30, tzinfo=UTC)    # Tue 07:30 Toronto: the coordinator run
# posts dated 11-17 have their veto deadline on Mon 11-16 19:00 Toronto = 11-17 00:00Z
CFG = dict(R.DEFAULTS) | {"owner_ok_gate": True}   # these tests pin the old gate; AK-107 tests cover it off
SEEN = {"seen": {p: {"angles": {"slow_evening"}, "formats": {"pinterest_pin", "video_timelapse"}}
                 for p in C.RULES}}
GOOD = {"score": 80, "verdict": "strong", "components": {"hook": 0.8, "legibility": 0.8}}


def post(**kw):
    p = {"post_id": "b:pinterest:2026-11-17:00", "platform": "pinterest", "date": "2026-11-17",
         "angle": "slow_evening", "asset_variant_id": "b:pinterest_pin:t0", "title": "Cozy page",
         "text": "A cozy page with bold lines for a slow evening.", "hashtags": ["coloringbook"]}
    p.update(kw)
    return p


class Judge(unittest.TestCase):
    def j(self, p, score=GOOD, history=(), ctx=SEEN):
        return R.judge(p, score, list(history), ctx, CFG)

    def test_clean_post_is_approved_without_escalation(self):
        r = self.j(post())
        self.assertEqual((r["verdict"], r["escalate"]), ("approve", []))

    def test_health_claim_is_rejected(self):
        r = self.j(post(text="This book reduces anxiety and is basically therapy."))
        self.assertEqual(r["verdict"], "reject")
        self.assertTrue(any("health claim" in x for x in r["reasons"]))

    def test_amazon_on_tiktok_rejected(self):
        r = self.j(post(platform="tiktok", title="", text="Find it on Amazon today"))
        self.assertEqual(r["verdict"], "reject")

    def test_trademark_and_hand_drawn_claim_rejected(self):
        self.assertEqual(self.j(post(text="Disney vibes in every page"))["verdict"], "reject")
        self.assertEqual(self.j(post(text="Every page hand-drawn, no AI"))["verdict"], "reject")

    def test_near_duplicate_is_sent_back(self):
        old = {"post_id": "old", "platform": "pinterest", "text": post()["text"], "status": "sent"}
        r = self.j(post(), history=[old])
        self.assertEqual(r["verdict"], "revise")
        self.assertIn("near-duplicate", r["reasons"][0])

    def test_same_asset_already_posted_rejected(self):
        old = {"post_id": "old", "platform": "pinterest", "text": "other words entirely",
               "asset_variant_id": "b:pinterest_pin:t0", "status": "scheduled"}
        self.assertEqual(self.j(post(), history=[old])["verdict"], "reject")

    def test_weak_hook_and_weak_score_sent_back(self):
        r = self.j(post(), score={"score": 70, "components": {"hook": 0.2}})
        self.assertEqual(r["verdict"], "revise")
        self.assertIn("weak hook", r["reasons"][0])
        self.assertEqual(self.j(post(), score={"score": 40, "components": {}})["verdict"], "revise")

    def test_borderline_and_missing_score_escalate(self):
        r = self.j(post(), score={"score": 55, "components": {}})
        self.assertEqual(r["verdict"], "approve")
        self.assertIn("borderline", r["escalate"][0])
        self.assertIn("no quality score", self.j(post(), score=None)["escalate"][0])
        self.assertTrue(self.j(post(), score={"score": "high"})["escalate"])   # garbage score

    def test_first_post_new_angle_new_format_near_miss_escalate(self):
        self.assertIn("first post on pinterest", self.j(post(), ctx={"seen": {}})["escalate"])
        self.assertTrue(any("new angle" in x for x in self.j(post(angle="colour_with_me"))["escalate"]))
        self.assertTrue(any("new format" in x for x in
                            self.j(post(asset_variant_id="b:video_hands:1"))["escalate"]))
        self.assertTrue(any("near-miss" in x for x in self.j(post(text="A soothing evening of colour"))["escalate"]))
        # AK-201 brand_rules: "stress" was a near-miss here but banned in titles; settled as banned everywhere.
        r = self.j(post(text="Melt the stress away"))
        self.assertEqual(r["verdict"], "reject")
        self.assertIn("health claim", r["reasons"][0])
        self.assertTrue(any("brand" in x for x in self.j(post(text="Try it with Crayola pencils"))["escalate"]))

    def test_too_many_hashtags_sent_back(self):
        r = self.j(post(platform="tiktok", title="", text="cozy", hashtags=list("abcdef")))
        self.assertEqual(r["verdict"], "revise")


class Release(unittest.TestCase):
    def rec(self, queued):
        return {"verdict": "approve", "escalate": [], "reasons": [],
                "deadline": R.deadline_for("2026-11-17", CFG).isoformat(), "queued_at": queued}

    def test_deadline_is_19h_toronto_the_evening_before(self):
        self.assertEqual(R.deadline_for("2026-11-17", CFG).astimezone(UTC),
                         dt.datetime(2026, 11, 17, 0, 0, tzinfo=UTC))
        self.assertIsNone(R.deadline_for("not a date", CFG))

    def test_window_open_then_passed(self):
        r = self.rec("2026-11-15T12:00:00Z")
        self.assertFalse(R.release(r, CFG, dt.datetime(2026, 11, 16, 23, 59, tzinfo=UTC), False)["ok"])
        self.assertTrue(R.release(r, CFG, dt.datetime(2026, 11, 17, 0, 0, tzinfo=UTC), False)["ok"])

    def test_listed_too_late_or_paused_never_releases(self):
        late = self.rec("2026-11-16T22:00:00Z")      # 17:00 Toronto: 2 h before the deadline
        self.assertIn("too late", R.release(late, CFG, T1, False)["why"])
        self.assertFalse(R.release(self.rec("2026-11-15T12:00:00Z"), CFG, T1, True)["ok"])
        self.assertFalse(R.release(self.rec(None), CFG, T1, False)["ok"])

    def test_gate_off_late_listing_still_goes_but_pause_holds(self):
        off = dict(R.DEFAULTS)                       # AK-107: owner_ok_gate False is the default
        self.assertFalse(off["owner_ok_gate"])
        late = self.rec("2026-11-16T22:00:00Z")
        self.assertTrue(R.release(late, off, T1, False)["ok"])
        self.assertFalse(R.release(late, off, T1, True)["ok"])

    def test_bad_config_falls_back(self):
        import tempfile, os
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "data", "g6"))
        with open(os.path.join(d, "data", "g6", "reviewer_config.json"), "w") as f:
            json.dump({"veto_deadline": "7pm", "min_notice_h": -3}, f)
        cfg, notes = R.config(d)
        self.assertEqual((cfg["veto_deadline"], cfg["min_notice_h"]), ("19:00", 4))
        self.assertEqual(len(notes), 2)


class VetoWindow(Base):
    """End to end through g6_golive.daily (the 07:30 task) with no explicit approval at all."""

    def setUp(self):
        super().setUp()
        sc = {"posts": [{"post_id": p["post_id"], **GOOD} for p in self.posts]}
        (self.mdir / "posts" / "scores.json").write_text(json.dumps(sc), encoding="utf-8")
        # these tests are about the veto window on fixed dates: mark the plan as already dated so
        # g6_golive.anchor_to_live (week 1 from the live day) leaves it alone
        pj = self.mdir / "posts" / "posts.json"
        doc = json.loads(pj.read_text(encoding="utf-8"))
        doc["rescheduled"] = {"by": "test fixture"}
        pj.write_text(json.dumps(doc), encoding="utf-8")
        self.explicit = set()
        (self.root / "data" / "g6").mkdir(parents=True, exist_ok=True)     # old gate pinned (AK-107)
        (self.root / "data" / "g6" / "reviewer_config.json").write_text('{"owner_ok_gate": true}', encoding="utf-8")

    def seed(self):
        """the owner's explicit OK on one later (11-18) post per platform and format: the realistic
        start. Everything else flows through the reviewer and the veto window."""
        done = set()
        for p in self.posts:
            key = (p["platform"], R.fmt(p))
            if p["date"] == "2026-11-18" and key not in done:
                done.add(key)
                self.explicit.add(p["post_id"])
                self.reply(R.WEEK_NEED, f"[{p['post_id']}] Approved", at="2026-11-12T09:00:00Z")

    def ids(self, date):
        return {p["post_id"] for p in self.posts if p["date"] == date}

    def sent(self):
        return set(self.ledger()) - self.explicit

    def veto(self):
        return json.loads((self.root / "data" / "g6" / "veto_queue.json").read_text(encoding="utf-8"))

    def test_silence_past_deadline_posts_only_that_day(self):
        self.seed()
        self.go_live(at="2026-11-14T10:00:00Z")
        self.daily(now=T0)
        self.assertEqual(self.sent(), set())                        # window still open
        v = self.veto()
        self.assertEqual(v["windows"][0]["for_date"], "2026-11-17")
        self.assertTrue(v["windows"][0]["headline"].startswith("These "))
        self.daily(now=T1)
        self.assertTrue(self.sent())
        self.assertTrue(self.sent() <= self.ids("2026-11-17"))      # 11-18 still in its window
        st = json.loads((self.root / "data" / "state" / "g6_content_reviewer.json").read_text(encoding="utf-8"))
        self.assertEqual(st["status"], "LIVE")
        self.assertTrue(st["metrics"]["agreement_cold_start"])

    def test_not_live_nothing_posts_even_after_the_window(self):
        self.seed()
        self.daily(now=T0)
        self.daily(now=T1)
        self.assertEqual(self.sent(), set())

    def test_stop_before_and_after_deadline_hold_post_and_trip_breaker(self):
        self.seed()
        self.go_live(at="2026-11-14T10:00:00Z")
        self.daily(now=T0)
        a, b = sorted(self.ids("2026-11-17"))[:2]
        self.reply(R.VETO_NEED, f"[{a}] Stop", at="2026-11-16T20:00:00Z")    # before 19:00 Toronto
        self.reply(R.VETO_NEED, f"[{b}] Stop", at="2026-11-17T03:00:00Z")    # after it, before 07:30
        self.daily(now=T1)
        self.assertNotIn(a, self.sent())
        self.assertNotIn(b, self.sent())
        cal = json.loads((self.root / "data" / "g6" / "reviewer_calibration.json").read_text(encoding="utf-8"))
        self.assertEqual({d["post_id"] for d in cal["disagreements"]}, {a, b})
        self.assertTrue(cal["breaker"])                    # 2 stops in the window
        self.assertEqual(self.sent(), set())               # breaker: everything needs her OK now
        needs = json.loads((self.root / "data" / "needs" / "g6_content_reviewer.json").read_text(encoding="utf-8"))
        self.assertEqual(needs[0]["id"], R.ESCALATE_NEED)

    def test_stop_after_post_was_sent_is_a_late_stop_need(self):
        self.seed()
        self.go_live(at="2026-11-14T10:00:00Z")
        self.daily(now=T0)
        self.daily(now=T1)
        pid = sorted(self.sent())[0]
        self.reply(R.VETO_NEED, f"[{pid}] Stop", at="2026-11-17T13:00:00Z")
        self.daily(now=T1 + dt.timedelta(hours=2))
        needs = json.loads((self.root / "data" / "needs" / "g6_content_reviewer.json").read_text(encoding="utf-8"))
        self.assertIn(f"{R.AGENT_ID}-late-stop-{pid}", {n["id"] for n in needs})
        self.assertEqual(self.veto()["late_stops"][0]["post_id"], pid)

    def test_pause_on_nothing_released(self):
        self.seed()
        self.go_live(at="2026-11-14T10:00:00Z")
        self.daily(now=T0)
        (self.root / "data" / "g6" / "PAUSE").write_text("stop")
        self.daily(now=T1)
        self.assertEqual(self.sent(), set())
        self.assertTrue(self.veto()["paused"])

    def test_corrupt_queue_and_log_fail_closed(self):
        self.seed()
        self.go_live(at="2026-11-14T10:00:00Z")
        self.daily(now=T0)
        (self.root / "data" / "g6" / "veto_queue.json").write_text("{not json")
        (self.root / "data" / "g6" / "reviews.jsonl").write_text("garbage\n{\"x\": 1}\n")
        self.daily(now=T1)
        self.assertEqual(self.sent(), set())               # queue times lost: no silent approval
        st = json.loads((self.root / "data" / "state" / "g6_content_reviewer.json").read_text(encoding="utf-8"))
        self.assertTrue(any("veto_queue.json was corrupt" in e for e in st["errors"]))
        self.assertTrue(any("reviews.jsonl" in e for e in st["errors"]))
        self.assertIsInstance(self.veto(), dict)          # rebuilt

    def test_text_changed_after_review_restarts_the_window(self):
        self.seed()
        self.go_live(at="2026-11-14T10:00:00Z")
        self.daily(now=T0)
        pid = sorted(self.ids("2026-11-17"))[0]
        (self.mdir / "posts" / "revisions.json").write_text(json.dumps(
            {pid: {"text": "Brand new words for this evening page.", "revised_at": "2026-11-16T23:30:00Z"}}))
        self.daily(now=T1)
        self.assertNotIn(pid, self.sent())
        self.assertTrue(self.sent())

    def test_first_post_on_a_platform_needs_explicit_ok(self):
        self.go_live(at="2026-11-14T10:00:00Z")
        self.daily(now=T0)
        self.daily(now=T1)
        self.assertEqual(self.sent(), set())
        esc = self.veto()["escalated"]
        self.assertTrue(any("first post on pinterest" in w for e in esc for w in e["why"]))


if __name__ == "__main__":
    unittest.main()
