"""AK-207 / AK-226: the Supervisor's post checks used the DRAFT's date, not the day the post is due.

Real case, 21 Dec: drafts dated 15-17 Dec were planned into free slots on 22-23 Dec and queued in Buffer.
The Supervisor said "its day has passed and we have no record" for all of them, and self-repair re-ran the
outcome sync 6 times in a week (AK-207). The media check looked at posts still only planned, whose media
the coordinator deploys just before sending, and self-repair redeployed the site 6 times (AK-226).
"""
import datetime as dt
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "agents"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import g0_supervisor_posts as pm  # noqa: E402

# 21 Dec 2026, 18:30 Toronto
NOW = dt.datetime(2026, 12, 21, 23, 30, tzinfo=dt.timezone.utc)
PID = "cottagecore-kitchen:pinterest:2026-12-16:r5109"


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / ".env").write_text("G6_SITE_BASE_URL=https://www.example.test\n", encoding="utf-8")
        (self.root / "data" / "g6").mkdir(parents=True)
        posts = self.root / "out" / "cottagecore-kitchen" / "marketing" / "posts"
        posts.mkdir(parents=True)
        (posts / "posts.json").write_text(json.dumps({"posts": [{"post_id": PID, "platform": "pinterest", "date": "2026-12-16",
                                                                  "text": "x", "asset_path": "pins\\pin_01.jpg"}]}), encoding="utf-8")
        (self.root / "data" / "g6" / "outcomes.json").write_text(json.dumps({"checked_at": "2026-12-21T23:00:00Z", "ok": True}))

    def ledger(self, due_at, last="scheduled"):
        rows = [{"post_id": PID, "event": "planned", "at": "2026-12-16T12:30:02Z", "platform": "pinterest",
                 "due_at": due_at, "media_path": "media/cottagecore-kitchen/pins/pin_01.jpg"}]
        if last in ("scheduled", "sending"):
            rows.append({"post_id": PID, "event": "sending", "at": "2026-12-20T23:30:03Z"})
        if last == "scheduled":
            rows.append({"post_id": PID, "event": "scheduled", "at": "2026-12-20T23:30:03Z", "remote_id": "b1"})
        (self.root / "data" / "g6" / "post_ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return pm.load_posts(self.root)[0]

    def outcome(self, posts):
        return [f for f in pm.check_outcome(self.root, posts, NOW) if f["status"] == "fail"]


class OutcomeUsesTheDueDay(Base):
    def test_queued_for_a_later_day_is_not_lost(self):
        posts = self.ledger("2026-12-22T19:00:00Z")
        self.assertEqual(posts[0]["date"], "2026-12-22")
        self.assertEqual(self.outcome(posts), [])

    def test_really_overdue_still_fails(self):
        """Deliberately broken: queued for a day that has passed, no outcome -> still flagged."""
        f = self.outcome(self.ledger("2026-12-19T19:00:00Z"))
        self.assertEqual(len(f), 1)
        self.assertIn("2026-12-19", f[0]["what"])

    def test_due_day_is_local_time_not_utc(self):
        # 22 Dec 00:00 UTC is 21 Dec 19:00 in Toronto: today, not tomorrow
        self.assertEqual(self.ledger("2026-12-22T00:00:00Z")[0]["date"], "2026-12-21")

    def test_garbled_or_missing_due_at_falls_back_to_the_draft_date(self):
        for bad in ("not a time", "", None):
            posts = self.ledger(bad)
            self.assertEqual(posts[0]["date"], "2026-12-16")
            self.assertEqual(len(self.outcome(posts)), 1)     # and the old, cautious behaviour stays


class MediaOnlyForPostsHandedOver(Base):
    def media(self, posts, fetch):
        return {f["status"] for f in pm.check_media(self.root, posts, {}, NOW, fetch=fetch)}

    def test_planned_post_is_left_to_the_coordinator(self):
        posts = self.ledger("2026-12-22T19:00:00Z", last="planned")
        self.assertEqual(self.media(posts, lambda u: self.fail("a planned post must not be fetched")), {"pass"})

    def test_missing_file_of_a_queued_post_still_fails(self):
        """Deliberately broken: Buffer holds the post and the site answers 404 -> fail."""
        posts = self.ledger("2026-12-22T19:00:00Z")
        self.assertEqual(self.media(posts, lambda u: 404), {"fail"})

    def test_queued_rescheduled_post_is_checked_on_its_real_day(self):
        # the draft says 16 Dec (outside the 3-day window); it is really due 22 Dec, so its file IS checked
        asked = []
        posts = self.ledger("2026-12-22T19:00:00Z")
        self.media(posts, lambda u: asked.append(u) or 200)
        self.assertEqual(asked, ["https://www.example.test/media/cottagecore-kitchen/pins/pin_01.jpg"])


if __name__ == "__main__":
    unittest.main()
