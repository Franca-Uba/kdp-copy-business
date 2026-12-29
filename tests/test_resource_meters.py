"""AK-86 slice 2: the resource meters, against missing and broken sources. No network, no Claude usage."""
import datetime as dt
import json
import os
import shutil
import sqlite3
import tempfile
import unittest

import g6_fixtures as F  # noqa: F401  (sets sys.path)
import resource_meters as R
import usage_governor as UG

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 14, 16, 0, tzinfo=UTC)
PLENTY = lambda: {"avail_mb": 4000, "commit_mb": 9000}          # noqa: E731


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="res-")
        for d in ("data/state", "data/spend", "data/g6", "out"):
            os.makedirs(os.path.join(self.root, d))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def put(self, rel, obj):
        with open(os.path.join(self.root, rel), "w", encoding="utf-8") as f:
            f.write(obj if isinstance(obj, str) else json.dumps(obj))

    def meters(self, probe=PLENTY):
        return {m["id"]: m for m in R.collect(self.root, NOW, probe)["meters"]}


class Panel(Base):
    def test_empty_business_never_crashes_and_never_shows_full(self):
        p = R.collect(self.root, NOW, PLENTY)
        m = {x["id"]: x for x in p["meters"]}
        self.assertEqual(m["claude_5h"]["label"], "not yet checked")
        self.assertEqual(m["buffer_queue"]["label"], "not yet checked")
        self.assertEqual(m["drive_space"]["status"], "unknown")
        self.assertEqual(m["youtube_quota"]["label"], "not metered yet")
        self.assertEqual(p["mode"], "normal")

    def test_posting_and_books_come_first_research_last(self):
        order = [m["serves"] for m in R.collect(self.root, NOW, PLENTY)["meters"]]
        self.assertEqual(order[0], "posting")
        self.assertEqual(order[-1], "research")

    def test_corrupt_sources_show_not_yet_checked(self):
        self.put("out/factory-quota.json", "{broken")
        self.put("data/state/g0_drive_backup.json", "[1,2")
        self.put("data/state/g6_coordinator.json", {"metrics": {"posts_scheduled": "many"}})
        self.put("data/spend/ledger.json", "nope")
        self.put("data/archive.db", "this is not sqlite")
        m = self.meters()
        self.assertEqual(m["cloudflare_neurons"]["used"], 0)                     # no file content -> today unknown
        self.assertEqual(m["drive_space"]["label"], "not yet checked")
        self.assertEqual(m["buffer_queue"]["label"], "not yet checked")
        self.assertEqual(m["canopy"]["label"], "not yet checked")
        self.assertIn("unreadable", m["canopy"]["note"])
        self.assertEqual(m["fal_credit"]["label"], "measured")                    # ledger missing -> ceiling

    def test_buffer_full_puts_the_business_in_low_resource_mode(self):
        self.put("data/state/g6_coordinator.json", {"last_run": "2026-11-14T15:00:00Z", "metrics": {"posts_scheduled": 10}})
        p = R.collect(self.root, NOW, PLENTY)
        self.assertEqual(p["mode"], "low-resource mode")
        self.assertIn("Buffer queue", p["why"])

    def test_research_running_out_never_triggers_low_mode(self):
        db = os.path.join(self.root, "data", "archive.db")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE canopy_requests (at TEXT, purpose TEXT)")
        con.executemany("INSERT INTO canopy_requests VALUES (?,?)", [("2026-11-05T00:00:00Z", "gate1")] * 600)
        con.commit()
        con.close()
        p = R.collect(self.root, NOW, PLENTY)
        m = {x["id"]: x for x in p["meters"]}
        self.assertEqual((m["canopy"]["status"], m["canopy"]["used_by"]["gate1"]), ("empty", 600))
        self.assertEqual(p["mode"], "normal")
        self.assertEqual(m["canopy"]["next_refill"], "2026-12-01T00:00:00Z")

    def test_canopy_meter_never_writes_the_ledger(self):
        R.collect(self.root, NOW, PLENTY)
        self.assertFalse(os.path.exists(os.path.join(self.root, "data", "archive.db")))

    def test_cloudflare_exhausted_today(self):
        self.put("out/factory-quota.json", {"2026-11-14": {"calls": 12, "exhausted": True}, "2026-11-13": {"calls": 55}})
        m = self.meters()["cloudflare_neurons"]
        self.assertEqual((m["status"], m["next_refill"]), ("empty", "2026-11-15T00:00:00Z"))

    def test_fal_uses_the_loaded_credit_from_the_spend_tracker(self):
        self.put("data/spend/ledger.json", [{"vendor": "fal.ai", "amount": 10.0, "currency": "USD"},
                                            {"vendor": "Buffer", "amount": 0, "currency": "USD"}])
        self.put("data/g6/ai_video_spend.jsonl", json.dumps({"at": "2026-11-13T18:00:39Z", "usd": 5.04, "seconds": 45,
                                                             "design": "d1", "status": "submitted"}) + "\n")
        m = self.meters()["fal_credit"]
        self.assertEqual(m["limit"], 10.0)
        self.assertIn("US$4.96 left", m["note"])

    def test_ram_probe_missing_or_failing(self):
        self.assertEqual(self.meters(lambda: None)["ram"]["label"], "not yet checked")

        def boom():
            raise OSError("no")
        self.assertEqual(self.meters(boom)["ram"]["label"], "not yet checked")
        self.assertEqual(self.meters(lambda: {"avail_mb": 126, "commit_mb": 900})["ram"]["status"], "low")

    def test_old_reading_without_reading_file_is_shown_with_its_age_and_gates_the_same(self):
        # the main checkout after merge: git-ignored data/claude_usage.json absent, state file has 16:10's reading
        at = NOW - dt.timedelta(hours=3)
        UG.record(self.root, {"used_pct": 3.0, "resets_at": "2026-11-14T20:50:00Z"},
                  {"used_pct": 32.0, "resets_at": "2026-11-20T17:00:00Z"}, "desktop_app", at)
        os.remove(UG.reading_path(self.root))
        m = self.meters()
        w = m["claude_week"]
        self.assertEqual((w["used"], w["label"], w["stale"], w["display"]), (32.0, "estimate", True, "32% used · 3 h ago"))
        self.assertIn("may be higher now", w["note"])
        self.assertEqual(m["claude_5h"]["used"], 3.0)
        # one source of truth: the gate sees the very same numbers
        v = UG.view(self.root, NOW)
        self.assertEqual((v["seven_day"]["used_pct"], v["five_hour"]["used_pct"]), (32.0, 3.0))
        self.assertEqual(UG.building(self.root, NOW)["verdict"], "slow down")
        # writing the state again keeps the reading (it never degrades itself to "unknown")
        UG.write_state(self.root, NOW)
        self.assertEqual(UG.view(self.root, NOW)["seven_day"]["used_pct"], 32.0)

    def test_derived_reset_view_in_state_is_not_taken_as_a_measurement(self):
        self.put("data/state/usage_governor.json", {"usage": {
            "five_hour": {"used_pct": 0.0, "as_of": "2026-11-14T10:00:00Z", "label": "reset since last reading"},
            "seven_day": {"used_pct": "lots", "as_of": "never", "label": "measured"}}})
        m = self.meters()
        self.assertEqual((m["claude_5h"]["label"], m["claude_week"]["label"]), ("not yet checked", "not yet checked"))

    def test_fresh_reading_is_not_greyed(self):
        UG.record(self.root, {"used_pct": 10.0, "resets_at": "2026-11-14T20:50:00Z"}, None, "test", NOW)
        m = self.meters()["claude_5h"]
        self.assertEqual((m["label"], m["stale"], m["display"]), ("measured", False, "10% used · just now"))

    def test_claude_meter_shows_business_reserve_and_building_share(self):
        UG.record(self.root, {"used_pct": 3.0, "resets_at": "2026-11-14T20:50:00Z"},
                  {"used_pct": 32.0, "resets_at": "2026-11-20T17:00:00Z"}, "test", NOW)
        m = self.meters()
        self.assertEqual(m["claude_week"]["split"]["reserved_for_business_pct"], 30.0)
        self.assertEqual(m["claude_week"]["split"]["available_for_building_pct"], 38.0)
        self.assertEqual(m["claude_5h"]["building_verdict"]["verdict"], "slow down")

    def test_state_file_follows_the_agent_contract(self):
        st = R.write_state(self.root, NOW, PLENTY)
        for k in ("agent_id", "status", "reason", "last_run", "last_result", "honesty", "metrics"):
            self.assertIn(k, st)
        self.assertEqual(st["honesty"], "delayed")          # some meters are not readable in an empty root


if __name__ == "__main__":
    unittest.main()
