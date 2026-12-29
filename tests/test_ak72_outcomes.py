"""AK-72: the ledger learns what really happened to each post, and the Buffer queue limit is respected.

    python -m unittest discover -s tests -p "test_ak72_outcomes.py"

13 Nov 2026: a Pinterest video pin errored in Buffer and nobody knew; the ledger said "scheduled"
for posts that had been sent hours earlier, so the dashboard showed "0 posted".
"""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

import g6_fixtures as F
import g6_coordinator as C
import g6_golive as G
import g6_publishers as P
import g0_truth_auditor as T

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 13, 18, 0, tzinfo=UTC)


class FakeBuffer:
    def __init__(self, posts=None, boom=None):
        self.posts_, self.boom, self.asked = posts or [], boom, 0

    def outcomes(self, org, chans):
        self.asked += 1
        if self.boom:
            raise self.boom
        return self.posts_


def pubs(buf):
    return P.Publishers({}, mock=False, channels={"organization_id": "org1", "channels": {"pinterest": "c1", "instagram": "c2"}},
                        buffer=buf)


class Sync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.led = str(self.root / "data" / "g6" / "post_ledger.jsonl")
        for i, plat in enumerate(("pinterest", "pinterest", "instagram")):
            C.append_event(self.led, f"b:{plat}:{i}", "planned", NOW, platform=plat, route="buffer",
                           due_at=f"2026-11-13T1{4 + i}:00:00Z", text="t")
            C.append_event(self.led, f"b:{plat}:{i}", "scheduled", NOW, remote_id=f"r{i}", channel_id="c")
        C.append_event(self.led, "b:youtube:9", "scheduled", NOW, route="youtube", remote_id="yt1", platform="youtube_shorts")

    def tearDown(self):
        self.tmp.cleanup()

    def ledger(self):
        recs, bad = C.read_ledger(self.led)
        self.assertEqual(bad, [])
        return recs

    def test_sent_and_error_are_written_to_the_ledger(self):
        buf = FakeBuffer([{"id": "r0", "status": "sent", "sentAt": "2026-11-13T14:01:12Z"},
                          {"id": "r1", "status": "error", "error": {"message": "this site doesn't allow pins to be saved"}},
                          {"id": "r2", "status": "scheduled"}, {"id": "someone-elses", "status": "error"}])
        o = G.sync_outcomes(str(self.root), pubs(buf), NOW)
        led = self.ledger()
        self.assertEqual(led["b:pinterest:0"]["status"], "sent")
        self.assertEqual(led["b:pinterest:0"]["sent_at"], "2026-11-13T14:01:12Z")
        self.assertEqual((led["b:pinterest:1"]["status"], led["b:pinterest:1"]["kind"]), ("failed", "platform_error"))
        self.assertIn("allow pins", led["b:pinterest:1"]["why"])
        self.assertEqual(led["b:instagram:2"]["status"], "scheduled")
        self.assertEqual(led["b:youtube:9"]["status"], "scheduled")           # not a Buffer post: left alone
        self.assertFalse(o["ok"])
        self.assertEqual(o["scheduled_in_buffer"], 1)
        self.assertEqual([e["post_id"] for e in o["errors"]], ["b:pinterest:1"])
        card = G.outcome_need(o)
        self.assertEqual(card[0]["id"], G.OUTCOME_NEED)
        self.assertIn("allow pins", card[0]["why"])
        for k in ("what", "where", "why", "when", "effort", "blocks", "ticket", "kind", "check"):
            self.assertIn(k, card[0])

    def test_running_twice_adds_nothing_and_the_error_stays_on_the_card(self):
        buf = FakeBuffer([{"id": "r1", "status": "error", "error": {"message": "nope"}}])
        G.sync_outcomes(str(self.root), pubs(buf), NOW)
        n = len(open(self.led, encoding="utf-8").read().splitlines())
        o = G.sync_outcomes(str(self.root), pubs(buf), NOW + dt.timedelta(hours=3))
        self.assertEqual(len(open(self.led, encoding="utf-8").read().splitlines()), n)
        self.assertFalse(o["ok"])
        # Buffer stops listing it (old page): the known error is still reported, not forgotten
        o = G.sync_outcomes(str(self.root), pubs(FakeBuffer([])), NOW + dt.timedelta(hours=6))
        self.assertEqual([e["post_id"] for e in o["errors"]], ["b:pinterest:1"])

    def test_a_failed_post_that_buffer_later_sends_becomes_sent_and_the_card_closes(self):
        G.sync_outcomes(str(self.root), pubs(FakeBuffer([{"id": "r1", "status": "error", "error": {"message": "x"}}])), NOW)
        o = G.sync_outcomes(str(self.root), pubs(FakeBuffer([{"id": "r1", "status": "sent", "sentAt": "2026-11-13T19:04:00Z"}])),
                            NOW + dt.timedelta(hours=1))
        self.assertEqual(self.ledger()["b:pinterest:1"]["status"], "sent")
        self.assertTrue(o["ok"])
        self.assertEqual(G.outcome_need(o), [])

    def test_buffer_down_or_odd_answers_never_raise_and_are_not_ok(self):
        for buf in (FakeBuffer(boom=P.PublishError("transient", "network")), FakeBuffer(boom=KeyError("posts")),
                    FakeBuffer([None, 3, {"status": "sent"}, {"id": "r0"}, {"id": "r1", "status": "error", "error": None}])):
            o = G.sync_outcomes(str(self.root), pubs(buf), NOW)
            self.assertIn("ok", o)
        o = G.sync_outcomes(str(self.root), pubs(FakeBuffer(boom=OSError("down"))), NOW)
        self.assertFalse(o["ok"])
        self.assertTrue(G.outcome_need(o))
        with open(self.led, "a", encoding="utf-8") as f:
            f.write("{broken\n")
        self.assertFalse(G.sync_outcomes(str(self.root), pubs(FakeBuffer([])), NOW)["ok"])

    def test_dry_run_and_mock_write_nothing(self):
        before = open(self.led, encoding="utf-8").read()
        buf = FakeBuffer([{"id": "r0", "status": "sent", "sentAt": "x"}])
        G.sync_outcomes(str(self.root), pubs(buf), NOW, dry_run=True)
        G.sync_outcomes(str(self.root), P.Publishers({}, mock=True, channels={}), NOW)
        self.assertEqual(open(self.led, encoding="utf-8").read(), before)
        self.assertFalse((self.root / "data" / "g6" / "outcomes.json").exists())

    def yt(self, items=None, boom=None):
        class YT:
            def _api(_self, method, url, body=None, headers=None):
                if boom:
                    raise boom
                return {}, json.dumps({"items": items}).encode()
        pb = pubs(FakeBuffer([]))
        pb._youtube = YT()
        return pb

    def test_youtube_short_past_its_time_is_confirmed_with_its_link(self):
        C.append_event(self.led, "b:youtube:9", "scheduled", NOW, due_at="2026-11-13T17:00:00Z")   # an hour ago
        o = G.sync_outcomes(str(self.root), self.yt([{"id": "yt1", "status": {"privacyStatus": "public"}}]), NOW)
        rec = self.ledger()["b:youtube:9"]
        self.assertEqual((rec["status"], rec["post_url"]), ("sent", "https://www.youtube.com/shorts/yt1"))
        self.assertIn("b:youtube:9", o["sent"])

    def test_youtube_not_yet_due_private_rejected_gone_or_down(self):
        root = str(self.root)
        C.append_event(self.led, "b:youtube:9", "scheduled", NOW, due_at="2026-11-13T22:00:00Z")   # still to come
        G.sync_outcomes(root, self.yt(boom=AssertionError("must not be asked")), NOW)
        C.append_event(self.led, "b:youtube:9", "scheduled", NOW, due_at="2026-11-13T17:00:00Z")
        G.sync_outcomes(root, self.yt([{"id": "yt1", "status": {"privacyStatus": "private", "uploadStatus": "processed"}}]), NOW)
        self.assertEqual(self.ledger()["b:youtube:9"]["status"], "scheduled")                       # wait, look again later
        o = G.sync_outcomes(root, self.yt(boom=P.PublishError("transient", "YouTube 503")), NOW)
        self.assertIn("youtube_error", o)
        self.assertEqual(self.ledger()["b:youtube:9"]["status"], "scheduled")
        o = G.sync_outcomes(root, self.yt([{"id": "yt1", "status": {"uploadStatus": "rejected", "rejectionReason": "duplicate"}}]), NOW)
        self.assertEqual(self.ledger()["b:youtube:9"]["status"], "failed")
        self.assertIn("duplicate", o["errors"][0]["why"])
        self.assertFalse(o["ok"])

    def test_truth_auditor_reports_refused_posts_and_a_stale_check(self):
        buf = FakeBuffer([{"id": "r1", "status": "error", "error": {"message": "refused"}}])
        G.sync_outcomes(str(self.root), pubs(buf), NOW)
        a = T.Audit(self.root, NOW, 0, None, None, None, None)
        a.run_check("post_outcomes", a.check_post_outcomes)
        self.assertTrue([f for f in a.findings if f["check"] == "post_outcomes" and f["severity"] == "critical"])
        G.sync_outcomes(str(self.root), pubs(FakeBuffer([{"id": "r1", "status": "sent", "sentAt": "y"}])), NOW)
        ok = T.Audit(self.root, NOW, 0, None, None, None, None)
        ok.run_check("post_outcomes", ok.check_post_outcomes)
        self.assertEqual([f for f in ok.findings if f["check"] == "post_outcomes"], [])
        late = T.Audit(self.root, NOW + dt.timedelta(hours=13), 0, None, None, None, None)
        late.run_check("post_outcomes", late.check_post_outcomes)
        self.assertTrue([f for f in late.findings if f["check"] == "post_outcomes"])


class PinterestVideoLink(unittest.TestCase):
    """13 Nov 2026: Pinterest refused a video pin carrying our site link; without it, it was accepted."""

    def sent(self, asset_type, env=None, link=None):
        buf = P.MockBuffer()
        pubs_ = P.Publishers({"G6_SITE_BASE_URL": "https://www.example.test", **(env or {})}, mock=True,
                             channels=F.CHANNELS, buffer=buf)
        entry = {"post_id": "b:pinterest:1", "platform": "pinterest", "asset_type": asset_type, "book_slug": "b",
                 "media_path": "media/b/x", "title": "Cozy page", "text": "A cozy page.", "due_at": "2026-11-20T14:00:00Z",
                 "route": "buffer", "board": None}
        if link:
            entry["link"] = link
        pubs_.publish(entry)
        return buf.posts_made[-1]["metadata"]["pinterest"]

    def test_video_pins_go_without_a_link_and_image_pins_keep_it(self):
        self.assertNotIn("url", self.sent("video_timelapse"))
        self.assertNotIn("url", self.sent("video_closeup", link="https://www.example.test/free/b/"))
        self.assertIn("/books/b/", self.sent("pinterest_pin")["url"])

    def test_the_link_can_be_switched_back_on(self):
        self.assertIn("/books/b/", self.sent("video_timelapse", env={"G6_PINTEREST_VIDEO_LINK": "on"})["url"])
        self.assertNotIn("url", self.sent("video_timelapse", env={"G6_PINTEREST_VIDEO_LINK": "maybe"}))


class ExactWordsSent(unittest.TestCase):
    """AK-77: one record of the exact words handed to the platform."""

    def test_the_sending_row_carries_the_words(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            manifest = F.make_book(root)
            doc = F.copy_doc(manifest)
            now = dt.datetime(2026, 11, 16, 13, 0, tzinfo=UTC)
            rep = C.run(str(root), [str(manifest)], [doc], now, P.Publishers({}, mock=True, channels=F.CHANNELS))
            self.assertTrue(rep["sent"])
            rows = [json.loads(x) for x in (root / "data" / "g6" / "post_ledger.jsonl").read_text(encoding="utf-8").splitlines()]
            sending = [r for r in rows if r["event"] == "sending"]
            self.assertEqual(len(sending), len(rep["sent"]))
            by_id = {p["slot_id"]: p for p in doc["posts"]}
            for r in sending:
                self.assertEqual(r["sent_text"], by_id[r["post_id"]]["text"])
                self.assertEqual(r["sent_title"], by_id[r["post_id"]]["title"])
            led, bad = C.read_ledger(str(root / "data" / "g6" / "post_ledger.jsonl"))
            self.assertEqual(bad, [])
            self.assertTrue(all(led[s["post_id"]].get("sent_text") for s in rep["sent"]))


class ContentFlow(unittest.TestCase):
    """The Truth Auditor notices when posts run out or finished content sits unused."""

    def setUp(self):
        import os
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mk = self.root / "out" / "b" / "marketing"
        (self.mk / "posts").mkdir(parents=True)
        (self.mk / "video").mkdir()
        (self.root / "out" / "b" / "live.json").write_text("{}", encoding="utf-8")
        self.now = dt.datetime(2026, 11, 13, 18, 0, tzinfo=UTC)
        old = self.now.timestamp() - 72 * 3600
        for name in ("a.mp4", "b.mp4", "new.mp4"):
            f = self.mk / "video" / name
            f.write_bytes(b"x")
            if name != "new.mp4":
                os.utime(f, (old, old))
            else:
                os.utime(f, (self.now.timestamp(), self.now.timestamp()))
        self.assets = [{"variant_id": "v:a", "path": "video\\a.mp4"}, {"variant_id": "v:b", "path": "video/b.mp4"},
                       {"variant_id": "v:new", "path": "video/new.mp4"}]

    def tearDown(self):
        self.tmp.cleanup()

    def audit(self, posts, assets=None, manifest_text=None):
        (self.mk / "manifest.json").write_text(manifest_text if manifest_text is not None
                                               else json.dumps({"assets": assets or self.assets}), encoding="utf-8")
        (self.mk / "posts" / "posts.json").write_text(posts if isinstance(posts, str) else json.dumps({"posts": posts}),
                                                      encoding="utf-8")
        a = T.Audit(self.root, self.now, 0, None, None, None, None)
        a.run_check("content_flow", a.check_content_flow)
        return [f for f in a.findings if f["check"] == "content_flow"]

    def post(self, day, vid):
        return {"post_id": f"p{day}{vid}", "date": f"2026-11-{day:02d}", "asset_variant_id": vid}

    def test_healthy_book_has_no_findings(self):
        self.assertEqual(self.audit([self.post(14, "v:a"), self.post(19, "v:b")]), [])   # new.mp4 is too new to count

    def test_posts_running_out_is_reported(self):
        f = self.audit([self.post(13, "v:a"), self.post(15, "v:b")])                      # 2 days ahead
        self.assertEqual([x["severity"] for x in f], ["high"])
        f = self.audit([self.post(12, "v:a"), self.post(13, "v:b")])                      # nothing ahead
        self.assertEqual([x["severity"] for x in f], ["critical"])
        self.assertIn("2026-11-13", f[0]["real"])

    def test_finished_content_in_no_post_is_reported(self):
        f = self.audit([self.post(19, "v:a")])
        self.assertEqual(len(f), 1)
        self.assertIn("video/b.mp4", f[0]["real"])
        self.assertNotIn("new.mp4", f[0]["real"])

    def test_broken_files_are_a_finding_not_a_crash(self):
        for posts, man in (("{oops", None), ([self.post(19, "v:a")], "{oops"), ('{"posts": 5}', None),
                           ([None, {"date": "soon"}, {"date": None}], None)):
            f = self.audit(posts, manifest_text=man)
            self.assertTrue(f, (posts, man))
        a = T.Audit(self.root / "nowhere", self.now, 0, None, None, None, None)
        a.run_check("content_flow", a.check_content_flow)
        self.assertEqual(a.findings, [])

    def test_a_book_that_is_not_live_is_ignored(self):
        (self.root / "out" / "b" / "live.json").unlink()
        self.assertEqual(self.audit([]), [])


class QueueLimit(unittest.TestCase):
    def test_no_more_than_ten_scheduled_across_the_whole_account(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            manifest = F.make_book(root)
            buf = P.MockBuffer()
            now = dt.datetime(2026, 11, 16, 13, 0, tzinfo=UTC)
            sent_total = 0
            for day in range(4):
                rep = C.run(str(root), [str(manifest)], [F.copy_doc(manifest)], now + dt.timedelta(minutes=5 * day),
                            P.Publishers({}, mock=True, channels=F.CHANNELS, buffer=buf))
                sent_total += len([s for s in rep["sent"] if s["platform"] != "youtube_shorts"])
                led, _ = C.read_ledger(str(root / "data" / "g6" / "post_ledger.jsonl"))
                queued = [r for r in led.values() if r.get("route") == "buffer" and r.get("status") == "scheduled"]
                self.assertLessEqual(len(queued), C.BUFFER_ORG_CAP)
                self.assertIn("buffer_queue", rep)
                self.assertLessEqual(rep["buffer_queue"]["scheduled"], C.BUFFER_ORG_CAP)
            self.assertLessEqual(sent_total, C.BUFFER_ORG_CAP)
            self.assertGreater(sent_total, 0)


if __name__ == "__main__":
    unittest.main()
