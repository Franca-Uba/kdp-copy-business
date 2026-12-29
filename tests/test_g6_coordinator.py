"""Tests for tools/agents/g6_coordinator.py (AK-37), good and deliberately broken input.

    python -m unittest tests/test_g6_coordinator.py -v
"""
import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import g6_fixtures as F
import g6_coordinator as C
import g6_publishers as P

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 9, 11, 0, tzinfo=UTC)   # 06:00 Toronto, Monday


def mock_pubs(env=None, **kw):
    return P.Publishers(env or {}, mock=True, channels=F.CHANNELS, **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.manifest = F.make_book(self.root)
        self.ledger = self.root / "data" / "g6" / "post_ledger.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def write_copy(self, doc, name="post_copy.json"):
        p = self.manifest.parent / name
        p.write_text(json.dumps(doc), encoding="utf-8")
        return str(p)

    def run_(self, copy=None, pubs=None, now=NOW, **kw):
        copy = copy or self.write_copy(F.copy_doc(self.manifest))
        return C.run(str(self.root), [str(self.manifest)], [copy], now, pubs or mock_pubs(), **kw)

    def events(self):
        return [json.loads(l) for l in self.ledger.read_text(encoding="utf-8").splitlines() if l.strip()]


class Pacing(Base):
    def test_pinterest_three_a_day_spread_out(self):
        rep = self.run_()
        self.assertEqual(rep["result"], "OK", rep["errors"])
        pins = [p for p in rep["planned"] if p["platform"] == "pinterest"]
        by_day = {}
        for p in pins:
            by_day.setdefault(C.local_date(p["due_at"]), []).append(p["due_at"])
        for day, times in by_day.items():
            self.assertLessEqual(len(times), 3, day)
            ts = sorted(dt.datetime.fromisoformat(t.replace("Z", "+00:00")) for t in times)
            for a, b in zip(ts, ts[1:]):
                self.assertGreaterEqual((b - a).total_seconds(), 2 * 3600)
            for t in ts:
                loc = t.astimezone(C.TZ)
                self.assertTrue(8 <= loc.hour <= 21, loc)

    def test_one_video_a_day_on_short_platforms(self):
        rep = self.run_()
        for plat in ("tiktok", "instagram", "youtube_shorts"):
            days = [C.local_date(p["due_at"]) for p in rep["planned"] if p["platform"] == plat]
            self.assertEqual(len(days), len(set(days)), plat)
            self.assertTrue(days, plat)

    def test_never_too_close_to_now(self):
        late = dt.datetime(2026, 11, 9, 16, 50, tzinfo=UTC)  # 11:50 Toronto: 09:00 and 12:00 gone
        rep = self.run_(now=late)
        for p in rep["planned"]:
            self.assertGreater(p["due_at"], P.now_iso(late + dt.timedelta(minutes=C.LEAD_MIN - 1)))

    def test_burst_to_five_only_with_deep_backlog(self):
        hashes = [f"{i:016x}" for i in range(0)]  # build a book of 24 very different pins
        hashes = [format((0x9E3779B97F4A7C15 * (i + 1)) & (2 ** 64 - 1), "016x") for i in range(24)]
        F.make_book(self.root, slug="big-book", hashes=hashes)
        big = self.root / "out" / "big-book" / "manifest.json"
        m = json.loads(big.read_text())
        for a in m["assets"]:
            a["platforms"] = ["pinterest"]
        big.write_text(json.dumps(m))
        rep = C.run(str(self.root), [str(big)], [None], NOW, mock_pubs(), from_manifest=True)
        per_day = {}
        for p in rep["planned"]:
            per_day[C.local_date(p["due_at"])] = per_day.get(C.local_date(p["due_at"]), 0) + 1
        self.assertGreater(max(per_day.values()), 3)
        self.assertLessEqual(max(per_day.values()), 5)


class Duplicates(Base):
    def test_near_identical_pins_are_refused(self):
        hashes = list(F.PIN_HASHES)
        hashes[1] = "0000000000000001"  # 1 bit from pin 0
        F.make_book(self.root, slug="dupe-book", hashes=hashes)
        d = self.root / "out" / "dupe-book" / "manifest.json"
        rep = C.run(str(self.root), [str(d)], [None], NOW, mock_pubs(), from_manifest=True)
        planned_pins = {p["post_id"] for p in rep["planned"] if p["platform"] == "pinterest"}
        self.assertFalse(any("t0" in p for p in planned_pins) and any("t1" in p for p in planned_pins))
        self.assertTrue(any("near-identical" in d_["why"] for d_ in rep["deferred"]), rep["deferred"])

    def test_same_asset_never_twice_on_a_platform_across_runs(self):
        self.run_()
        # second book copy points at the SAME assets under new slot ids
        doc = F.copy_doc(self.manifest)
        for p in doc["posts"]:
            p["slot_id"] += ":again"
        rep = self.run_(copy=self.write_copy(doc, "again.json"),
                        now=NOW + dt.timedelta(days=1))
        self.assertFalse([p for p in rep["planned"] if p["post_id"].endswith(":again")])

    def test_same_design_not_within_three_days(self):
        rep = self.run_()
        led, _ = C.read_ledger(str(self.ledger))
        for plat in C.RULES:
            rows = [r for r in led.values() if r["platform"] == plat]
            for a in rows:
                for b in rows:
                    if a is not b and a["dedupe_group"] == b["dedupe_group"]:
                        gap = abs((C.local_date(a["due_at"]) - C.local_date(b["due_at"])).days)
                        self.assertGreaterEqual(gap, 3)

    def test_rerun_is_idempotent(self):
        self.run_()
        n1 = len(self.events())
        rep = self.run_()
        self.assertEqual(rep["planned"], [])
        self.assertEqual(rep["sent"], [])
        self.assertEqual(len(self.events()), n1)


class CopyRules(Base):
    def one(self, **post):
        base = F.copy_doc(self.manifest)["posts"]
        target = [p for p in base if p["platform"] == post.get("platform", "pinterest")][0]
        target.update(post)
        return self.write_copy({"posts": [target]})

    def why(self, rep):
        return " | ".join(r["why"] for r in rep["rejected"])

    def test_health_claim_rejected(self):
        rep = self.run_(copy=self.one(text="This book reduces anxiety and is therapeutic."))
        self.assertFalse(rep["planned"])
        self.assertIn("health claim", self.why(rep))

    def test_amazon_banned_on_tiktok_only(self):
        rep = self.run_(copy=self.one(platform="tiktok", text="Available on Amazon now"))
        self.assertIn("not allowed on tiktok", self.why(rep))
        rep2 = self.run_(copy=self.one(platform="pinterest", text="Find it on Amazon", slot_id="x2"))
        self.assertFalse(rep2["rejected"], rep2["rejected"])

    def test_competitor_name_rejected(self):
        rep = self.run_(copy=self.one(text="Like Coco Wyo but cozier"))
        self.assertIn("not allowed", self.why(rep))

    def test_wrong_schema_unknown_platform_missing_asset_duplicate_id(self):
        posts = F.copy_doc(self.manifest)["posts"][:4]
        posts[0]["schema"] = "g6.post_copy/v0"
        posts[1]["platform"] = "myspace"
        posts[2]["asset_variant_id"] = "nope"
        posts.append(dict(posts[3]))           # duplicate of a valid item
        posts.append("not a dict")
        rep = self.run_(copy=self.write_copy({"posts": posts}))
        w = self.why(rep)
        for s in ("schema", "unknown platform", "not in manifest", "item is not an object",
                  "duplicate slot_id"):
            self.assertIn(s, w)
        self.assertEqual([p["post_id"] for p in rep["planned"]], [posts[3]["slot_id"]])

    def test_pin_asset_on_tiktok_rejected(self):
        posts = F.copy_doc(self.manifest)["posts"]
        pin = [p for p in posts if p["platform"] == "pinterest" and "pin" in p["asset_variant_id"]][0]
        pin["platform"] = "tiktok"
        rep = self.run_(copy=self.write_copy({"posts": [pin]}))
        self.assertIn("not made for tiktok", self.why(rep))

    def test_horizontal_or_long_video_not_a_short(self):
        m = json.loads(self.manifest.read_text())
        for a in m["assets"]:
            if a["type"] == "video_timelapse":
                a["width"], a["height"], a["duration_s"] = 1920, 1080, 400
        self.manifest.write_text(json.dumps(m))
        rep = self.run_(copy=self.one(platform="youtube_shorts"))
        self.assertIn("not vertical", self.why(rep))
        self.assertIn("over 180s", self.why(rep))

    def test_overlong_and_missing_title(self):
        rep = self.run_(copy=self.one(title="", text="x" * 900))
        w = self.why(rep)
        self.assertIn("missing title", w)
        self.assertIn(f"over {C.RULES['pinterest']['text_max']}", w)     # AK-107: Buffer's 500, with margin

    def test_guard_unavailable_fails_closed(self):
        with mock.patch.object(C, "_medical", side_effect=C.GuardUnavailable("no list")):
            rep = self.run_()
        self.assertEqual(rep["result"], "FAILED")
        self.assertEqual(rep["planned"], [])

    def test_bad_date_rejected_and_earliest_respected(self):
        rep = self.run_(copy=self.one(date="soon"))
        self.assertTrue(rep["rejected"])
        rep = self.run_(copy=self.one(date="2026-11-12", slot_id="later"))
        self.assertEqual(C.local_date(rep["planned"][0]["due_at"]), dt.date(2026, 11, 12))


class Ak36Format(Base):
    """The Content Writer's posts.json shape (AK-36, agreed 2026-11-08)."""

    def test_blocked_items_skipped(self):
        doc = F.copy_doc(self.manifest)
        doc["posts"][0]["status"] = "blocked"
        doc["posts"][1]["status"] = "draft"
        rep = self.run_(copy=self.write_copy(doc))
        self.assertTrue(any("blocked" in r["why"] and r["post_id"] == doc["posts"][0]["slot_id"]
                            for r in rep["rejected"]))
        self.assertIn(doc["posts"][1]["slot_id"], [p["post_id"] for p in rep["planned"]])

    def test_nested_copy_and_extra_fields_carried(self):
        doc = F.copy_doc(self.manifest)
        tk = [p for p in doc["posts"] if p["platform"] == "tiktok"][0]
        tk["copy"] = {"text": tk.pop("text"), "title": tk.pop("title")}
        tk.update(commercial_disclosure="your_brand", board=None, link=None, hook_type="question",
                  checks={"ok": True}, angle_version="v1")
        rep = self.run_(copy=self.write_copy({"posts": [tk]}))
        self.assertEqual(rep["rejected"], [])
        led, _ = C.read_ledger(str(self.ledger))
        self.assertEqual(led[tk["slot_id"]]["commercial_disclosure"], "your_brand")
        self.assertTrue(led[tk["slot_id"]]["text"])

    def test_tiktok_hashtag_limit(self):
        doc = F.copy_doc(self.manifest)
        tk = [p for p in doc["posts"] if p["platform"] == "tiktok"][0]
        tk["text"] = "Cozy page #a #b #c"
        tk["hashtags"] = ["d", "#e", "f"]
        rep = self.run_(copy=self.write_copy({"posts": [tk]}))
        self.assertIn("allows 5", rep["rejected"][0]["why"])

    def test_same_tags_in_text_and_list_count_once_and_list_not_appended(self):
        doc = F.copy_doc(self.manifest)
        tk = [p for p in doc["posts"] if p["platform"] == "tiktok"][0]
        tk["text"] = "Cozy page #cozy #ColoringBook #slowliving #teatime #craft"
        tk["hashtags"] = ["cozy", "#coloringbook", "slowliving", "teatime", "craft"]
        pubs = mock_pubs()
        rep = self.run_(copy=self.write_copy({"posts": [tk]}), pubs=pubs)
        self.assertEqual(rep["rejected"], [])
        sent = [p for p in pubs.buffer().posts_made if p["channelId"] == "chT"]
        self.assertEqual(sent[0]["text"], tk["text"])   # caption exactly as written

    def test_skip_platform_switch(self):
        rep = self.run_(pubs=mock_pubs(env={"G6_SKIP_PLATFORMS": "tiktok"}))
        self.assertFalse([p for p in rep["planned"] if p["platform"] == "tiktok"])
        self.assertTrue(any("switched off" in r["why"] for r in rep["rejected"]))

    def test_tiktok_sent_as_reminder_in_mock(self):
        pubs = mock_pubs()
        self.run_(pubs=pubs)
        tks = [p for p in pubs.buffer().posts_made if p["channelId"] == "chT"]
        self.assertTrue(tks)
        self.assertTrue(all(p["schedulingType"] == "notification" for p in tks))


class BrokenFiles(Base):
    def test_missing_and_corrupt_manifest(self):
        rep = C.run(str(self.root), [str(self.root / "nope.json")], [None], NOW, mock_pubs(),
                    from_manifest=True)
        self.assertIn("not found", rep["errors"][0])
        bad = self.root / "bad.json"
        bad.write_text("{not json")
        rep = C.run(str(self.root), [str(bad)], [None], NOW, mock_pubs(), from_manifest=True)
        self.assertIn("unreadable", rep["errors"][0])
        bad.write_text(json.dumps({"book": {"slug": "Bad Slug!"}, "assets": [{"path": "x"}]}))
        rep = C.run(str(self.root), [str(bad)], [None], NOW, mock_pubs(), from_manifest=True)
        self.assertTrue(any("slug invalid" in e for e in rep["errors"]))
        self.assertEqual(rep["planned"], [])

    def test_copy_file_wrong_shape(self):
        rep = self.run_(copy=self.write_copy({"posts": "nope"}))
        self.assertEqual(rep["planned"], [])
        self.assertTrue(rep["rejected"])

    def test_corrupt_ledger_blocks_sending_but_not_planning(self):
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.ledger.write_text("{garbage\n", encoding="utf-8")
        rep = self.run_(now=NOW)
        self.assertEqual(rep["sent"], [])
        self.assertTrue(any("sending is blocked" in e for e in rep["errors"]))
        st = C.write_state(str(self.root), rep, mock_pubs(), NOW)
        self.assertEqual(st["status"], "PARTLY BUILT")
        needs = json.loads((self.root / "data" / "needs" / "g6_coordinator.json").read_text())
        self.assertTrue(any(n["id"].endswith("ledger") for n in needs))

    def test_state_file_is_valid_contract(self):
        rep = self.run_()
        st = C.write_state(str(self.root), rep, mock_pubs(), NOW)
        for k in ("agent_id", "name", "group", "kind", "status", "reason", "ticket", "last_run",
                  "last_result", "inputs", "outputs", "metrics", "quality", "honesty"):
            self.assertIn(k, st)
        self.assertEqual(st["honesty"], "simulated")
        self.assertIn(st["status"], ("LIVE", "PARTLY BUILT", "WAITING", "BEING BUILT", "NOT BUILT YET"))
        self.assertTrue(all(isinstance(v, (int, float)) for v in st["metrics"].values()))


class Sending(Base):
    def test_mock_sends_within_window_only(self):
        rep = self.run_()
        self.assertTrue(rep["sent"])
        for s in rep["sent"]:
            due = dt.datetime.fromisoformat(s["due_at"].replace("Z", "+00:00"))
            self.assertLessEqual(due - NOW, dt.timedelta(hours=72))
        yt = [s for s in rep["sent"] if s["platform"] == "youtube_shorts"]
        for s in yt:
            due = dt.datetime.fromisoformat(s["due_at"].replace("Z", "+00:00"))
            self.assertLessEqual(due - NOW, dt.timedelta(hours=24))

    def test_sending_written_before_api_call(self):
        seen = []
        pubs = mock_pubs()
        orig = pubs.publish

        def spy(entry):
            evs = [e for e in self.events() if e["post_id"] == entry["post_id"]]
            seen.append(evs[-1]["event"])
            return orig(entry)
        pubs.publish = spy
        self.run_(pubs=pubs)
        self.assertTrue(seen)
        self.assertTrue(all(s == "sending" for s in seen))

    def test_crash_mid_send_is_reconciled_not_resent(self):
        pubs = mock_pubs()
        self.run_(pubs=pubs)
        sent_before = len(pubs.buffer().posts_made)
        # simulate: last post's "scheduled" never got written (crash after API call)
        evs = self.events()
        last = [i for i, e in enumerate(evs) if e["event"] == "scheduled" and e.get("channel_id")][-1]
        pid = evs[last]["post_id"]
        del evs[last]
        self.ledger.write_text("".join(json.dumps(e) + "\n" for e in evs), encoding="utf-8")
        rep = self.run_(pubs=pubs)
        self.assertEqual(len(pubs.buffer().posts_made), sent_before)   # no double post
        led, _ = C.read_ledger(str(self.ledger))
        self.assertEqual(led[pid]["status"], "scheduled")
        self.assertEqual(rep["result"], "OK", rep)

    def test_crash_before_reaching_platform_is_replanned(self):
        pubs = mock_pubs()
        self.run_(pubs=pubs)
        evs = self.events()
        idx = [i for i, e in enumerate(evs) if e["event"] == "scheduled" and e.get("channel_id")][-1]
        pid = evs[idx]["post_id"]
        del evs[idx]
        self.ledger.write_text("".join(json.dumps(e) + "\n" for e in evs), encoding="utf-8")
        fresh = mock_pubs()   # platform never got it
        self.run_(pubs=fresh)
        led, _ = C.read_ledger(str(self.ledger))
        self.assertIn(led[pid]["status"], ("planned", "scheduled"))   # re-planned, not lost

    def test_limit_error_halts_only_that_platform(self):
        buf = P.MockBuffer(fail={"pinterest": P.PublishError("limit_reached", "Buffer: limit reached")})
        pubs = mock_pubs(buffer=buf)
        rep = self.run_(pubs=pubs)
        halts = C.read_halts(str(self.root))
        self.assertIn("pinterest", halts)
        self.assertTrue([s for s in rep["sent"] if s["platform"] == "tiktok"])
        self.assertFalse([s for s in rep["sent"] if s["platform"] == "pinterest"])
        C.write_state(str(self.root), rep, pubs, NOW)
        needs = json.loads((self.root / "data" / "needs" / "g6_coordinator.json").read_text())
        self.assertTrue(any(n["id"] == "g6_coordinator-halt-pinterest" for n in needs))
        # next day: still halted, nothing new on pinterest
        rep2 = self.run_(pubs=mock_pubs(), now=NOW + dt.timedelta(days=1))
        self.assertFalse([p for p in rep2["planned"] + rep2["sent"] if p["platform"] == "pinterest"])
        self.assertEqual(C.main(["clear-halt", "pinterest", "--root", str(self.root)]), 0)
        self.assertNotIn("pinterest", C.read_halts(str(self.root)))

    def test_rejected_post_marked_failed_not_retried(self):
        buf = P.MockBuffer(fail={"tiktok": P.PublishError("rejected", "Buffer: bad caption")})
        rep = self.run_(pubs=mock_pubs(buffer=buf))
        fails = [f for f in rep["failed"] if f["kind"] == "rejected"]
        self.assertTrue(fails)
        rep2 = self.run_(pubs=mock_pubs(), now=NOW + dt.timedelta(hours=1))
        self.assertNotIn(fails[0]["post_id"], [s["post_id"] for s in rep2["sent"]])

    def test_transient_error_stops_route_and_marks_uncertain(self):
        buf = P.MockBuffer(fail={"pinterest": P.PublishError("transient", "network")})
        rep = self.run_(pubs=mock_pubs(buffer=buf))
        self.assertTrue(rep["uncertain"])
        self.assertFalse(C.read_halts(str(self.root)))

    def test_pause_file_stops_everything(self):
        (self.root / "data" / "g6").mkdir(parents=True, exist_ok=True)
        (self.root / "data" / "g6" / "PAUSE").write_text("")
        rep = self.run_()
        self.assertTrue(rep["paused"])
        self.assertEqual(rep["sent"], [])

    def test_buffer_queue_cap(self):
        pubs = mock_pubs()
        with mock.patch.object(C, "BUFFER_QUEUE_CAP", 1):
            rep = self.run_(pubs=pubs)
        per = {}
        for s in rep["sent"]:
            if s["platform"] != "youtube_shorts":
                per[s["platform"]] = per.get(s["platform"], 0) + 1
        self.assertTrue(all(v <= 1 for v in per.values()), per)

    def test_dry_run_writes_nothing(self):
        rep = self.run_(dry_run=True)
        self.assertTrue(rep["planned"])
        self.assertFalse(self.ledger.exists())

    def test_account_boundary_nothing_sent_without_credentials(self):
        pubs = P.Publishers({}, mock=False, channels={})
        rep = self.run_(pubs=pubs)
        self.assertEqual(rep["sent"], [])
        self.assertTrue(rep["planned"])
        st = C.write_state(str(self.root), rep, pubs, NOW)
        self.assertEqual(st["status"], "WAITING")
        self.assertEqual(st["honesty"], "simulated")
        # a week later the stale plan expires and is re-planned, not lost
        rep2 = self.run_(pubs=pubs, now=NOW + dt.timedelta(days=8))
        self.assertTrue(rep2["expired"])
        self.assertTrue(rep2["planned"])


class RssRoute(Base):
    def test_rss_releases_only_due_items_and_feed_lists_only_those(self):
        env = {"G6_PINTEREST_ROUTE": "rss", "G6_SITE_BASE_URL": "https://kdp-test.pages.dev"}
        pubs = mock_pubs(env=env)
        rep = self.run_(pubs=pubs)
        today = NOW.astimezone(C.TZ).date()
        rel = set(rep["released"])
        pins_today = {p["post_id"] for p in rep["planned"]
                      if p["platform"] == "pinterest" and C.local_date(p["due_at"]) == today}
        self.assertEqual(rel, pins_today)
        self.assertLessEqual(len(rel), C.RULES["pinterest"]["max_per_day"])
        books = {"cottage-kitchen": {"title": "Cottage Kitchen", "dir": str(self.manifest.parent)}}
        site = self.root / "site"
        res = C.build_site_from_ledger(str(self.root), str(site), env, books)
        self.assertEqual(res["rss_items"], len(rel))
        feed = (site / "feed.xml").read_text(encoding="utf-8")
        import xml.etree.ElementTree as ET
        items = ET.fromstring(feed).findall("./channel/item")
        self.assertEqual(len(items), len(rel))
        for it in items:
            self.assertTrue(it.findtext("link").startswith("https://kdp-test.pages.dev/"))
        self.assertTrue((site / "books" / "cottage-kitchen" / "index.html").exists())
        # a later run on the same day releases nothing new
        rep2 = self.run_(pubs=pubs, now=NOW + dt.timedelta(hours=2))
        self.assertEqual(rep2["released"], [])

    def test_pin_never_goes_by_both_routes(self):
        rep = self.run_(pubs=mock_pubs(env={"G6_PINTEREST_ROUTE": "rss",
                                             "G6_SITE_BASE_URL": "https://kdp-test.pages.dev"}))
        pin_sent = [s for s in rep["sent"] if s["platform"] == "pinterest"]
        self.assertEqual(pin_sent, [])


class ReadyPubs:
    """Accounts connected (3 of 4), not a mock: what g6_publishers status reported 2026-11-09."""
    mock = False

    def readiness(self):
        return {"pinterest": (True, "ok"), "instagram": (True, "ok"), "tiktok": (True, "ok"),
                "youtube_shorts": (False, "no OAuth")}


class StatusFromFacts(Base):
    """AK-48: the coordinator's reason comes from readiness + slot ledger, not build-time text."""

    def slot_ledger(self, text):
        p = self.root / "data" / "slot_ledger.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def test_accounts_ready_no_book_says_waiting_for_live_book(self):
        st = C.write_state(str(self.root), None, ReadyPubs(), NOW)
        self.assertEqual(st["status"], "WAITING")
        self.assertIn("waiting for a live book", st["reason"])
        self.assertIn("3 of 4", st["reason"])
        self.assertNotIn("until your accounts are connected", st["reason"])

    def test_published_book_named(self):
        self.slot_ledger(json.dumps({"id": 1, "kind": "publish", "title": "Cottagecore Kitchen",
                                     "format": "paperback", "at": "2026-11-12T00:00:00Z"}) + "\n")
        self.assertEqual(C.published_books(str(self.root)), (["Cottagecore Kitchen"], None))
        st = C.write_state(str(self.root), None, ReadyPubs(), NOW)
        # AK-54: a KDP submission is not live
        self.assertIn("Cottagecore Kitchen is submitted to KDP; waiting for it to go live", st["reason"])
        self.assertNotIn("is published", st["reason"])
        self.assertEqual(st["metrics"]["books_submitted"], 1)

    def test_corrupt_slot_ledger_is_said_not_hidden(self):
        self.slot_ledger("{garbage\n")
        st = C.write_state(str(self.root), None, ReadyPubs(), NOW)
        self.assertEqual(st["status"], "WAITING")
        self.assertIn("slot ledger unreadable", st["reason"])

    def test_no_accounts_still_says_connect(self):
        st = C.write_state(str(self.root), None, P.Publishers({}, mock=False, channels={}), NOW)
        self.assertIn("until your accounts are connected", st["reason"])

    def test_mock_never_claims_posting(self):
        st = C.write_state(str(self.root), None, mock_pubs(), NOW)
        self.assertEqual(st["status"], "WAITING")
        self.assertIn("mock", st["reason"])


if __name__ == "__main__":
    unittest.main()
