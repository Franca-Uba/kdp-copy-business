"""AK-189 (Destroyer row 86): a platform-review email that asks for something gets a card that says what was
asked and how to answer, and joins an open card for the same ticket. Real case, 9 Dec: TikTok ticket 4599993
asked for a verified Business Center ID, to be sent through the ticket link (the email can't take replies).
Broken input on purpose: no ask sentence, links and phone numbers in the ask, a done card, a broken needs file."""
import json
import os
import shutil
import tempfile
import unittest

from test_ak88_email_platform_review import NOW, Off, eml
import g8_email_agent as E

TT = "notifications.tiktok.com"
WAITING = ("Ticketing awaiting your reply: 4599993-Request to recheck rejected developer profile: Kettle & Crayon")
WAITING_BODY = ("Hello,\n\nThank you for contacting TikTok for Developers. To recheck the domain security of your "
                "developer profile, please provide the ID of your verified TikTok Business Center or a verified ad "
                "account.\n\nThis email can't receive replies. To update your ticket, click the link below:\n"
                "https://support.tiktok.com/ticket/4599993?token=abc\n\nTikTok Developer Support")
LEAD = {"id": "g0_lead_session-tiktok-business-center",
        "what": "TikTok auto-posting: create a free TikTok Business Center and send its ID on ticket 4599993",
        "kind": "account", "blocks": ["g6_publishers"]}


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ak189-")
        self.box = os.path.join(self.root, "_inbox")
        os.makedirs(self.box)
        os.makedirs(os.path.join(self.root, "data", "needs"))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def lead(self, items):
        with open(os.path.join(self.root, "data", "needs", "g0_lead_session.json"), "w", encoding="utf-8") as f:
            f.write(items if isinstance(items, str) else json.dumps(items))

    def run_with(self, *mails):
        for i, raw in enumerate(mails):
            with open(os.path.join(self.box, f"{i:02d}.eml"), "wb") as f:
                f.write(raw)
        return E.run(self.root, now=NOW, gm=E.MockGmail(self.box), run_job=Off())

    def cards(self):
        with open(os.path.join(self.root, "data", "needs", "g8_email_agent.json"), encoding="utf-8") as f:
            return [n for n in json.load(f) if "-mail-" in n["id"]]


class Ask(Base):
    def test_tiktok_ticket_card_says_what_and_how(self):
        self.run_with(eml("no-reply@" + TT, WAITING, WAITING_BODY, TT))
        [c] = self.cards()
        self.assertIn("Business Center", c["what"])
        self.assertIn("TikTok asks for", c["what"])
        self.assertIn("can't take replies", c["why"])
        self.assertIn("ticket link", c["why"])
        self.assertEqual(c["platform_ticket"], "4599993")
        blob = json.dumps(c)
        self.assertNotIn("https://", blob)                       # needs files are committed: no links
        self.assertNotIn("token=", blob)
        self.assertNotIn("same_as", c)

    def test_joins_the_open_card_for_the_same_ticket(self):
        self.lead([LEAD])
        self.run_with(eml("no-reply@" + TT, WAITING, WAITING_BODY, TT))
        [c] = self.cards()
        self.assertEqual(c["same_as"], LEAD["id"])

    def test_done_or_other_ticket_cards_are_not_joined(self):
        self.lead([dict(LEAD, done=True), dict(LEAD, id="x-other", what="ticket 4599993111 is different")])
        self.run_with(eml("no-reply@" + TT, WAITING, WAITING_BODY, TT))
        self.assertNotIn("same_as", self.cards()[0])

    def test_broken_lead_needs_file_never_stops_the_card(self):
        self.lead("{broken")
        self.run_with(eml("no-reply@" + TT, WAITING, WAITING_BODY, TT))
        self.assertIn("Business Center", self.cards()[0]["what"])

    def test_ticket_received_mail_makes_no_card(self):
        out = self.run_with(eml("no-reply@" + TT, "New Ticket Submitted: 4599993-Request to recheck rejected "
                                "developer profile", "We have received your request and will reply soon.", TT))
        self.assertEqual(self.cards(), [])
        self.assertIn("confirmed a ticket was received", out["events"][0]["action"])

    def test_no_ask_sentence_falls_back_to_read_it(self):
        self.run_with(eml("no-reply@" + TT, "Your app review was rejected", "Unfortunately it did not pass.", TT))
        [c] = self.cards()
        self.assertIn("read what they want", c["what"])
        self.assertIn("open it", c["why"])

    def test_unknown_ask_is_quoted_scrubbed(self):
        body = ("Your submission was rejected.\n\nPlease provide a written description of how your app uses the "
                "Content Posting API, and call +1 (555) 010-2030 or write to dev-help@tiktok.com with questions.")
        self.run_with(eml("no-reply@" + TT, "App review rejected", body, TT))
        [c] = self.cards()
        self.assertIn("Content Posting API", c["what"])
        self.assertNotIn("555", json.dumps(c))
        self.assertNotIn("dev-help@", json.dumps(c))

    def test_replyable_sender_says_reply_to_the_email(self):
        body = "Your request was declined. Please reply with a link to your privacy policy."
        self.run_with(eml("reviews@youtube.com", "API access request declined", body, "youtube.com",
                          name="YouTube"))
        [c] = self.cards()
        self.assertIn("privacy policy", c["what"])
        self.assertIn("Reply to the email itself", c["reply_how"])


class Backfill(Base):
    def test_older_review_cards_join_the_ticket_card(self):
        self.lead([LEAD])
        g8 = os.path.join(self.root, "data", "g8")
        os.makedirs(g8)
        with open(os.path.join(g8, "log.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"ref": "b68e8e", "category": "platform_review", "subject": WAITING}) + "\n{broken\n")
        old = {"id": "g8_email_agent-mail-b68e8e", "what": "TikTok did not approve the app or request: read why "
               "[ref b68e8e]", "kind": "account"}
        other = {"id": "g8_email_agent-mail-ffffff", "what": "TikTok did not approve the app or request: read why "
                 "[ref ffffff]", "kind": "account"}
        opened = {old["id"]: dict(old), other["id"]: dict(other)}
        self.assertEqual(E.link_open_review_cards(self.root, opened), 1)
        self.assertEqual(opened[old["id"]]["same_as"], LEAD["id"])
        self.assertNotIn("same_as", opened[other["id"]])            # no log row: left alone

    def test_ticket_number_forms(self):
        self.assertEqual(E.platform_ticket(WAITING, ""), "4599993")
        self.assertEqual(E.platform_ticket("Update", "Your case #12345678 is open"), "12345678")
        self.assertIsNone(E.platform_ticket("Your app review was rejected", "Nothing here 2026."))


if __name__ == "__main__":
    unittest.main()
