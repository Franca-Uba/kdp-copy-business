"""AK-191 Self-repair: triage, the playbook, the guards, the code gates, merge, verify and auto-revert.

Each repair test builds a throwaway git repo with a deliberately broken job, and a FAKE fixer (no AI) that edits the
scratch worktree the way the real `claude -p` fixer would. Broken input on purpose: a fix that touches a protected
file, a test that does not reproduce the failure, a fix that breaks another test, a crash that comes back.

    python -m unittest discover -s tests -p "test_g0_self_repair.py" -v
"""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "agents"))
import g0_self_repair as SR  # noqa: E402

NOW = dt.datetime(2026, 12, 9, 15, 0, tzinfo=dt.timezone.utc)
TASK = "KDP Demo job"

BUGGY = '''import json, sys
def total(rows):
    return sum(r["price"] for r in rows)
if __name__ == "__main__":
    print(total([{"price": 2}, {"cost": 3}]))
'''
FIXED = BUGGY.replace('return sum(r["price"] for r in rows)', 'return sum(r.get("price", r.get("cost", 0)) for r in rows)')
REPRO_TEST = '''import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "agents"))
import demo_job
class T(unittest.TestCase):
    def test_row_without_price(self):
        self.assertEqual(demo_job.total([{"price": 2}, {"cost": 3}]), 5)
'''
WEAK_TEST = '''import unittest
class T(unittest.TestCase):
    def test_nothing(self):
        self.assertTrue(True)
'''
OTHER_TEST = '''import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "agents"))
import demo_job
class T(unittest.TestCase):
    def test_prices(self):
        self.assertEqual(demo_job.total([{"price": 2}, {"price": 3}]), 5)
'''
TRACEBACK = '''starting
Traceback (most recent call last):
  File "{root}/tools/agents/demo_job.py", line 5, in <module>
    print(total([{{"price": 2}}, {{"cost": 3}}]))
  File "{root}/tools/agents/demo_job.py", line 3, in total
    return sum(r["price"] for r in rows)
KeyError: 'price'
'''


def g(cwd, *a):
    return subprocess.run(["git", *a], cwd=str(cwd), capture_output=True, text=True, check=True)


def make_repo(tmp: Path) -> Path:
    root = tmp / "repo"
    (root / "tools" / "agents").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "data" / "supervisor").mkdir(parents=True)
    (root / "out").mkdir()
    (root / "tools" / "agents" / "demo_job.py").write_text(BUGGY, encoding="utf-8")
    (root / "tests" / "test_other.py").write_text(OTHER_TEST, encoding="utf-8")
    (root / ".gitignore").write_text("data/\nout/\n", encoding="utf-8")
    g(tmp, "init", "-q", "-b", "main", str(root))
    g(root, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    g(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    reg = {"tasks": {TASK: {"evidence": [{"file": "out/demo.log"}], "rerun": "safe",
                            "verify_cmd": ["python", "tools/agents/demo_job.py"]}}}
    (root / "data" / "supervisor" / "registry.json").write_text(json.dumps(reg), encoding="utf-8")
    (root / "out" / "demo.log").write_text(TRACEBACK.format(root=str(root).replace("\\", "/")), encoding="utf-8")
    write_findings(root, [crash_finding()])
    (root / "data" / "ai_config.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
    return root


def crash_finding():
    return {"id": "result-code-demo", "check": "result-code", "subject": TASK, "status": "fail",
            "what": f"'{TASK}' the script exited with an error; 1 failure(s) in the last day",
            "action": {"type": "open_ticket", "title": "x", "text": "y"}}


def write_findings(root: Path, fails: list) -> None:
    (root / "data" / "supervisor" / "findings.json").write_text(json.dumps({"at": "x", "fail": fails}), encoding="utf-8")


def fake_fixer(code=FIXED, test=REPRO_TEST, extra: dict | None = None, gave_up: str | None = None):
    """Stands in for `claude -p`: edits the worktree (cwd), writes result.json to the --add-dir evidence folder."""
    calls = []

    def runner(cmd, stdin, cwd, timeout_s):
        calls.append({"cmd": cmd, "stdin": stdin, "cwd": str(cwd)})
        ev = Path(cmd[cmd.index("--add-dir") + 1])
        cwd = Path(cwd)
        if gave_up:
            (ev / "result.json").write_text(json.dumps({"gave_up": gave_up}), encoding="utf-8")
        else:
            if code is not None:
                (cwd / "tools" / "agents" / "demo_job.py").write_text(code, encoding="utf-8")
            if test is not None:
                (cwd / "tests" / "test_repair_demo.py").write_text(test, encoding="utf-8")
            for p, txt in (extra or {}).items():
                (cwd / p).parent.mkdir(parents=True, exist_ok=True)
                (cwd / p).write_text(txt, encoding="utf-8")
            (ev / "result.json").write_text(json.dumps({"plain_what": "demo job crashed on a row with no price",
                                                        "plain_fix": "rows without a price use their cost",
                                                        "test": "tests/test_repair_demo.py"}), encoding="utf-8")
        env = {"type": "result", "subtype": "success", "is_error": False, "result": "done", "total_cost_usd": 0.4,
               "usage": {"input_tokens": 1000, "output_tokens": 200}, "num_turns": 9}
        return {"rc": 0, "stdout": json.dumps(env), "stderr": "", "timed_out": False}
    runner.calls = calls
    return runner


class Base(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = Path(self.td.name)
        self.root = make_repo(self.tmp)
        os.environ["SELF_REPAIR_HOME"] = str(self.tmp / "repairs")
        os.environ["AI_LOCK_PATH"] = str(self.tmp / "ai.lock")
        self.addCleanup(os.environ.pop, "SELF_REPAIR_HOME", None)
        self.addCleanup(os.environ.pop, "AI_LOCK_PATH", None)

    def tearDown(self):
        subprocess.run(["git", "worktree", "prune"], cwd=str(self.root), capture_output=True)
        self.td.cleanup()

    def run_pass(self, runner, **kw):
        kw.setdefault("guard", lambda *a, **k: "")
        kw.setdefault("playbook_live", True)
        return SR.cmd_run(self.root, now=NOW, runner=runner, **kw)

    def head_file(self):
        return (self.root / "tools" / "agents" / "demo_job.py").read_text(encoding="utf-8")

    def repairs(self):
        return SR._read_jsonl(self.root / "data" / "self_repair" / "repairs.jsonl")


class Triage(Base):
    def test_crash_with_traceback_goes_to_the_ai_fixer(self):
        reg = SR.read_json(self.root / "data" / "supervisor" / "registry.json")
        t = SR.triage(self.root, crash_finding(), reg, NOW)
        self.assertEqual(t["tier"], "ai")
        self.assertEqual(t["crash"]["file"], "tools/agents/demo_job.py")
        self.assertEqual(t["crash"]["func"], "total")
        self.assertIn("KeyError", t["crash"]["exc"])

    def test_signature_is_stable_across_line_numbers(self):
        tb1 = TRACEBACK.format(root="C:/x")
        tb2 = tb1.replace("line 3", "line 30")
        self.assertEqual(SR.crash_of(Path("C:/x"), tb1)["sig"], SR.crash_of(Path("C:/x"), tb2)["sig"])

    def test_supervisor_fixes_are_left_to_the_supervisor(self):
        f = {**crash_finding(), "action": {"type": "rerun_task", "task": TASK}}
        self.assertEqual(SR.triage(self.root, f, {}, NOW)["tier"], "supervisor")

    def test_logins_and_admin_are_never_touched(self):
        for what in ("every AI job is failing because its login expired", "Windows wants an administrator",
                     "it runs only while signed in (S4U needed)", "the plan's usage limit was hit"):
            f = {**crash_finding(), "what": what}
            self.assertEqual(SR.triage(self.root, f, {}, NOW)["tier"], "leave", what)

    def test_no_traceback_no_ai(self):
        (self.root / "out" / "demo.log").write_text("it failed, no detail\n", encoding="utf-8")
        reg = SR.read_json(self.root / "data" / "supervisor" / "registry.json")
        self.assertEqual(SR.triage(self.root, crash_finding(), reg, NOW)["tier"], "leave")

    def test_crash_in_a_library_only_is_not_ours(self):
        tb = 'Traceback (most recent call last):\n  File "C:/Python313/Lib/json/decoder.py", line 3, in decode\n    x\nValueError: bad\n'
        self.assertIsNone(SR.crash_of(Path("C:/repo"), tb))

    def test_crash_in_a_protected_file_is_left(self):
        (self.root / "out" / "demo.log").write_text(
            TRACEBACK.format(root=str(self.root).replace("\\", "/")).replace("demo_job.py", "g0_spend_tracker.py"),
            encoding="utf-8")
        reg = SR.read_json(self.root / "data" / "supervisor" / "registry.json")
        t = SR.triage(self.root, crash_finding(), reg, NOW)
        self.assertEqual(t["tier"], "leave")
        self.assertIn("protected", t["why"])

    def test_post_outcome_uses_the_playbook(self):
        f = {"id": "post-outcome-x", "check": "post-outcome", "subject": "a:pinterest:2026-12-04:08", "status": "fail",
             "what": "we have no record that it went out", "action": {"type": "open_ticket"}}
        t = SR.triage(self.root, f, {}, NOW)
        self.assertEqual((t["tier"], t["entry"]["id"]), ("playbook", "post-outcome"))

    def test_secrets_are_masked_in_evidence(self):
        self.assertNotIn("abcdef1234567890XYZ", SR.scrub("api_key=abcdef1234567890XYZ failed"))


class Gates(Base):
    def branch_with(self, files: dict) -> tuple[Path, str]:
        wt = self.tmp / "wt"
        g(self.root, "worktree", "add", "-q", "-b", "repair/t", str(wt), "main")
        base = g(wt, "rev-parse", "HEAD").stdout.strip()
        for p, txt in files.items():
            (wt / p).parent.mkdir(parents=True, exist_ok=True)
            (wt / p).write_text(txt, encoding="utf-8")
        g(wt, "add", "-A")
        g(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x")
        return wt, base

    def test_good_fix_passes_every_gate(self):
        wt, base = self.branch_with({"tools/agents/demo_job.py": FIXED, "tests/test_repair_demo.py": REPRO_TEST})
        ok, why, files = SR.gate_diff(wt, base, SR.DEFAULTS)
        self.assertTrue(ok, why)
        ok, why = SR.gate_reproduces(wt, base, files)
        self.assertTrue(ok, why)
        self.assertEqual(self.head_file(), BUGGY)            # the gate's checkout of the old code never leaks into main

    def test_protected_path_is_refused(self):
        wt, base = self.branch_with({"tools/agents/demo_job.py": FIXED, "tests/test_repair_demo.py": REPRO_TEST,
                                     "tools/agents/g0_supervisor.py": "x = 1\n"})
        ok, why, _ = SR.gate_diff(wt, base, SR.DEFAULTS)
        self.assertFalse(ok)
        self.assertIn("protected", why)

    def test_scheduled_task_registration_is_refused(self):
        wt, base = self.branch_with({"tools/agents/demo_job.py": FIXED + "\n# schtasks /create /tn KDP x\n",
                                     "tests/test_repair_demo.py": REPRO_TEST})
        ok, why, _ = SR.gate_diff(wt, base, SR.DEFAULTS)
        self.assertFalse(ok)
        self.assertIn("never do", why)

    def test_too_big_is_refused(self):
        wt, base = self.branch_with({"tools/agents/demo_job.py": FIXED + "\n".join(f"x{i} = {i}" for i in range(200)),
                                     "tests/test_repair_demo.py": REPRO_TEST})
        ok, why, _ = SR.gate_diff(wt, base, SR.DEFAULTS)
        self.assertFalse(ok)
        self.assertIn("too big", why)

    def test_fix_without_a_test_is_refused(self):
        wt, base = self.branch_with({"tools/agents/demo_job.py": FIXED})
        ok, why, _ = SR.gate_diff(wt, base, SR.DEFAULTS)
        self.assertFalse(ok)
        self.assertIn("no test", why)

    def test_a_test_that_passes_on_old_code_proves_nothing(self):
        wt, base = self.branch_with({"tools/agents/demo_job.py": FIXED, "tests/test_repair_demo.py": WEAK_TEST})
        _, _, files = SR.gate_diff(wt, base, SR.DEFAULTS)
        ok, why = SR.gate_reproduces(wt, base, files)
        self.assertFalse(ok)
        self.assertIn("old code", why)


class Repair(Base):
    def test_first_sighting_waits_one_pass(self):
        st = self.run_pass(fake_fixer())
        self.assertEqual(st["actions"][0]["outcome"], "waiting")
        self.assertEqual(self.head_file(), BUGGY)

    def test_good_fix_is_merged_verified_and_watched(self):
        runner = fake_fixer()
        self.run_pass(runner)
        st = self.run_pass(runner)
        self.assertEqual(st["actions"][0]["outcome"], "merged", st["actions"])
        self.assertEqual(self.head_file(), FIXED)
        log = g(self.root, "log", "-1", "--format=%P %s").stdout
        self.assertEqual(len(log.split(" ", 2)[0:2]), 2)          # a real --no-ff merge commit (two parents)
        self.assertIn("self-repair", log)
        rep = self.repairs()[-1]
        self.assertEqual(rep["outcome"], "merged")
        self.assertIn("job ran cleanly", rep["verified"])
        mem = SR.read_json(self.root / "data" / "self_repair" / "memory.json")
        self.assertEqual(mem["watching"]["task"], TASK)
        self.assertEqual(SR.read_json(self.root / "data" / "needs" / "g0_self_repair.json"), [])
        # the fixer was the real command shape: Sonnet, bounded turns, budget, no push, no web
        cmd = runner.calls[0]["cmd"]
        self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")
        self.assertIn("--max-turns", cmd)
        self.assertIn("--max-budget-usd", cmd)
        self.assertIn("Bash(git push*)", cmd)
        usage = SR._read_jsonl(self.root / "data" / "ai_usage.jsonl")
        self.assertEqual(usage[-1]["agent_id"], "g0_self_repair")    # counted in the shared AI cap
        self.assertTrue(usage[-1]["called"])

    def test_an_old_failing_test_on_main_does_not_block_a_good_fix(self):
        (self.root / "tests" / "test_old_broken.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_old(self):\n        self.assertEqual(1, 2)\n",
            encoding="utf-8")
        g(self.root, "add", "-A")
        g(self.root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "an old broken test")
        self.run_pass(fake_fixer())
        st = self.run_pass(fake_fixer())
        self.assertEqual(st["actions"][0]["outcome"], "merged", st["actions"])
        self.assertIn("1 already failing", self.repairs()[-1]["suite"])

    def test_a_weak_test_is_not_merged_and_gets_a_card(self):
        self.run_pass(fake_fixer(test=WEAK_TEST))
        st = self.run_pass(fake_fixer(test=WEAK_TEST))
        self.assertEqual(st["actions"][0]["outcome"], "failed")
        self.assertEqual(self.head_file(), BUGGY)
        cards = SR.read_json(self.root / "data" / "needs" / "g0_self_repair.json")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["check"], {"agent": "g0_self_repair"})
        self.assertIn("repair/", cards[0]["where"])                  # the branch is kept for a build session
        branches = g(self.root, "branch", "--list", "repair/*").stdout
        self.assertIn("repair/", branches)

    def test_a_fix_that_breaks_another_test_is_not_merged(self):
        breaks = FIXED.replace('r.get("price", r.get("cost", 0))', 'r.get("price", r.get("cost", 0)) * 2 if "cost" in r else 0')
        self.run_pass(fake_fixer(code=breaks, test=REPRO_TEST.replace("5)", "6)")))
        st = self.run_pass(fake_fixer(code=breaks, test=REPRO_TEST.replace("5)", "6)")))
        self.assertEqual(st["actions"][0]["outcome"], "failed")
        self.assertIn("passed before now fail", st["actions"][0]["why"])
        self.assertEqual(self.head_file(), BUGGY)

    def test_fixer_giving_up_changes_nothing(self):
        self.run_pass(fake_fixer(gave_up="needs a new API key"))
        st = self.run_pass(fake_fixer(gave_up="needs a new API key"))
        self.assertEqual(st["actions"][0]["outcome"], "failed")
        self.assertIn("gave up", st["actions"][0]["why"])
        self.assertEqual(g(self.root, "branch", "--list", "repair/*").stdout.strip(), "")

    def test_verify_failure_reverts_the_merge(self):
        reg = SR.read_json(self.root / "data" / "supervisor" / "registry.json")
        reg["tasks"][TASK]["verify_cmd"] = ["python", "-c", "import sys; sys.exit(3)"]
        (self.root / "data" / "supervisor" / "registry.json").write_text(json.dumps(reg), encoding="utf-8")
        self.run_pass(fake_fixer())
        st = self.run_pass(fake_fixer())
        self.assertEqual(st["actions"][0]["outcome"], "reverted")
        self.assertEqual(self.head_file(), BUGGY)                     # taken back out
        self.assertIn("Revert", g(self.root, "log", "-1", "--format=%s").stdout)

    def test_dry_run_changes_nothing(self):
        self.run_pass(fake_fixer())
        st = self.run_pass(fake_fixer(), dry=True)
        self.assertEqual(st["actions"][0]["outcome"], "dry")
        self.assertEqual(self.head_file(), BUGGY)


class Guards(Base):
    def test_tries_per_failure(self):
        mem = {"tries": {"abc": 2}}
        self.assertIn("tried 2 times", SR.ai_guard(self.root, SR.DEFAULTS, mem, "abc", NOW))

    def test_daily_cap(self):
        mem = {"ai_runs": {SR.local_day(NOW): 2}}
        self.assertIn("today's limit", SR.ai_guard(self.root, SR.DEFAULTS, mem, "abc", NOW))

    def test_one_at_a_time_while_watching(self):
        self.assertIn("one repair at a time", SR.ai_guard(self.root, SR.DEFAULTS, {"watching": {"sig": "x"}}, "abc", NOW))

    def test_claude_down_means_no_ai(self):
        why = SR.ai_guard(self.root, SR.DEFAULTS, {}, "abc", NOW, login_lost=lambda r: {"since": "x", "count": 3})
        self.assertIn("sign-in has expired", why)

    def test_shared_cap(self):
        rows = [{"agent_id": "g6_content_reviewer", "day": SR.local_day(NOW), "called": True, "status": "ok",
                 "cost_usd": 0.01, "input_tokens": 1, "output_tokens": 1}] * 60
        with open(self.root / "data" / "ai_usage.jsonl", "w", encoding="utf-8") as fh:
            fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
        why = SR.ai_guard(self.root, SR.DEFAULTS, {}, "abc", NOW, login_lost=lambda r: None,
                          decide=lambda *a, **k: {"allow": True}, probe=lambda: {"avail_mb": 4000, "commit_mb": 9000})
        self.assertIn("shared daily AI cap", why)

    def test_low_memory(self):
        why = SR.ai_guard(self.root, SR.DEFAULTS, {}, "abc", NOW, login_lost=lambda r: None,
                          decide=lambda *a, **k: {"allow": True}, probe=lambda: {"avail_mb": 600, "commit_mb": 9000})
        self.assertIn("low memory", why)

    def test_usage_governor(self):
        why = SR.ai_guard(self.root, SR.DEFAULTS, {}, "abc", NOW, login_lost=lambda r: None,
                          decide=lambda *a, **k: {"allow": False, "why": "this week is 85% used"},
                          probe=lambda: {"avail_mb": 4000, "commit_mb": 9000})
        self.assertIn("85%", why)

    def test_all_clear(self):
        why = SR.ai_guard(self.root, SR.DEFAULTS, {}, "abc", NOW, login_lost=lambda r: None,
                          decide=lambda *a, **k: {"allow": True}, probe=lambda: {"avail_mb": 4000, "commit_mb": 9000})
        self.assertEqual(why, "")

    def test_repeated_failure_becomes_a_card_not_a_loop(self):
        mem = {"tries": {}, "seen": {"result-code-demo": 5}}
        reg = SR.read_json(self.root / "data" / "supervisor" / "registry.json")
        sig = SR.triage(self.root, crash_finding(), reg, NOW)["crash"]["sig"]
        mem["tries"][sig] = 2
        (self.root / "data" / "self_repair").mkdir(parents=True, exist_ok=True)
        (self.root / "data" / "self_repair" / "memory.json").write_text(json.dumps(mem), encoding="utf-8")
        runner = fake_fixer()
        st = SR.cmd_run(self.root, now=NOW, runner=runner, playbook_live=True)
        self.assertEqual(st["actions"][0]["outcome"], "held")
        self.assertEqual(runner.calls, [])
        cards = SR.read_json(self.root / "data" / "needs" / "g0_self_repair.json")
        self.assertIn("keeps crashing", cards[0]["what"])

    def test_another_repair_running_skips_the_pass(self):
        (self.root / "data" / "self_repair").mkdir(parents=True, exist_ok=True)
        (self.root / "data" / "self_repair" / "repair.lock").write_text("1", encoding="utf-8")
        st = self.run_pass(fake_fixer())
        self.assertEqual(st["last_result"], "SKIPPED")


class Watch(Base):
    def merged(self):
        self.run_pass(fake_fixer())
        self.run_pass(fake_fixer())
        self.assertEqual(self.head_file(), FIXED)
        return SR.read_json(self.root / "data" / "self_repair" / "memory.json")

    def runs(self, rc):
        with open(self.root / "data" / "supervisor" / "runs.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"task": TASK, "ran_at": "2026-12-09T16:00:00Z", "last_result": rc}) + "\n")

    def test_clean_next_run_closes_it(self):
        self.merged()
        os.utime(self.root / "out" / "demo.log", (0, 0))      # the old crash is old news
        self.runs(0)
        write_findings(self.root, [])
        st = SR.cmd_run(self.root, now=NOW + dt.timedelta(hours=2), runner=fake_fixer(), guard=lambda *a, **k: "")
        self.assertEqual(st["actions"][0]["outcome"], "verified")
        self.assertIsNone(SR.read_json(self.root / "data" / "self_repair" / "memory.json").get("watching"))

    def test_same_crash_again_reverts(self):
        self.merged()
        self.runs(1)
        log = self.root / "out" / "demo.log"
        log.write_text(log.read_text(encoding="utf-8") + "\n" + TRACEBACK.format(root=str(self.root).replace("\\", "/")),
                       encoding="utf-8")
        st = SR.cmd_run(self.root, now=NOW + dt.timedelta(hours=2), runner=fake_fixer(), guard=lambda *a, **k: "held")
        self.assertEqual(st["actions"][0]["outcome"], "reverted")
        self.assertEqual(self.head_file(), BUGGY)
        self.assertIn("Revert", g(self.root, "log", "-1", "--format=%s").stdout)


class Playbook(Base):
    def test_playbook_never_runs_tasks_from_a_work_folder(self):
        write_findings(self.root, [{"id": "post-outcome-x", "check": "post-outcome", "subject": "a:pinterest:2026-12-04:08",
                                    "status": "fail", "what": "no record that it went out", "action": {"type": "open_ticket"}}])
        SR.cmd_run(self.root, now=NOW, playbook_live=False)
        st = SR.cmd_run(self.root, now=NOW, playbook_live=False)
        a = st["actions"][0]
        self.assertEqual((a["tier"], a["outcome"]), ("playbook", "failed"))
        self.assertIn("work folder", a["detail"])
        SR.cmd_run(self.root, now=NOW, playbook_live=False)                  # second scripted try of the day
        st = SR.cmd_run(self.root, now=NOW, playbook_live=False)
        self.assertEqual(st["actions"][0]["outcome"], "held")       # capped per day: no loop

    def test_unreadable_findings_fail_loudly(self):
        (self.root / "data" / "supervisor" / "findings.json").write_text("{broken", encoding="utf-8")
        st = SR.cmd_run(self.root, now=NOW)
        self.assertEqual(st["last_result"], "FAILED")


if __name__ == "__main__":
    unittest.main()
