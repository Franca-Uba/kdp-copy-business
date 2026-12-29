"""AK-185 (Destroyer row 87): on 8 Dec a half-finished Claude update left a 500-byte placeholder claude.exe and
90 AI jobs in a row "failed to start" with no card and no saved error. Now: a placeholder is never picked, the
error and the exe are kept, one retry runs with the other installed copy, and the Supervisor raises a card."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import g6_fixtures as F  # noqa: F401  (sets sys.path)
import ai_runtime as AI
import g0_supervisor as S
from test_ai_runtime import NOW, SCHEMA, Fake, envelope

PLACEHOLDER = b"claude native binary not installed. The postinstall did not run.\r\n"
MISSING = {"rc": None, "stdout": "", "stderr": "[WinError 216] This version of %1 is not compatible",
           "timed_out": False, "missing": True}


def real_exe(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"MZ" + b"\0" * (AI.MIN_EXE_BYTES + 10))


def stub_exe(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(PLACEHOLDER)


class Resolver(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ak185-")
        self.npm = os.path.join(self.tmp, "AppData", "npm")
        os.makedirs(self.npm)
        open(os.path.join(self.npm, "claude.cmd"), "w").close()
        self.pkg = os.path.join(self.npm, "node_modules", "@anthropic-ai", "claude-code")
        self.bin = os.path.join(self.pkg, "bin", "claude.exe")
        self.plat = os.path.join(self.pkg, "node_modules", "@anthropic-ai", "claude-code-win32-x64", "claude.exe")
        self.env = mock.patch.dict(os.environ, {"APPDATA": os.path.join(self.tmp, "AppData"),
                                                "USERPROFILE": self.tmp, "HOME": self.tmp})
        self.env.start()
        os.environ.pop("AI_CLAUDE_BIN", None)
        self.which = mock.patch.object(AI.shutil, "which", return_value=None)
        self.which.start()

    def tearDown(self):
        self.which.stop()
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_placeholder_is_not_runnable(self):
        stub_exe(self.bin)
        ok, why = AI.runnable(self.bin)
        self.assertFalse(ok)
        self.assertIn("not a program", why)

    def test_tiny_or_unreadable_file_is_not_runnable(self):
        p = os.path.join(self.tmp, "x.exe")
        with open(p, "wb") as f:
            f.write(b"MZ123")
        self.assertFalse(AI.runnable(p)[0])
        self.assertFalse(AI.runnable(os.path.join(self.tmp, "gone.exe"))[0])

    def test_8_dec_layout_picks_the_real_program(self):
        """bin\\claude.exe is the placeholder, the real one sits in the platform package."""
        stub_exe(self.bin)
        real_exe(self.plat)
        self.assertEqual(AI.claude_candidates(), [self.plat])
        self.assertEqual(AI.find_claude(), self.plat)

    def test_both_good_copies_are_candidates_in_order(self):
        real_exe(self.bin)
        real_exe(self.plat)
        local = os.path.expanduser("~/.local/bin/claude.exe")
        real_exe(local)
        self.assertEqual(AI.claude_candidates(), [self.bin, self.plat, local])

    def test_nothing_runnable_is_none(self):
        stub_exe(self.bin)
        self.assertEqual(AI.claude_candidates(), [])
        self.assertIsNone(AI.find_claude())


class Retry(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ak185-rt-")
        os.makedirs(os.path.join(self.root, "data"))
        with open(os.path.join(self.root, "data", "ai_config.json"), "w") as f:
            json.dump({"enabled": True, "min_gap_s": 0, "min_free_mb": 0, "min_commit_mb": 0, "ram_wait_s": 0}, f)
        self.brief = os.path.join(self.root, "brief.md")
        with open(self.brief, "w") as f:
            f.write("You are a test.")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def run_with(self, runner, cands, exe=None):
        with mock.patch.object(AI, "claude_candidates", return_value=cands):
            return AI.run_job(self.root, "t_agent", "job1", self.brief, "task", SCHEMA, now=NOW, runner=runner, exe=exe)

    def test_start_failure_retries_with_the_other_copy(self):
        f = Fake(MISSING, envelope({"v": "a"}))
        r = self.run_with(f, ["C:/a/claude.exe", "C:/b/claude.exe"])
        self.assertEqual((r["status"], r["answer"], r["attempts"]), ("ok", {"v": "a"}, 1))
        self.assertEqual([c["cmd"][0] for c in f.calls], ["C:/a/claude.exe", "C:/b/claude.exe"])
        rows = AI.read_usage(self.root)[0]
        self.assertEqual([x["status"] for x in rows], ["unavailable", "ok"])
        self.assertTrue(rows[0]["start_failed"])
        self.assertEqual(rows[0]["exe"], "C:/a/claude.exe")
        self.assertIn("WinError 216", rows[0]["stderr"])          # the cause is kept now

    def test_both_copies_fail_once_each_then_stop(self):
        f = Fake(MISSING, MISSING, envelope({"v": "never"}))
        r = self.run_with(f, ["C:/a/claude.exe", "C:/b/claude.exe"])
        self.assertEqual(r["status"], "unavailable")
        self.assertIn("WinError 216", r["why"])
        self.assertEqual(len(f.calls), 2)                          # one retry only, never a loop
        rows = AI.read_usage(self.root)[0]
        self.assertEqual([x["exe"] for x in rows], ["C:/a/claude.exe", "C:/b/claude.exe"])

    def test_single_copy_no_retry(self):
        f = Fake(MISSING)
        r = self.run_with(f, ["C:/a/claude.exe"])
        self.assertEqual((r["status"], len(f.calls)), ("unavailable", 1))

    def test_exe_given_by_caller_is_never_swapped(self):
        f = Fake(MISSING)
        r = self.run_with(f, ["C:/other/claude.exe"], exe=sys.executable)
        self.assertEqual((r["status"], len(f.calls)), ("unavailable", 1))

    def test_answer_retry_still_works_after_a_start_retry(self):
        f = Fake(MISSING, "not json", envelope({"v": "b"}))
        r = self.run_with(f, ["C:/a/claude.exe", "C:/b/claude.exe"])
        self.assertEqual((r["status"], r["attempts"], len(f.calls)), ("ok", 2, 3))


START = {"agent_id": "g6_content_reviewer", "status": "unavailable", "called": False, "at": "2026-12-08T14:20:00Z",
         "why": "claude CLI failed to start", "start_failed": True, "exe": "C:/npm/claude.exe",
         "stderr": "[WinError 216] This version of %1 is not compatible"}
OLD_START = {"agent_id": "g6_content_writer", "status": "unavailable", "called": False,
             "at": "2026-12-08T14:20:42Z", "why": "claude CLI failed to start"}     # 8 Dec rows: no stderr
OK = {"agent_id": "g6_content_reviewer", "status": "ok", "called": True, "at": "2026-12-08T13:00:00Z"}
CAPPED = {"agent_id": "g6_content_writer", "status": "capped", "called": False, "why": "daily cap"}


class Card(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "data").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def usage(self, rows, junk=""):
        (self.root / "data" / "ai_usage.jsonl").write_text(junk + "".join(json.dumps(r) + "\n" for r in rows),
                                                            encoding="utf-8")

    def test_five_in_a_row_raise_a_card_with_the_error(self):
        self.usage([OK] + [OLD_START] * 2 + [CAPPED] + [START] * 3)
        c = S.ai_start_card(self.root)
        self.assertEqual((c["id"], c["kind"], c["ticket"]), ("g0_supervisor-ai-start", "account", "AK-185"))
        self.assertIn("5 AI jobs", c["why"])                       # capped rows neither count nor clear
        self.assertIn("WinError 216", c["why"])
        self.assertIn("npm install -g @anthropic-ai/claude-code", " ".join(c["steps"]))

    def test_four_is_not_enough(self):
        self.usage([OK] + [START] * 4)
        self.assertIsNone(S.ai_start_card(self.root))

    def test_a_job_that_started_clears_it(self):
        self.usage([START] * 6 + [dict(OK, status="invalid")])
        self.assertIsNone(S.ai_start_card(self.root))

    def test_broken_or_missing_log_raises_nothing(self):
        self.assertIsNone(S.ai_start_card(self.root))
        self.usage([], junk="{broken\n\x00\n")
        self.assertIsNone(S.ai_start_card(self.root))
        self.usage([START] * 5, junk="{broken\n")
        self.assertIsNotNone(S.ai_start_card(self.root))

    def test_login_failures_are_not_start_failures(self):
        login = {"status": "unavailable", "called": True, "why": "Failed to authenticate: OAuth session expired"}
        self.usage([login] * 6)
        self.assertIsNone(S.ai_start_card(self.root))


if __name__ == "__main__":
    unittest.main()
