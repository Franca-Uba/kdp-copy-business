"""Tests for the G1 Backlog Builder (AK-47). Run: python -m unittest tests/test_g1_backlog.py
Everything is mocked: a temp root with its own archive.db, themes, seeds and catalogue. No Canopy calls."""
import datetime as dt
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools" / "agents"))
sys.path.insert(0, str(REPO / "tools"))
import g1_backlog as B  # noqa: E402
import slot_ledger as L  # noqa: E402

NOW = dt.datetime(2026, 11, 9, 19, 0, tzinfo=dt.timezone.utc)
TODAY = NOW.date()
PASS_EV = {"best_rank": 2181, "titles_at_viable_rank": 7, "titles_at_hit_rank": 5, "entrenched_incumbents": 1}
THEMES = [
    {"theme": "valentine", "score": 0.6, "status": "coming up", "moment": "Valentine's Day",
     "publish_by": "2026-12-20", "window_end": "2027-02-14", "feed_scout": True},
    {"theme": "hearts", "score": 0.6, "status": "coming up", "moment": "Valentine's Day",
     "publish_by": "2026-12-20", "window_end": "2027-02-14", "feed_scout": True},
    {"theme": "winter", "score": 0.0, "status": "past publish-by", "publish_by": "2026-10-26",
     "window_end": "2026-12-21", "feed_scout": False},
    {"theme": "cozy", "score": 0.1, "status": "later", "publish_by": "2027-07-28", "window_end": "2027-09-22",
     "feed_scout": False},
]


def seed(keyword, title, **kw):
    s = {"keyword": keyword, "title": title, "summary": f"{title}: one small world, bold lines.",
         "differentiation": "One recurring place in bold low-detail lines, unlike the busy books ranking now.",
         "text_ai_note": "none"}
    s.update(kw)
    return s


GOOD_SEEDS = [seed("mushroom coloring book for adults", "Toadstool Hollow", evergreen=True),
              seed("valentine coloring book for adults", "Love Notes and Teacups"),
              seed("cozy winter coloring book", "Snowed-In Evenings")]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.write("data/trends/themes.json", {"themes": THEMES})
        self.write("data/scout/candidates.json", {"candidates": [
            {"keyword": "mushroom coloring books with a spiral binding", "score": 0.14}]})
        self.write("data/g2/catalogue.jsonl", None,
                   raw=json.dumps({"concept_id": "AK-C001-cottagecore-kitchen", "title": "Cottagecore Kitchen",
                                   "subtitle": "A Year of Cozy Scenes", "theme": "Cottagecore Kitchen"}) + "\n")
        self.seeds(GOOD_SEEDS)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, obj, raw=None):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(raw if raw is not None else json.dumps(obj), encoding="utf-8")
        return p

    def seeds(self, items):
        self.write("data/backlog_seeds.json", {"seeds": items})

    def db(self, rows):
        p = self.data / "archive.db"
        con = sqlite3.connect(p)
        con.execute("create table gate1_results (at text, keyword text, verdict text, requests_used int, "
                    "reasons text, evidence text)")
        con.executemany("insert into gate1_results values (?,?,?,?,?,?)",
                        [(at, kw, v, 9, json.dumps(["r"]), json.dumps(ev)) for at, kw, v, ev in rows])
        con.commit()
        con.close()

    def run_(self, **kw):
        return B.run(self.root, today=kw.pop("today", TODAY), now=kw.pop("now", NOW), **kw)

    def by_title(self, b):
        return {c["title"]: c for c in b["candidates"]}


class Happy(Base):
    def test_ranked_queue(self):
        self.db([("2026-11-08T04:00:59Z", "mushroom coloring book", "PASS", PASS_EV)])
        b = self.run_()
        t = self.by_title(b)
        self.assertEqual(t["Toadstool Hollow"]["status"], "ready")
        self.assertEqual(t["Toadstool Hollow"]["rank"], 1)
        self.assertEqual(t["Toadstool Hollow"]["gate1_verdict"], "PASS")
        v = t["Love Notes and Teacups"]
        self.assertEqual(v["status"], "needs-gate1")
        self.assertEqual(v["gate1_verdict"], "INSUFFICIENT-DATA")
        self.assertIn('niche_gate.py "valentine coloring book for adults" --n 7', v["gate1_command"])
        self.assertGreater(v["timing"]["score"], 0.5)  # in window: favoured
        self.assertEqual(t["Snowed-In Evenings"]["status"], "rejected")  # winter publish-by has passed
        self.assertIn("missed the season", t["Snowed-In Evenings"]["status_reasons"][0])
        self.assertEqual(t["Cottagecore Kitchen"]["status"], "in-production")
        spiral = [c for c in b["candidates"] if "spiral" in (c.get("keyword") or "")][0]
        self.assertEqual(spiral["status"], "rejected")
        # AK-97: every rejection carries a plain reason, its evidence, who decided and when to revisit
        for c in b["candidates"]:
            if c["status"] == "rejected":
                self.assertTrue(c.get("rejection"), c["keyword"])
                for x in c["rejection"]:
                    for k in ("rule", "reason", "evidence", "by", "revisit"):
                        self.assertTrue(str(x.get(k) or "").strip(), (c["keyword"], k))
            else:
                self.assertNotIn("rejection", c)
        self.assertEqual(spiral["rejection"][0]["rule"], "unprintable")
        self.assertEqual(t["Snowed-In Evenings"]["rejection"][0]["rule"], "missed-season")
        # one candidate per moment: no separate "hearts" next to valentine
        self.assertFalse(any((c.get("keyword") or "").startswith("hearts") for c in b["candidates"]))
        self.assertIsNone(b["hold"])

    def test_state_and_needs_follow_contract(self):
        self.db([("2026-11-08T04:00:59Z", "mushroom coloring book", "PASS", PASS_EV)])
        self.run_()
        s = json.loads((self.data / "state" / "g1_backlog.json").read_text(encoding="utf-8"))
        for k in ("agent_id", "name", "group", "kind", "status", "reason", "ticket", "last_run", "last_result",
                  "inputs", "outputs", "metrics", "quality", "honesty"):
            self.assertIn(k, s)
        self.assertTrue(all(isinstance(v, (int, float)) or v is None for v in s["metrics"].values()))
        self.assertEqual(s["metrics"]["status_ready"], 1)
        self.assertEqual(s["top3"][0]["title"], "Toadstool Hollow")
        needs = json.loads((self.data / "needs" / "g1_backlog.json").read_text(encoding="utf-8"))
        self.assertEqual(len(needs), 1)
        self.assertEqual(needs[0]["kind"], "decision")
        # 24 Nov: a default with a veto, so the dashboard shows it under "Happening unless you say no"
        self.assertIsInstance(needs[0].get("default"), dict)
        self.assertTrue(needs[0]["what"].startswith("We'll make 'Toadstool Hollow' the next book"))
        self.assertTrue(needs[0]["what"].endswith("unless you say no"))
        self.run_()                                              # a rebuild keeps the first due time
        again = json.loads((self.data / "needs" / "g1_backlog.json").read_text(encoding="utf-8"))
        self.assertEqual(again[0]["default"]["due_at"], needs[0]["default"]["due_at"])

    def test_old_pass_needs_recheck(self):
        self.db([("2026-07-01T00:00:00Z", "mushroom coloring book", "PASS", PASS_EV)])
        self.assertEqual(self.by_title(self.run_())["Toadstool Hollow"]["status"], "needs-gate1")

    def test_gate1_fail_rejected(self):
        self.db([("2026-11-08T00:00:00Z", "valentine coloring book", "FAIL", {})])
        c = self.by_title(self.run_())["Love Notes and Teacups"]
        self.assertEqual((c["status"], c["gate1_verdict"]), ("rejected", "FAIL"))
        self.assertEqual(c["rejection"][0]["rule"], "gate1-fail")   # empty evidence {} still gives a reason
        self.assertTrue(c["rejection"][0]["evidence"])

    def test_requests_constant_matches_niche_gate(self):
        import niche_gate
        self.assertEqual(B.GATE1_REQUESTS, niche_gate.requests_needed(B.GATE1_N))


class Broken(Base):
    def test_empty_archive_holds_and_creates_no_db(self):
        b = self.run_()
        self.assertFalse((self.data / "archive.db").exists())
        self.assertEqual(self.by_title(b)["Toadstool Hollow"]["status"], "needs-gate1")
        self.assertTrue(b["hold"]["recommended"])
        self.assertIn("wait for Gate 1", b["hold"]["reason"])
        self.assertTrue(any("archive.db missing" in w for w in b["warnings"]))
        self.assertEqual(json.loads((self.data / "needs" / "g1_backlog.json").read_text(encoding="utf-8")), [])
        self.assertEqual(B.main(["--root", str(self.root), "--today", "2026-11-09", "run"]), 3)

    def test_archive_without_table(self):
        (self.data / "archive.db").write_bytes(b"")
        b = self.run_()
        self.assertTrue(any("gate1_results unreadable" in w for w in b["warnings"]))

    def test_corrupt_backlog_is_set_aside(self):
        self.db([("2026-11-08T04:00:59Z", "mushroom coloring book", "PASS", PASS_EV)])
        self.write("data/backlog.json", None, raw='{"candidates": [ truncated')
        b = self.run_()
        self.assertTrue(any("set aside" in w for w in b["warnings"]))
        self.assertEqual(len(list(self.data.glob("backlog.corrupt-*.json"))), 1)
        json.loads((self.data / "backlog.json").read_text(encoding="utf-8"))  # rebuilt, valid

    def test_corrupt_inputs_do_not_crash(self):
        self.write("data/trends/themes.json", None, raw="\xff not json")
        self.write("data/scout/candidates.json", ["wrong shape"])
        self.write("data/backlog_seeds.json", None, raw="")
        b = self.run_()
        self.assertGreaterEqual(len(b["warnings"]), 3)
        self.assertTrue(b["hold"]["recommended"])

    def test_every_candidate_rejected_recommends_hold(self):
        self.db([("2026-11-08T00:00:00Z", "mushroom coloring book", "FAIL", {})])
        self.write("data/scout/candidates.json", {"candidates": []})
        self.write("data/trends/themes.json", {"themes": [t for t in THEMES if t["theme"] == "winter"]})
        self.seeds([seed("mushroom coloring book", "Toadstool Hollow"),
                    seed("cozy winter coloring book", "Snowed-In Evenings")])
        b = self.run_()
        self.assertEqual(b["counts"]["ready"], 0)
        self.assertEqual(b["counts"]["needs-gate1"], 0)
        self.assertTrue(b["hold"]["recommended"])
        self.assertIn("Every candidate was rejected", b["hold"]["reason"])
        self.assertIn("Gate 1 FAIL", b["hold"]["reason"])
        s = json.loads((self.data / "state" / "g1_backlog.json").read_text(encoding="utf-8"))
        self.assertTrue(s["reason"].startswith("HOLD recommended"))
        self.assertEqual(s["metrics"]["hold_recommended"], 1)

    def test_duplicate_of_our_own_title(self):
        self.db([("2026-11-08T00:00:00Z", "cottagecore coloring book", "PASS", PASS_EV)])
        self.seeds([seed("cottagecore coloring book for adults", "Cottagecore Kitchen Volume Two"),
                    seed("cottage kitchen coloring book", "Cottagecore Kitchen")])
        t = self.by_title(self.run_())
        c = t["Cottagecore Kitchen Volume Two"]
        self.assertEqual(c["status"], "rejected")
        self.assertIn("near-duplicate", c["status_reasons"][0])
        self.assertNotIn("rank", c)
        self.assertEqual(t["Cottagecore Kitchen"]["status"], "in-production")

    def test_trademark_rejected(self):
        self.db([("2026-11-08T00:00:00Z", "stitch coloring book", "PASS", PASS_EV)])
        self.seeds([seed("stitch coloring book", "Stitch and Friends")])
        self.assertEqual(self.by_title(self.run_())["Stitch and Friends"]["status"], "rejected")

    def test_tripwire_two_holds(self):
        p = self.data / "slot_ledger.jsonl"
        for at in ("2026-11-02T10:00Z", "2026-11-03T10:00Z"):
            t = L.parse_when(at)
            L.append(p, {"kind": "hold", "_at": t, "format": "paperback", "reason": "test"}, t)
        b = self.run_()
        self.assertTrue(b["tripwire"]["tripped"])
        self.assertIn("Gate 1 is broken", b["hold"]["tripwire"])

    def test_damaged_ledger_does_not_crash(self):
        self.write("data/slot_ledger.jsonl", None, raw="{not json\n")
        b = self.run_()
        self.assertFalse(b["tripwire"]["tripped"])
        self.assertIn("damaged", b["tripwire"]["note"])


class MonthlyGate1(Base):
    def setUp(self):
        super().setUp()
        self.calls = []

    def runner(self, cmd, cwd):
        self.calls.append(cmd)
        return 0

    def test_refuses_before_december(self):
        r = B.gate1(self.root, live=True, today=TODAY, now=NOW, remaining=45, runner=self.runner)
        self.assertIn("not before", r["skipped"])
        self.assertEqual(self.calls, [])

    def test_dry_run_spends_nothing(self):
        d = dt.date(2026, 12, 1)
        r = B.gate1(self.root, live=False, today=d, now=NOW, remaining=45, runner=self.runner)
        self.assertTrue(r["dry_run"])
        self.assertEqual(self.calls, [])

    def test_runs_within_budget_once_a_month(self):
        d = dt.date(2026, 12, 1)
        now = dt.datetime(2026, 12, 1, 14, 0, tzinfo=dt.timezone.utc)
        self.seeds(GOOD_SEEDS + [seed("bunny coloring book for adults", "Bunny Meadow", evergreen=True)])
        r = B.gate1(self.root, live=True, today=d, now=now, remaining=20, runner=self.runner)
        self.assertEqual(len(self.calls), 2)  # 20 left, 9 each: the third is refused
        self.assertIn("budget left", r["stopped"])
        self.assertIn("--n", self.calls[0])
        # AK-97: a later run the same month checks the ones not yet tried, never the two already tried
        r2 = B.gate1(self.root, live=True, today=d, now=now, remaining=45, runner=self.runner)
        self.assertEqual(len(self.calls), 3)
        tried = {self.calls[0][2], self.calls[1][2]}
        self.assertNotIn(self.calls[2][2], tried)
        r3 = B.gate1(self.root, live=True, today=d, now=now, remaining=45, runner=self.runner)
        self.assertIn("tried in the last", r3["skipped"])
        self.assertEqual(len(self.calls), 3)
        # 30 days later a keyword whose lookup failed may be tried again
        later = dt.date(2027, 1, 2)
        r4 = B.gate1(self.root, live=False, today=later, now=dt.datetime(2027, 1, 2, 14, tzinfo=dt.timezone.utc),
                     remaining=45, runner=self.runner)
        self.assertTrue(r4["planned"])

    def test_not_before_and_bad_max(self):
        r = B.gate1(self.root, live=True, today=dt.date(2026, 11, 1), now=NOW, remaining=450, runner=self.runner)
        self.assertIn("not before", r["skipped"])
        r = B.gate1(self.root, live=True, today=dt.date(2026, 12, 1), max_n=-5, now=NOW, remaining=450,
                    runner=self.runner)
        self.assertEqual(self.calls, [])

    def test_corrupt_run_history_does_not_block(self):
        d = dt.date(2026, 12, 1)
        bl = self.root / "data" / "backlog.json"
        B.run(self.root, today=d, now=NOW)
        doc = json.loads(bl.read_text(encoding="utf-8"))
        doc["gate1_runs"] = [None, "x", {"at": "garbage", "ran": ["bad", {"keyword": None}]}]
        bl.write_text(json.dumps(doc), encoding="utf-8")
        r = B.gate1(self.root, live=False, today=d, now=NOW, remaining=45, runner=self.runner)
        self.assertTrue(r["planned"])


class Helpers(unittest.TestCase):
    def test_head(self):
        self.assertEqual(B.head("Mushroom Colouring Book for Adults"), "mushroom coloring book")
        self.assertEqual(B.head("cottagecore coloring book bold and easy"), "cottagecore coloring book")


if __name__ == "__main__":
    unittest.main()
