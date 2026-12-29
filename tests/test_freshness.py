"""Freshness (AK-82): on time / late / stopped is worked out from the schedule, never self-reported.

    python -m unittest tests/test_freshness.py -v
"""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
import freshness as F  # noqa: E402
import dashboard as D  # noqa: E402

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 13, 20, 0, tzinfo=UTC)
REG = {"tasks": {
    "KDP Daily": {"max_gap_h": 26, "evidence": [{"state": "g0_daily"}, {"file": "out/x.log"}]},
    "KDP Fast": {"max_gap_h": 1, "evidence": [{"state": "g0_fast"}]},
    "KDP Logon": {"max_gap_h": None, "evidence": [{"state": "g0_logon"}]},
    "KDP Listed": {"max_gap_h": 26, "evidence": [], "agents": ["g0_listed"]},
    "KDP Broken": "not a dict"},
    "on_demand": {"g0_oneoff": "made once"}}
WIRING = {"g0_inside": "task 'KDP Daily' -> runner", "g0_traced": "task 'KDP Fast'", "g0_daily": "task 'KDP Fast'"}


def write(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")


class Paused(unittest.TestCase):
    def test_off_on_purpose_is_paused_unless_another_task_still_runs_it(self):
        reg = {"tasks": {"A": {"max_gap_h": 26, "may_be_off": "the owner paused it", "evidence": [{"state": "x"}, {"state": "both"}]},
                         "B": {"max_gap_h": 26, "evidence": [{"state": "both"}, {"state": "y"}]}}}
        with tempfile.TemporaryDirectory() as d:
            write(Path(d) / "data/supervisor/registry.json", reg)
            s = F.schedules(Path(d))
        old = NOW - dt.timedelta(days=30)
        self.assertEqual(F.agent_state(old, "OK", s, "x", NOW)["label"], "paused")
        self.assertEqual(F.agent_state(old, "OK", s, "both", NOW)["state"], "stopped")
        self.assertEqual(F.agent_state(old, "OK", s, "y", NOW)["state"], "stopped")


class PausedSourceOnAPage(unittest.TestCase):
    def test_every_page_strip_draws_when_all_its_sources_are_paused(self):
        """25 Dec 2026: the strip did not know a paused source, so /needs, /books and /workflow crashed."""
        ids = sorted({how[1] for _, _, how, _, _ in F.SOURCES if how[0] == "state"})
        reg = {"tasks": {"T": {"max_gap_h": 26, "may_be_off": "the owner paused it", "evidence": [{"state": i} for i in ids]}}}
        old = (NOW - dt.timedelta(days=9)).isoformat()
        with tempfile.TemporaryDirectory() as d:
            write(Path(d) / "data/supervisor/registry.json", reg)
            src = F.sources(Path(d), {i: {"last_run": old} for i in ids}, NOW)
        for page in sorted({x["page"] for x in src}):
            html = D.fresh_strip({"sources": src, "now": NOW}, page)
            if any(x["page"] == page and x["state"] == "ondemand" for x in src):
                self.assertIn("paused", html)
            self.assertNotIn("out of date", html)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "tools").mkdir()
        write(self.root / "data/supervisor/registry.json", REG)
        write(self.root / "data/truth/report.json", {"wiring": WIRING, "generated_at": "2026-11-13T19:50:00Z"})

    def tearDown(self):
        self.tmp.cleanup()

    def st(self, aid, hours_ago, result="OK"):
        last = None if hours_ago is None else NOW - dt.timedelta(hours=hours_ago)
        return F.agent_state(last, result, F.schedules(self.root), aid, NOW)["state"]


class AgentStates(Base):
    def test_period_and_grace(self):
        self.assertEqual(self.st("g0_daily", 25), "ontime")
        self.assertEqual(self.st("g0_daily", 27), "late")
        self.assertEqual(self.st("g0_daily", 53), "stopped")
        self.assertEqual(self.st("g0_daily", None), "never")
        self.assertEqual(self.st("g0_daily", 1, "FAILED"), "failed", "a fresh run that failed is not 'on time'")
        self.assertEqual(self.st("g0_fast", 1.5), "late")

    def test_where_the_schedule_comes_from(self):
        sched = F.schedules(self.root)
        self.assertEqual(sched["agents"]["g0_daily"]["task"], "KDP Daily", "the registry wins over the trace")
        self.assertEqual(sched["agents"]["g0_traced"]["gap_h"], 1.0, "a directly traced task gives a schedule")
        self.assertEqual(sched["agents"]["g0_listed"]["task"], "KDP Listed", "an explicit agents list is read")
        self.assertNotIn("g0_logon", sched["agents"], "a task with no deadline sets no clock")
        self.assertEqual(self.st("g0_inside", 500), "ondemand", "run inside another task only when there is work")
        self.assertEqual(self.st("g0_oneoff", 500), "ondemand")
        self.assertEqual(self.st("g0_inside", 500, "FAILED"), "failed")
        self.assertEqual(self.st("g0_nobody_knows", 1), "unknown", "no schedule known is said, never guessed as fine")

    def test_missing_and_corrupt_registry_never_says_on_time(self):
        for bad in ("{not json", "[]", json.dumps({"tasks": []})):
            write(self.root / "data/supervisor/registry.json", bad)
            write(self.root / "data/truth/report.json", "garbage")
            sched = F.schedules(self.root)
            self.assertTrue(sched["note"])
            self.assertEqual(F.agent_state(NOW, "OK", sched, "g0_daily", NOW)["state"], "unknown")
        (self.root / "data/supervisor/registry.json").unlink()
        self.assertEqual(self.st("g0_daily", 0), "unknown")


class Sources(Base):
    def test_each_kind_and_its_broken_form(self):
        states = {"g0_book_factory": {"last_run": "2026-11-13T19:00:00Z"}, "g7_scorekeeper": {"last_run": "yesterday"},
                  "g0_spend_tracker": "garbage"}
        write(self.root / "data/supervisor/findings.json", {"at": "2026-11-13T17:30:00Z"})     # 2.5 h, allowed 1 h
        write(self.root / "data/g6/content_index.json", "{broken")
        note = self.root / "data/ceo/notes/2026-11-12.md"
        write(note, "old note")
        old = (NOW - dt.timedelta(hours=40)).timestamp()
        os.utime(note, (old, old))
        got = {(x["page"], x["label"]): x for x in F.sources(self.root, states, NOW)}
        self.assertEqual(got[("books", "Book factory")]["state"], "ontime")
        self.assertEqual(got[("today", "Problem check")]["state"], "stopped")
        self.assertEqual(got[("today", "Chief of Staff note")]["state"], "late")
        for key in (("business", "Sales numbers"), ("cost", "Spend ledger"), ("marketing", "Content list"),
                    ("business", "KDP report"), ("cost", "AI use")):
            self.assertEqual((got[key]["state"], got[key]["at"]), ("unknown", None), key)
            self.assertTrue(got[key]["why"])


class OnTheDashboard(Base):
    def agent(self, aid, hours_ago, result="OK", **kw):
        last = (D.utcnow() - dt.timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        write(self.root / f"data/state/{aid}.json", dict({"agent_id": aid, "name": aid, "group": "G0", "kind": "code",
              "status": "LIVE", "reason": "fine", "last_run": last, "last_result": result}, **kw))

    def test_late_and_stopped_agents_reach_today_and_their_own_page(self):
        self.agent("g0_daily", 30)
        self.agent("g0_fast", 9)
        self.agent("g0_oneoff", 900)
        s = D.collect(self.root, allow_jira=False)
        fr = {a["id"]: a["fresh"]["state"] for a in s["agents"] if a.get("source") == "state"}
        self.assertEqual(fr, {"g0_daily": "late", "g0_fast": "stopped", "g0_oneoff": "ondemand"})
        today = D.render("today", s)
        self.assertIn("is late", today)
        self.assertIn("stopped", today)
        self.assertNotIn("Nothing broken", today, "a LIVE agent that stopped running is a problem, whatever its status says")
        self.assertIn("more than twice its allowed gap", D.render("agent", s, key="g0_fast"))
        self.assertIn("runs when needed", D.render("agent", s, key="g0_oneoff"))

    def test_strip_says_not_checked_yet_instead_of_a_time(self):
        html = D.render("today", D.collect(self.root, allow_jira=False))
        self.assertIn("Problem check · not checked yet", html)
        self.assertIn("Truth check ·", html)

    def test_old_chief_of_staff_note_is_marked_out_of_date(self):
        write(self.root / "data/state/g0_ceo.json", {"agent_id": "g0_ceo", "status": "LIVE"})
        note = self.root / "data/ceo/notes/2026-11-10.md"
        write(note, "# Note\nTrust score 36/100")
        old = (D.utcnow() - dt.timedelta(hours=40)).timestamp()
        os.utime(note, (old, old))
        html = D.render("today", D.collect(self.root, allow_jira=False))
        self.assertIn('card ceo stale', html)
        self.assertIn("Numbers in it are from then", html)

    def test_freshness_that_crashes_never_takes_a_page_down(self):
        orig = F.schedules
        F.schedules = lambda root: 1 / 0
        try:
            self.agent("g0_daily", 1)
            s = D.collect(self.root, allow_jira=False)
            for pg in D.RENDER:
                self.assertNotIn("hit an error", D.render(pg, s), pg)
            self.assertEqual({a["fresh"]["state"] for a in s["agents"]}, {"unknown"})
        finally:
            F.schedules = orig


class OpenProblems(Base):
    def findings(self, hours_ago=0.1, **kw):
        at = (D.utcnow() - dt.timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        write(self.root / "data/supervisor/findings.json", dict({"at": at, "fail": [], "unknown": [], "incidents": []}, **kw))

    def today(self):
        return D.render("today", D.collect(self.root, allow_jira=False))

    def test_findings_and_incidents_show_with_what_is_being_done(self):
        self.findings(fail=[{"what": "Backup <failed> twice", "severity": "high", "action": {"type": "open_ticket", "text": "see AK-63"}},
                            {"no_what": 1}, "garbage"],
                      unknown=[{"what": "Task Scheduler could not be read"}],
                      incidents=[{"id": "INC-01", "title": "Tasks skipped on battery", "status": "closed", "why": "proven"},
                                 {"id": "INC-02", "title": "Counts read the wrong field", "status": "open", "why": "no check yet"},
                                 {"id": "INC-03", "title": "Odd status", "status": "banana"}, {"id": "INC-04"}])
        write(self.root / "data/supervisor/incidents.jsonl", json.dumps({"id": "INC-02", "ticket": "AK-77", "date": "2026-11-13",
              "symptom": "0 posted shown"}) + "\n{broken\n")
        html = self.today()
        self.assertIn("Backup &lt;failed&gt; twice", html)
        self.assertIn("ticket opened", html)
        self.assertIn("Could not check: Task Scheduler", html)
        self.assertIn("Known problems · 1 of 3 guarded", html)
        self.assertIn("AK-77", html)
        self.assertIn("0 posted shown", html)
        self.assertNotIn("Nothing broken", html)

    def test_old_missing_and_corrupt_supervisor_list_is_never_a_clean_bill(self):
        self.findings(hours_ago=5)
        html = self.today()
        self.assertIn("Problem check</a> is out of date", html)
        self.assertNotIn("Nothing broken", html)
        write(self.root / "data/supervisor/findings.json", "{broken")
        html = self.today()
        self.assertIn("is out of date", html)
        self.assertNotIn("hit an error", html)
        (self.root / "data/supervisor/findings.json").unlink()
        self.assertIn("NOT YET CHECKED", self.today())


class ContentLibrary(Base):
    def index(self, hours_ago=1, assets=None):
        at = (D.utcnow() - dt.timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        assets = assets if assets is not None else [
            {"id": "a1", "kind": "pinterest_pin", "file": "out/b/pin.jpg", "thumbnail": "out/b/pin.jpg", "exists": True,
             "made_at": "2026-11-09T15:00:00Z", "status": "posted", "uses": [
                 {"post_id": "b:pinterest:1", "platform": "pinterest", "status": "posted", "url": "https://www.pinterest.com/pin/1", "sent_at": "2026-11-13T14:00:00Z"},
                 {"post_id": "b:tiktok:1", "platform": "tiktok", "status": "posted", "url": None},
                 {"post_id": "b:instagram:1", "platform": "instagram", "status": "failed", "why": "Media <too> long", "url": "javascript:alert(1)"}, "junk"]},
            {"id": "a2", "kind": "video_ai_hands", "file": "out/b/v.mp4", "thumbnail": None, "exists": False, "ai_label_needed": True,
             "made_at": "not a date", "status": "not used yet", "uses": []},
            {"no_id": True}, "junk"]
        write(self.root / "data/g6/content_index.json", {"schema": "g6.content_index/v1", "generated_at": at,
              "books": [{"slug": "b", "title": "Book B", "counts": {}, "assets": assets}, "junk"]})

    def page(self, **q):
        s = D.collect(self.root, allow_jira=False)
        s["q"] = {k: [v] for k, v in q.items()}
        return D.render("marketing", s)

    def test_cards_links_reasons_and_filters(self):
        self.index()
        html = self.page()
        self.assertEqual(html.count("card clc"), 2)
        self.assertIn('href="https://www.pinterest.com/pin/1"', html)
        self.assertIn("Posted by phone: TikTok gives no link", html)
        self.assertIn("Media &lt;too&gt; long", html)
        self.assertNotIn("javascript:alert", html, "only https links from the index are ever made clickable")
        self.assertIn("file missing", html)
        self.assertIn(">AI<", html)
        self.assertIn("date unknown", html)
        self.assertEqual(self.page(cl="posted").count("card clc"), 1)
        self.assertEqual(self.page(pl="tiktok").count("card clc"), 1)
        self.assertIn("Nothing matches this filter", self.page(cl="<script>alert(1)</script>"))
        self.assertNotIn("<script>alert", self.page(cl="<script>alert(1)</script>"))

    def test_missing_corrupt_and_old_index_say_so(self):
        self.assertIn("has not been built yet", self.page())
        write(self.root / "data/g6/content_index.json", "{broken")
        self.assertIn("NOT YET CHECKED", self.page())
        write(self.root / "data/g6/content_index.json", {"books": "nope"})
        self.assertNotIn("hit an error", self.page())
        self.index(hours_ago=40)
        self.assertIn("may be missing", self.page())


class NewCodeAfterAMerge(unittest.TestCase):
    def test_health_says_stale_when_code_on_disk_is_newer(self):
        self.assertFalse(D.code_is_stale())
        orig = D.CODE_AT_START
        D.CODE_AT_START = orig - 60
        try:
            self.assertTrue(D.code_is_stale())
            with tempfile.TemporaryDirectory() as tmp:
                self.assertIn("new version loading", D.render("today", D.collect(Path(tmp), allow_jira=False)))
        finally:
            D.CODE_AT_START = orig


if __name__ == "__main__":
    unittest.main()
