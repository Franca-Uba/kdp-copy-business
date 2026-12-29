"""AK-192 (Destroyer row 88): on 9 Dec none of the 26 KDP tasks could wake the PC, so a sleeping PC posted
nothing and posts expired. The admin fix script now sets WakeToRun (still S4U, priority 4, never PRV-*), and the
Supervisor flags any KDP task that can't wake the PC, on the same single card as the S4U fix."""
import datetime as dt
import os
import shutil
import subprocess
import unittest
from pathlib import Path

import g6_fixtures as F  # noqa: F401  (sets sys.path)
import g0_supervisor as S
import g0_supervisor_replays as SR
import kdp_tasks as KT

HERE = Path(__file__).resolve().parent
PS1 = HERE.parent / "tools" / "s4u" / "convert_s4u.ps1"


class Script(unittest.TestCase):
    def setUp(self):
        self.src = PS1.read_text(encoding="utf-8")

    def test_sets_wake_keeps_s4u_and_priority_4(self):
        self.assertIn("$t.Settings.WakeToRun = $true", self.src)
        self.assertIn("$t.Settings.Priority = 4", self.src)
        self.assertIn("-LogonType S4U", self.src)
        self.assertIn("Export-ScheduledTask", self.src)                     # backup before any change

    def test_only_kdp_tasks_never_ats(self):
        self.assertIn('$_.TaskName -like "KDP*" -and $_.TaskName -notlike "PRV-*"', self.src)
        self.assertNotIn("Unregister-ScheduledTask", self.src)
        self.assertNotIn("Register-ScheduledTask", self.src)               # changed in place, never re-registered

    def test_an_s4u_task_without_wake_is_not_skipped(self):
        skip = [ln for ln in self.src.splitlines() if "SKIP" in ln][0]
        self.assertIn("WakeToRun", skip)
        self.assertIn("Priority -eq 4", skip)

    @unittest.skipUnless(shutil.which("powershell"), "Windows PowerShell not here")
    def test_script_parses(self):
        cmd = ("$e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile('%s',[ref]$null,[ref]$e); "
               "if ($e.Count) { $e | %% { $_.Message }; exit 1 }" % str(PS1))
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class Reader(unittest.TestCase):
    def test_wake_flag_is_read_and_defaults_to_off(self):
        self.assertTrue(KT.parse_xml("<Task><Settings><WakeToRun>true</WakeToRun></Settings></Task>")["wake_to_run"])
        self.assertFalse(KT.parse_xml("<Task><Settings></Settings></Task>")["wake_to_run"])    # Windows default
        self.assertFalse(KT.parse_xml("<broken")["wake_to_run"])


class Supervisor(unittest.TestCase):
    def test_replay_catches_it_without_false_alarms(self):
        r = SR.REPLAYS["INC-16"]()
        self.assertIn("task-logon", r["caught"])
        self.assertNotIn("task-logon", r["false_alarms"])

    def test_one_card_names_the_tasks_and_the_script(self):
        root = Path(os.environ.get("TEMP", ".")) / "ak191-sv"
        shutil.rmtree(root, ignore_errors=True)
        try:
            reg, cache = SR.fleet(root, SR.task(root, wake_to_run=False))
            f = [x for x in S.check_tasks(root, reg, cache, {}, SR.NOW) if x["check"] == "task-logon"]
            self.assertEqual([x["status"] for x in f], ["fail"])
            self.assertIn("can't wake the PC", f[0]["what"])
            self.assertIn("2-FIX-run-when-signed-out.cmd", f[0]["action"]["title"])
            self.assertNotIn("sign in:", f[0]["what"])                       # it IS S4U: only the wake part is said
            reg, cache = SR.fleet(root, SR.task(root, wake_to_run=False, logon_type="InteractiveToken"))
            f = [x for x in S.check_tasks(root, reg, cache, {}, SR.NOW) if x["check"] == "task-logon"]
            self.assertEqual(len(f), 1)                                       # both problems, still one card
            self.assertIn("sign in", f[0]["what"])
            self.assertIn("wake", f[0]["what"])
            reg, cache = SR.fleet(root, SR.task(root, exists=False, wake_to_run=False))
            f = [x for x in S.check_tasks(root, reg, cache, {}, SR.NOW) if x["check"] == "task-logon"]
            self.assertFalse([x for x in f if x["status"] == "fail"])        # a missing task is reported as missing
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
