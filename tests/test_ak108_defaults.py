"""AK-108: only money depends on the owner. Non-money asks become defaults with a veto window, and each owning
agent really acts on them when they fall due. Good input and deliberately broken input.

    python -m unittest tests/test_ak108_defaults.py
"""
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools" / "agents"))
sys.path.insert(0, str(REPO / "tools"))
sys.path.insert(0, str(REPO / "tests"))
import defaults as D  # noqa: E402

NOW = dt.datetime(2026, 11, 17, 14, 0, tzinfo=dt.timezone.utc)


def write(root: Path, rel: str, data) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return p


def reply(root: Path, need_id: str, text: str, done: bool, at: dt.datetime) -> None:
    p = root / "data" / "inbox" / "replies.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps({"need_id": need_id, "at": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "text": text, "done": done}) + "\n")


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ak108_"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def card(self, nid="a-default-x", hours=48, now=NOW):
        return D.card("a", nid, "do the thing", action="do_thing", why="because", ticket="AK-108", now=now, hours=hours)


class Helper(Base):
    def test_card_is_a_notice_not_a_question(self):
        c = self.card()
        self.assertTrue(c["what"].startswith("We'll do the thing on "))
        self.assertIn("unless you say no", c["what"])
        self.assertEqual(c["default"]["due_at"], "2026-11-19T14:00:00Z")
        self.assertEqual(c["effort"], "0 min (only if you want to stop it)")

    def test_forbidden_actions_are_refused(self):
        for bad in ("spend_money", "accept_terms", "create_account", "kdp_upload", "grant_oauth", "", "set_api_key",
                    "Accept-Terms", "buy.domain", "upgrade_plan", "sign_in_again"):

            with self.assertRaises(ValueError, msg=bad):
                D.card("a", "a-x", "x", action=bad, why="", ticket="AK-108")
        for good in ("open_ticket", "withdraw_post", "file_email", "switch_on_rank_scoring"):
            self.assertFalse(D.forbidden(good), good)

    def test_rebuilding_never_moves_the_deadline(self):
        c1 = self.card()
        c2 = D.card("a", c1["id"], "do the thing", action="do_thing", why="", ticket="AK-108",
                    now=NOW + dt.timedelta(hours=30), prev=[c1])
        self.assertEqual(c2["default"]["due_at"], c1["default"]["due_at"])
        self.assertEqual(c2["raised_at"], c1["raised_at"])

    def test_minimum_notice(self):
        c = D.card("a", "a-x", "x", action="x", why="", ticket="AK-108", now=NOW, due=NOW - dt.timedelta(days=3))
        self.assertEqual(D.parse(c["default"]["due_at"]), NOW + dt.timedelta(hours=D.MIN_VETO_H))

    def test_waits_then_fires_once(self):
        c, calls = self.card(), []
        act = lambda it: (calls.append(it["id"]) or True, "done it")       # noqa: E731
        keep, rows, _ = D.run(self.root, "a", [c, {"id": "plain"}], act, NOW + dt.timedelta(hours=47))
        self.assertEqual((len(keep), calls, rows), (2, [], []))
        keep, rows, _ = D.run(self.root, "a", keep, act, NOW + dt.timedelta(hours=48))
        self.assertEqual(calls, [c["id"]])
        self.assertEqual([k.get("id") for k in keep], ["plain"])
        self.assertTrue(D.in_force(self.root, c["id"]))
        keep, rows, _ = D.run(self.root, "a", [c], act, NOW + dt.timedelta(days=5))   # rebuilt card: never again
        self.assertEqual((calls, keep, rows), ([c["id"]], [], []))

    def test_no_vetoes(self):
        c, calls = self.card(), []
        reply(self.root, c["id"], "No", True, NOW + dt.timedelta(hours=1))
        keep, rows, acted = D.run(self.root, "a", [c], lambda it: (calls.append(1) or True, ""), NOW + dt.timedelta(days=3))
        self.assertEqual((keep, calls), ([], []))
        self.assertEqual(rows[0]["outcome"], "vetoed")
        self.assertEqual(acted[0]["verdict"], "no")
        self.assertTrue(D.vetoed(self.root, c["id"]))
        self.assertFalse(D.in_force(self.root, c["id"]))

    def test_done_goes_ahead_early(self):
        c = self.card()
        reply(self.root, c["id"], "Done", True, NOW + dt.timedelta(hours=1))
        keep, rows, _ = D.run(self.root, "a", [c], lambda it: (True, "ok"), NOW + dt.timedelta(hours=2))
        self.assertEqual((keep, rows[0]["outcome"]), ([], "fired"))

    def test_her_words_hold_it(self):
        c = self.card()
        reply(self.root, c["id"], "Change: do it next week", False, NOW + dt.timedelta(hours=1))
        keep, rows, _ = D.run(self.root, "a", [c], lambda it: (True, ""), NOW + dt.timedelta(days=3))
        self.assertEqual((len(keep), rows), (1, []))
        self.assertEqual(keep[0]["answer"]["verdict"], "change")

    def test_answer_to_an_older_card_is_ignored(self):
        c = self.card()
        reply(self.root, c["id"], "No", True, NOW - dt.timedelta(days=2))
        self.assertEqual(D.status(c, NOW + dt.timedelta(days=3), root=self.root)[0], "due")

    def test_failing_or_crashing_act_keeps_the_card(self):
        for act in (lambda it: (False, "Gmail down"), lambda it: 1 / 0):
            c = self.card(nid=f"a-{id(act)}")
            keep, rows, _ = D.run(self.root, "a", [c], act, NOW + dt.timedelta(days=3))
            self.assertEqual(len(keep), 1)
            self.assertEqual(rows[0]["outcome"], "failed")
            self.assertIn("error", keep[0]["default"])
            self.assertFalse(D.in_force(self.root, c["id"]))

    def test_broken_due_never_fires(self):
        c = self.card()
        c["default"]["due_at"] = "next tuesday"
        keep, rows, _ = D.run(self.root, "a", [c, "junk", None], lambda it: (True, ""), NOW + dt.timedelta(days=30))
        self.assertEqual((len(keep), rows), (3, []))
        self.assertIn("error", keep[0]["default"])

    def test_corrupt_log_and_replies_do_not_crash(self):
        write(self.root, "data/defaults/log.jsonl", "not json\n{\"need_id\": 5}\n")
        write(self.root, "data/inbox/replies.jsonl", "garbage\n")
        c = self.card()
        keep, rows, _ = D.run(self.root, "a", [c], lambda it: (True, ""), NOW + dt.timedelta(days=3))
        self.assertEqual((keep, rows[0]["outcome"]), ([], "fired"))


class Scorekeeper(unittest.TestCase):
    def test_rank_decides_only_once_the_default_is_in_force(self):
        import g7_scorekeeper as SK
        t = {"launched_on": "2026-08-01", "best_30d_in_first_90": 3, "asin": "B0X"}
        today = dt.date(2026, 11, 17)
        self.assertEqual(SK.judge(t, None, today, None, 40_000, False)[0], "AWAITING REPORT")
        v, why = SK.judge(t, None, today, None, 40_000, True)
        self.assertEqual(v, "HIT")
        self.assertIn("estimated from rank", why)
        self.assertEqual(SK.judge(t, None, today, None, 400_000, True)[0], "NOT HIT")
        self.assertEqual(SK.judge(t, None, today, None, None, True)[0], "AWAITING REPORT")     # no data: no verdict
        self.assertEqual(SK.judge(t, None, today, None, "junk", True)[0], "AWAITING REPORT")
        t2 = dict(t, best_30d_in_first_90=80, best_30d_starts="2026-08-03")                                                   # a report still wins
        self.assertEqual(SK.judge(t2, "2026-11-15", today, None, 400_000, True)[0], "HIT")


class ContentWriter(Base):
    PID = "bk:pinterest:2026-11-25:09"

    def setUp(self):
        super().setUp()
        self.posts = write(self.root, "out/bk/marketing/posts/posts.json",
                           {"posts": [{"post_id": self.PID, "status": "draft"}, {"post_id": "bk:x:2026-11-26:09"}]})
        write(self.root, "out/bk/marketing/manifest.json", {"book": {"slug": "bk", "title": "Bk"}})

    def test_withdraw_marks_the_post_and_never_touches_others(self):
        import g6_content_writer_ai as W
        rd = {self.PID: {"status": "escalated", "versions": [{}]}}
        item = W.needs_items(rd, NOW, [], str(self.root))[0]
        self.assertEqual(item["id"], W.esc_need_id(self.PID))
        self.assertEqual(item["default"]["action"], "withdraw_post")
        self.assertLessEqual(D.parse(item["default"]["due_at"]), NOW + dt.timedelta(hours=48))
        ok, why = W.withdraw(str(self.root), item, rd, NOW)
        self.assertTrue(ok, why)
        posts = json.loads(self.posts.read_text(encoding="utf-8"))["posts"]
        self.assertEqual(posts[0]["status"], "withdrawn")
        self.assertNotIn("status", posts[1])
        self.assertEqual(rd[self.PID]["status"], "withdrawn")

    def test_a_post_that_already_went_out_closes_the_card_and_is_not_touched(self):
        import g6_content_writer_ai as W
        write(self.root, "data/g6/post_ledger.jsonl", "")
        (self.root / "data/g6/post_ledger.jsonl").write_text(json.dumps(
            {"schema": "g6.post_ledger/v1", "post_id": self.PID, "event": "sent", "at": "2026-11-20T10:00:00Z"}) + chr(10),
            encoding="utf-8")
        rd = {self.PID: {"status": "escalated", "versions": [{}]}}
        ok, why = W.withdraw(str(self.root), {"post_ids": [self.PID]}, rd, NOW)
        self.assertTrue(ok, why)                                  # spent, not failed: no endless retries
        self.assertIn("already went out", why)
        self.assertEqual(json.loads(self.posts.read_text(encoding="utf-8"))["posts"][0]["status"], "draft")

    def test_veto_brings_back_the_pick_card(self):
        import g6_content_writer_ai as W
        rd = {self.PID: {"status": "escalated", "versions": [{}]}}
        D.log(self.root, W.AGENT_ID, W.esc_need_id(self.PID), "vetoed", "the owner said no")
        items = W.needs_items(rd, NOW, [], str(self.root))
        self.assertEqual([i["id"] for i in items], [W.ESC_NEED])
        self.assertNotIn("default", items[0])

    def test_broken_posts_file_or_missing_post_fails_safely(self):
        import g6_content_writer_ai as W
        item = {"post_ids": ["bk:nope:2026-11-25:09"]}
        self.assertFalse(W.withdraw(str(self.root), item, {}, NOW)[0])
        self.assertFalse(W.withdraw(str(self.root), {"post_ids": []}, {}, NOW)[0])
        self.posts.write_text("{broken", encoding="utf-8")
        self.assertFalse(W.withdraw(str(self.root), {"post_ids": [self.PID]}, {}, NOW)[0])


class Email(Base):
    def test_file_email_moves_labels_and_needs_gmail(self):
        import g8_email_agent as G
        gm = G.MockGmail(str(self.root))                       # no .eml files: an empty inbox
        gm.msgs["m1"] = {"id": "m1"}
        write(self.root, "data/g8/log.jsonl", json.dumps({"ref": "abc123", "gmail_id": "m1"}) + "\n")
        item = {"id": "g8_email_agent-mail-abc123", "ref": "abc123"}
        self.assertFalse(G.file_email(str(self.root), None, item)[0])            # not connected: retried later
        ok, why = G.file_email(str(self.root), gm, item)
        self.assertTrue(ok, why)
        names = {v: k for k, v in gm.labels().items()}
        self.assertEqual([names[x] for x in gm.labelled["m1"]], ["K&C/Handled"])
        self.assertFalse(G.file_email(str(self.root), gm, {"id": "g8_email_agent-mail-zzz999", "ref": "zzz999"})[0])


class Ceo(Base):
    def setUp(self):
        super().setUp()
        import test_g0_ceo as T
        self.T = T
        write(self.root, "data/ceo/policy.json", (REPO / "data" / "ceo" / "policy.json").read_text(encoding="utf-8"))
        write(self.root, "data/supervisor/registry.json",
              (REPO / "data" / "supervisor" / "registry.json").read_text(encoding="utf-8"))
        r = self.root
        for aid in ("g6_coordinator", "g0_drive_backup", "g0_spend_tracker"):
            write(r, f"data/state/{aid}.json", T.state(aid))
        write(r, "data/spend/ledger.json", {"items": []})
        write(r, "data/desk_lead/needs.json", {"open": [], "done": []})
        write(r, "tasks.json", [T.task("KDP Marketing coordinator")])
        self.tickets = []

    def rounds(self, now):
        import g0_ceo as ceo
        T = self.T
        write(self.root, "data/truth/report.json", {"generated_at": (now - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                    "trust": {"score": 95, "unknown_checks": []}, "findings": [],
                                                    "wiring": {"g6_coordinator": "task"}})
        write(self.root, f"data/daily/{now:%Y-%m-%d}.md", "ok")
        jira = lambda root, title, text, **_: (self.tickets.append(title) or f"AK-{900 + len(self.tickets)}", None)  # noqa: E731
        ceo.cmd_rounds(self.root, dry=False, offline=False, tasks_mock=self.root / "tasks.json", now=now, jira=jira,
                       sched=lambda a: (True, "ok"))
        return json.loads((self.root / "data/needs/g0_ceo.json").read_text(encoding="utf-8"))

    def test_legacy_cards_become_tickets_and_defaults_then_fire(self):
        write(self.root, "data/needs/g0_ceo.json", [
            {"id": "g0_ceo-c1-52eef82e67", "kind": "decision", "what": "'KDP Book factory daily' failed its last run",
             "why": "x", "raised_at": "2026-11-16T13:25:41Z", "check": {"manual": True}},
            {"id": "g0_ceo-c10-027b3e9052", "kind": "decision", "what": "Real colouring clips: weekly chore?",
             "why": "y", "raised_at": "2026-11-16T13:25:42Z", "check": {"manual": True}},
            {"id": "g0_ceo-c9-moneyabc", "kind": "money", "what": "Keep or cancel X?", "raised_at": "2026-11-16T13:25:42Z"}])
        needs = self.rounds(NOW)
        ids = {n["id"]: n for n in needs}
        self.assertNotIn("g0_ceo-c1-52eef82e67", ids)                                # a failing job: no card...
        self.assertTrue(any(t.startswith("Fix: 'KDP Book factory daily'") for t in self.tickets))   # ...a fix ticket
        self.assertTrue(D.is_default(ids["g0_ceo-c10-027b3e9052"]))                  # a decision: a default
        self.assertEqual(ids["g0_ceo-c9-moneyabc"]["kind"], "money")                 # money stays an ask
        n_before = len(self.tickets)
        self.rounds(NOW + dt.timedelta(hours=49))
        self.assertTrue(any(t.startswith("Default taken: Real colouring clips") for t in self.tickets[n_before:]))
        self.assertTrue(D.in_force(self.root, "g0_ceo-c10-027b3e9052"))
        needs = self.rounds(NOW + dt.timedelta(hours=60))
        self.assertNotIn("g0_ceo-c10-027b3e9052", {n["id"] for n in needs})
        self.assertEqual(sum(t.startswith("Default taken") for t in self.tickets), 1)  # never twice

    def test_veto_opens_no_ticket(self):
        write(self.root, "data/needs/g0_ceo.json", [
            {"id": "g0_ceo-c10-abc", "kind": "decision", "what": "Something to decide", "why": "y",
             "raised_at": "2026-11-16T13:25:42Z", "check": {"manual": True}}])
        self.rounds(NOW)
        reply(self.root, "g0_ceo-c10-abc", "No", True, NOW + dt.timedelta(hours=1))
        needs = self.rounds(NOW + dt.timedelta(hours=49))
        self.assertFalse(any(t.startswith("Default taken") for t in self.tickets))
        self.assertTrue(D.vetoed(self.root, "g0_ceo-c10-abc"))
        self.assertNotIn("g0_ceo-c10-abc", {n["id"] for n in needs})

    def test_routes(self):
        import g0_ceo as ceo
        self.assertEqual(ceo.ask_route({"check": 10}, {"type": "money_decision"}), "money")
        self.assertEqual(ceo.ask_route({"check": 8}, {"type": "ask_owner", "title": "A login has stopped working for X"}), "account")
        self.assertEqual(ceo.ask_route({"check": 10}, {"type": "new_account"}), "account")
        self.assertEqual(ceo.ask_route({"check": 1}, {"type": "ask_owner", "title": "'KDP CEO' has failed 3 runs in a row and needs a fix session"}), "ops")
        self.assertEqual(ceo.ask_route({"check": 10}, {"type": "irreversible_choice"}), "default")
        self.assertEqual(ceo.ask_route({}, {}), "default")


if __name__ == "__main__":
    unittest.main()
