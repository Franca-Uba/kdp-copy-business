"""Tests for the G6 Trend Scout (AK-100): broken and hostile input first. No network.

    python -m unittest tests/test_g6_trend_scout.py -v
"""
import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tools" / "agents"))
import g6_creative_director as D  # noqa: E402
import g6_creative_intel as I  # noqa: E402
import g6_trend_scout as T  # noqa: E402
import trend_fake as F  # noqa: E402
from test_g6_creative_director import CONCEPT, manifest  # noqa: E402

NOW = dt.datetime(2026, 11, 17, 12, tzinfo=dt.timezone.utc)
PHRASES = ["coloring videos", "color with me", "coloring asmr", "satisfying coloring", "cozy coloring",
           "coloring book"]
HOSTILE = ["bluey", "posca", "ohuhu", "disney", "anxiety", "therapy", "sparklechan", "inkymoon",
           "grandma", "kuromi"]


def v(i, title, channel="Chan%d", views=2_000_000, secs=40, days=8, desc="", phrases=None):
    return {"id": f"vid{i:05d}xx", "title": title, "channel": channel % i if "%d" in channel else channel,
            "views": views, "secs": secs, "days": days, "desc": desc, "phrases": phrases or PHRASES}


def good_rows():
    rows = []
    for i in range(12):
        rows.append(v(i, f"Cozy coloring with me, satisfying markers #coloringasmr #{i}", days=5 + i % 5,
                      desc="link in bio for the pages #asmr"))
    for i in range(12, 20):
        rows.append(v(i, "Which colour would you pick? satisfying coloring asmr", days=100, views=40_000_000))
    for i in range(20, 26):
        rows.append(v(i, "Christmas coloring book gift, cozy coloring #christmas", days=6, desc="comment XMAS for the link"))
    # hostile: brands, characters, creators, medical claims, a person on camera, emoji, another language
    for i in range(26, 32):
        rows.append(v(i, "Bluey coloring with Posca markers #ohuhu #disney", channel="SparkleChan", days=4))
    for i in range(32, 36):
        rows.append(v(i, "Coloring reduces anxiety, coloring therapy that heals", channel="InkyMoon", days=4))
    for i in range(36, 40):
        rows.append(v(i, "Grandma coloring prank on my mom", days=3))
    for i in range(40, 44):
        rows.append(v(i, "🌈🎨✨🖍️ ✨✨ 🎄", days=3))
        rows.append(v(i + 100, "Colorear mandalas relajante para adultos 🎨 ぬりえ", days=3))
    rows.append(v(50, "Kuromi kids coloring for toddlers learn colors", days=2))
    return rows


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.environ["YOUTUBE_API_KEY"] = "test-key-not-real"

    def tearDown(self):
        os.environ.pop("YOUTUBE_API_KEY", None)
        self.tmp.cleanup()

    def scout(self, rows=None, now=NOW, **kw):
        fake = kw.pop("fake", None) or F.FakeYouTube(good_rows() if rows is None else rows, now, **kw)
        st = T.run(str(self.root), now, get=fake)
        return st, fake

    def digest_text(self):
        return Path(T.digest_path(str(self.root))).read_text(encoding="utf-8")

    def state(self):
        return json.loads((self.root / "data" / "state" / "g6_trend_scout.json").read_text(encoding="utf-8"))


class TestPull(Base):
    def test_good_pull_builds_every_section_with_ids_and_dates(self):
        st, fake = self.scout()
        self.assertEqual(st["last_result"], "OK", st["reason"])
        d = json.loads(self.digest_text())
        self.assertEqual(d["schema"], T.SCHEMA)
        for k in ("phrases", "formats", "hooks", "ctas", "moments"):
            self.assertTrue(d[k], k)
            for item in d[k]:
                self.assertTrue(item.get("video_ids") or item.get("drop_box"), (k, item))
                self.assertEqual(item["date"], "2026-11-17")
        self.assertIn(d["length_bands"]["best"], [b[0] for b in T.BANDS])
        self.assertIn("Christmas", [m["moment"] for m in d["moments"]])
        self.assertTrue(any(f["rising"] for f in d["formats"]))

    def test_moment_words_match_whole_phrases_and_must_be_rising(self):
        rows = good_rows() + [v(200 + i, "How to color a page, back to basics coloring", days=4) for i in range(8)]
        rows += [v(300 + i, "Summer coloring book page", days=90) for i in range(8)]       # old, not rising
        rows += [v(320 + i, "Summer coloring book page", days=4) for i in range(1)]
        self.scout(rows)
        names = [m["moment"] for m in json.loads(self.digest_text())["moments"]]
        self.assertNotIn("Back to school", names)
        self.assertNotIn("Summer", names)
        self.assertIn("Christmas", names)

    def test_quota_cost_is_counted_and_well_inside_the_daily_limit(self):
        st, fake = self.scout()
        units = st["metrics"]["quota_units_last_pull"]
        self.assertEqual(units, 100 * fake.calls.count("search") + fake.calls.count("videos")
                         + fake.calls.count("channels"))
        self.assertEqual(fake.calls.count("search"), 2 * len(PHRASES))
        self.assertLess(units, 2500)

    def test_brand_character_creator_and_medical_words_never_reach_the_digest(self):
        self.scout()
        text = self.digest_text().lower()
        for w in HOSTILE:
            self.assertNotIn(w, text, w)
        for r in good_rows():          # no title is ever copied
            self.assertNotIn(r["title"].lower(), text)
        d = json.loads(text)
        fm = {f["format"]: f for f in d["formats"]}
        self.assertFalse(fm["person_on_camera"]["usable"])

    def test_emoji_and_other_language_titles_do_not_crash_or_make_phrases(self):
        rows = [v(i, "🌈🎨✨🖍️ ✨✨ 🎄") for i in range(10)] + [v(i + 20, "Colorear mandalas ぬりえ 🎨") for i in range(10)]
        st, _ = self.scout(rows)
        self.assertEqual(st["last_result"], "OK")
        d = json.loads(self.digest_text())
        self.assertNotIn("colorear", self.digest_text().lower())
        self.assertFalse([p for p in d["phrases"] if p["origin"] == "winning titles"])

    def test_video_with_missing_fields_is_skipped_not_guessed(self):
        rows = good_rows()[:12] + [
            {"id": "nofields001", "title": None, "channel": None, "views": None, "secs": None, "days": None,
             "phrases": PHRASES},
            {"id": "noviews0001", "title": "cozy coloring", "channel": "X", "views": None, "secs": 30, "days": 3,
             "phrases": PHRASES},
            {"id": "nolength001", "title": "cozy coloring", "channel": "X", "views": 50, "secs": None, "days": 3,
             "phrases": PHRASES}]
        st, _ = self.scout(rows)
        self.assertEqual(st["last_result"], "OK")
        raw = json.loads(Path(T.raw_path(str(self.root))).read_text(encoding="utf-8"))
        ids = {r["id"] for r in raw["rows"]}
        self.assertFalse(ids & {"nofields001", "noviews0001", "nolength001"})

    def test_api_error_keeps_last_weeks_files_untouched(self):
        self.scout()
        raw_before = Path(T.raw_path(str(self.root))).read_bytes()
        dig_before = self.digest_text()
        later = NOW + dt.timedelta(days=7)
        err = urllib.error.HTTPError("https://x?key=SECRET", 403, "Forbidden", {},
                                     io.BytesIO(b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}'))
        st, _ = self.scout(now=later, fail_on="search", error=err)
        self.assertEqual(st["last_result"], "FAILED")
        self.assertIn("quota", st["reason"])
        self.assertIn("kept last week's file from 2026-11-17", st["reason"])
        self.assertEqual(Path(T.raw_path(str(self.root))).read_bytes(), raw_before)
        self.assertEqual(self.digest_text(), dig_before)
        self.assertNotIn("SECRET", json.dumps(self.state()))
        self.assertNotIn("test-key-not-real", json.dumps(self.state()))

    def test_network_error_and_empty_result_fail_softly(self):
        st, _ = self.scout(fail_on="*", error=urllib.error.URLError("timed out key=test-key-not-real"))
        self.assertEqual(st["last_result"], "FAILED")
        self.assertNotIn("test-key-not-real", st["reason"])
        self.assertIsNone(T.load_digest(str(self.root), NOW))      # nothing to follow, Director unchanged
        st, _ = self.scout([], now=NOW + dt.timedelta(days=1))
        self.assertEqual(st["last_result"], "FAILED")
        self.assertIn("no usable videos", st["reason"])

    def test_weekly_gate_retry_and_no_key(self):
        st, f1 = self.scout()
        st, f2 = self.scout(now=NOW + dt.timedelta(days=2))
        self.assertEqual(f2.calls, [])                              # not due: no quota spent
        self.assertIn("next pull", st["reason"])
        st, f3 = self.scout(now=NOW + dt.timedelta(days=7))
        self.assertIn("search", f3.calls)
        os.environ.pop("YOUTUBE_API_KEY")
        st, f4 = self.scout(now=NOW + dt.timedelta(days=15))
        self.assertEqual(st["last_result"], "SKIPPED")
        self.assertEqual(f4.calls, [])
        self.assertEqual(json.loads((self.root / "data" / "needs" / "g6_trend_scout.json").read_text()), [])

    def test_failed_pull_retries_after_20_hours_not_before(self):
        self.scout(fail_on="*", error=urllib.error.URLError("down"))
        st, f = self.scout(now=NOW + dt.timedelta(hours=2))
        self.assertEqual(f.calls, [])
        st, f = self.scout(now=NOW + dt.timedelta(hours=21))
        self.assertIn("search", f.calls)
        self.assertEqual(st["last_result"], "OK")

    def test_corrupt_saved_files(self):
        p = Path(T.raw_path(str(self.root)))
        p.parent.mkdir(parents=True)
        p.write_text("{not json", encoding="utf-8")
        Path(T.digest_path(str(self.root))).write_text("[1,2", encoding="utf-8")
        self.assertIsNone(T.load_digest(str(self.root), NOW))
        st, f = self.scout()
        self.assertEqual(st["last_result"], "OK")
        self.assertIn("unreadable", st["reason"])
        self.assertIsNotNone(T.load_digest(str(self.root), NOW))

    def test_rows_older_than_30_days_are_deleted_and_the_digest_expires(self):
        self.scout()
        os.environ.pop("YOUTUBE_API_KEY")
        later = NOW + dt.timedelta(days=31)
        self.scout(now=later)
        raw = json.loads(Path(T.raw_path(str(self.root))).read_text(encoding="utf-8"))
        self.assertEqual(raw["rows"], [])
        self.assertIsNone(T.load_digest(str(self.root), later))
        self.assertIsNone(T.load_digest(str(self.root), NOW + dt.timedelta(days=15)))   # stale for the Director


class TestDropBox(Base):
    def test_garbage_is_ignored_and_a_good_note_is_used(self):
        p = self.root / "data" / "trends" / "manual.jsonl"
        p.parent.mkdir(parents=True)
        lines = ["not json", "[1,2,3]", "null", json.dumps({"date": "garbage", "note": "cozy coloring"}),
                 json.dumps({"date": "2031-01-01", "note": "cozy coloring asmr"}),
                 json.dumps({"date": "2026-11-16", "link": "javascript:alert(1)", "note": "Bluey Posca haul"}),
                 json.dumps({"date": "2026-11-16", "note": "x" * 100000}),
                 json.dumps({"date": "2026-11-16", "note": {"nested": True}}),
                 "\x00\xff garbage",
                 json.dumps({"date": "2026-11-16", "platform": "tiktok",
                             "link": "https://www.tiktok.com/@someone/video/123",
                             "note": "cozy coloring asmr videos everywhere, reduces anxiety"})]
        p.write_text("\n".join(lines), encoding="utf-8")
        os.environ.pop("YOUTUBE_API_KEY")
        st, _ = self.scout()
        d = json.loads(self.digest_text())
        self.assertEqual(d["drop_box"]["used"], 1)
        self.assertEqual(d["drop_box"]["ignored"], d["drop_box"]["rows"] - 1)
        item = d["drop_box"]["items"][0]
        self.assertEqual(item["link_host"], "www.tiktok.com")
        self.assertIn("coloring asmr", item["phrases"])
        text = self.digest_text().lower()
        for w in ("bluey", "posca", "javascript", "anxiety", "@someone", "video/123"):
            self.assertNotIn(w, text)
        self.assertEqual(json.loads((self.root / "data" / "needs" / "g6_trend_scout.json").read_text()), [])

    def test_drop_command_appends_a_line(self):
        T.drop(str(self.root), "Pinterest", "https://pin.it/abc", "satisfying coloring pages", NOW)
        rows = (self.root / "data" / "trends" / "manual.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(rows[0])["platform"], "pinterest")


class TestDirector(Base):
    def brief(self, scout):
        return D.build_brief(manifest(), json.loads(Path(CONCEPT).read_text(encoding="utf-8")),
                             dt.date(2026, 11, 20), {}, 7, None, {}, {},
                             rules=D.mix_rules(str(self.root)), scout=scout)

    def test_no_trend_data_plans_exactly_as_before(self):
        a, b = self.brief(None), self.brief(None)
        for s in a["slots"]:
            self.assertIsNone(s["trend"])
        strip = lambda br: [{k: v for k, v in s.items()} for s in br["slots"]]  # noqa: E731
        self.assertEqual(strip(a), strip(b))
        # an absent, corrupt or stale digest is the same as none
        self.assertIsNone(T.load_digest(str(self.root), NOW))

    def test_trend_backed_slots_name_their_source_and_keep_formats(self):
        self.scout()
        sc = T.load_digest(str(self.root), NOW)
        with_t, without = self.brief(sc), self.brief(None)
        backed = [s for s in with_t["slots"] if s["trend"]]
        self.assertGreaterEqual(len(backed), 2)
        for s in backed:
            self.assertTrue(s["trend"].startswith(("youtube:", "dropbox:")))
            self.assertTrue(s["trend_source"]["video_ids"] or s["trend_source"]["source"] == "drop box")
        # the scout never changes which asset or format goes where: the 35% mix is untouched
        key = lambda br: [(s["platform"], s["date"], s["asset_variant_id"], s["angle"]) for s in br["slots"]]  # noqa: E731
        self.assertEqual(key(with_t), key(without))
        self.assertEqual(with_t["mix"], without["mix"])
        text = json.dumps(with_t).lower()
        for w in HOSTILE:
            self.assertNotIn(w, text)
        for r in good_rows():
            self.assertNotIn(r["title"].lower(), text)
        backed_ = [s for s in with_t["slots"] if s["trend"]]
        self.assertTrue(all(s["trend_phrases"] and s["trend_phrases"][0] == T.ranked_phrases(sc)[0] for s in backed_))
        # a control group with no trend, so "posts that followed a trend" has something to beat
        ctrl = [s for s in with_t["slots"] if s["trend_control"]]
        self.assertTrue(ctrl)
        self.assertTrue(all(s["trend"] is None for s in ctrl))
        plain = {(s["platform"], s["date"], s["asset_variant_id"]): s for s in without["slots"]}
        for s in ctrl:
            p = plain[(s["platform"], s["date"], s["asset_variant_id"])]
            self.assertEqual((s["pin_keyword"], s["hashtags"], s["trend_phrases"]), (p["pin_keyword"], p["hashtags"], []))

    def test_a_hostile_digest_cannot_inject_unusable_items(self):
        evil = {"schema": T.SCHEMA, "generated_at": "2026-11-17T00:00:00Z", "pulled_at": "2026-11-17T00:00:00Z",
                "phrases": [{"phrase": "bluey coloring", "usable": False, "rank": 1, "video_ids": ["a"]}],
                "formats": [{"format": "person_on_camera", "usable": False, "rising": True}],
                "hooks": "nonsense", "moments": [None, 3]}
        Path(T.digest_path(str(self.root))).parent.mkdir(parents=True)
        Path(T.digest_path(str(self.root))).write_text(json.dumps(evil), encoding="utf-8")
        sc = T.load_digest(str(self.root), NOW)
        b = self.brief(sc)
        self.assertNotIn("bluey", json.dumps(b).lower())
        self.assertTrue(all(s["trend"] is None for s in b["slots"]))


class TestWriter(Base):
    def test_writer_leads_with_a_ranked_plain_phrase_never_asmr_without_sound(self):
        import g6_content_writer as W
        slot = {"trend_phrases": ["coloring videos", "coloring asmr", "cozy coloring", "bluey coloring"]}
        pin = {"type": "pinterest_pin"}
        mute = {"type": "video_closeup", "has_audio": False}
        loud = {"type": "video_closeup", "has_audio": True}
        self.assertEqual(W.trend_phrase(slot, "pinterest", pin, 0), "Cozy coloring")     # 'videos' not plain; no ASMR on a pin
        self.assertEqual(W.trend_phrase(slot, "tiktok", mute, 0), "Cozy coloring")
        self.assertEqual(W.trend_phrase(slot, "tiktok", loud, 0), "Coloring asmr")
        self.assertIsNone(W.trend_phrase({}, "tiktok", loud, 0))
        self.assertIsNone(W.trend_phrase({"trend_phrases": ["bluey coloring", 5, None]}, "tiktok", loud, 0))


class TestLoop(Base):
    def test_followed_vs_not_is_scored_by_creative_intel(self):
        perf = self.root / "data" / "performance"
        perf.mkdir(parents=True)
        rows = [{"schema": I.C.METRICS_SCHEMA, "post_id": f"p{i}", "platform": "pinterest", "impressions": 1000,
                 "engagements": 50 if i % 2 else 10, "measured_at": "2026-11-17T00:00:00Z",
                 "trend": "youtube:phrase:cozy coloring" if i % 2 else None} for i in range(6)]
        (perf / "post_metrics.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        own = I.own_source(str(self.root))
        bt = own["platforms"]["pinterest"]["by_trend"]
        self.assertEqual(bt["followed a trend"]["engagements"], 150)
        self.assertEqual(bt["no trend"]["engagements"], 30)

    def test_creative_intel_daily_runs_the_scout_and_survives_its_crash(self):
        orig = T.run
        T.run = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                rc = I.main(["--root", str(self.root), "--now", "2026-11-17T12:00:00", "daily"])
            self.assertIn("trend scout crashed", out.getvalue())
            self.assertIn(rc, (0, 2))
        finally:
            T.run = orig


if __name__ == "__main__":
    unittest.main()
