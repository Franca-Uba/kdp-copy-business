"""AK-97: never waste a publishing slot. Canopy pay-as-you-go caps and the book factory's 2-book buffer."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [os.path.join(ROOT, "tools"), os.path.join(ROOT, "tools", "agents")]
import book_factory as F  # noqa: E402
import canopy_ledger as L  # noqa: E402

def put(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        f.write(obj if isinstance(obj, str) else json.dumps(obj))


DONE = {"status": "done", "reason": "ok"}


class Ledger(unittest.TestCase):
    def setUp(self):
        self.con = L.connect(os.path.join(tempfile.mkdtemp(), "a.db"))

    def fill(self, n, purpose="gate1"):
        self.con.executemany("INSERT INTO canopy_requests (at, purpose, asin, ok, note) VALUES (?,?,?,?,?)",
                             [(L.now(), purpose, None, 1, None)] * n)
        self.con.commit()

    def test_caps_match_five_dollar_hard_cap(self):
        self.assertEqual(L.TOTAL_CAP, 600)
        self.assertEqual(sum(L.CAPS.values()), L.TOTAL_CAP)
        self.assertAlmostEqual((L.TOTAL_CAP - L.FREE_PER_MONTH) * L.PRICE_USD, L.HARD_CAP_USD)

    def test_paid_flag_and_cost(self):
        self.fill(99)
        L.spend(self.con, "gate1", lambda: 1)          # the 100th: still free
        L.spend(self.con, "gate1", lambda: 1)          # the 101st: paid
        flags = [r[0] for r in self.con.execute("SELECT paid FROM canopy_requests WHERE note IS NULL AND rowid > 99")]
        self.assertEqual(flags, [0, 1])
        s = L.summary(self.con)
        self.assertEqual((s["billing"]["paid_used"], s["billing"]["est_cost_usd"]), (1, 0.01))

    def test_hard_stop_at_cap_even_with_unknown_purpose_spend(self):
        self.fill(L.TOTAL_CAP, purpose="mystery")      # something spent outside the purposes
        with self.assertRaises(L.BudgetExceeded):
            L.spend(self.con, "gate1", lambda: self.fail("must not call"))
        self.assertEqual(L.summary(self.con)["billing"]["est_cost_usd"], 5.0)

    def test_gate1_cap_holds(self):
        self.fill(L.CAPS["gate1"])
        with self.assertRaises(L.BudgetExceeded):
            L.spend(self.con, "gate1", lambda: self.fail("must not call"))
        L.spend(self.con, "scout", lambda: 1)          # the scout's own share is untouched

    def test_old_archive_is_migrated(self):
        db = os.path.join(tempfile.mkdtemp(), "old.db")
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE canopy_requests (at TEXT NOT NULL, purpose TEXT NOT NULL, asin TEXT, "
                  "ok INTEGER NOT NULL, note TEXT)")
        c.execute("INSERT INTO canopy_requests VALUES ('2026-11-01T00:00:00Z','sampler',NULL,1,NULL)")
        c.commit()
        c.close()
        con = L.connect(db)
        L.spend(con, "gate1", lambda: 1)
        self.assertEqual(L.used(con, None, L.now()[:7]) >= 1, True)


class Buffer(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.root, "data", "plans"))
        self.started = []

    def book(self, bid, done=(), current=None, live=False, source=None, raw=None):
        d = os.path.join(self.root, "out", bid)
        os.makedirs(d, exist_ok=True)
        if raw is not None:
            put(os.path.join(d, "factory.json"), raw)
            return
        f = {"book_id": bid, "current": current, "stages": {s: DONE for s in done}}
        if source:
            f["source"] = {"backlog_id": source}
        put(os.path.join(d, "factory.json"), f)
        if live:
            put(os.path.join(d, "live.json"), {"asin": "B0X"})

    def backlog(self, cands):
        put(os.path.join(self.root, "data", "backlog.json"), {"candidates": cands})

    def plan(self, cid, status="ready-for-factory", title="The Glasshouse Garden"):
        put(os.path.join(self.root, "data", "plans", f"{cid}.json"), {"title": title, "status": status})

    def starter(self, root, cid, bid, plan):
        self.started.append((cid, bid))
        os.makedirs(os.path.join(root, "out", bid), exist_ok=True)
        return 0

    def go(self, allow=True, **kw):
        return F.refill(self.root, log=lambda m: None, starter=self.starter,
                        governor=lambda: {"allow": allow, "why": "this week is 85% used"}, **kw)

    def test_full_buffer_starts_nothing(self):
        self.book("a", done=F.CHECKED, current="marketing")
        self.book("b", done=F.CHECKED, current="publish")
        self.backlog([{"id": "x", "status": "ready", "title": "X"}])
        self.plan("x")
        r = self.go()
        self.assertEqual((r["action"], self.started), ("full", []))

    def test_short_starts_top_ready_with_plan(self):
        self.book("toad", done=F.CHECKED, current="marketing")
        self.book("cottage", done=F.CHECKED + ("publish",), live=True)   # published: not in the buffer
        self.backlog([{"id": "first", "status": "ready", "title": "First"},
                      {"id": "second", "status": "ready", "title": "Second"}])
        self.plan("second")                                               # 'first' has no plan yet
        r = self.go()
        self.assertEqual(r["action"], "started")
        self.assertEqual(self.started, [("second", "the-glasshouse-garden")])
        self.assertIn("the-glasshouse-garden", r["in_production"])   # the recorded buffer includes the new book
        self.assertEqual(r["published"], ["cottage"])

    def test_one_book_draws_at_a_time(self):
        self.book("new", current="art")
        self.backlog([{"id": "x", "status": "ready"}])
        self.plan("x")
        r = self.go()
        self.assertEqual((r["action"], self.started), ("wait", []))

    def test_draft_plan_waiting_for_gate1_is_not_started(self):
        self.backlog([{"id": "x", "status": "ready"}])
        self.plan("x", status="draft-waits-for-gate1")
        r = self.go()
        self.assertEqual((r["action"], self.started), ("no-concept", []))
        self.assertIn("draft-waits-for-gate1", r["reason"])

    def test_governor_defers(self):
        self.backlog([{"id": "x", "status": "ready", "title": "X"}])
        self.plan("x")
        r = self.go(allow=False)
        self.assertEqual((r["action"], self.started), ("deferred", []))
        self.assertIn("85%", r["reason"])

    def test_governor_crash_defers(self):
        self.backlog([{"id": "x", "status": "ready"}])
        self.plan("x")
        r = F.refill(self.root, log=lambda m: None, starter=self.starter, governor=lambda: 1 / 0)
        self.assertEqual((r["action"], self.started), ("deferred", []))

    def test_owner_no_skips_that_concept(self):
        os.makedirs(os.path.join(self.root, "data", "inbox"))
        with open(os.path.join(self.root, "data", "inbox", "replies.jsonl"), "w") as f:
            f.write(json.dumps({"need_id": "g1_backlog-approve-x", "text": "no", "done": True,
                                "at": "2026-11-16T10:00:00Z"}) + "\n")
        self.backlog([{"id": "x", "status": "ready"}, {"id": "y", "status": "ready", "title": "Y"}])
        self.plan("x")
        self.plan("y", title="Y Book")
        r = self.go()
        self.assertEqual(self.started, [("y", "y-book")])

    def test_already_a_book_is_skipped_and_slug_collision(self):
        self.book("the-glasshouse-garden", done=F.CHECKED + ("publish",), source="x")
        self.backlog([{"id": "x", "status": "ready"}, {"id": "z", "status": "ready"}])
        self.plan("x")
        self.plan("z")                                  # same title as the published book
        self.go()
        self.assertEqual(self.started, [("z", "the-glasshouse-garden-2")])

    def test_broken_inputs(self):
        self.book("junk", raw="{not json")             # unreadable book: counted as being made, never over-start
        r = self.go()
        self.assertIn(r["action"], ("wait",))
        os.remove(os.path.join(self.root, "out", "junk", "factory.json"))
        put(os.path.join(self.root, "data", "backlog.json"), "[]")   # wrong shape
        r = self.go()
        self.assertEqual(r["action"], "no-concept")
        self.backlog([{"id": "x", "status": "ready"}, "garbage", {"status": "ready"}])
        put(os.path.join(self.root, "data", "plans", "x.json"), "{broken")
        r = self.go()
        self.assertEqual((r["action"], self.started), ("no-concept", []))

    def test_passed_but_no_concept_is_named(self):
        self.backlog([{"id": "h", "status": "needs-concept", "title": "Cozy Halloween"},
                      {"id": "v", "status": "needs-gate1"}])
        r = self.go()
        self.assertEqual(r["action"], "no-concept")
        self.assertIn("passed Gate 1 but still need a concept", r["reason"])
        self.assertIn("Cozy Halloween", r["reason"])

    def test_refused_bridge_is_reported(self):
        self.backlog([{"id": "x", "status": "ready"}])
        self.plan("x")
        r = F.refill(self.root, log=lambda m: None, starter=lambda *a: 2, governor=lambda: {"allow": True})
        self.assertEqual(r["action"], "refused")

    def test_state_carries_buffer(self):
        self.book("toad", done=F.CHECKED, current="marketing")
        self.go()
        st = F.write_state(self.root, None, "OK")
        self.assertEqual((st["metrics"]["buffer_target"], st["metrics"]["buffer_ready"]), (2, 1))
        self.assertEqual(st["buffer"]["action"], "no-concept")


class OneCrowdingRule(unittest.TestCase):
    """AK-97 (lead, 2026-11-16): Gate 1 and the Devil's Advocate agree: 3+ entrenched rivals = no room."""

    def test_gate1_and_devils_advocate_agree(self):
        import g0_devils_advocate as DA
        import niche_gate as NG
        self.assertEqual(NG.MAX_MOATS + 1, 3)          # Gate 1 fails when len(moats) > MAX_MOATS
        sev = lambda n: [o["severity"] for o in DA.check_saturation(
            {"verdict": "PASS", "evidence": {"entrenched_incumbents": n}, "reasons": []})]
        self.assertEqual(sev(2), ["medium"])
        self.assertEqual(sev(3), ["high"])
        self.assertEqual(sev(0), [])
        self.assertEqual(sev("3"), [])                 # broken evidence: no crash, no invented objection

    def test_valentine_phrasings_are_one_niche(self):
        import g1_backlog as B
        for k in ("valentines day coloring book for adults", "Valentine's Day Coloring Book",
                  "valentines coloring book"):
            self.assertEqual(B.head(k), "valentine coloring book", k)
        # AK-144: a kids phrasing is its own audience (one kids Valentine niche), not the adult book's variant
        for k in ("valentine coloring books for kids", "valentines day coloring book for toddlers"):
            self.assertEqual(B.head(k), "valentine coloring book for kids", k)
        self.assertEqual(B.head(""), "")
        self.assertEqual(B.head(None), "")


class FactoryPriority(unittest.TestCase):
    """AK-97 (lead, 2026-11-16): the factory's start check is P1; AI steps inside a book keep their own priority."""

    def test_start_is_p1_but_ai_steps_are_not(self):
        import datetime as dt
        import usage_governor as UG
        root = tempfile.mkdtemp()
        now = dt.datetime(2026, 11, 16, 20, 0, tzinfo=dt.timezone.utc)
        week = {"used_pct": 85.0, "resets_at": "2026-11-20T00:00:00Z"}
        UG.record(root, None, week, "test", now)
        self.assertTrue(UG.decide(root, F.AGENT_ID, None, now)["allow"])           # the start goes ahead at 85%
        for aid in ("g6_content_writer", "g6_content_reviewer", "g3_cover_generator", "g2_concept_ai", "g1_seed_writer"):
            if aid == "g6_content_reviewer":                                       # posting-critical by its own rule
                continue
            self.assertFalse(UG.decide(root, aid, None, now)["allow"], aid)        # AI steps still wait

    def test_factory_never_calls_claude_under_its_own_id(self):
        import re as _re
        src = open(F.__file__, encoding="utf-8").read()
        self.assertNotIn("run_job(", src)                                          # no Claude job from the factory
        self.assertEqual(len(_re.findall(r"UG\.decide\(", src)), 1)              # the one start check
        import g6_content_writer_ai as CW
        import g3_cover_generator as G3
        self.assertNotEqual(CW.AGENT_ID, F.AGENT_ID)
        self.assertNotEqual(G3.AGENT_ID, F.AGENT_ID)


class BacklogSeesStartedBooks(unittest.TestCase):
    def test_started_candidate_is_in_production_before_its_concept_exists(self):
        import g1_backlog as B
        from pathlib import Path
        root = Path(tempfile.mkdtemp())
        put_dir = root / "out" / "love-letters"
        put_dir.mkdir(parents=True)
        put(put_dir / "factory.json", {"book_id": "love-letters", "source": {"backlog_id": "valentine-coloring-book"}})
        (root / "out" / "junk").mkdir()
        put(root / "out" / "junk" / "factory.json", "{broken")              # broken file: ignored, no crash
        (root / "out" / "nosrc").mkdir()
        put(root / "out" / "nosrc" / "factory.json", {"source": None})
        self.assertEqual(B.factory_started(root), {"valentine-coloring-book": "out/love-letters/"})
        self.assertEqual(B.factory_started(Path(tempfile.mkdtemp())), {})


if __name__ == "__main__":
    unittest.main()
