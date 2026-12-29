"""Broken-input tests for tools/slot_ledger.py (AK-18).

    python -m unittest tests/test_slot_ledger.py -v
"""
import contextlib
import datetime as dt
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import slot_ledger as L  # noqa: E402

UTC = dt.timezone.utc


def T(s):
    return L.parse_when(s)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = Path(self.tmp.name) / "slot_ledger.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, kind, at, now=None, override=None, **kw):
        rec = {"kind": kind, "_at": T(at), **kw}
        if kind != "void":
            rec.setdefault("format", "paperback")
        if kind in ("publish", "draft", "submit"):
            rec.setdefault("title", "Book")
        if kind in ("hold", "void"):
            rec.setdefault("reason", "test")
        return L.append(self.p, rec, T(now or at), override)

    def cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = L.main(["--ledger", str(self.p), *args])
        return code, out.getvalue()


class WeekBoundary(Base):
    def test_exactly_sunday_midnight_utc_is_the_new_week(self):
        self.assertEqual(L.week_start(T("2026-11-08T00:00:00Z")), T("2026-11-08T00:00:00Z"))
        self.assertEqual(L.week_start(T("2026-11-07T23:59:59Z")), T("2026-11-01T00:00:00Z"))
        self.assertEqual(L.next_reset(T("2026-11-08T00:00:00Z")), T("2026-11-15T00:00:00Z"))
        self.assertEqual(L.next_reset(T("2026-11-07T23:59:59Z")), T("2026-11-08T00:00:00Z"))

    def test_every_weekday_maps_to_the_preceding_sunday(self):
        for d in range(1, 8):  # Sun 1 Nov .. Sat 7 Nov 2026
            self.assertEqual(L.week_start(T(f"2026-11-0{d}T12:00Z")), T("2026-11-01T00:00Z"), d)

    def test_slots_reset_at_the_boundary(self):
        self.add("publish", "2026-11-07T23:00Z")
        self.add("publish", "2026-11-07T23:59:59Z")
        with self.assertRaises(L.LedgerError):
            self.add("publish", "2026-11-07T23:59:59Z")
        self.add("publish", "2026-11-08T00:00:00Z")  # new week: allowed


class TorontoVsUtc(Base):
    def test_saturday_evening_toronto_winter_is_next_kdp_week(self):
        # Sat 7 Nov 2026 19:30 EST = Sun 8 Nov 00:30 UTC
        t = T("2026-11-07 19:30")
        self.assertEqual(t, T("2026-11-08T00:30Z"))
        self.assertEqual(L.week_start(t), T("2026-11-08T00:00Z"))
        self.assertEqual(L.week_start(T("2026-11-07 18:59")), T("2026-11-01T00:00Z"))

    def test_saturday_evening_toronto_summer_flips_an_hour_later(self):
        # EDT: reset is Sat 20:00 local
        self.assertEqual(L.week_start(T("2026-10-03 19:59")), T("2026-09-27T00:00Z"))
        self.assertEqual(L.week_start(T("2026-10-03 20:00")), T("2026-10-04T00:00Z"))

    def test_naive_time_is_stored_as_utc(self):
        line = self.add("publish", "2026-11-07 19:30", now="2026-11-08T01:00Z")
        self.assertEqual(line["at"], "2026-11-08T00:30:00Z")

    def test_cli_warns_when_local_day_and_kdp_week_differ(self):
        code, out = self.cli("--now", "2026-11-08T02:00Z", "publish", "Late", "--at", "2026-11-07 19:30")
        self.assertEqual(code, 0, out)
        self.assertIn("counts in the week starting Sun 08 Nov", out)


class SlotCap(Base):
    def test_third_publish_refused_and_not_written(self):
        self.add("publish", "2026-11-02T10:00Z")
        self.add("publish", "2026-11-03T10:00Z")
        before = self.p.read_text()
        with self.assertRaisesRegex(L.LedgerError, "only 2 new paperback"):
            self.add("publish", "2026-11-04T10:00Z")
        self.assertEqual(self.p.read_text(), before)

    def test_hold_uses_a_slot(self):
        self.add("hold", "2026-11-02T10:00Z")
        self.add("publish", "2026-11-03T10:00Z")
        with self.assertRaises(L.LedgerError):
            self.add("publish", "2026-11-04T10:00Z")

    def test_two_drafts_use_up_creation(self):
        self.add("draft", "2026-11-02T10:00Z")
        self.add("draft", "2026-11-02T11:00Z")
        with self.assertRaisesRegex(L.LedgerError, "created"):
            self.add("publish", "2026-11-03T10:00Z")
        self.add("submit", "2026-11-03T10:00Z")  # submitting a draft is still allowed
        s = L.summary(self.p, T("2026-11-03T12:00Z"))
        self.assertEqual(s["formats"]["paperback"]["left"], 0)

    def test_formats_are_separate(self):
        self.add("publish", "2026-11-02T10:00Z")
        self.add("publish", "2026-11-02T11:00Z")
        self.add("publish", "2026-11-02T12:00Z", format="ebook")

    def test_void_frees_the_slot(self):
        self.add("publish", "2026-11-02T10:00Z")
        bad = self.add("publish", "2026-11-02T11:00Z")
        self.add("void", "2026-11-02T12:00Z", ref=bad["id"])
        self.add("publish", "2026-11-03T10:00Z")
        with self.assertRaises(L.LedgerError):
            self.add("void", "2026-11-03T11:00Z", ref=bad["id"])  # already voided

    def test_future_and_pre_rule_times_refused(self):
        with self.assertRaisesRegex(L.LedgerError, "future"):
            self.add("publish", "2026-11-09T10:00Z", now="2026-11-08T10:00Z")
        with self.assertRaisesRegex(L.LedgerError, "before"):
            self.add("publish", "2026-09-20T10:00Z", now="2026-11-08T10:00Z")

    def test_status_counts_left_and_reset(self):
        self.add("publish", "2026-11-02T10:00Z")
        s = L.summary(self.p, T("2026-11-04T12:00Z"))
        f = s["formats"]["paperback"]
        self.assertEqual(f["left"], 1)
        self.assertEqual([t["state"] for t in f["tiles"]], ["used", "empty"])
        self.assertEqual(s["reset"], T("2026-11-08T00:00Z"))
        self.assertEqual(s["until_reset"], dt.timedelta(days=3, hours=12))


class Tripwire(Base):
    def test_third_hold_in_a_row_refused_across_weeks(self):
        self.add("publish", "2026-11-02T10:00Z")
        self.add("hold", "2026-11-05T10:00Z")
        self.add("hold", "2026-11-09T10:00Z")  # next week
        s = L.summary(self.p, T("2026-11-09T11:00Z"))
        self.assertTrue(s["tripped"])
        with self.assertRaisesRegex(L.LedgerError, "TRIPWIRE"):
            self.add("hold", "2026-11-10T10:00Z")

    def test_override_is_recorded_and_wire_stays_tripped(self):
        self.add("hold", "2026-11-02T10:00Z")
        self.add("hold", "2026-11-03T10:00Z")
        line = self.add("hold", "2026-11-09T10:00Z", override="Gate 1 fix in progress, AK-19")
        self.assertEqual(line["override"], "Gate 1 fix in progress, AK-19")
        self.assertEqual(len(L.summary(self.p, T("2026-11-09T11:00Z"))["streak"]), 3)
        with self.assertRaises(L.LedgerError):
            self.add("hold", "2026-11-10T10:00Z", override="   ")

    def test_a_publish_resets_the_streak(self):
        self.add("hold", "2026-11-02T10:00Z")
        self.add("publish", "2026-11-03T10:00Z")
        self.add("hold", "2026-11-09T10:00Z")
        self.assertFalse(L.summary(self.p, T("2026-11-09T11:00Z"))["tripped"])

    def test_unrecorded_slots_are_empty_not_holds(self):
        # AK-181: on 7 Dec five unrecorded slots read as "Gate 1 broken: 5 HOLDs in a row" while the real
        # cause was a finished book waiting for the owner's upload. An empty slot is not a Gate 1 verdict.
        self.add("publish", "2026-11-02T10:00Z")
        self.add("publish", "2026-11-03T10:00Z")
        s = L.summary(self.p, T("2026-11-29T09:00Z"))          # weeks of 8, 15 and 22 Nov: 6 empty slots
        self.assertFalse(s["tripped"])
        self.assertEqual(s["streak"], [])
        self.assertEqual(len(s["empty"]), 6)
        self.add("hold", "2026-11-29T10:00Z")                    # a real HOLD is still allowed: 1 of 2

    def test_empty_slots_neither_count_nor_break_a_hold_streak(self):
        self.add("hold", "2026-11-02T10:00Z", reason="nothing passed Gate 2")
        self.add("hold", "2026-11-03T10:00Z", reason="still nothing")   # week of 1 Nov: 2 real HOLDs
        s = L.summary(self.p, T("2026-11-20T09:00Z"))                # week of 8 Nov: 2 empty slots
        self.assertTrue(s["tripped"])
        self.assertEqual([d["kind"] for d in s["streak"]], ["hold", "hold"])
        with self.assertRaisesRegex(L.LedgerError, "TRIPWIRE"):
            self.add("hold", "2026-11-20T10:00Z")

    def test_publish_clears_empty_slots(self):
        self.add("publish", "2026-11-02T10:00Z")
        self.add("publish", "2026-11-17T10:00Z")
        s = L.summary(self.p, T("2026-11-18T09:00Z"))
        self.assertEqual(s["empty"], [])


    def test_current_week_empty_slots_are_not_yet_silent(self):
        self.add("publish", "2026-11-02T10:00Z")
        self.add("publish", "2026-11-03T10:00Z")
        self.assertFalse(L.summary(self.p, T("2026-11-14T23:59:59Z"))["tripped"])

    def test_cli_status_exit_code_3_when_tripped(self):
        self.add("hold", "2026-11-02T10:00Z")
        self.add("hold", "2026-11-03T10:00Z")
        code, out = self.cli("--now", "2026-11-04T10:00Z", "status")
        self.assertEqual(code, 3)
        self.assertIn("TRIPWIRE", out)


class BrokenLedger(Base):
    def test_missing_file(self):
        s = L.summary(self.p, T("2026-11-04T10:00Z"))
        self.assertTrue(s["ok"])
        self.assertFalse(s["exists"])
        self.assertEqual(s["formats"]["paperback"]["left"], 2)

    def test_empty_file(self):
        self.p.write_text("")
        s = L.summary(self.p, T("2026-11-04T10:00Z"))
        self.assertTrue(s["ok"])
        self.assertEqual(s["n_entries"], 0)

    def test_bom_and_blank_lines_are_fine(self):
        self.add("publish", "2026-11-02T10:00Z")
        self.p.write_bytes(b"\xef\xbb\xbf\n" + self.p.read_bytes() + b"\n")
        self.assertTrue(L.summary(self.p, T("2026-11-04T10:00Z"))["ok"])

    def assertBroken(self, content: bytes, needle: str):
        self.p.write_bytes(content)
        s = L.summary(self.p, T("2026-11-04T10:00Z"))
        self.assertFalse(s["ok"])
        self.assertTrue(any(needle in e for e in s["errors"]), s["errors"])
        with self.assertRaisesRegex(L.LedgerError, "nothing was written"):
            self.add("publish", "2026-11-04T10:00Z")
        self.assertEqual(self.p.read_bytes(), content)
        code, out = self.cli("--now", "2026-11-04T10:00Z", "status")
        self.assertEqual(code, 2)
        self.assertIn("UNREADABLE", out)

    def good(self, **kw):
        d = {"v": 1, "id": 1, "kind": "publish", "format": "paperback", "title": "A", "at": "2026-11-02T10:00:00Z"}
        d.update(kw)
        return (json.dumps(d) + "\n").encode()

    def test_garbage(self):
        self.assertBroken(b"this is not json\n", "not valid JSON")

    def test_cut_off_last_line(self):
        self.assertBroken(self.good() + b'{"v": 1, "id": 2, "kin', "cut off")

    def test_binary(self):
        self.assertBroken(b"\xff\xfe\x00\x01", "not UTF-8")

    def test_duplicate_id(self):
        self.assertBroken(self.good() + self.good(), "not after")

    def test_local_time_stored_without_zone(self):
        self.assertBroken(self.good(at="2026-11-02T10:00:00"), "UTC")

    def test_unknown_kind_and_format(self):
        self.assertBroken(self.good(kind="publishd"), "unknown kind")
        self.assertBroken(self.good(format="pdf"), "unknown format")

    def test_hold_without_reason(self):
        self.assertBroken(self.good(kind="hold", title=None), "reason")

    def test_void_pointing_nowhere(self):
        self.assertBroken(self.good() + self.good(id=2, kind="void", ref=9, reason="x"), "not an earlier line")

    def test_json_array_line(self):
        self.assertBroken(b"[1,2]\n", "not a JSON object")


class EmptySlotCause(unittest.TestCase):
    """AK-181: name the real reason a slot is empty, from the agents' own reports. Broken input included."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "data" / "state").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, rel, obj=None, raw=None):
        (self.root / rel).write_text(raw if raw is not None else json.dumps(obj), encoding="utf-8")

    def test_waiting_upload_comes_first_then_failed_book(self):
        self.put("data/state/g0_book_factory.json", {"books": [
            {"book_id": "love-letters", "stage": "publish", "stage_label": "Publish on KDP", "status": "waiting"},
            {"book_id": "hedgewitch", "stage": "concept", "stage_label": "Concept", "status": "failed", "reason": "x"},
            {"book_id": "toadstool", "stage": "publish", "status": "finished"}]})
        self.put("data/backlog.json", {"counts": {"ready": 11}})
        c = L.empty_slot_cause(self.root)
        self.assertEqual(c["kind"], "waiting_on_owner")
        self.assertEqual([x["kind"] for x in c["causes"]], ["waiting_on_owner", "factory_failed"])
        self.assertEqual(c["causes"][0]["books"][0]["book_id"], "love-letters")
        self.assertEqual(c["causes"][1]["books"][0]["stage"], "Concept")

    def test_no_ready_concept(self):
        self.put("data/state/g0_book_factory.json", {"books": []})
        self.put("data/backlog.json", {"candidates": [{"status": "needs-gate1"}, {"status": "rejected"}]})
        self.assertEqual(L.empty_slot_cause(self.root)["kind"], "no_ready_concept")

    def test_broken_and_missing_reports_say_unknown_never_raise(self):
        self.assertEqual(L.empty_slot_cause(self.root)["kind"], "unknown")             # nothing there
        self.put("data/state/g0_book_factory.json", raw="{garbage")
        self.put("data/backlog.json", raw="[1, 2")
        c = L.empty_slot_cause(self.root)
        self.assertEqual(c["kind"], "unknown")
        self.assertIn("unreadable", c["causes"][0]["fix"])
        self.put("data/state/g0_book_factory.json", {"books": ["junk", 5, None, {"status": "failed"}]})
        self.put("data/backlog.json", {"counts": {"ready": "eleven"}, "candidates": "nope"})
        c = L.empty_slot_cause(self.root)
        self.assertEqual(c["kind"], "factory_failed")
        self.assertEqual(c["causes"][0]["books"][0]["book_id"], "?")


if __name__ == "__main__":
    unittest.main()
