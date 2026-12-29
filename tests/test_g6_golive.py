"""AK-54: nothing posts until BOTH gates are open (the owner approved it, the book is live).
Buffer is always the in-memory mock here; nothing reaches a platform."""
import datetime as dt
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

import g6_fixtures as F  # noqa: F401  (sets sys.path)
import g6_coordinator as C
import g6_golive as G
import g6_publishers as P

NOW = dt.datetime(2026, 11, 16, 13, 0, tzinfo=dt.timezone.utc)   # 08:00 Toronto
SLUG = "cottagecore-kitchen"
LINK = "https://www.amazon.com/Cottagecore-Kitchen-Coloring-Adults-Seniors/dp/123456789X/ref=sr_1_1"


class FakeRun:
    def __init__(self, rc=0):
        self.calls, self.rc = [], rc

    def __call__(self, cmd, **kw):
        self.calls.append(cmd[2:])
        return type("R", (), {"returncode": self.rc, "stdout": "ok", "stderr": ""})()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = Path(self.tmp)
        F.make_book(self.root, slug=SLUG)
        book = self.root / "out" / SLUG
        os.rename(book, self.root / "out" / "tmpbook")
        book.mkdir()
        os.rename(self.root / "out" / "tmpbook", book / "marketing")
        self.mdir = book / "marketing"
        doc = F.copy_doc(self.mdir / "manifest.json")
        for i, p in enumerate(doc["posts"]):
            p["post_id"] = p["slot_id"]
            p["date"] = "2026-11-17" if i % 2 else "2026-11-18"
        (self.mdir / "posts").mkdir()
        (self.mdir / "posts" / "posts.json").write_text(json.dumps(doc), encoding="utf-8")
        self.posts = doc["posts"]
        (self.root / "data" / "needs").mkdir(parents=True)
        (self.root / "data" / "inbox").mkdir(parents=True)
        (self.root / "data" / "needs" / "g0_lead_session.json").write_text(json.dumps(
            [{"id": "g0_lead_session-book1-asin", "what": "paste link", "blocks": ["g6_coordinator"]}]))
        (self.root / "data" / "slot_ledger.jsonl").write_text(json.dumps(
            {"v": 1, "id": 1, "kind": "publish", "title": "Cottage Kitchen", "format": "paperback",
             "at": "2026-11-10T04:39:20Z", "recorded_at": "2026-11-10T04:39:20Z"}) + "\n")
        self.site = FakeRun()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def reply(self, need_id, text, done=True, at="2026-11-12T10:00:00Z"):
        with open(self.root / "data" / "inbox" / "replies.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"need_id": need_id, "at": at, "text": text, "done": done}) + "\n")

    def approve_week(self, at="2026-11-12T09:00:00Z"):
        self.reply(G.WEEK_NEED, "Approved the whole week", at=at)

    def go_live(self, at="2026-11-12T11:00:00Z"):
        self.reply("g0_lead_session-book1-asin", LINK, at=at)

    def daily(self, **kw):
        pubs = kw.pop("pubs", None) or P.Publishers({}, mock=True, channels={})
        rep, summ = G.daily(str(self.root), pubs, kw.pop("now", NOW), runner=self.site, **kw)
        st = json.loads((self.root / "data" / "state" / "g6_coordinator.json").read_text(encoding="utf-8"))
        needs = json.loads((self.root / "data" / "needs" / "g6_coordinator.json").read_text(encoding="utf-8"))
        return rep, summ, st, needs, pubs

    def ledger(self):
        recs, bad = C.read_ledger(str(self.root / "data" / "g6" / "post_ledger.jsonl"))
        self.assertEqual(bad, [])
        return recs


class LinkParsing(unittest.TestCase):
    def test_good_links_and_codes(self):
        self.assertEqual(G.parse_link(LINK)["asin"], "123456789X")              # paperback ASIN = ISBN-10
        self.assertEqual(G.parse_link(LINK)["url"], "https://www.amazon.com/dp/123456789X")
        self.assertEqual(G.parse_link("https://www.amazon.ca/dp/B0ABC12345?th=1")["url"],
                         "https://www.amazon.ca/dp/B0ABC12345")
        self.assertEqual(G.parse_link("here it is: https://amazon.co.uk/gp/product/B0ABC12345/")["asin"], "B0ABC12345")
        self.assertEqual(G.parse_link("ASIN B0ABC12345")["asin"], "B0ABC12345")

    def test_malformed_links_rejected(self):
        for text in ("i skipped this , no need to orde rpls", "https://amzn.to/3xYzAbc",
                     "https://www.amazon.com/s?k=cottagecore+kitchen", "978-1-23-456789-7",
                     "https://www.amazon.com/dp/1234567890",            # ISBN-10 checksum wrong
                     "https://www.amazon.evil.example/dp/B0ABC12345", "https://www.amazon.com/dp/B0ABCDEFGH",
                     "", None):
            self.assertFalse(G.parse_link(text)["ok"], text)


class Gates(Base):
    """The approval mechanics with the old owner-OK gate on (reviewer_config owner_ok_gate: true).
    AK-107 made "off" the default; GateOff below covers that."""

    def setUp(self):
        super().setUp()
        (self.root / "data" / "g6").mkdir(parents=True, exist_ok=True)
        (self.root / "data" / "g6" / "reviewer_config.json").write_text('{"owner_ok_gate": true}', encoding="utf-8")

    def test_unapproved_and_not_live_nothing_posts(self):
        rep, summ, st, needs, pubs = self.daily()
        self.assertEqual((rep["planned"], rep["sent"], self.ledger()), ([], [], {}))
        self.assertEqual(len(rep["held"]), len(self.posts))
        self.assertEqual(st["status"], "WAITING")
        self.assertIn("Waiting for Cottage Kitchen to go live (submitted to KDP 2026-11-10", st["reason"])
        self.assertIn("waiting for your approval of week 1", st["reason"])
        self.assertNotIn("is published", st["reason"])
        self.assertEqual(needs, [])          # the lead's link ask and the writer's week ask are open

    def test_approved_but_only_submitted_nothing_posts(self):
        self.approve_week()
        rep, summ, st, needs, pubs = self.daily()
        self.assertEqual((rep["planned"], rep["sent"]), ([], []))
        self.assertEqual(st["gates"]["waiting_on"], [f"{SLUG}:live"])
        self.assertTrue(st["reason"].startswith("Waiting for Cottage Kitchen to go live"))
        self.assertFalse((self.root / "out" / SLUG / "live.json").exists())

    def test_live_but_unapproved_nothing_posts(self):
        self.go_live()
        rep, summ, st, needs, pubs = self.daily()
        self.assertEqual((rep["planned"], rep["sent"]), ([], []))
        self.assertEqual(st["gates"]["waiting_on"], [f"{SLUG}:approval"])
        self.assertTrue(st["reason"].startswith("Waiting for your approval of week 1 of Cottage Kitchen (0 of"))

    def test_malformed_link_keeps_book_not_live_and_ask_open(self):
        self.approve_week()
        self.reply("g0_lead_session-book1-asin", "i skipped this , no need to orde rpls")
        rep, summ, st, needs, pubs = self.daily()
        self.assertEqual(rep["sent"], [])
        self.assertIn("has no Amazon link or ASIN in it", st["reason"])
        self.assertEqual([n["id"] for n in needs], [G.own_link_need(SLUG)])
        self.assertEqual(needs[0]["answer"]["verdict"], "unconfirmed")
        self.assertEqual(needs[0]["same_as"], "g0_lead_session-book1-asin")

    def test_link_pasted_and_week_approved_posts_and_stores_once(self):
        self.approve_week()
        self.go_live()
        rep, summ, st, needs, pubs = self.daily()
        self.assertTrue(rep["sent"])
        self.assertEqual(rep["held"], [])
        self.assertEqual(st["gates"]["waiting_on"], [])
        self.assertTrue(st["reason"].startswith("Posting 22 approved post(s)"))
        live = json.loads((self.root / "out" / SLUG / "live.json").read_text(encoding="utf-8"))
        self.assertEqual((live["asin"], live["url"]), ("123456789X", "https://www.amazon.com/dp/123456789X"))
        kit = live["steps"].pop("listing_kit")   # AK-95: this fixture has no final art, so the kit refuses
        self.assertTrue(kit == "ok" or kit.startswith("failed: "), kit)
        self.assertEqual(live["steps"], {"manifest": "ok", "sampler": "ok", "site": "deployed"})
        m = json.loads((self.mdir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["book"]["amazon_url"], live["url"])
        con = sqlite3.connect(self.root / "data" / "archive.db")
        self.assertEqual(con.execute("SELECT asin FROM our_titles").fetchall(), [("123456789X",)])
        con.close()
        # AK-114: add the book if the site lacks it, deploy, then a real fetch of the live page
        self.assertEqual(self.site.calls, [["add-book", SLUG, live["url"], "--root", str(self.root)],
                                           ["deploy", "--root", str(self.root)], ["verify-book", SLUG, live["url"]]])
        self.daily(now=NOW + dt.timedelta(days=1))          # second run: nothing redone
        self.assertEqual(len(self.site.calls), 3)
        self.assertEqual(json.loads((self.root / "out" / SLUG / "live.json").read_text())["recorded_at"],
                         live["recorded_at"])

    def test_failed_site_deploy_is_retried_next_run(self):
        self.go_live()
        self.site.rc = 1
        self.daily()
        self.assertTrue(json.loads((self.root / "out" / SLUG / "live.json").read_text())["steps"]["site"]
                        .startswith("failed at add-book"))
        self.site.rc = 0
        self.daily()
        self.assertEqual(json.loads((self.root / "out" / SLUG / "live.json").read_text())["steps"]["site"],
                         "deployed")

    def test_only_approved_posts_go_out(self):
        self.go_live()
        pid = next(p["post_id"] for p in self.posts if p["platform"] == "instagram")
        self.reply(G.WEEK_NEED, f"[{pid}] Approved", done=False)
        rep, summ, st, needs, pubs = self.daily()
        self.assertEqual([s["post_id"] for s in rep["sent"]], [pid])
        self.assertEqual(set(self.ledger()), {pid})
        self.assertIn("held for approval", st["reason"])

    def test_change_answer_holds_post_until_rewrite_is_approved(self):
        self.go_live()
        self.approve_week(at="2026-11-12T09:00:00Z")
        pid = next(p["post_id"] for p in self.posts if p["platform"] == "instagram")
        self.reply(G.WEEK_NEED, f"[{pid}] Change: say evening, not night", done=False, at="2026-11-12T12:00:00Z")
        rep, summ, st, needs, pubs = self.daily()
        self.assertNotIn(pid, self.ledger())
        cr = json.loads((self.root / "data" / "g6" / "change_requests.json").read_text(encoding="utf-8"))
        self.assertEqual([(r["post_id"], r["request"]) for r in cr["requests"]], [(pid, "say evening, not night")])
        self.assertIn("waiting for the rewrite", cr["requests"][0]["status"])
        # the rewrite: still held, now waiting for a fresh approval (this class runs the OLD owner-OK gate;
        # with the gate off, the default, AK-138 never says that: test_ak138_posts_flow)
        G.revise(str(self.root), SLUG, pid, "A slow evening page. Bold lines, no rush.", None,
                 NOW + dt.timedelta(hours=1))
        rep, *_ = self.daily(now=NOW + dt.timedelta(hours=2))
        self.assertNotIn(pid, self.ledger())
        held = {h["post_id"]: h["why"] for h in rep["held"]}
        self.assertIn("fresh approval", held[pid])
        self.reply(G.WEEK_NEED, f"[{pid}] Approved", done=False, at="2026-11-16T15:00:00Z")
        self.daily(now=NOW + dt.timedelta(hours=3))
        self.assertEqual(self.ledger()[pid]["text"], "A slow evening page. Bold lines, no rush.")

    def test_rewrite_with_health_claim_refused(self):
        pid = self.posts[0]["post_id"]
        with self.assertRaises(SystemExit):
            G.revise(str(self.root), SLUG, pid, "This page reduces anxiety.", None, NOW)

    def test_text_changed_after_approval_is_held(self):
        self.go_live()
        pid = next(p["post_id"] for p in self.posts if p["platform"] == "instagram")
        self.reply(G.WEEK_NEED, f"[{pid}] Approved", done=False)
        pause = self.root / "data" / "g6" / "PAUSE"
        pause.parent.mkdir(parents=True, exist_ok=True)
        pause.write_text("")
        self.daily()                     # approval seen and pinned to its text; paused, nothing sent
        pause.unlink()
        doc = json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))
        for p in doc["posts"]:
            if p["post_id"] == pid:
                p["text"] = "Different words she never saw."
        (self.mdir / "posts" / "posts.json").write_text(json.dumps(doc), encoding="utf-8")
        rep, *_ = self.daily()
        self.assertEqual(rep["sent"], [])
        self.assertIn("changed after you approved", {h["post_id"]: h["why"] for h in rep["held"]}[pid])

    def test_gate_closing_after_planning_stops_the_send(self):
        self.go_live()
        self.approve_week(at="2026-11-12T09:00:00Z")
        rep, *_ = self.daily(dry_run=False, now=NOW)
        planned_not_sent = [pid for pid, r in self.ledger().items() if r["status"] == "planned"]
        self.assertTrue(planned_not_sent)          # beyond the 72 h Buffer window
        pid = planned_not_sent[0]
        self.reply(G.WEEK_NEED, f"[{pid}] Change: no", done=False, at="2026-11-16T14:00:00Z")
        rep, *_ = self.daily(now=NOW + dt.timedelta(days=4))
        self.assertNotIn(pid, [s["post_id"] for s in rep["sent"]])
        self.assertNotEqual(self.ledger()[pid]["status"], "scheduled")

    def test_pause_file_stops_everything_with_both_gates_open(self):
        self.go_live()
        self.approve_week()
        (self.root / "data" / "g6").mkdir(parents=True, exist_ok=True)
        (self.root / "data" / "g6" / "PAUSE").write_text("")
        rep, summ, st, needs, pubs = self.daily()
        self.assertEqual(rep["sent"], [])
        self.assertEqual(pubs.buffer().posts_made, [])
        self.assertIn("PAUSE file present: nothing sent", rep["errors"])

    def test_final_posts_file_follows_revisions_while_posts_json_stays_as_written(self):
        # AK-77: posts.json went stale against what was really sent (13 Nov 2026)
        self.go_live()
        self.approve_week()
        self.daily()
        final = self.mdir / "posts" / "posts.final.json"
        before = json.loads(final.read_text(encoding="utf-8"))
        self.assertEqual(before["schema"], "g6.posts_final/v1")
        pid = next(p["post_id"] for p in self.posts if p["platform"] == "pinterest")
        original = (self.mdir / "posts" / "posts.json").read_text(encoding="utf-8")
        G.revise(str(self.root), SLUG, pid, "A corrected cozy page with bold lines.", None, NOW)
        self.daily(now=NOW + dt.timedelta(minutes=5))
        after = {p["post_id"]: p for p in json.loads(final.read_text(encoding="utf-8"))["posts"]}
        self.assertEqual(after[pid]["text"], "A corrected cozy page with bold lines.")
        self.assertTrue(after[pid]["revised_at"])
        self.assertEqual(len(after), len(self.posts))
        self.assertEqual((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"), original)

    def test_content_index_lists_everything_made_and_what_became_of_it(self):
        # the owner, 13 Nov 2026: "the dashboard should never miss any content"
        import g0_truth_auditor as T
        self.go_live()
        self.approve_week()
        rep, *_ = self.daily()
        idx = json.loads((self.root / "data" / "g6" / "content_index.json").read_text(encoding="utf-8"))
        self.assertEqual(idx["schema"], "g6.content_index/v1")
        book = idx["books"][0]
        man = json.loads((self.mdir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual({a["id"] for a in book["assets"]}, {a["variant_id"] for a in man["assets"]})   # nothing missing
        sent = {s["post_id"] for s in rep["sent"]}
        uses = [u for a in book["assets"] for u in a["uses"]]
        self.assertEqual(len(uses), len(self.posts))                                                  # every post appears once
        self.assertEqual({u["post_id"] for u in uses if u["status"] == "queued"}, sent)
        for a in book["assets"]:
            self.assertTrue(a["made_at"] and a["file"] and a["exists"], a["id"])
            self.assertIn(a["status"], ("posted", "queued", "planned", "drafted", "not used yet", "failed", "missed"))
        # a post confirmed sent, with its link, shows as posted with the link
        pid = sorted(sent)[0]
        C.append_event(str(self.root / "data" / "g6" / "post_ledger.jsonl"), pid, "sent", NOW,
                       sent_at="2026-11-16T14:01:00Z", post_url="https://example.test/pin/1")
        idx = G.content_index(str(self.root), NOW)
        u = next(u for a in idx["books"][0]["assets"] for u in a["uses"] if u["post_id"] == pid)
        self.assertEqual((u["status"], u["url"], u["sent_at"]), ("posted", "https://example.test/pin/1", "2026-11-16T14:01:00Z"))
        # the Truth Auditor: complete and fresh is clean ...
        now = dt.datetime.now(dt.timezone.utc)
        G.write_content_index(str(self.root), now)
        a = T.Audit(self.root, now, 0, None, None, None, None)
        a.run_check("content_index", a.check_content_index)
        self.assertEqual([f for f in a.findings if f["check"] == "content_index"], [])
        # ... an asset added without a rebuild is reported, and so is a missing or broken list
        man["assets"].append({"variant_id": "x:new:1", "path": "video/new.mp4", "type": "video_closeup"})
        (self.mdir / "manifest.json").write_text(json.dumps(man), encoding="utf-8")
        a = T.Audit(self.root, now, 0, None, None, None, None)
        a.run_check("content_index", a.check_content_index)
        self.assertTrue([f for f in a.findings if "x:new:1" in f["real"]])
        for bad in ("{oops", "[]"):
            (self.root / "data" / "g6" / "content_index.json").write_text(bad, encoding="utf-8")
            a = T.Audit(self.root, now, 0, None, None, None, None)
            a.run_check("content_index", a.check_content_index)
            self.assertTrue([f for f in a.findings if f["severity"] == "high"], bad)

    def test_content_index_survives_broken_files(self):
        (self.mdir / "posts" / "posts.json").write_text("{oops", encoding="utf-8")
        self.assertIsNotNone(G.write_content_index(str(self.root), NOW))
        (self.mdir / "manifest.json").write_text(json.dumps({"assets": [None, 3, {"path": 5}, {"path": "gone.mp4"}]}), encoding="utf-8")
        idx = G.content_index(str(self.root), NOW)
        self.assertTrue(all(not a["exists"] for b in idx["books"] for a in b["assets"]))
        with open(self.root / "data" / "g6" / "post_ledger.jsonl", "a", encoding="utf-8") as f:
            f.write("{broken\n")
        self.assertIsNotNone(G.write_content_index(str(self.root), NOW))

    def test_full_buffer_queue_sends_nothing_more(self):
        self.go_live()
        self.approve_week()
        lp = str(self.root / "data" / "g6" / "post_ledger.jsonl")
        for i in range(C.BUFFER_QUEUE_CAP):
            C.append_event(lp, f"other:{i}", "scheduled", NOW, platform="instagram", route="buffer",
                           variant_id=f"v{i}", dedupe_group=f"g{i}", visual_dhash="1234123412341234",
                           book_slug="other", due_at=P.now_iso(NOW + dt.timedelta(days=1, hours=i)))
        rep, summ, st, needs, pubs = self.daily()
        self.assertFalse([s for s in rep["sent"] if s["platform"] == "instagram"])
        # AK-72: the limit is held for the whole Buffer account (10 scheduled), so nothing more is
        # queued on any Buffer platform, and the run says so instead of failing
        self.assertFalse([s for s in rep["sent"] if s["platform"] in ("pinterest", "tiktok")])
        self.assertTrue(rep["queue_full"])
        self.assertEqual(rep["buffer_queue"]["scheduled"], C.BUFFER_ORG_CAP)
        self.assertGreater(rep["buffer_queue"]["waiting_for_room"], 0)
        self.assertFalse(rep["failed"])

    def test_tiktok_never_says_amazon_even_when_approved(self):
        doc = json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))
        for p in doc["posts"]:
            if p["platform"] == "tiktok":
                p["text"] = "Now available on Amazon!"
        (self.mdir / "posts" / "posts.json").write_text(json.dumps(doc), encoding="utf-8")
        self.go_live()
        self.approve_week()
        rep, *_ = self.daily()
        self.assertFalse([s for s in rep["sent"] if s["platform"] == "tiktok"])
        self.assertTrue([r for r in rep["rejected"] if "amazon" in r["why"].lower()])

    def test_week_approval_does_not_cover_later_weeks(self):
        doc = json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))
        doc["posts"][0]["date"] = "2026-11-30"
        (self.mdir / "posts" / "posts.json").write_text(json.dumps(doc), encoding="utf-8")
        self.go_live()
        self.approve_week()
        rep, *_ = self.daily()
        self.assertIn(doc["posts"][0]["post_id"], {h["post_id"] for h in rep["held"]})

    def test_quality_blocked_post_never_goes_out_even_approved(self):
        self.go_live()
        self.approve_week()
        pid = next(p["post_id"] for p in self.posts if p["platform"] == "instagram")
        (self.mdir / "posts" / "scores.json").write_text(json.dumps({"schema": "g6.post_scores/v1", "posts": [
            {"post_id": pid, "score": 12, "verdict": "BLOCKED", "blocked": ["same hook as last week"]}]}))
        rep, summ, st, *_ = self.daily()
        self.assertNotIn(pid, [s["post_id"] for s in rep["sent"]])
        self.assertIn("quality check: same hook", {h["post_id"]: h["why"] for h in rep["held"]}[pid])
        self.assertEqual(st["gates"]["books"][SLUG]["scores"], {pid: 12})

    def test_video_hands_assets_allowed(self):
        for plat in ("tiktok", "instagram", "youtube_shorts", "pinterest"):
            self.assertIn("video_hands", C.RULES[plat]["asset_types"])


class GateOff(Base):
    """AK-107 (the owner, 16 Nov: "nothing should wait for my approval"): with the default owner_ok_gate off,
    a live book's posts go out through the reviewer and the veto window without her approval; a book
    that is not live still posts nothing; PAUSE still stops everything."""

    def test_not_live_still_nothing_posts(self):
        rep, summ, st, needs, pubs = self.daily()
        self.assertEqual((rep["planned"], rep["sent"], self.ledger()), ([], [], {}))

    def test_live_unapproved_posts_go_through_the_reviewer_and_veto_window(self):
        self.go_live()
        rep, *_ = self.daily()
        self.assertTrue(rep["planned"])
        held = {h["post_id"]: h["why"] for h in rep["held"]}
        self.assertFalse(any("your approval" in w or "your OK" in w for w in held.values()), held)

    def test_paused_nothing_goes(self):
        self.go_live()
        pause = self.root / "data" / "g6" / "PAUSE"
        pause.parent.mkdir(parents=True, exist_ok=True)
        pause.write_text("")
        rep, *_ = self.daily()
        self.assertEqual(rep["sent"], [])

    def test_text_changed_after_approval_goes_to_the_reviewer_not_back_to_her(self):
        self.go_live()
        pid = next(p["post_id"] for p in self.posts if p["platform"] == "instagram")
        self.reply(G.WEEK_NEED, f"[{pid}] Approved", done=False)
        pause = self.root / "data" / "g6" / "PAUSE"
        pause.parent.mkdir(parents=True, exist_ok=True)
        pause.write_text("")
        self.daily()
        pause.unlink()
        doc = json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))
        for p in doc["posts"]:
            if p["post_id"] == pid:
                p["text"] = "Different words she never saw, about a slow evening page."
        (self.mdir / "posts" / "posts.json").write_text(json.dumps(doc), encoding="utf-8")
        rep, *_ = self.daily()
        why = {h["post_id"]: h["why"] for h in rep["held"]}.get(pid, "")
        self.assertNotIn("fresh approval", why)
        self.assertNotIn("changed after you approved", why)


class PerformanceReader(Base):
    """Lead's scope addition: the reader is a no-op until something posted; then it reads and
    asks the Creative Director for NEXT week's brief, once, near the end of the drafted week."""

    def brief(self):
        (self.mdir / "posts" / "brief.json").write_text(json.dumps({"schema": "g6.creative_brief/v1"}))

    def test_nothing_posted_is_an_honest_no_op(self):
        pubs = P.Publishers({}, channels={})              # live mode: any API call would fail
        res = G.perf_daily(str(self.root), pubs, NOW, runner=self.site)
        self.assertEqual((res["posted"], res["briefs"], self.site.calls), (0, [], []))
        st = json.loads((self.root / "data" / "state" / "g6_performance_reader.json").read_text())
        self.assertEqual(st["reason"], "Nothing posted yet, so nothing to read.")

    def posted(self):
        self.go_live()
        self.approve_week()
        self.daily()
        self.assertTrue([r for r in self.ledger().values() if r["status"] == "scheduled"])
        (self.root / "data" / "performance").mkdir(parents=True, exist_ok=True)
        (self.root / "data" / "performance" / "post_metrics.jsonl").write_text('{"x": 1}'+chr(10))
        self.brief()

    def writer(self, posts=None, rc=0):
        """A fake runner: the Director writes the brief file, the Writer writes week-<date>/posts.json."""
        calls = self.site.calls

        def run(cmd, **kw):
            calls.append(cmd[2:])
            if "--out" in cmd:                                  # Creative Director
                Path(cmd[cmd.index("--out") + 1]).write_text(json.dumps({"slots": [{"day": 1}]}))   # AK-180: an empty brief is skipped
            if "--out-dir" in cmd:                              # Content Writer
                d = Path(cmd[cmd.index("--out-dir") + 1])
                d.mkdir(parents=True, exist_ok=True)
                if posts is not None:
                    (d / "posts.json").write_text(json.dumps({"posts": posts}), encoding="utf-8")
            return type("R", (), {"returncode": rc, "stdout": "ok", "stderr": ""})()
        return run

    def new_posts(self):
        return [{"post_id": f"{SLUG}:pinterest:2026-11-18:{i:02d}", "platform": "pinterest", "date": "2026-11-18",
                 "asset_variant_id": f"{SLUG}:new:{i}", "title": "Cozy page", "text": "A cozy page.", "status": "draft"}
                for i in range(3)]

    def test_next_week_is_planned_and_drafted_once_and_existing_posts_are_untouched(self):
        self.posted()
        pubs = P.Publishers({}, mock=True, channels={})
        before = json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))["posts"]
        # live 12 Nov, first run 16 Nov: the drafted week ends Nov 17, so next week starts Nov 18
        res = G.perf_daily(str(self.root), pubs, NOW, runner=self.writer(self.new_posts()))
        self.assertEqual([b["start"] for b in res["briefs"]], ["2026-11-18"])
        self.assertEqual(res["briefs"][0]["drafts"]["added"], 3)                # AK-72: the plan became real drafts
        doc = json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["posts"][:len(before)], before)                    # week 1 exactly as it was
        self.assertEqual(len(doc["posts"]), len(before) + 3)
        self.assertEqual(doc["weeks"], ["2026-11-18"])
        self.assertTrue((self.mdir / "posts" / "brief-2026-11-18.json").exists())
        self.assertEqual(json.loads((self.mdir / "posts" / "brief.json").read_text())["schema"],
                         "g6.creative_brief/v1")                               # current week's brief untouched
        # next day: that week is drafted, so nothing is planned or added twice
        res = G.perf_daily(str(self.root), pubs, NOW + dt.timedelta(days=1), runner=self.writer(self.new_posts()))
        doc2 = json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))
        self.assertEqual(len(doc2["posts"]), len(before) + 3)
        self.assertFalse([b for b in res["briefs"] if b["start"] == "2026-11-18"])

    def test_a_week_that_was_planned_but_never_drafted_is_drafted_on_the_next_run(self):
        self.posted()
        pubs = P.Publishers({}, mock=True, channels={})
        n = len(json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))["posts"])
        for bad in (self.writer(None), self.writer([]), self.writer([None, {"no": "id"}]), self.writer(self.new_posts(), rc=2)):
            res = G.perf_daily(str(self.root), pubs, NOW, runner=bad)           # the writer fails in four ways
            self.assertFalse(res["briefs"][0]["drafts"]["ok"])
            self.assertEqual(len(json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))["posts"]), n)
        res = G.perf_daily(str(self.root), pubs, NOW + dt.timedelta(hours=3), runner=self.writer(self.new_posts()))
        self.assertEqual(res["briefs"][0]["drafts"]["added"], 3)                # retried, not stuck for ever

    def test_week_two_is_planned_even_with_no_engagement_numbers(self):
        self.posted()
        (self.root / "data" / "performance" / "post_metrics.jsonl").unlink()
        res = G.perf_daily(str(self.root), P.Publishers({}, mock=True, channels={}), NOW,
                           runner=self.writer(self.new_posts()))
        self.assertEqual(res["briefs"][0]["drafts"]["added"], 3)

    def test_no_brief_far_from_week_end(self):
        self.posted()
        res = G.perf_daily(str(self.root), P.Publishers({}, mock=True, channels={}),
                           NOW - dt.timedelta(days=9), runner=self.site)
        self.assertEqual(res["briefs"], [])


if __name__ == "__main__":
    unittest.main()


class LiveAnchor(Base):
    """Week 1 is dated from the day the book went live (live.json from KDP's email), once."""
    NOW13 = dt.datetime(2026, 11, 13, 12, 30, tzinfo=dt.timezone.utc)    # Fri 07:30 Toronto

    def write_live(self, since="2026-11-12T07:19:10Z", recorded_at="2026-11-12T12:57:52Z"):
        (self.root / "out" / SLUG / "live.json").write_text(json.dumps(
            {"schema": "g6.live/v1", "slug": SLUG, "title": "Cottagecore Kitchen", "asin": "B0HRDMV7R6",
             "url": "https://www.amazon.com/dp/B0HRDMV7R6", "since": since, "source": "g8_email_agent: test",
             "recorded_at": recorded_at, "steps": {}}), encoding="utf-8")

    def doc(self):
        return json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))

    def dates(self):
        return {p["post_id"]: p["date"] for p in self.doc()["posts"]}

    def test_live_json_moves_plan_to_day_after_live_keeping_spacing(self):
        before = self.dates()
        self.approve_week()
        self.write_live()
        rep, summ, st, needs, pubs = self.daily(now=self.NOW13)
        after = self.dates()
        self.assertEqual(set(after), set(before))                       # post_ids unchanged
        self.assertEqual(min(after.values()), "2026-11-13")             # live 12 Nov -> start 13 Nov
        d = lambda s: dt.date.fromisoformat(s)
        self.assertEqual({k: (d(before[k]) - d(after[k])).days for k in before}, {k: 4 for k in before})
        mark = self.doc()["rescheduled"]
        self.assertEqual((mark["live_day"], mark["live_day_from"], mark["shift_days"]), ("2026-11-12", "since", -4))
        self.assertTrue(rep["sent"])                                    # approvals survived the move
        self.assertEqual(rep["held"], [])
        self.assertTrue(all(C.local_date(r["due_at"]) >= dt.date(2026, 11, 13) for r in self.ledger().values()))
        self.daily(now=self.NOW13 + dt.timedelta(days=1))               # never moved twice
        self.assertEqual(self.dates(), after)

    def test_missing_live_json_moves_nothing_and_posts_nothing(self):
        before = self.dates()
        self.approve_week()
        rep, *_ = self.daily(now=self.NOW13)
        self.assertEqual(self.dates(), before)
        self.assertNotIn("rescheduled", self.doc())
        self.assertFalse(rep["sent"])

    def test_bad_since_falls_back_to_recorded_at(self):
        self.write_live(since="not-a-date", recorded_at="2026-11-12T20:00:00Z")
        self.daily(now=self.NOW13)
        mark = self.doc()["rescheduled"]
        self.assertEqual((mark["live_day_from"], mark["start"]), ("recorded_at", "2026-11-13"))

    def test_no_usable_date_at_all_uses_first_seen_day(self):
        self.write_live(since="", recorded_at="garbage")
        self.daily(now=self.NOW13)
        mark = self.doc()["rescheduled"]
        self.assertEqual((mark["live_day_from"], mark["live_day"], mark["start"]),
                         ("first seen live", "2026-11-13", "2026-11-14"))

    def test_naive_timestamp_is_not_trusted(self):
        self.write_live(since="2026-11-12T07:19:10", recorded_at="2026-11-12T12:57:52Z")
        self.daily(now=self.NOW13)
        self.assertEqual(self.doc()["rescheduled"]["live_day_from"], "recorded_at")

    def test_live_noticed_late_starts_today_not_in_the_past(self):
        self.write_live(since="2026-11-01T15:00:00Z")
        self.daily(now=self.NOW13)
        self.assertEqual(min(self.dates().values()), "2026-11-13")

    def test_dry_run_shows_the_move_but_writes_nothing(self):
        before = self.dates()
        self.approve_week()
        self.write_live()
        pubs = P.Publishers({}, mock=True, channels={})
        rep, _ = G.daily(str(self.root), pubs, self.NOW13, dry_run=True, runner=self.site)
        self.assertEqual(self.dates(), before)
        self.assertTrue(rep["planned"])
        self.assertTrue(all(C.local_date(e["due_at"]) < dt.date(2026, 11, 17) for e in rep["planned"]
                            if e["due_at"][:10] == "2026-11-13"))

    def test_already_rescheduled_or_started_plan_is_never_moved(self):
        doc = self.doc()
        doc["rescheduled"] = {"by": "AK-54 by hand"}
        (self.mdir / "posts" / "posts.json").write_text(json.dumps(doc), encoding="utf-8")
        before = self.dates()
        self.write_live()
        self.daily(now=self.NOW13)
        self.assertEqual(self.dates(), before)

    def test_plan_with_posts_in_ledger_is_never_moved(self):
        led = self.root / "data" / "g6" / "post_ledger.jsonl"
        led.parent.mkdir(parents=True, exist_ok=True)
        led.write_text(json.dumps({"schema": C.LEDGER_SCHEMA, "post_id": self.posts[0]["post_id"],
                                   "event": "planned", "at": "2026-11-12T00:00:00Z", "book_slug": SLUG,
                                   "platform": "pinterest", "due_at": "2026-11-17T14:00:00Z"}) + "\n")
        before = self.dates()
        self.write_live()
        self.daily(now=self.NOW13)
        self.assertEqual(self.dates(), before)

    def test_bad_post_date_leaves_plan_as_drafted(self):
        doc = self.doc()
        doc["posts"][0]["date"] = "17/11/2026"
        (self.mdir / "posts" / "posts.json").write_text(json.dumps(doc), encoding="utf-8")
        self.write_live()
        self.daily(now=self.NOW13)
        self.assertNotIn("rescheduled", self.doc())

    def test_same_day_evening_run_starts_tomorrow_not_tonight(self):
        self.approve_week()
        self.write_live()                                               # email 12 Nov 02:19 Toronto
        rep, *_ = self.daily(now=dt.datetime(2026, 11, 12, 23, 30, tzinfo=dt.timezone.utc))  # 18:30 run
        self.assertEqual(min(self.dates().values()), "2026-11-13")
        self.assertTrue(rep["planned"])
        self.assertTrue(all(C.local_date(r["due_at"]) >= dt.date(2026, 11, 13) for r in self.ledger().values()))
