"""Book dates (AK-82): the factory's estimates for a book in progress, and how the dashboard shows them.

Every date is an estimate: it says "about", is recomputed on every run, and is never shown when a stage failed.

    python -m unittest tests/test_book_dates.py -v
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
sys.path.insert(0, str(HERE.parent / "tools" / "agents"))
import book_factory as bf  # noqa: E402
import dashboard as D  # noqa: E402

UTC = dt.timezone.utc
# Saturday 14 Nov 2026, 17:00 UTC = 12:00 Toronto (EST, UTC-5): tonight's run is 19:15 Toronto = 00:15 UTC Sunday
NOON_SAT = dt.datetime(2026, 11, 14, 17, 0, tzinfo=UTC)


def write(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "tools").mkdir()
        write(self.root / "out/test-book/concept.json", {"title": "Test Book", "design_count": 54, "page_count": 110})

    def tearDown(self):
        self.tmp.cleanup()

    def factory(self, stages=None, days=None, checkpoints=None, finished=False, **settings):
        f = {"book_id": "test-book", "current": "art", "stages": stages or {"concept": {"status": "done"},
             "art": {"status": "waiting", "reason": "52 of 54 pages done"}},
             "settings": dict(bf.DEFAULTS, **settings), "checkpoints": checkpoints or {},
             "art": {"days": days if days is not None else [{"pages_done": 23}, {"pages_done": 52}], "fail_runs": {}, "swaps": []},
             "finished": finished}
        write(self.root / "out/test-book/factory.json", f)

    def tg(self, at=NOON_SAT):
        return bf.targets(bf.Book(str(self.root), "test-book", log=lambda m: None), at)

    def ledger(self, *titles_at):
        write(self.root / "data/slot_ledger.jsonl", "\n".join(json.dumps(
            {"id": i + 1, "kind": "publish", "format": "paperback", "title": t, "at": at, "logged_at": at})
            for i, (t, at) in enumerate(titles_at)) + "\n")


class FactoryEstimates(Base):
    def test_next_run_is_tonight_before_19_15_and_tomorrow_after(self):
        self.assertEqual(bf.next_run(NOON_SAT), dt.datetime(2026, 11, 15, 0, 15, tzinfo=UTC))
        late = dt.datetime(2026, 11, 15, 1, 0, tzinfo=UTC)          # Sat 20:00 Toronto
        self.assertEqual(bf.next_run(late), dt.datetime(2026, 11, 16, 0, 15, tzinfo=UTC))

    def test_two_pages_left_then_your_page_look_then_ready(self):
        self.factory()
        t = self.tg()
        self.assertIn("Page art 52/54", t["snapshot"])
        self.assertIn("tonight 19:15", t["snapshot"])
        steps = {x["stage"]: x for x in t["steps"]}
        self.assertEqual(steps["art"]["eta"], "2026-11-15T00:15:00Z")
        self.assertEqual(steps["review"]["eta"], "2026-11-16T00:15:00Z", "her look at the sheet costs one more nightly run")
        self.assertTrue(steps["review"]["you"])
        self.assertEqual(t["ready"], "2026-11-16T00:15:00Z")
        self.assertEqual(t["live_by"], "2026-11-19T00:15:00Z", "72 h of KDP review")
        self.assertEqual(t["publish_by"], "2026-11-22T00:00:00Z", "ready Sunday falls in the next KDP week")
        self.assertIsNone(t["stopped"])

    def test_many_pages_left_use_the_books_own_pace(self):
        self.factory(stages={"concept": {"status": "done"}, "art": {"status": "waiting"}},
                     days=[{"pages_done": 0}, {"pages_done": 10}], page_review="skip")
        t = self.tg()
        self.assertIn("Page art 10/54", t["snapshot"])
        self.assertEqual(t["steps"][0]["eta"], "2026-11-19T00:15:00Z", "44 pages at 10 a night = 5 nights")
        self.assertTrue(any("own pace" in a for a in t["assumes"]))
        self.assertEqual(t["ready"], t["steps"][0]["eta"], "page review switched off: no extra night")

    def test_no_history_uses_the_free_allowance(self):
        self.factory(days=[], page_review="skip")
        t = self.tg()
        self.assertEqual(t["steps"][0]["eta"], "2026-11-16T00:15:00Z", "54 pages at 29 a night = 2 nights")
        self.assertTrue(any("29" in a for a in t["assumes"]))

    def test_full_week_moves_publish_by_to_the_next_week(self):
        self.factory(page_review="skip")
        self.ledger(("A", "2026-11-16T15:00:00Z"), ("B", "2026-11-17T15:00:00Z"))
        self.assertEqual(self.tg()["publish_by"], "2026-11-29T00:00:00Z")

    def test_damaged_ledger_gives_no_publish_date_and_says_why(self):
        self.factory(page_review="skip")
        write(self.root / "data/slot_ledger.jsonl", "{broken\n")
        t = self.tg()
        self.assertIsNone(t["publish_by"])
        self.assertTrue(any("publish date unknown" in a for a in t["assumes"]))
        self.assertTrue(t["ready"], "the ready date does not depend on the ledger")

    def test_a_failed_stage_stops_every_date(self):
        self.factory(stages={"concept": {"status": "done"}, "art": {"status": "done"}, "review": {"status": "done"},
                             "compose": {"status": "failed", "reason": "Gate 3 refused the gutter"}})
        t = self.tg()
        self.assertIn("Gate 3 refused", t["stopped"])
        self.assertIsNone(t["ready"])
        self.assertIsNone(t["live_by"])

    def test_finished_book_has_no_dates(self):
        self.factory(finished=True)
        self.assertEqual((self.tg()["snapshot"], self.tg()["ready"]), ("Published", None))

    def test_state_file_carries_targets_and_survives_a_broken_concept(self):
        self.factory()
        st = bf.write_state(str(self.root))
        self.assertEqual(st["books"][0]["targets"]["snapshot"][:14], "Page art 52/54")
        write(self.root / "out/test-book/concept.json", "{broken")
        st = bf.write_state(str(self.root))
        self.assertIn("targets", st["books"][0], "the state is still written")
        self.assertNotIn("Page art 52/54", st["books"][0]["targets"].get("snapshot") or "")

    def test_publish_card_is_due_today_when_the_package_is_ready(self):
        self.factory(stages={k: {"status": "done"} for k in bf.STAGES[:-1]} | {"publish": {"status": "waiting"}})
        f = json.loads((self.root / "out/test-book/factory.json").read_text(encoding="utf-8"))
        f["current"] = "publish"
        write(self.root / "out/test-book/factory.json", f)
        import publish_kit                       # AK-113: the card needs a complete publish kit; this test has none
        real, publish_kit.check = publish_kit.check, lambda book_dir: []
        try:
            items = bf.book_needs(bf.Book(str(self.root), "test-book", log=lambda m: None))
        finally:
            publish_kit.check = real
        pub = next(x for x in items if x["what"].startswith("Publish"))
        self.assertEqual(pub["due"], dt.date.today().isoformat())
        self.assertIn("publish-kit/0-STEPS.md", pub["where"])


class OnTheBooksPage(Base):
    def state(self, targets):
        write(self.root / "data/state/g0_book_factory.json", {
            "agent_id": "g0_book_factory", "name": "Book Factory", "group": "G0", "kind": "code", "status": "LIVE",
            "last_run": D.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), "last_result": "OK",
            "books": [{"book_id": "test-book", "stage": "art", "stage_label": "Page art", "status": "waiting",
                       "reason": "52 of 54", "targets": targets}]})

    def test_card_and_page_show_snapshot_dates_and_about(self):
        self.factory()
        self.state(bf.targets(bf.Book(str(self.root), "test-book", log=lambda m: None), NOON_SAT))
        s = D.collect(self.root, allow_jira=False)
        books = D.render("books", s)
        self.assertIn("Page art 52/54", books)
        self.assertIn("ready for you ~", books)
        self.assertIn("publish by", books)
        key = next(b["key"] for b in s["books"] if "test" in b["key"])
        page = D.render("book", s, key=key)
        self.assertIn("Ready for you to publish", page)
        self.assertIn("Estimates, not promises", page)
        self.assertIn("✋ you", page)

    def test_failed_stopped_and_garbage_targets_never_show_a_date(self):
        self.factory()
        for tg in ({"stopped": "Interior failed: <boom>", "steps": []}, "garbage", {"steps": "nope", "ready": None}, None):
            self.state(tg)
            s = D.collect(self.root, allow_jira=False)
            key = next(b["key"] for b in s["books"] if "test" in b["key"])
            for html in (D.render("books", s), D.render("book", s, key=key)):
                self.assertNotIn("hit an error", html)
                self.assertNotIn("ready for you ~", html)
            if isinstance(tg, dict) and tg.get("stopped"):
                self.assertIn("Interior failed: &lt;boom&gt;", D.render("books", s))


class ResourcesPanel(unittest.TestCase):
    """AK-86 panel on the Cost page, from data/state/resource_meters.json; broken input never shows a full bar."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "tools").mkdir()
        D._res_cache.clear()

    def tearDown(self):
        self.tmp.cleanup()

    def panel(self, meters, mode="normal", why="", deferred=None, age_min=1):
        at = (D.utcnow() - dt.timedelta(minutes=age_min)).strftime("%Y-%m-%dT%H:%M:%SZ")
        write(self.root / "data/state/resource_meters.json", {"agent_id": "resource_meters", "panel": {
            "updated": at, "mode": mode, "why": why, "meters": meters, "deferred_today": deferred or []}})

    def cost(self):
        return D.render("cost", D.collect(self.root, allow_jira=False))

    def test_rings_rows_and_waiting_list(self):
        split = {"reserved_for_business_pct": 30.0, "available_for_building_pct": 38.0}
        self.panel([
            {"id": "claude_5h", "name": "Claude: this 5-hour window", "used": 3.0, "limit": 100, "unit": "%", "left_pct": 97.0,
             "label": "measured", "as_of": "2026-11-14T16:00:00Z", "split": split, "building_verdict": {"verdict": "slow down", "why": "ahead of pace"}},
            {"id": "claude_week", "name": "Claude: this week", "used": 32.0, "limit": 100, "unit": "%", "left_pct": 68.0,
             "label": "estimate", "split": split},
            {"id": "canopy", "name": "Canopy <lookups>", "used": 95, "limit": 100, "unit": "lookups", "left_pct": 5.0, "label": "measured",
             "used_by": {"sampler": 10, "gate1": 9}, "rule": "caps per purpose"},
            {"id": "youtube_quota", "name": "YouTube API quota", "used": None, "limit": 10000, "left_pct": None, "label": "not metered yet"},
            {"id": "awake", "name": "Laptop awake time", "left_pct": 100, "label": "not metered yet"},
            "junk"],
            mode="low-resource mode", why="Canopy: 5% left",
            deferred=[{"agent_id": "g6_content_writer", "why": "the week is ahead of pace", "next_window": "2026-11-15T08:30:00Z"}])
        html = self.cost()
        self.assertIn("Low-resource mode", html)
        self.assertIn("Canopy: 5% left", html)
        self.assertIn("97%", html)
        self.assertIn("Building: slow down", html)
        self.assertIn("Canopy &lt;lookups&gt;", html)
        self.assertIn("var(--bad)", html, "5% left is red")
        self.assertIn("sampler: 10", html)
        self.assertEqual(html.count('class="mbar none"'), 2, "not metered yet is a dashed bar, never a full one, even if left_pct says 100")
        self.assertIn("Waiting for room · 1", html)
        self.assertIn("g6_content_writer", html)
        self.assertIn("estimate", html)

    def test_normal_and_nothing_waiting(self):
        self.panel([{"id": "ram", "name": "Laptop memory", "used": 1000, "limit": 8000, "unit": "MB", "left_pct": 87.5, "label": "measured"}])
        html = self.cost()
        self.assertIn("Business running normally", html)
        self.assertIn("Nothing waiting", html)

    def test_stale_reading_is_greyed_with_its_display_and_never_a_question_mark(self):
        self.panel([{"id": "claude_week", "name": "Claude: this week", "used": 32.0, "limit": 100, "unit": "%", "left_pct": 68.0,
                     "label": "estimate", "display": "32% used · 3 h ago", "stale": True, "split": {"reserved_for_business_pct": 30.0}},
                    {"id": "claude_5h", "name": "Claude: this 5-hour window", "used": 3.0, "limit": 100, "unit": "%", "left_pct": 97.0,
                     "label": "measured", "display": "3% used · 2 min ago", "stale": False, "split": {}}])
        html = self.cost()
        self.assertIn("32% used · 3 h ago", html)
        self.assertIn("3% used · 2 min ago", html)
        self.assertIn("68%", html)
        self.assertNotIn(">?<", html, "an old reading is shown greyed, not as unknown")
        self.assertEqual(html.count('style="opacity:.55"'), 1, "only the stale ring is greyed")
        self.assertEqual(html.count("old reading"), 1)
        self.assertIn('stroke="var(--faint)"', html)

    def test_unchecked_claude_ring_and_unknown_verdict_say_not_yet_checked(self):
        self.panel([{"id": "claude_5h", "name": "Claude: this 5-hour window", "used": None, "limit": 100, "left_pct": None,
                     "label": "not yet checked", "split": {}, "building_verdict": {"verdict": "unknown"}}])
        html = self.cost()
        self.assertIn("Building: not yet checked", html)
        self.assertIn(">?<", html)

    def test_broken_or_missing_panel_never_crashes(self):
        import resource_meters
        orig = resource_meters.collect
        resource_meters.collect = lambda root: 1 / 0
        try:
            for bad in (None, "{broken", {"panel": "nope"}, {"panel": {"meters": "nope", "updated": "x"}}):
                D._res_cache.clear()
                p = self.root / "data/state/resource_meters.json"
                if bad is None:
                    p.unlink(missing_ok=True)
                else:
                    write(p, bad)
                html = self.cost()
                self.assertNotIn("hit an error", html)
                self.assertIn("could not be read", html)
        finally:
            resource_meters.collect = orig


if __name__ == "__main__":
    unittest.main()
