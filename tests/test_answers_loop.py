"""AK-87: who asked, the asker's receipt, the sent -> received -> done trail, and the session relay.
Good input and deliberately broken input: unknown asker, malformed reply, duplicate send,
secret-looking text, an asker that never acks."""
import datetime as dt
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "tools" / "agents"))
sys.path.insert(0, str(HERE / "tools"))
sys.path.insert(0, str(HERE / "tests"))
import owner_answers as fa  # noqa: E402
from test_owner_answers import Base, item  # noqa: E402

SID = "local_3b571a6c-e047-4e1d-96f4-af09ac508f86"
NOW = dt.datetime(2026, 11, 14, 20, 0, tzinfo=dt.timezone.utc)


def at(h_ago: float) -> str:
    return (NOW - dt.timedelta(hours=h_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Asker(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(fa.asker({"id": "x", "session": SID, "ticket": "AK-9"}, "g6_x")["kind"], "session")
        self.assertEqual(fa.asker({"id": "x", "session": SID}, "g6_x")["session"], SID)
        self.assertEqual(fa.asker({"id": "x"}, "g0_lead_session")["kind"], "session")
        self.assertEqual(fa.asker({"id": "x"}, "g0_run_monitor")["kind"], "job")
        self.assertEqual(fa.asker({"id": "x"}, "g3_cover_generator")["kind"], "agent")

    def test_broken_asker_fields(self):
        # a made-up session id, a non-dict item: never a crash, never a fake session
        self.assertEqual(fa.asker({"id": "x", "session": "rm -rf /"}, "g6_x")["kind"], "agent")
        self.assertEqual(fa.asker(None, "g6_x")["kind"], "agent")
        self.assertEqual(fa.asker({"id": "x", "session": 42}, "g6_x")["kind"], "agent")


class Trail(unittest.TestCase):
    def test_sent_received_done(self):
        r = {"need_id": "a", "at": at(30), "text": "", "done": True}
        self.assertEqual(fa.trail(None, None, True, NOW)["stage"], "none")
        t = fa.trail(r, None, True, NOW)
        self.assertEqual((t["stage"], t["late"]), ("sent", True))           # never acked after 24 h
        self.assertFalse(fa.trail({**r, "at": at(2)}, None, True, NOW)["late"])
        rc = {"agent": "g6_x", "by": "g6_x", "acted_at": at(1), "verdict": "note"}
        self.assertEqual(fa.trail(r, rc, True, NOW)["stage"], "received")
        self.assertEqual(fa.trail(r, rc, False, NOW)["stage"], "acted")
        self.assertEqual(fa.trail(r, {**rc, "verdict": "confirmed"}, True, NOW)["stage"], "done")
        self.assertEqual(fa.trail(r, {**rc, "verdict": "no"}, True, NOW)["stage"], "done")
        self.assertEqual(fa.trail(r, {**rc, "verdict": "unconfirmed"}, True, NOW)["stage"], "received")

    def test_job_and_removed_and_broken(self):
        r = {"need_id": "dashboard-x", "at": at(30), "text": "", "done": True}
        t = fa.trail(r, None, True, NOW, kind="job")                        # the dashboard reads it itself
        self.assertEqual((t["stage"], t["by"], t["late"]), ("done", "dashboard", False))
        self.assertEqual(fa.trail({**r, "need_id": "a"}, None, False, NOW)["stage"], "gone")  # never "done"
        auto = {**r, "by": "needs_checks"}
        self.assertEqual(fa.trail(auto, None, False, NOW)["stage"], "done")
        for bad_at in (None, "", "yesterday", 5):                           # malformed time: no crash, no flag
            self.assertFalse(fa.trail({"need_id": "a", "at": bad_at}, None, True, NOW)["late"])


class Receipts(Base):
    def test_first_receipt_time_and_by_are_kept(self):
        rec = {"need_id": "a", "agent": "g6_x", "answer_at": at(5), "verdict": "note", "acted_at": at(4)}
        fa.record(self.root, [rec])
        fa.record(self.root, [{**rec, "verdict": "done", "acted_at": at(1)}], by="g0_desk_lead")
        row = fa.ledger_rows(self.root)[f"a@{at(5)}"]
        self.assertEqual((row["verdict"], row["received_at"], row["by"]), ("done", at(4), "g0_desk_lead"))
        fa.record(self.root, [{"need_id": "b", "agent": "g6_x", "answer_at": at(5), "verdict": "note"}])
        self.assertEqual(fa.ledger_rows(self.root)[f"b@{at(5)}"]["by"], "g6_x")   # the asker itself

    def test_damaged_ledger(self):
        (self.root / "data/answers").mkdir(parents=True)
        (self.root / fa.LEDGER).write_text("{not json", encoding="utf-8")
        self.assertEqual(fa.ledger_rows(self.root), {})
        (self.root / fa.LEDGER).write_text('{"acted": ["x"]}', encoding="utf-8")
        self.assertEqual(fa.ledger_rows(self.root), {})

    def test_desk_lead_marks_its_receipts(self):
        self.needs("g6_x", [item("g6_x-a")])
        self.replies({"need_id": "g6_x-a", "at": at(3), "text": "", "done": True})
        fa.deliver_all(self.root, now=at(0))
        self.assertEqual(fa.ledger_rows(self.root)[f"g6_x-a@{at(3)}"]["by"], "g0_desk_lead")


class SessionRelay(Base):
    def setUp(self):
        super().setUp()
        self.card = item("g0_lead_session-ak87-test", session=SID, ticket="AK-87")
        self.needs("g0_lead_session", [self.card])

    def test_desk_lead_never_closes_a_session_card(self):
        self.replies({"need_id": self.card["id"], "at": at(3), "text": "", "done": True})
        rep = fa.deliver_all(self.root, now=at(0))
        self.assertEqual(rep["acted"], 0)
        self.assertEqual([x["id"] for x in self.read("data/needs/g0_lead_session.json")], [self.card["id"]])
        self.assertEqual(len(fa.session_pending(self.root)), 1)

    def test_done_relayed_acked_and_closed_everywhere(self):
        self.replies({"need_id": self.card["id"], "at": at(3), "text": "fine", "done": True})
        p = fa.session_pending(self.root)
        self.assertEqual((p[0]["session"], p[0]["ticket"], p[0]["verdict"]), (SID, "AK-87", "done"))
        self.assertIn("NOT permission to spend", p[0]["message"])
        self.assertIn("closed", p[0]["message"])
        res = fa.ack(self.root, self.card["id"], at(3), by=SID, now=at(0))
        self.assertEqual((res["ok"], res["closed"], res["recorded"]), (True, True, 1))
        self.assertEqual(self.read("data/needs/g0_lead_session.json"), [])        # closed in its needs file
        row = fa.ledger_rows(self.root)[f'{self.card["id"]}@{at(3)}']
        self.assertEqual((row["by"], row["verdict"]), (SID, "done"))
        self.assertEqual(fa.trail({"need_id": self.card["id"], "at": at(3), "done": True}, row, False, NOW)["stage"], "done")
        self.assertEqual(fa.session_pending(self.root), [])

    def test_note_stays_open_with_her_words(self):
        self.replies({"need_id": self.card["id"], "at": at(3), "text": "use the blue one", "done": False})
        res = fa.ack(self.root, self.card["id"], at(3), by="lead")
        self.assertEqual((res["closed"], res["verdict"]), (False, "note"))
        self.assertEqual(len(self.read("data/needs/g0_lead_session.json")), 1)
        self.assertEqual(fa.session_pending(self.root), [])                      # received: not relayed twice

    def test_duplicate_send_and_double_ack(self):
        r = {"need_id": self.card["id"], "at": at(3), "text": "ok", "done": False}
        self.replies(r, r)
        self.assertEqual(len(fa.session_pending(self.root)), 1)
        self.assertEqual(fa.ack(self.root, self.card["id"], at(3), by="lead")["recorded"], 1)
        self.assertEqual(fa.ack(self.root, self.card["id"], at(3), by="lead")["recorded"], 0)

    def test_secret_looking_text_is_never_relayed(self):
        self.replies({"need_id": self.card["id"], "at": at(3), "text": "password: hunter2hunter2", "done": False})
        msg = fa.session_pending(self.root)[0]["message"]
        self.assertNotIn("hunter2", msg)
        self.assertIn("hidden", msg)

    def test_unknown_and_malformed(self):
        self.replies({"need_id": "nobody-asked-this", "at": at(3), "text": "x", "done": True},
                     raw='not json\n{"need_id": ""}\n["list"]\n')
        self.assertEqual(fa.session_pending(self.root), [])
        self.assertFalse(fa.ack(self.root, "nobody-asked-this", at(3), by="lead")["ok"])   # unknown asker
        self.assertFalse(fa.ack(self.root, self.card["id"], at(3), by="lead")["ok"])       # no such answer
        self.assertFalse(fa.ack(self.root, self.card["id"], at(3), by="  ")["ok"])         # nobody named
        self.assertFalse((self.root / fa.LEDGER).exists())                                  # nothing written
        self.assertEqual(fa.load(self.root)["bad"], 3)

    def test_old_answer_before_raised_again_is_ignored(self):
        self.needs("g0_lead_session", [{**self.card, "raised_at": at(1)}])
        self.replies({"need_id": self.card["id"], "at": at(3), "text": "", "done": True})
        self.assertEqual(fa.session_pending(self.root), [])

    def test_cli(self):
        self.replies({"need_id": self.card["id"], "at": at(3), "text": "", "done": True})
        self.assertEqual(fa._cli(["sessions", "--json", "--root", str(self.root)]), 0)
        self.assertEqual(fa._cli(["ack", self.card["id"], "--root", str(self.root)]), 2)
        self.assertEqual(fa._cli(["ack", self.card["id"], at(3), "--by", "lead", "--root", str(self.root)]), 0)
        self.assertEqual(fa._cli(["ack", self.card["id"], at(3), "--by", "lead", "--root", str(self.root)]), 1)


class Card(unittest.TestCase):
    """The dashboard's chip and trail line."""
    def setUp(self):
        import dashboard as d
        self.d = d
        self.s = {"now": NOW, "_agent_names": {"g6_x": "Content Writer"}, "receipts": {}}

    def test_chip(self):
        n = {"agent_name": "Content Writer", "ticket": "AK-9", "asker": {"kind": "session"}}
        self.assertIn("💬 session · AK-9", self.d.asker_chip(n, self.s))
        self.assertIn("🤖 Content Writer", self.d.asker_chip({**n, "asker": {"kind": "agent"}}, self.s))
        self.assertIn("⏰", self.d.asker_chip({**n, "asker": {"kind": "job"}}, self.s))
        self.assertIn("🤖", self.d.asker_chip({**n, "asker": {"kind": "???"}}, self.s))   # unknown kind

    def test_trail_line_and_late_warning(self):
        r = {"need_id": "a", "at": at(30), "text": "", "done": True}
        h = self.d.trail_html(self.d.need_trail(self.s, r, True, "agent"), self.s)
        self.assertIn("Not picked up yet", h)
        self.s["receipts"] = {f"a@{at(30)}": {"by": "g6_x", "acted_at": at(20), "verdict": "done"}}
        h = self.d.trail_html(self.d.need_trail(self.s, r, True, "agent"), self.s)
        self.assertIn("received by Content Writer", h)
        self.assertIn("✓ done", h)
        self.assertNotIn("Not picked up", h)
        self.assertEqual(self.d.trail_html({}, self.s), "")


if __name__ == "__main__":
    unittest.main()
