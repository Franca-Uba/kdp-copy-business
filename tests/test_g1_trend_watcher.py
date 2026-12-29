"""Tests for the G1 Trend Watcher (AK-28). Mostly broken input; no network.

    python -m unittest tests/test_g1_trend_watcher.py -v
"""
import datetime as dt
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "tools"))
sys.path.insert(0, str(HERE / "tools" / "agents"))
import canopy_ledger as L  # noqa: E402
import g1_trend_watcher as W  # noqa: E402
import g1_keyword_scout as S  # noqa: E402

D = dt.date
REQUIRED_STATE_KEYS = {"agent_id", "name", "group", "kind", "status", "reason", "ticket", "last_run",
                       "last_result", "inputs", "outputs", "metrics", "quality", "honesty"}


def pins(theme, n, saves, imp=1000, at="2027-01-10"):
    return [{"at": at, "theme": theme, "pin_id": f"{theme}{i}", "impressions": imp, "saves": saves}
            for i in range(n)]


class CalendarTests(unittest.TestCase):
    def test_easter_known_dates(self):
        self.assertEqual(W.easter(2026), D(2026, 4, 5))
        self.assertEqual(W.easter(2027), D(2027, 3, 28))
        self.assertEqual(W.easter(2038), D(2038, 4, 25))

    def test_us_holidays(self):
        self.assertEqual(W.nth_weekday(2027, 5, 6, 2), D(2027, 5, 9))     # Mother's Day
        self.assertEqual(W.nth_weekday(2026, 11, 3, 4), D(2026, 11, 26))  # Thanksgiving

    def by_moment(self, today):
        return {s["moment"]: s for s in W.calendar_signals(today)}

    def test_today_christmas_past_and_valentine_coming(self):
        m = self.by_moment(D(2026, 11, 7))
        self.assertEqual(m["Christmas"]["status"], "past publish-by")
        self.assertEqual(m["Christmas"]["publish_by"], "2026-10-30")
        self.assertEqual(m["Valentine's Day"]["status"], "coming up")
        self.assertEqual(m["Valentine's Day"]["start_by"], "2026-12-06")

    def test_boundaries(self):
        # Valentine's 2027: start_by 2026-12-06, publish_by 2026-12-20
        self.assertEqual(self.by_moment(D(2026, 12, 6))["Valentine's Day"]["status"], "act now")
        self.assertEqual(self.by_moment(D(2026, 12, 20))["Valentine's Day"]["status"], "act now")
        self.assertEqual(self.by_moment(D(2026, 12, 21))["Valentine's Day"]["status"], "past publish-by")

    def test_peak_day_and_year_rollover(self):
        m = self.by_moment(D(2026, 12, 25))
        self.assertEqual(m["Christmas"]["peak"], "2026-12-25")
        m = self.by_moment(D(2026, 12, 26))
        self.assertEqual(m["Christmas"]["peak"], "2027-12-25")
        self.assertEqual(m["Christmas"]["status"], "later")

    def test_leap_day(self):
        self.assertTrue(W.calendar_signals(D(2028, 2, 29)))


class Base(unittest.TestCase):
    TODAY = D(2026, 11, 7)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.trends = self.d / "trends"
        self.trends.mkdir()
        self.db = self.d / "archive.db"

    def tearDown(self):
        self.tmp.cleanup()

    def run_w(self, today=None, token=None, fetch=None):
        return W.run(self.trends, self.d / "state", self.d / "needs", self.db, today or self.TODAY,
                     token=token, fetch=fetch)

    def state(self):
        return json.loads((self.d / "state" / "g1_trend_watcher.json").read_text(encoding="utf-8"))

    def needs(self):
        return json.loads((self.d / "needs" / "g1_trend_watcher.json").read_text(encoding="utf-8"))

    def write(self, name, text):
        (self.trends / name).write_text(text, encoding="utf-8")

    def theme(self, out, name):
        return next((t for t in out["themes"] if t["theme"] == name), None)


class RunTests(Base):
    def test_no_token_calendar_only(self):
        out = self.run_w()
        st = self.state()
        self.assertTrue(REQUIRED_STATE_KEYS <= st.keys())
        self.assertEqual(st["status"], "PARTLY BUILT")
        self.assertEqual(st["kind"], "AI")
        self.assertIn("Valentine's Day, start by 2026-12-06", st["reason"])
        self.assertEqual(out["pinterest"], "no token")
        kinds = {n["kind"] for n in self.needs()}
        self.assertEqual(kinds, {"account", "decision"})
        self.assertTrue(self.theme(out, "valentine")["feed_scout"])
        self.assertFalse(self.theme(out, "christmas")["feed_scout"])  # past publish-by
        self.assertFalse(list((self.d / "state").glob("*.tmp")))

    def test_pinterest_rows_mapped_unmapped_and_theme_map(self):
        resp = {"trends": [
            {"keyword": "Mushroom Art", "pct_growth_mom": 250, "pct_growth_wow": 10, "time_series": {}},
            {"keyword": "summer nails", "pct_growth_mom": 900},
            {"keyword": "quiet luxury", "pct_growth_mom": 50},
            {"keyword": "axolotl plush", "pct_growth_mom": True},  # bool is not a growth number
            {"keyword": ""}, "junk", {"pct_growth_mom": 5},
        ]}
        self.write("theme_map.json", json.dumps({"Quiet Luxury": None}))
        out = self.run_w(token="t", fetch=lambda tt: resp)
        self.assertEqual(out["pinterest"], "ok")
        mush = self.theme(out, "mushroom")
        self.assertGreater(mush["score"], 0.8)
        self.assertTrue(mush["feed_scout"])
        self.assertEqual(self.theme(out, "summer")["signals"][-1]["source"], "pinterest")  # vocab hit
        self.assertEqual(self.theme(out, "axolotl")["signals"][0]["weight"], 0.3)
        self.assertEqual(out["unmapped_rising_keywords"], [])  # quiet luxury judged null
        self.assertEqual(self.state()["status"], "LIVE")
        self.assertEqual([n["kind"] for n in self.needs()], ["decision"])

    def test_unmapped_goes_to_the_ai_step(self):
        out = self.run_w(token="t", fetch=lambda tt: {"trends": [{"keyword": "quiet luxury"}]})
        self.assertEqual(out["unmapped_rising_keywords"], ["quiet luxury"])
        un = json.loads((self.trends / "unmapped.json").read_text(encoding="utf-8"))
        self.assertEqual(un["keywords"][0]["keyword"], "quiet luxury")
        self.write("theme_map.json", json.dumps({"quiet luxury": "Vintage"}))
        out = self.run_w(token="t", fetch=lambda tt: {"trends": [{"keyword": "quiet luxury"}]})
        self.assertIsNotNone(self.theme(out, "vintage"))

    def test_pinterest_failures_never_fatal(self):
        for fetch in (lambda tt: (_ for _ in ()).throw(TimeoutError("slow")),
                      lambda tt: {"code": 3, "message": "Authentication failed"},
                      lambda tt: None, lambda tt: {"trends": "nope"}):
            out = self.run_w(token="t", fetch=fetch)
            self.assertEqual(out["pinterest"], "failed")
            self.assertTrue(out["notes"])
            self.assertEqual(self.state()["status"], "PARTLY BUILT")
            self.assertTrue(self.theme(out, "valentine")["feed_scout"])

    def test_corrupt_inputs_skipped(self):
        self.write("theme_map.json", "[1, 2")
        self.write("manual.jsonl", '{"theme": "frog", "observed_at": "2026-11-01"}\nnot json\n[1]\n'
                                   '{"theme": "", "observed_at": "2026-11-01"}\n'
                                   '{"theme": "owl", "observed_at": "2099-01-01"}\n'
                                   '{"theme": "bee", "observed_at": "garbage"}\n'
                                   '{"theme": "old", "observed_at": "2026-01-01"}\n')
        self.write("predictions.jsonl", "{broken\n")
        self.write("engagement.jsonl", "nope\n")
        out = self.run_w()
        self.assertEqual(self.theme(out, "frog")["signals"][0]["source"], "manual")
        self.assertIsNone(self.theme(out, "owl"))   # future date rejected
        self.assertIsNone(self.theme(out, "old"))   # stale, ignored quietly
        joined = " ".join(out["notes"])
        for frag in ("manual.jsonl: 5", "predictions.jsonl: 1", "engagement.jsonl: 1"):
            self.assertIn(frag, joined)

    def test_predictions_logged_once(self):
        self.run_w()
        self.run_w(today=self.TODAY + dt.timedelta(days=1))
        preds = [json.loads(x) for x in (self.trends / "predictions.jsonl").read_text(encoding="utf-8").splitlines()]
        ids = [p["id"] for p in preds]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn("valentine|2027-02-14", ids)


class ScoringTests(Base):
    def make_db(self, suggestions=(), verdicts=()):
        con = L.connect(self.db)
        for s in suggestions:
            L.save_autocomplete(con, "x", "scout", [s])
        for kw, v in verdicts:
            con.execute("INSERT INTO gate1_results VALUES (?,?,?,?,?,?)", ("2026-11-01T00:00:00Z", kw, v, 9, "[]", "{}"))
        con.commit()
        con.close()

    def test_engagement_rules(self):
        rows = pins("frog", 3, 30) + pins("cat", 3, 10) + [{"at": "2027-01-10", "theme": "frog", "impressions": 0, "saves": 5},
                                                           {"at": "bad", "theme": "frog", "impressions": 10, "saves": 1},
                                                           {"at": "2027-01-10", "theme": "frog", "impressions": "10", "saves": 1}]
        r = W.score_engagement(rows, "frog", D(2027, 1, 1), D(2027, 1, 31))
        self.assertEqual(r["result"], "beat")
        self.assertEqual(r["theme_pins"], 3)
        self.assertEqual(W.score_engagement(rows, "cat", D(2027, 1, 1), D(2027, 1, 31))["result"], "missed")
        self.assertEqual(W.score_engagement(pins("frog", 2, 30) + pins("cat", 5, 1), "frog",
                                            D(2027, 1, 1), D(2027, 1, 31))["result"], "not yet checked")
        self.assertEqual(W.score_engagement(rows, "frog", D(2027, 2, 1), D(2027, 2, 28))["result"], "not yet checked")

    def test_scored_after_window_and_hit_rate_needs_five(self):
        self.run_w()  # predicts valentine|2027-02-14 and hearts|2027-02-14
        self.write("engagement.jsonl", "\n".join(json.dumps(r) for r in
                                                  pins("valentine", 3, 40, at="2027-01-05") + pins("cat", 4, 5, at="2027-01-05")))
        self.run_w(today=D(2027, 2, 13))  # window still open
        self.assertFalse((self.trends / "scores.jsonl").exists() and
                         "valentine|" in (self.trends / "scores.jsonl").read_text(encoding="utf-8"))
        self.run_w(today=D(2027, 2, 15))
        scores = [json.loads(x) for x in (self.trends / "scores.jsonl").read_text(encoding="utf-8").splitlines()]
        val = next(s for s in scores if s["id"] == "valentine|2027-02-14")
        self.assertEqual(val["engagement"]["result"], "beat")
        self.assertIsNone(val["amazon_confirmed"])  # no archive: unknown, not False
        st = self.state()
        self.assertEqual(st["metrics"]["predictions_beat"], 1)
        self.assertIsNone(st["quality"]["score"])  # 1 scored, need 5
        self.run_w(today=D(2027, 2, 16))
        again = (self.trends / "scores.jsonl").read_text(encoding="utf-8").count("valentine|2027-02-14")
        self.assertEqual(again, 1)  # not re-scored

    def test_amazon_check(self):
        self.make_db(suggestions=["valentine coloring book for adults", "hearts necklace"],
                     verdicts=[("mushroom coloring book", "PASS"), ("frog coloring book", "FAIL")])
        self.assertTrue(W.amazon_confirms(self.db, "valentine"))
        self.assertFalse(W.amazon_confirms(self.db, "hearts"))  # not a colouring suggestion
        self.assertTrue(W.amazon_confirms(self.db, "mushroom"))
        self.assertFalse(W.amazon_confirms(self.db, "frog"))
        self.assertIsNone(W.amazon_confirms(self.d / "missing.db", "frog"))
        self.db.write_bytes(b"not a database")
        self.assertIsNone(W.amazon_confirms(self.db, "frog"))


class ScoutHandoffTests(Base):
    def test_scout_reads_themes_json(self):
        self.run_w(today=D(2026, 12, 7))  # valentine is "act now"
        themes = S.trend_themes(self.trends / "themes.json")
        self.assertIn("valentine", themes)
        self.assertNotIn("christmas", themes)
        self.assertLessEqual(len(themes), 10)


if __name__ == "__main__":
    unittest.main()
