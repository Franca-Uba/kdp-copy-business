"""Merge gate: a real throwaway git repo, with the hook installed, merging good and broken branches into main."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = Path(HERE).parent / "tools" / "merge_gate.py"
sys.path.insert(0, str(SRC.parent))
import merge_gate as MG  # noqa: E402

GOOD = "def add(a, b):\n    return a + b\n"
BROKEN = "def add(a, b):\n    return a - b\n"
TEST = ("import sys, os, unittest\nsys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'tools'))\n"
        "import calc\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(2, 2), 4)\n")


class MergeGate(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.env = dict(os.environ, KDP_PYTHON=sys.executable.replace("\\", "/"), GIT_CONFIG_NOSYSTEM="1")
        self.env.pop("KDP_MERGE_GATE", None)
        self.g("init", "-q", "-b", "main")
        self.g("config", "user.name", "Test")
        self.g("config", "user.email", "t@localhost")
        (self.d / "tools").mkdir()
        (self.d / "tests").mkdir()
        shutil.copy(SRC, self.d / "tools" / "merge_gate.py")
        (self.d / "tools" / "calc.py").write_text(GOOD)
        (self.d / "tools" / "other.py").write_text("X = 1\n")
        (self.d / "tests" / "__init__.py").write_text("")
        (self.d / "tests" / "test_calc.py").write_text(TEST)
        self.g("add", "-A")
        self.g("commit", "-qm", "base")
        r = subprocess.run([sys.executable, "tools/merge_gate.py", "install"], cwd=self.d, capture_output=True,
                           text=True, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def g(self, *a, env=None):
        return subprocess.run(["git", *a], cwd=self.d, capture_output=True, text=True, env=env or self.env)

    def branch(self, name, path, text):
        self.g("checkout", "-q", "-b", name)
        (self.d / path).write_text(text)
        self.g("commit", "-qam", name)
        self.g("checkout", "-q", "main")

    def merge(self, name, env=None):
        return self.g("merge", "--no-ff", "-m", f"merge {name}", name, env=env)

    def test_broken_change_is_blocked(self):
        self.branch("bad", "tools/calc.py", BROKEN)
        r = self.merge("bad")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("BLOCKED", r.stderr)
        self.assertEqual((self.d / "tools" / "calc.py").read_text(), BROKEN)   # left mid-merge, not committed
        self.assertEqual(self.g("log", "--oneline").stdout.count("\n"), 1)
        self.g("merge", "--abort")

    def test_good_change_merges(self):
        self.branch("ok", "tools/calc.py", GOOD + "\n# comment\n")
        r = self.merge("ok")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tests passed", r.stderr)

    def test_unrelated_file_runs_no_tests(self):
        self.branch("other", "tools/other.py", "X = 2\n")
        r = self.merge("other")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("running 0 test", r.stderr)

    def test_merging_into_a_work_branch_is_not_gated(self):
        self.branch("bad", "tools/calc.py", BROKEN)
        self.g("checkout", "-q", "-b", "work")
        self.assertEqual(self.merge("bad").returncode, 0)

    def test_bypass_and_self_repair_skip(self):
        self.branch("bad", "tools/calc.py", BROKEN)
        r = self.merge("bad", env=dict(self.env, KDP_MERGE_GATE="off"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.g("reset", "-q", "--hard", "HEAD~1")
        r = self.g("-c", "user.name=KDP Self-repair", "merge", "--no-ff", "-m", "m", "bad")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_tests_that_import_sibling_helpers_run(self):
        # 12 Dec: tests importing a helper in tests/ (like g6_fixtures) failed when run from the repo root
        (self.d / "tests" / "helper_fix.py").write_text("VALUE = 4\n")
        (self.d / "tests" / "test_calc.py").write_text(TEST + "\nimport helper_fix\n")
        self.g("add", "-A")
        self.g("commit", "-qm", "helper")
        self.branch("ok2", "tools/calc.py", GOOD + "\n# again\n")
        r = self.merge("ok2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tests passed", r.stderr)

    def test_tests_that_use_git_get_a_clean_environment(self):
        # 12 Dec: the hook's GIT_INDEX_FILE leaked into tests that run git in their own temp repo
        (self.d / "tests" / "test_calc.py").write_text(TEST + (
            "\nimport subprocess, tempfile\n\nclass G(unittest.TestCase):\n    def test_git(self):\n"
            "        d = tempfile.mkdtemp()\n        open(d + '/f', 'w').write('x')\n"
            "        for a in (['init', '-q'], ['add', 'f'], ['-c', 'user.name=t', '-c', 'user.email=t@l', 'commit', '-qm', 'm']):\n"
            "            self.assertEqual(subprocess.run(['git', *a], cwd=d).returncode, 0)\n"
            "        self.assertNotIn('GIT_INDEX_FILE', __import__('os').environ)\n"))
        self.g("add", "-A")
        self.g("commit", "-qm", "git test")
        self.branch("ok3", "tools/calc.py", GOOD + "\n# git\n")
        r = self.merge("ok3")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tests passed", r.stderr)

    def gate(self, *args):
        return subprocess.run([sys.executable, "tools/merge_gate.py", *args], cwd=self.d, capture_output=True,
                              text=True, env=self.env)

    def test_merge_command_tests_in_a_copy_then_merges_at_once(self):
        self.branch("ok4", "tools/calc.py", GOOD + "\n# copy\n")
        r = self.gate("merge", "ok4", "-m", "merge ok4")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("in a test copy", r.stderr)
        self.assertIn("already passed in a test copy", r.stderr)   # the hook saw the pre-approved tree
        self.assertIn("merge ok4", self.g("log", "-1", "--format=%s").stdout)
        self.assertEqual(self.g("worktree", "list").stdout.count("\n"), 1)    # the test copy is gone

    def test_merge_command_refuses_a_broken_branch_without_touching_main(self):
        self.branch("bad2", "tools/calc.py", BROKEN)
        head = self.g("rev-parse", "HEAD").stdout
        r = self.gate("merge", "bad2", "-m", "x")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("NOT merged", r.stderr)
        self.assertEqual(self.g("rev-parse", "HEAD").stdout, head)
        self.assertEqual((self.d / "tools" / "calc.py").read_text(), GOOD)
        self.assertEqual(self.g("status", "--porcelain", "--", "tools", "tests").stdout.strip(), "")

    def test_merge_command_reports_a_conflict(self):
        self.branch("c1", "tools/calc.py", GOOD + "# a\n")
        (self.d / "tools" / "calc.py").write_text(GOOD + "# b\n")
        self.g("commit", "-qam", "main edit")
        r = self.gate("merge", "c1", "-m", "x")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("does not merge cleanly", r.stderr)

    def test_pick_finds_importers_and_named_tests(self):
        (self.d / "tests" / "test_uses_other.py").write_text("import other\n")
        self.assertEqual(MG.pick_tests(self.d, ["tools/calc.py"]), ["test_calc"])
        self.assertEqual(MG.pick_tests(self.d, ["tools/other.py"]), ["test_uses_other"])
        self.assertEqual(MG.pick_tests(self.d, ["README.md", "tests/missing_test.py"]), [])
        self.assertEqual(MG.pick_tests(self.d / "nope", ["tools/calc.py"]), [])


if __name__ == "__main__":
    unittest.main()
