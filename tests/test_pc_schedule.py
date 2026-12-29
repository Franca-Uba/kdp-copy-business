import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "agents"))
import pc_schedule as ps  # noqa: E402


def task(start, interval=None, kind="CalendarTrigger", **kw):
    return {"triggers": [{"kind": kind, "start": f"2026-11-09T{start}:00-05:00", "interval": interval, "enabled": True}],
            "enabled": True, "start_when_available": True, **kw}


LOCAL = dt.datetime.now().astimezone().tzinfo


def at(h, m):
    return dt.datetime(2026, 12, 9, h, m, tzinfo=LOCAL)


class PcSchedule(unittest.TestCase):
    def test_windows_follow_the_schedule(self):
        tasks = {"KDP A": task("03:00"), "KDP B": task("03:30"), "KDP C": task("19:00"),
                 "KDP Supervisor": task("09:53", "PT10M", "TimeTrigger")}
        t = ps.build({"tasks": tasks}, at(12, 0))
        busy = [(w["from"], w["to"]) for w in t["windows"] if w["busy"]]
        self.assertEqual(busy, [("03:00", "04:15"), ("19:00", "19:45")])   # repeating Supervisor never blocks
        self.assertEqual(t["now"], {"safe": True, "until": "19:00", "next_job": "C"})

    def test_schedule_change_moves_the_table(self):
        a = ps.build({"tasks": {"KDP A": task("03:00")}}, at(12, 0))
        b = ps.build({"tasks": {"KDP A": task("14:00")}}, at(12, 0))
        self.assertNotEqual(a["windows"], b["windows"])
        self.assertEqual(b["now"]["until"], "14:00")

    def test_busy_now_names_the_end_of_the_stretch(self):
        t = ps.build({"tasks": {"KDP A": task("03:00"), "KDP B": task("03:30")}}, at(3, 40))
        self.assertEqual((t["now"]["safe"], t["now"]["until"]), (False, "04:15"))

    def test_facts(self):
        t = ps.build({"tasks": {"KDP A": task("03:00", wake_to_run=True), "KDP B": task("05:00", no_start_on_battery=True)}}, at(1, 0))
        self.assertEqual(t["facts"]["can_wake_pc"], 1)
        self.assertEqual(t["facts"]["skip_on_battery"], 1)

    def test_broken_input_is_never_a_made_up_table(self):
        for bad in ({}, {"tasks": {}}, {"tasks": "x"}, [], None):
            self.assertEqual(ps.build(bad, at(1, 0))["status"], "not yet checked")
        # junk entries are skipped, not crashed on
        t = ps.build({"tasks": {"KDP A": "junk", "KDP B": {"triggers": [None, {"kind": "CalendarTrigger", "start": "garbage"}]},
                                "Other": task("05:00"), "KDP C": task("06:00", enabled=False)}}, at(1, 0))
        self.assertEqual([w for w in t["windows"] if w["busy"]], [])

    def test_run_writes_state_and_handles_missing_or_corrupt_cache(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertEqual(ps.run(root)["honesty"], "not yet checked")
            p = root / ps.CACHE_REL
            p.parent.mkdir(parents=True)
            p.write_text("{not json", encoding="utf-8")
            self.assertEqual(ps.run(root)["status"], "WAITING")
            p.write_text(json.dumps({"tasks": {"KDP A": task("03:00")}}), encoding="utf-8")
            s = ps.run(root)
            self.assertEqual(s["status"], "LIVE")
            on_disk = json.loads((root / "data" / "state" / "pc_schedule.json").read_text(encoding="utf-8"))
            self.assertEqual(on_disk["table"]["windows"], s["table"]["windows"])


if __name__ == "__main__":
    unittest.main()
