"""Tests for the G0 Spend Tracker (AK-65). Run: python -m unittest tests/test_g0_spend_tracker.py"""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools" / "agents"))
import g0_spend_tracker as s  # noqa: E402

TODAY = dt.date(2026, 11, 12)


def domain(**kw):
    it = {"id": "cf-domain", "name": "Domain example.com", "vendor": "Cloudflare Registrar", "account": "a@b.c",
          "amount": 18.44, "currency": "CAD", "period": "yearly", "purchased": "2026-11-12",
          "next_renewal": "2027-11-12", "auto_renew": True, "manage_url": "https://dash", "status": "active"}
    it.update(kw)
    return it


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def ledger(self, items, raw=None, **kw):
        p = Path(self.root) / s.LEDGER_REL
        p.parent.mkdir(parents=True, exist_ok=True)
        if raw is not None:
            p.write_text(raw, encoding="utf-8")
            return
        led = s.empty_ledger()
        led["fx_to_cad"]["USD"] = 1.40
        led.update(kw)
        led["items"] = items
        p.write_text(json.dumps(led), encoding="utf-8")

    def reply(self, need_id, text="ok", done=True):
        p = Path(self.root) / "data" / "inbox" / "replies.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps({"need_id": need_id, "at": "2026-11-12T12:00:00Z", "text": text, "done": done}) + "\n")

    def go(self, today=TODAY, **kw):
        st = s.run(self.root, today=today, email=False, **kw)
        needs = json.loads((Path(self.root) / "data" / "needs" / "g0_spend_tracker.json").read_text()) \
            if (Path(self.root) / "data" / "needs" / "g0_spend_tracker.json").exists() else None
        return st, needs

    def ids(self, needs):
        return [n["id"] for n in needs]


class Totals(Base):
    def test_yearly_and_monthly_in_cad(self):
        self.ledger([domain(), domain(id="sub", name="Tool", period="monthly", amount=5, currency="USD",
                                      next_renewal="2026-12-01"),
                     {"id": "free-x", "name": "X", "vendor": "X", "amount": 0, "currency": "CAD", "period": "free"}])
        st, _ = self.go()
        self.assertEqual(st["metrics"]["yearly_cad"], round(18.44 + 5 * 1.40 * 12, 2))
        self.assertEqual(st["metrics"]["monthly_cad"], round((18.44 + 84) / 12, 2))
        self.assertEqual(st["metrics"]["paid_items"], 2)
        self.assertEqual(st["honesty"], "not yet checked")      # USD converted at an approximate rate
        self.assertEqual(st["next_renewals"][0]["id"], "sub")

    def test_cancelled_not_counted(self):
        self.ledger([domain(status="cancelled")])
        st, needs = self.go()
        self.assertEqual(st["metrics"]["yearly_cad"], 0)
        self.assertEqual(needs, [])

    @unittest.skip("needs private files that are not in this copy")
    def test_real_seed_ledger_is_valid(self):
        led, err = s.load_ledger(str(REPO))
        self.assertIsNone(err)
        for it in led["items"]:
            self.assertEqual(s.validate_item(it, led["fx_to_cad"]), [], it.get("id"))
        p = s.plan(led, TODAY)
        self.assertEqual(p["totals"]["yearly_cad"], 18.44)
        ids = [n["id"] for n in p["needs"]]
        self.assertIn("g0_spend_tracker-cloudflare-domain-kettleandcrayon-com-autorenew", ids)
        # ICANN verification was done 2026-11-12, so its todo card must not come back
        self.assertNotIn("g0_spend_tracker-cloudflare-domain-kettleandcrayon-com-todo-icann-verify", ids)


class Reminders(Base):
    def test_no_card_far_from_renewal(self):
        self.ledger([domain()])
        _, needs = self.go()
        self.assertEqual(needs, [])

    def test_30_then_7_day_cards(self):
        self.ledger([domain()])
        _, needs = self.go(dt.date(2027, 10, 20))             # 23 days before
        self.assertEqual(self.ids(needs), ["g0_spend_tracker-cf-domain-renew-2027-11-12-30"])
        self.assertEqual(needs[0]["due"], "2027-11-12")
        self.assertEqual(needs[0]["kind"], "money")
        _, needs = self.go(dt.date(2027, 11, 6))              # 6 days before: only the 7-day card
        self.assertEqual(self.ids(needs), ["g0_spend_tracker-cf-domain-renew-2027-11-12-7"])

    def test_answered_card_is_dropped_and_stays_dropped(self):
        self.ledger([domain()])
        cid = "g0_spend_tracker-cf-domain-renew-2027-11-12-30"
        self.reply(cid, "keep it")
        st, needs = self.go(dt.date(2027, 10, 20))
        self.assertEqual(needs, [])
        _, needs = self.go(dt.date(2027, 10, 21))
        self.assertEqual(needs, [])
        self.assertEqual(st["answers"]["acted_on"], 1)

    def test_no_answer_adds_turn_off_card(self):
        self.ledger([domain()])
        self.reply("g0_spend_tracker-cf-domain-renew-2027-11-12-7", "no, cancel it")
        _, needs = self.go(dt.date(2027, 11, 8))
        self.assertEqual(self.ids(needs), ["g0_spend_tracker-cf-domain-cancel-2027-11-12"])

    def test_todo_card_with_due(self):
        self.ledger([domain(todo=[{"id": "icann", "what": "Verify email", "due": "2026-11-26"},
                                  {"id": "old", "what": "x", "done": True}])])
        _, needs = self.go()
        self.assertEqual(self.ids(needs), ["g0_spend_tracker-cf-domain-todo-icann"])
        self.assertEqual(needs[0]["due"], "2026-11-26")

    def test_free_item_never_gets_a_renewal_card(self):
        self.ledger([domain(amount=0, auto_renew=None, next_renewal="2026-11-15")])
        _, needs = self.go()
        self.assertEqual(needs, [])


class BrokenInput(Base):
    def test_missing_currency_is_reported_not_counted(self):
        bad = domain(id="bad")
        del bad["currency"]
        self.ledger([domain(), bad])
        st, _ = self.go()
        self.assertEqual(st["last_result"], "FAILED")
        self.assertEqual(st["metrics"]["yearly_cad"], 18.44)
        self.assertEqual(st["problems"][0]["entry"], "bad")
        self.assertIn("currency", st["problems"][0]["problems"][0])
        self.assertIn("need fixing", st["reason"])

    def test_unknown_currency_without_cad_amount(self):
        self.ledger([domain(currency="EUR")])
        st, _ = self.go()
        self.assertEqual(st["metrics"]["ledger_problems"], 1)

    def test_renewal_date_in_past_with_auto_renew_rolls_forward(self):
        self.ledger([domain(next_renewal="2025-11-12")])
        st, needs = self.go()
        self.assertEqual(st["next_renewals"][0]["next_renewal"], "2026-11-12")
        self.assertEqual(st["next_renewals"][0]["days_left"], 0)
        ids = self.ids(needs)
        self.assertIn("g0_spend_tracker-cf-domain-charged-2025-11-12", ids)
        self.assertIn("g0_spend_tracker-cf-domain-renew-2026-11-12-7", ids)

    def test_renewal_date_in_past_without_auto_renew_asks_if_lapsed(self):
        self.ledger([domain(next_renewal="2026-10-01", auto_renew=False)])
        _, needs = self.go()
        lapsed = [n for n in needs if "-lapsed-" in n["id"]]
        self.assertEqual(len(lapsed), 1)
        self.assertEqual(lapsed[0]["due"], TODAY.isoformat())

    def test_auto_renew_unknown_gets_card_at_once(self):
        for ar in ("check", None):
            self.ledger([domain(auto_renew=ar)])
            _, needs = self.go()
            self.assertEqual(self.ids(needs), ["g0_spend_tracker-cf-domain-autorenew"], ar)

    def test_auto_renew_garbage_is_a_problem(self):
        self.ledger([domain(auto_renew="maybe")])
        st, needs = self.go()
        self.assertEqual(st["metrics"]["ledger_problems"], 1)
        self.assertEqual(needs, [])

    def test_bad_dates_and_amounts(self):
        self.ledger([domain(id="a", next_renewal="12/11/2027"), domain(id="b", amount=-1),
                     domain(id="c", amount="18.44"), domain(id="d", period="weekly"), "not an object"])
        st, _ = self.go()
        self.assertEqual(st["metrics"]["ledger_problems"], 5)
        self.assertEqual(st["metrics"]["tracked_items"], 0)

    def test_malformed_ledger_keeps_old_cards(self):
        self.ledger([domain(auto_renew="check")])
        _, needs = self.go()
        self.assertEqual(len(needs), 1)
        for raw in ("{not json", "[]", '{"items": "x", "fx_to_cad": {}}', '{"items": [], "fx_to_cad": {"USD": "x"}}'):
            self.ledger(None, raw=raw)
            st, needs2 = self.go()
            self.assertEqual(st["last_result"], "FAILED", raw)
            self.assertEqual(st["honesty"], "not yet checked")
            self.assertEqual(needs2, needs, raw)              # cards from the last good run survive

    def test_missing_ledger(self):
        st, needs = self.go()
        self.assertEqual(st["last_result"], "FAILED")
        self.assertIn("missing", st["reason"])
        self.assertIsNone(needs)

    def test_feb_29_rolls_to_feb_28(self):
        self.assertEqual(s.step(dt.date(2028, 2, 29), "yearly"), dt.date(2029, 2, 28))
        self.assertEqual(s.step(dt.date(2027, 1, 31), "monthly"), dt.date(2027, 2, 28))


class AddCommand(Base):
    def test_add_creates_ledger_and_computes_renewal(self):
        rc = s.main(["--root", self.root, "add", "--name", "Domain", "--vendor", "Cloudflare", "--amount", "18.44",
                     "--currency", "cad", "--period", "yearly", "--purchased", "2026-11-12", "--auto-renew", "check"])
        self.assertEqual(rc, 0)
        led, err = s.load_ledger(self.root)
        self.assertIsNone(err)
        self.assertEqual(led["items"][0]["next_renewal"], "2027-11-12")
        self.assertEqual(led["items"][0]["auto_renew"], "check")
        self.assertEqual(led["items"][0]["id"], "cloudflare-domain")

    def test_add_rejects_missing_currency_and_duplicates(self):
        self.ledger([domain()])
        with self.assertRaises(ValueError):
            s.add_entry(self.root, {"name": "T", "vendor": "V", "amount": 5, "period": "monthly",
                                    "next_renewal": "2026-12-01"})
        with self.assertRaises(ValueError):
            s.add_entry(self.root, domain())
        rc = s.main(["--root", self.root, "add", "--name", "T", "--vendor", "V", "--amount", "5", "--period", "monthly"])
        self.assertEqual(rc, 2)
        self.assertEqual(len(s.load_ledger(self.root)[0]["items"]), 1)

    def test_add_refuses_to_overwrite_malformed_ledger(self):
        self.ledger(None, raw="{broken")
        with self.assertRaises(ValueError):
            s.add_entry(self.root, domain())
        self.assertEqual((Path(self.root) / s.LEDGER_REL).read_text(), "{broken")

    def test_set_auto_renew_clears_card(self):
        self.ledger([domain(auto_renew="check")])
        s.set_field(self.root, "cf-domain", "auto_renew", "on")
        _, needs = self.go()
        self.assertEqual(needs, [])
        with self.assertRaises(ValueError):
            s.set_field(self.root, "cf-domain", "auto_renew", "maybe")


class FakeGmail:
    def __init__(self):
        self.calls = []

    def api(self, method, path, query=None, body=None):
        self.calls.append((method, path, body))
        return 200, {"id": f"d{len(self.calls)}"}


class Email(Base):
    def test_one_draft_inside_7_days_never_sent(self):
        self.ledger([domain()])
        g = FakeGmail()
        st = s.run(self.root, today=dt.date(2027, 11, 6), gmail_client=g)
        st = s.run(self.root, today=dt.date(2027, 11, 7), gmail_client=g)
        self.assertEqual(len(g.calls), 1)                      # once per renewal, not every day
        self.assertEqual(g.calls[0][:2], ("POST", "/drafts"))   # a draft; /drafts/send is never called
        self.assertEqual(st["email"]["made"], 0)

    def test_no_draft_far_out_and_no_gmail_is_fine(self):
        self.ledger([domain()])
        g = FakeGmail()
        s.run(self.root, today=dt.date(2027, 10, 20), gmail_client=g)
        self.assertEqual(g.calls, [])
        st = s.run(self.root, today=dt.date(2027, 11, 6))       # no .env in the temp root
        self.assertEqual(st["email"]["made"], 0)
        self.assertIn("not connected", st["email"]["note"])
        self.assertEqual(st["last_result"], "OK")


if __name__ == "__main__":
    unittest.main()
