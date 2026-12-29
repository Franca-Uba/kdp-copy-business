"""7 Dec: an expired claude login stopped every AI job for 8 days with no card. The Supervisor raises one."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "tools", "agents"))
sys.path.insert(0, os.path.join(HERE, "..", "tools"))
import g0_supervisor as S  # noqa: E402

FAIL = {"agent_id": "g6_content_writer", "status": "unavailable", "at": "2026-12-01T10:00:00Z",
        "why": "claude reported success: Failed to authenticate: OAuth session expired and could not be refreshed"}
OK = {"agent_id": "g6_content_reviewer", "status": "ok", "at": "2026-12-01T11:00:00Z"}


class Login(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "data").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def usage(self, rows):
        (self.root / "data" / "ai_usage.jsonl").write_text("".join(json.dumps(r) + chr(10) for r in rows),
                                                            encoding="utf-8")

    def test_failing_login_raises_an_account_card(self):
        self.usage([OK, FAIL, FAIL])
        card = S.ai_login_card(self.root)
        self.assertEqual(card["kind"], "account")
        self.assertIn("/login", card["where"])
        self.assertIn("2 AI calls", card["why"])

    def test_one_good_call_after_clears_it(self):
        self.usage([FAIL, FAIL, OK])
        self.assertIsNone(S.ai_login_card(self.root))

    def test_other_failures_and_no_file_raise_nothing(self):
        self.assertIsNone(S.ai_login_card(self.root))
        self.usage([{"status": "unavailable", "why": "low memory"}, {"status": "capped", "why": "daily cap"}])
        self.assertIsNone(S.ai_login_card(self.root))
        (self.root / "data" / "ai_usage.jsonl").write_text("{broken" + chr(10), encoding="utf-8")
        self.assertIsNone(S.ai_login_card(self.root))


if __name__ == "__main__":
    unittest.main()
