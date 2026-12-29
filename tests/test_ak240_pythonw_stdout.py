"""AK-240: scheduled tasks run scripts under pythonw.exe, where sys.stdout is None.

'KDP Weekly self-audit' crashed on its first line (sys.stdout.reconfigure) with exit 1 for 9 days and
logged nothing, because pythonw has no stdout. These tests run the real script under pythonw, and
check that no other tool calls reconfigure() without a guard.
"""
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PYTHONW = Path(sys.executable).with_name("pythonw.exe")
# run by hand from a console only (never by a scheduled task)
MANUAL_ONLY = {"tools/dashboard.py"}


class PythonwStdout(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt" and PYTHONW.exists(), "needs pythonw.exe (Windows)")
    def test_weekly_audit_starts_under_pythonw(self):
        r = subprocess.run([str(PYTHONW), str(REPO / "tools" / "agents" / "g0_weekly_audit.py"), "--help"],
                           cwd=str(REPO), timeout=120)
        self.assertEqual(r.returncode, 0, "the weekly audit crashes before main() under pythonw")

    @unittest.skipUnless(os.name == "nt" and PYTHONW.exists(), "needs pythonw.exe (Windows)")
    def test_broken_guard_really_fails_under_pythonw(self):
        """Deliberately broken input: the old unguarded line must fail, or the test above proves nothing."""
        r = subprocess.run([str(PYTHONW), "-c", "import sys; sys.stdout.reconfigure(encoding='utf-8')"], timeout=60)
        self.assertNotEqual(r.returncode, 0)

    def test_no_unguarded_reconfigure_in_tools(self):
        bad = []
        for p in sorted((REPO / "tools").rglob("*.py")):
            rel = p.relative_to(REPO).as_posix()
            if rel in MANUAL_ONLY:
                continue
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            for i, line in enumerate(lines):
                if re.search(r"sys\.std(out|err)\.reconfigure\(", line):
                    before = " ".join(lines[max(0, i - 3):i + 1])
                    if not re.search(r"is not None|hasattr|getattr|try:", before):
                        bad.append(f"{rel}:{i + 1}")
        self.assertEqual(bad, [], "reconfigure() without a guard crashes under pythonw")


if __name__ == "__main__":
    unittest.main()
