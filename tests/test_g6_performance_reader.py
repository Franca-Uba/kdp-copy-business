"""Tests for tools/agents/g6_performance_reader.py (AK-38), good and deliberately broken input.

    python -m unittest discover -s tests -p "test_g6_performance_reader.py" -v
"""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

import g6_fixtures as F
import g6_coordinator as C
import g6_publishers as P
import g6_performance_reader as R

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 11, 9, 11, 0, tzinfo=UTC)
LATER = T0 + dt.timedelta(days=4)


class FakeBufferMetrics:
    """gql() answers the PostsMetrics query from a dict remote_id -> (status, metrics list)."""

    def __init__(self, data, fail=None):
        self.data, self.fail, self.requests = data, fail, 0

    def gql(self, query, variables=None):
        self.requests += 1
        if self.fail:
            raise self.fail
        return {"posts": {"edges": [{"node": {"id": rid, "status": st, "metrics": m,
                                              "metricsUpdatedAt": "2026-11-12T03:00:00Z"}}
                                    for rid, (st, m) in self.data.items()],
                          "pageInfo": {"hasNextPage": False}}}


def met(**kw):
    return [{"type": k, "name": k, "value": v, "unit": "count"} for k, v in kw.items()]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.manifest = F.make_book(self.root)
        self.pubs = P.Publishers({}, mock=True, channels=F.CHANNELS)
        copy = self.manifest.parent / "post_copy.json"
        copy.write_text(json.dumps(F.copy_doc(self.manifest)), encoding="utf-8")
        C.run(str(self.root), [str(self.manifest)], [str(copy)], T0, self.pubs)
        self.ledger, _ = C.read_ledger(str(self.root / "data" / "g6" / "post_ledger.jsonl"))
        self.buf = {pid: r for pid, r in self.ledger.items()
                    if r.get("status") == "scheduled" and r.get("route") == "buffer"}
        self.metrics_file = self.root / "data" / "performance" / "post_metrics.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def read(self, data, now=LATER, fail=None, yt=None):
        return R.run(str(self.root), now, self.pubs, buffer_client=FakeBufferMetrics(data, fail),
                     youtube_client=yt or P.MockYouTube())

    def rows(self):
        if not self.metrics_file.exists():
            return []
        return [json.loads(l) for l in self.metrics_file.read_text(encoding="utf-8").splitlines() if l.strip()]

    def data_all(self, **kw):
        return {r["remote_id"]: ("sent", met(**kw)) for r in self.buf.values()}


class Reading(Base):
    def test_rows_match_creative_director_contract(self):
        rep = self.read(self.data_all(impressions=400, reactions=10, saves=5))
        self.assertEqual(rep["result"], "OK", rep["errors"])
        rows = self.rows()
        self.assertEqual(len(rows), len(self.buf))
        for r in rows:   # exactly what AK-36's load_metrics() checks
            self.assertEqual(r["schema"], "g6.post_metrics/v1")
            self.assertIn(r["platform"], ("pinterest", "tiktok", "instagram", "youtube_shorts"))
            self.assertIsInstance(r["impressions"], int)
            self.assertIsInstance(r["engagements"], int)
            self.assertLessEqual(r["engagements"], r["impressions"])
            self.assertEqual((r["impressions"], r["engagements"]), (400, 15))
            self.assertTrue(r["angle"])
            self.assertTrue(r["measured_at"])

    def test_unchanged_numbers_write_no_new_rows(self):
        d = self.data_all(impressions=400, reactions=10)
        self.read(d)
        n = len(self.rows())
        rep = self.read(d, now=LATER + dt.timedelta(days=1))
        self.assertEqual(rep["rows"], 0)
        self.assertEqual(len(self.rows()), n)
        rep = self.read(self.data_all(impressions=500, reactions=12), now=LATER + dt.timedelta(days=2))
        self.assertEqual(rep["rows"], n)

    def test_missing_metric_is_not_zero(self):
        rep = self.read({r["remote_id"]: ("sent", met(reactions=3)) for r in self.buf.values()})
        self.assertEqual(self.rows(), [])
        self.assertGreaterEqual(rep["awaiting"], len(self.buf))
        st = json.loads((self.root / "data" / "performance" / "post_status.json").read_text())
        self.assertTrue(all("not reported" in v["measured"] or "no reading" in v["measured"]
                            for v in st["posts"].values() if v["route"] == "buffer"))

    def test_stored_numbers_survive_buffer_30_day_window(self):
        self.read(self.data_all(impressions=400, reactions=10))
        n = len(self.rows())
        rep = self.read({}, now=LATER + dt.timedelta(days=40))   # Buffer Free forgot them
        self.assertEqual(len(self.rows()), n)
        scores = json.loads((self.root / "data" / "performance" / "angle_scores.json").read_text())
        self.assertTrue(scores["platforms"])
        self.assertEqual(rep["rows"], 0)

    def test_engagements_over_impressions_capped_and_flagged(self):
        self.read(self.data_all(impressions=10, reactions=8, clicks=9))
        for r in self.rows():
            self.assertEqual(r["engagements"], 10)
            self.assertTrue(r["engagements_capped"])

    def test_error_post_is_not_posted(self):
        rid = next(iter(self.buf.values()))["remote_id"]
        rep = self.read({rid: ("error", [])})
        self.assertEqual(len(rep["platform_failed"]), 1)
        st = json.loads((self.root / "data" / "performance" / "post_status.json").read_text())
        self.assertIn("not posted", st["posts"][rep["platform_failed"][0]]["measured"])

    def test_buffer_auth_error_keeps_old_rows(self):
        self.read(self.data_all(impressions=400, reactions=10))
        n = len(self.rows())
        rep = self.read({}, fail=P.PublishError("auth", "bad key"))
        self.assertTrue(any("auth" in e for e in rep["errors"]))
        self.assertEqual(len(self.rows()), n)
        st = R.write_state(str(self.root), rep, P.Publishers({}, channels={}))
        self.assertIn(st["status"], ("WAITING", "LIVE"))

    def test_corrupt_metrics_lines_skipped_not_fatal(self):
        self.metrics_file.parent.mkdir(parents=True, exist_ok=True)
        self.metrics_file.write_text('{bad\n{"schema":"g6.post_metrics/v1","post_id":"x","platform":"pinterest",'
                                     '"angle":"a","impressions":5,"engagements":9,"measured_at":"z"}\n',
                                     encoding="utf-8")
        rep = self.read(self.data_all(impressions=400, reactions=10))
        self.assertEqual(rep["result"], "OK")
        self.assertEqual(len([w for w in rep["warnings"] if "skipped" in w]), 2)

    def test_corrupt_ledger_line_is_a_warning(self):
        lp = self.root / "data" / "g6" / "post_ledger.jsonl"
        lp.write_text(lp.read_text(encoding="utf-8") + "garbage\n", encoding="utf-8")
        rep = self.read(self.data_all(impressions=400, reactions=10))
        self.assertTrue(any("ledger" in w for w in rep["warnings"]))
        self.assertTrue(self.rows())


class YouTubeReading(Base):
    def test_youtube_stats_and_analytics(self):
        yt_posts = {r["remote_id"]: pid for pid, r in self.ledger.items() if r.get("route") == "youtube"
                    and r.get("status") == "scheduled"}
        self.assertTrue(yt_posts)

        def fn(method, url, h, body):
            if url == P.GOOGLE_TOKEN:
                return 200, {}, json.dumps({"access_token": "a"}).encode()
            if "/videos?" in url:
                return 200, {}, json.dumps({"items": [{"id": v, "status": {"privacyStatus": "public"},
                                                       "statistics": {"viewCount": "900", "likeCount": "30",
                                                                      "commentCount": "2"}}
                                                      for v in yt_posts]}).encode()
            if "youtubeanalytics" in url:
                return 200, {}, json.dumps({"columnHeaders": [{"name": "video"}, {"name": "engagedViews"},
                                                              {"name": "shares"}],
                                            "rows": [[v, 700, 4] for v in yt_posts]}).encode()
            raise AssertionError(url)
        yt = P.YouTubeClient(F.env_live(), F.FakeTransport(fn=fn))
        pubs = P.Publishers(F.env_live(), channels=F.CHANNELS)
        rep = R.run(str(self.root), LATER, pubs, buffer_client=FakeBufferMetrics({}), youtube_client=yt)
        yrows = [r for r in self.rows() if r["platform"] == "youtube_shorts"]
        self.assertEqual(len(yrows), len(yt_posts))
        self.assertEqual((yrows[0]["impressions"], yrows[0]["engagements"]), (900, 36))
        self.assertEqual(yrows[0]["raw"]["engagedViews"], 700)
        self.assertEqual(rep["result"], "OK")

    def test_analytics_failure_is_only_a_warning(self):
        def fn(method, url, h, body):
            if url == P.GOOGLE_TOKEN:
                return 200, {}, json.dumps({"access_token": "a"}).encode()
            if "/videos?" in url:
                return 200, {}, json.dumps({"items": [{"id": "x", "statistics": {"viewCount": "5"}}]}).encode()
            return 403, {}, json.dumps({"error": {"errors": [{"reason": "insufficientPermissions"}]}}).encode()
        got, warns = R.youtube_readings(P.YouTubeClient(F.env_live(), F.FakeTransport(fn=fn)), ["x"],
                                        "2026-11-01", "2026-11-09")
        self.assertEqual(got["x"]["metrics"]["views"], 5.0)
        self.assertTrue(warns)


class Scoring(Base):
    def test_rss_posts_marked_unmeasurable(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        m = F.make_book(root)
        pubs = P.Publishers({"G6_PINTEREST_ROUTE": "rss", "G6_SITE_BASE_URL": "https://k.pages.dev"},
                            mock=True, channels=F.CHANNELS)
        C.run(str(root), [str(m)], [None], T0, pubs, from_manifest=True)
        rep = R.run(str(root), LATER, pubs, buffer_client=FakeBufferMetrics({}), youtube_client=P.MockYouTube())
        self.assertGreater(rep["unmeasurable"], 0)
        tmp.cleanup()

    def test_scores_stay_within_platform_and_need_volume(self):
        self.read(self.data_all(impressions=50, reactions=5))
        s = json.loads((self.root / "data" / "performance" / "angle_scores.json").read_text())
        for plat, kinds in s["platforms"].items():
            self.assertIn(plat, ("pinterest", "tiktok", "instagram", "youtube_shorts"))
            for kind in kinds:
                self.assertIn(kind, ("angle", "hook", "trend", "format", "sound", "link"))   # AK-109 sound, AK-131 link test
        pin = s["platforms"]["pinterest"]["angle"]["slow_evening"]
        self.assertLess(pin["impressions"], R.MIN_IMPRESSIONS + 1000)
        if pin["impressions"] < R.MIN_IMPRESSIONS:
            self.assertEqual(pin["verdict"], "too early to tell")

    def test_clearly_ahead_only_when_intervals_separate(self):
        latest = {"a": {"platform": "pinterest", "angle": "A", "impressions": 5000, "engagements": 500},
                  "b": {"platform": "pinterest", "angle": "B", "impressions": 5000, "engagements": 50},
                  "c": {"platform": "tiktok", "angle": "A", "impressions": 5000, "engagements": 10}}
        sc = R.score_tags(latest, {})
        self.assertEqual(sc["pinterest"]["angle"]["A"]["verdict"], "clearly ahead")
        self.assertEqual(sc["pinterest"]["angle"]["B"]["verdict"], "clearly behind")
        self.assertEqual(sc["tiktok"]["angle"]["A"]["verdict"], "scored")   # alone on its platform
        close = {"a": {"platform": "pinterest", "angle": "A", "impressions": 400, "engagements": 12},
                 "b": {"platform": "pinterest", "angle": "B", "impressions": 400, "engagements": 10}}
        sc = R.score_tags(close, {})
        self.assertEqual({v["verdict"] for v in sc["pinterest"]["angle"].values()}, {"scored"})

    def test_never_claims_causation(self):
        self.read(self.data_all(impressions=400, reactions=10))
        R.write_state(str(self.root), self.read(self.data_all(impressions=401, reactions=10)), self.pubs)
        blobs = [p.read_text(encoding="utf-8").lower() for p in (self.root / "data" / "performance").glob("*.json")]
        blobs.append((self.root / "data" / "state" / "g6_performance_reader.json").read_text().lower())
        for b in blobs:
            for bad in ("caused", "drove sales", "led to sales", "generated sales", "because of this post"):
                self.assertNotIn(bad, b)
        self.assertTrue(all("correlation" in b for b in blobs))


class StateAndMock(unittest.TestCase):
    def test_empty_project_waits(self):
        with tempfile.TemporaryDirectory() as d:
            pubs = P.Publishers({}, channels={})
            rep = R.run(d, T0, pubs)
            st = R.write_state(d, rep, pubs)
            self.assertEqual(st["status"], "WAITING")
            self.assertEqual(st["honesty"], "simulated")
            self.assertEqual(json.loads(Path(d, "data", "needs", "g6_performance_reader.json").read_text()), [])
            for k in ("agent_id", "name", "group", "kind", "status", "reason", "ticket", "last_run",
                      "last_result", "inputs", "outputs", "metrics", "quality", "honesty"):
                self.assertIn(k, st)

    def test_mock_cli_invents_no_numbers(self):
        with tempfile.TemporaryDirectory() as d:
            m = F.make_book(Path(d))
            self.assertEqual(C.main(["run", "--root", d, "--manifest", str(m), "--from-manifest", "--mock",
                                     "--now", "2026-11-09T11:00:00Z"]), 0)
            self.assertEqual(R.main(["run", "--root", d, "--mock", "--now", "2026-11-12T11:00:00Z"]), 0)
            self.assertFalse(Path(d, "data", "performance", "post_metrics.jsonl").exists())
            st = json.loads(Path(d, "data", "state", "g6_performance_reader.json").read_text())
            self.assertEqual(st["honesty"], "simulated")
            self.assertGreater(st["metrics"]["awaiting_numbers"], 0)


if __name__ == "__main__":
    unittest.main()
