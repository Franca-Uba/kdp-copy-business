"""AK-201 item 6: a neutral, unconditional invitation to an honest review on the sample page and in reader
replies. Run: python -m unittest tests/test_review_invite.py"""
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools" / "agents"))
sys.path.insert(0, str(REPO / "tools"))
import review_request as RR  # noqa: E402
import g8_email_agent as G  # noqa: E402
import g6_brand_site as S  # noqa: E402


class Wording(unittest.TestCase):
    def test_invite_passes_amazon_rules(self):
        t = RR.invite()
        self.assertIn("honest review", t)
        self.assertRegex(t, r"whatever it says")
        for bad in ("star", "positive", "free", "gift", "http", ".com", "if you loved", "rate"):
            self.assertNotIn(bad, t.lower())

    def test_bad_wording_is_refused(self):
        with mock.patch.object(RR, "INVITE", "Leave five stars and get a free page!"):
            with self.assertRaises(RR.ReviewPageError):
                RR.invite()


class Email(unittest.TestCase):
    def test_reply_carries_it_before_the_sign_off(self):
        body = G.TEMPLATES["customer_message"].format(first="Jo")
        out = G.with_review_invite(body)
        self.assertIn(RR.invite(), out)
        self.assertTrue(out.endswith("Warmly,\nOwner, Kettle & Crayon"))
        self.assertEqual(G.check_draft(out), [])                 # still passes the reply gate
        self.assertEqual(G.with_review_invite(out), out)         # never twice

    def test_a_broken_invite_leaves_the_reply_alone(self):
        with mock.patch.object(RR, "invite", side_effect=RR.ReviewPageError("x")):
            self.assertEqual(G.with_review_invite("Hi\n\nThanks\n\nOwner"), "Hi\n\nThanks\n\nOwner")


class Site(unittest.TestCase):
    def test_sample_page_block(self):
        self.assertIn(RR.invite().split(",")[0], S.review_invite())
        with mock.patch.object(RR, "invite", side_effect=RuntimeError("x")):
            self.assertEqual(S.review_invite(), "")


if __name__ == "__main__":
    unittest.main()
