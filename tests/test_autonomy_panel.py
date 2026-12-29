"""The "Are we fully autonomous?" panel and the Truth Auditor's recount of it, on deliberately broken input.

    python -m unittest tests/test_autonomy_panel.py
"""
import datetime as dt
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
sys.path.insert(0, str(HERE.parent / "tools" / "agents"))
import dashboard as D  # noqa: E402
import g0_truth_auditor as ta  # noqa: E402

NOW = dt.datetime(2026, 12, 15, 17, 0, tzinfo=dt.timezone.utc)      # 15 Dec, noon in Toronto
DAYS = (12, 13, 14)


def rows(day, n, event="sent", tag="a"):
    """n posts slotted on `day` December, taken through planned -> scheduled -> `event`."""
    out = []
    for i in range(n):
        pid, at = f"book:{tag}:2026-12-{day:02d}:{i}", f"2026-12-{day:02d}T18:00:00Z"
        out.append({"post_id": pid, "event": "planned", "at": at, "due_at": at})
        out.append({"post_id": pid, "event": "scheduled", "at": at})
        if event != "scheduled":
            out.append({"post_id": pid, "event": event, "at": at, **({"sent_at": at} if event == "sent" else {})})
    return out


def good_days():
    return [r for d in DAYS for r in rows(d, 6)]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, rel, data):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")

    def ledger(self, rs, extra=""):
        self.put("data/g6/post_ledger.jsonl", "".join(json.dumps(r) + "\n" for r in rs) + extra)

    def verdict(self):
        a = D.autonomy_days(self.root, NOW)
        return a, D.autonomy_verdict(a)

    def panel(self, jira=None):
        s = {"root": self.root, "now": NOW,
             "jira": {"issues": {k: {"status": v} for k, v in (jira or {}).items()}}}
        return D.autonomy_panel(s)

    def healthy_signals(self):
        self.put("data/supervisor/findings.json", {"at": "2026-12-15T16:55:00Z", "fail": []})
        self.put("data/state/g0_weekly_audit.json", {"last_run": "2026-12-13T16:00:00Z"})


class Verdict(Base):
    def test_three_good_days_is_green(self):
        self.ledger(good_days())
        a, v = self.verdict()
        self.assertEqual((v["state"], v["passed"], v["earliest"]), ("green", 3, None))
        self.assertIn("Fully autonomous", self.panel())

    def test_a_day_with_five_sent_is_not_green(self):
        self.ledger([r for d in DAYS for r in rows(d, 5 if d == 13 else 6)])
        _, v = self.verdict()
        self.assertEqual((v["state"], v["passed"]), ("amber", 2))
        self.assertEqual(v["earliest"], dt.date(2026, 12, 17))   # 14, 15, 16 pass -> morning of the 17th

    def test_one_expired_post_is_red_even_with_six_sent(self):
        self.ledger(good_days() + rows(14, 1, "expired", "x"))
        a, v = self.verdict()
        self.assertEqual(v["state"], "red")
        self.assertEqual([d["expired"] for d in a["days"]], [0, 0, 1])
        self.assertIn("🔴", self.panel())

    def test_scheduled_and_planned_never_count(self):
        self.ledger([r for d in DAYS for r in rows(d, 6, "scheduled")])
        a, v = self.verdict()
        self.assertEqual([d["sent"] for d in a["days"]], [0, 0, 0])
        self.assertEqual(v["state"], "amber")

    def test_latest_event_wins_over_an_earlier_sent(self):
        rs = good_days()
        rs.append({"post_id": "book:a:2026-12-14:0", "event": "failed", "at": "2026-12-14T19:00:00Z"})
        self.ledger(rs)
        self.assertEqual(self.verdict()[0]["days"][2]["sent"], 5)

    def test_replanning_a_missed_post_does_not_erase_the_miss(self):
        pid = "book:x:2026-12-12:0"
        self.ledger(good_days() + rows(12, 1, "expired", "x") + [
            {"post_id": pid, "event": "planned", "at": "2026-12-14T10:00:00Z", "due_at": "2026-12-14T18:00:00Z"},
            {"post_id": pid, "event": "sent", "at": "2026-12-14T18:00:00Z", "sent_at": "2026-12-14T18:00:00Z"}])
        a, v = self.verdict()
        self.assertEqual(a["days"][0]["expired"], 1)
        self.assertEqual(v["state"], "red")

    def test_days_are_toronto_days(self):
        self.ledger([{"post_id": "p", "event": "sent", "at": "2026-12-14T03:00:00Z", "sent_at": "2026-12-14T03:00:00Z"}])
        self.assertEqual([d["sent"] for d in self.verdict()[0]["days"]], [0, 1, 0])   # 10 pm on the 13th

    def test_empty_missing_or_damaged_ledger_is_never_green(self):
        for text in (None, "", "{not json\n[1,2]\n"):
            if text is not None:
                self.put("data/g6/post_ledger.jsonl", text)
            self.assertEqual(self.verdict()[1]["state"], "amber", repr(text))
            self.assertIn("Not autonomous yet", self.panel())
        self.ledger(good_days(), extra="{half a li")
        self.assertEqual(self.verdict()[1]["state"], "amber")


class BuildSession(Base):
    def test_all_quiet_says_no(self):
        self.ledger(good_days())
        self.healthy_signals()
        self.assertIn("No — the business is fixing itself", self.panel())

    def test_two_short_days_and_open_audit_ticket_say_yes_once(self):
        self.ledger(rows(12, 6))
        self.healthy_signals()
        self.put("data/weekly_audit/latest.json",
                 {"problems": [{"id": "posts-expired", "title": "Posts expired", "ticket": "AK-209"}]})
        h = self.panel({"AK-209": "To Do"})
        self.assertIn("Yes — a build session is needed", h)
        self.assertEqual(h.count("/browse/AK-209"), 1)

    def test_closed_tickets_are_dropped(self):
        self.ledger(good_days())
        self.healthy_signals()
        self.put("data/weekly_audit/latest.json", {"problems": [{"id": "a", "title": "Old", "ticket": "AK-210"}]})
        self.put("data/self_repair/memory.json", {"recurring": {"post-outcome": {"ticket": "AK-207"}}})
        self.assertIn("No — the business", self.panel({"AK-210": "Done", "AK-207": "Done"}))
        self.assertIn("/browse/AK-207", self.panel({"AK-210": "Done", "AK-207": "To Do"}))

    def test_owner_action_is_hers_and_a_stuck_finding_is_a_build(self):
        self.ledger(good_days())
        self.healthy_signals()
        self.put("data/supervisor/findings.json", {"at": "2026-12-15T16:55:00Z", "fail": [
            {"id": "a", "what": "1 task needs sign-in", "action": {"type": "ask_owner", "title": "Run 2-FIX.cmd"}}]})
        h = self.panel()
        self.assertIn("<b>You:</b> Run 2-FIX.cmd", h)
        self.assertIn("No — the business", h)
        self.put("data/supervisor/findings.json", {"at": "2026-12-15T16:55:00Z", "fail": [
            {"id": "b", "what": "Backup keeps failing", "action": {"type": "run_playbook"}}]})
        self.put("data/supervisor/memory.json", {"fail_seen": {"b": "2026-12-15T10:00:00Z"}})
        self.assertIn("No — the business", self.panel())        # 7 h old: self-repair still has time
        self.put("data/supervisor/memory.json", {"fail_seen": {"b": "2026-12-13T10:00:00Z"}})
        self.assertIn("Yes — a build session", self.panel())

    def test_at_most_three_reasons_and_broken_signal_files_do_not_crash(self):
        self.ledger(good_days())
        self.healthy_signals()
        self.put("data/weekly_audit/latest.json",
                 {"problems": [{"id": str(i), "title": f"P{i}", "ticket": f"AK-{i}"} for i in range(6)]})
        h = self.panel()
        self.assertEqual(h.count("<li>"), 3)
        self.assertIn("+3 more", h)
        for rel in ("data/weekly_audit/latest.json", "data/supervisor/memory.json", "data/self_repair/memory.json",
                    "data/supervisor/findings.json", "data/state/g0_weekly_audit.json"):
            self.put(rel, "[1,")
        h = self.panel()
        self.assertIn("data-verdict=\"green\"", h)
        self.assertIn("Yes — a build session", h)              # unreadable self-repair signals are not "all fine"


class AuditorRecount(Base):
    def serve(self, html):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(html.encode())

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def audit(self, html):
        a = ta.Audit(self.root, NOW, self.serve(html), [], None, None, None)
        a.check_autonomy_panel()
        return [f for f in a.findings if f["check"] == "autonomy_panel"]

    def test_true_panel_passes_lying_or_missing_panel_is_found(self):
        self.ledger(good_days() + rows(14, 1, "expired", "x") + rows(13, 4, "scheduled", "s"))
        # The auditor excuses a page that "may not have caught up" when the ledger changed in the last 15 minutes of ITS
        # clock (NOW, fixed here). The file's real mtime is later than NOW once 15 Dec has passed, so age it explicitly.
        old = (NOW - dt.timedelta(days=1)).timestamp()
        os.utime(self.root / "data/g6/post_ledger.jsonl", (old, old))
        true = self.panel()
        self.assertEqual(self.audit(true), [])
        self.assertTrue(self.audit(true.replace("2026-12-14:6:1", "2026-12-14:6:0")))
        self.assertTrue(self.audit(true.replace('data-verdict="red"', 'data-verdict="green"')))
        self.assertTrue(self.audit("<h1>Today</h1>"))


if __name__ == "__main__":
    unittest.main()
