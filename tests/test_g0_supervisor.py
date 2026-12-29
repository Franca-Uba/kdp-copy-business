"""Tests for the G0 Supervisor (AK-77) and its Task Scheduler reader.

The incident replays ARE the first tests: each real incident of 11-13 Nov 2026 must be caught, and the
healthy copy must stay quiet. The rest is broken input: unreadable tasks, a damaged registry, a non-KDP
task, a broken check definition, a job that must never be re-run, Jira down.
    python -m unittest tests/test_g0_supervisor.py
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
import g0_ceo_policy as pol  # noqa: E402
import g0_supervisor as sv  # noqa: E402
import g0_supervisor_replays as rp  # noqa: E402
import kdp_tasks as kt  # noqa: E402

NOW = rp.NOW
ago, put = rp.ago, rp.put

XML = """<Task><RegistrationInfo><Date>{reg}</Date></RegistrationInfo><Principals><Principal><LogonType>S4U</LogonType></Principal></Principals><Triggers><CalendarTrigger><StartBoundary>2026-11-12T07:30:00</StartBoundary>
<Enabled>true</Enabled></CalendarTrigger></Triggers><Settings>{settings}</Settings>
<Actions><Exec><Command>{cmd}</Command><Arguments>{args}</Arguments><WorkingDirectory>{wd}</WorkingDirectory></Exec></Actions></Task>"""
GOOD = ("<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>"
        "<StartWhenAvailable>true</StartWhenAvailable><WakeToRun>true</WakeToRun><Priority>4</Priority>")
CSV_HEAD = '"HostName","TaskName","Next Run Time","Status","Logon Mode","Last Run Time","Last Result","Scheduled Task State"\n'


class Fleet(unittest.TestCase):
    """A small fake fleet with a fake Task Scheduler."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="sup_test_"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        r = self.root
        put(r, "data/ceo/policy.json", (REPO / "data" / "ceo" / "policy.json").read_text(encoding="utf-8"))
        self.py = str(put(r, "python/pythonw.exe", ""))
        self.sched = {}
        self.calls, self.jira_calls, self.shell_calls, self.reads = [], [], [], []
        self.reg = {"tasks": {}, "on_demand": {}, "limits": {"tasks_read_per_run": 10, "quarantine_after_failures": 3,
                                                           "quarantine_window_h": 24, "cards_per_day": 3, "stale_lock_min": 30}}
        self.add("KDP Reader", rerun="safe")
        self.add("KDP Poster", rerun="never", why_never="it posts to social platforms")
        put(r, "data/state/g0_truth_auditor.json", {"last_run": ago(0.1)})
        put(r, "tools/agents/g0_truth_auditor.py", "x=1\n")
        self.reg["on_demand"]["g0_truth_auditor"] = "test fixture"
        self.save()

    def add(self, name, rerun="safe", critical=False, last_run_h=2.0, result=0, settings=GOOD, **extra):
        stem = "g6_" + name.split()[-1].lower()
        put(self.root, f"tools/agents/{stem}.py", "x=1\n")
        put(self.root, f"data/state/{stem}.json", {"last_run": ago(last_run_h)})
        put(self.root, f"tools/install_{stem}.ps1", "# installer\n")
        self.reg["tasks"][name] = {"max_gap_h": 26, "evidence": [{"state": stem}], "rerun": rerun, "critical": critical,
                                   "installer": f"tools/install_{stem}.ps1", **extra}
        ran = (NOW - dt.timedelta(hours=last_run_h)).astimezone().strftime("%Y-%m-%d %I:%M:%S %p")   # agrees with the state file
        self.sched[name] = {"settings": settings, "result": result, "last_run": ran, "stem": stem, "fail": None}
        self.save()

    def save(self):
        put(self.root, "data/supervisor/registry.json", self.reg)

    def read(self, args, timeout):
        self.reads.append(args)
        if "/TN" not in args:                     # AK-114: the one-call list of every KDP* task and its state
            return "".join(f'"\\{n}","N/A","{t.get("state") or ("Disabled" if "<Enabled>false" in t.get("settings", "") else "Ready")}"\n'
                           for n, t in self.sched.items() if not t["fail"]), None
        name = args[args.index("/TN") + 1]
        t = self.sched.get(name)
        if t is None:
            return None, "ERROR: The system cannot find the file specified."
        if t["fail"]:
            return None, t["fail"]
        if "/XML" in args:
            return XML.format(reg="2026-11-01T10:00:00", settings=t["settings"], cmd=self.py,
                              args=f'"{self.root}\\tools\\agents\\{t["stem"]}.py" run', wd=str(self.root)), None
        return CSV_HEAD + f'"PC","\\{name}","N/A","Ready","Interactive only","{t["last_run"]}","{t["result"]}","Enabled"\n', None

    def jira(self, root, title, text, **_):
        self.jira_calls.append(title)
        return f"AK-{800 + len(self.jira_calls)}", None

    def schtasks(self, args):
        self.calls.append(args)
        return True, "ok"

    def shell(self, args, **kw):
        self.shell_calls.append(args)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    def go(self, now=NOW, **kw):
        return sv.cmd_run(self.root, dry=kw.pop("dry", False), offline=False, now=now, read=self.read, jira=self.jira,
                          sched=self.schtasks, shell=self.shell, preflight=kw.pop("preflight", False),
                          usage_read=kw.pop("usage_read", lambda root, now: None))

    def fails(self, r):
        return sorted({f["check"] for f in r["findings"] if f["status"] == "fail"})

    def needs(self):
        return json.loads((self.root / "data/needs/g0_supervisor.json").read_text(encoding="utf-8"))

    def decisions(self):
        return sv.read_jsonl(self.root / "data/ceo/decisions.jsonl")


class Replays(unittest.TestCase):
    """Each real incident is caught, and a healthy fleet is left alone."""

    def test_every_replay_is_proven(self):
        for inc, fn in rp.REPLAYS.items():
            r = fn()
            self.assertEqual(sorted(r["caught"]) and [c for c in r["expected"] if c not in r["caught"]], [], f"{inc} missed a check: {r}")
            self.assertTrue(r["caught"], inc)
            self.assertEqual(r["false_alarms"], [], f"{inc} false alarm on the healthy copy")

    @unittest.skip("needs private files that are not in this copy")
    def test_incident_closes_only_with_proof(self):
        root = Path(tempfile.mkdtemp(prefix="sup_inc_"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        for f in ("incidents.jsonl", "checks.json"):
            put(root, f"data/supervisor/{f}", (REPO / "data" / "supervisor" / f).read_text(encoding="utf-8"))
        before = {i["id"]: i["status"] for i in sv.incident_status(root)}
        self.assertEqual(set(before.values()), {"open"})                      # no proof file: nothing is closed
        sv.cmd_replay(root, dry=False, now=NOW)
        after = {i["id"]: i for i in sv.incident_status(root)}
        self.assertEqual(sorted(k for k, v in after.items() if v["status"] == "closed"), ["INC-01", "INC-02", "INC-03", "INC-04", "INC-05", "INC-06", "INC-10", "INC-11", "INC-12", "INC-15"])
        for k in ("INC-07", "INC-08", "INC-14"):
            self.assertEqual(after[k]["status"], "partly closed", k)          # detection proven, something still to do
        for k in ("INC-09", "INC-13"):
            self.assertEqual(after[k]["status"], "open", k)                   # honest: no automatic check yet
        checks = json.loads((root / "data/supervisor/checks.json").read_text(encoding="utf-8"))
        for c in checks["checks"]:
            c["mode"] = "shadow"
        put(root, "data/supervisor/checks.json", checks)
        self.assertEqual({i["id"]: i["status"] for i in sv.incident_status(root)}["INC-03"], "open")   # proven but still silent

    @unittest.skip("needs private files that are not in this copy")
    def test_registry_and_incident_files_are_sound(self):
        reg, err = sv.load_registry(REPO)
        self.assertIsNone(err)
        for name, spec in reg["tasks"].items():
            self.assertTrue(kt.ok_name(name), name)
            self.assertIn(spec["rerun"], ("safe", "never", "ask"), name)
            self.assertTrue((REPO / spec["installer"]).exists() or name.startswith("KDP Supervisor"), spec["installer"])
        self.assertEqual(reg["tasks"]["KDP Marketing coordinator"]["rerun"], "never")
        inc = sv.read_jsonl(REPO / "data" / "supervisor" / "incidents.jsonl")
        self.assertGreaterEqual(len(inc), 14)
        self.assertEqual(len({i["id"] for i in inc}), len(inc))
        self.assertTrue(all(i.get("found_by") in ("owner", "system", "session") for i in inc))
        known = {"deadman", "task-settings", "result-code", "never-ran", "wiring", "preflight-imports", "post-media", "post-failed",
                 "post-outcome", "post-facts", "identity", "task-logon"} | {
            c["id"] for c in json.loads((REPO / "data/supervisor/checks.json").read_text(encoding="utf-8"))["checks"]}
        for i in inc:
            self.assertTrue(set(i["detect"]) <= known, i["id"])


class TaskReader(unittest.TestCase):
    def test_missing_settings_mean_windows_defaults(self):
        t = kt.parse_xml("<Task><Settings></Settings></Task>")
        self.assertTrue(t["no_start_on_battery"])
        self.assertFalse(t["start_when_available"])
        self.assertTrue(t["enabled"])
        self.assertEqual(kt.parse_xml("not xml at all")["command"], None)

    def test_result_codes(self):
        row = CSV_HEAD + '"PC","\\KDP X","N/A","Ready","Interactive only","1999-11-30 12:00:00 AM","2147750692","Enabled"\n'
        v = kt.parse_verbose(row)
        self.assertEqual(v["last_result"], kt.BLOCKED)
        self.assertIsNone(v["last_run"])
        self.assertIsNone(kt.parse_verbose(CSV_HEAD + '"PC","\\PRV-Morning","N/A","Ready","x","x","0","Enabled"\n'))
        self.assertIsNone(kt.parse_verbose("garbage"))

    def test_only_kdp_tasks_are_ever_asked_about(self):
        asked = []
        for bad in ("PRV-Morning", "PrivateApp", "KDP x\" & del", "", None, 7, "kdp lower"):
            t = kt.read_one(bad, run=lambda a, t: asked.append(a) or ("", None))
            self.assertIn("refused", t["error"])
        self.assertEqual(asked, [])

    def test_cache_keeps_last_good_answer_and_is_all_or_nothing(self):
        root = Path(tempfile.mkdtemp(prefix="kt_"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        state = {"ok": True}

        def run(args, timeout):
            if not state["ok"]:
                return None, "no answer in 30 s"
            if "/XML" in args:
                return XML.format(reg="2026-11-01T10:00:00", settings=GOOD, cmd="p.exe", args="a.py", wd="C:\\x"), None
            return CSV_HEAD + f'"PC","\\{args[3]}","N/A","Ready","x","2026-11-13 7:30:01 AM","0","Enabled"\n', None
        cache = kt.refresh(root, ["KDP A", "KDP B", "PRV-Evil"], budget=5, now=NOW, run=run)
        kt.save_cache(root, cache)
        self.assertEqual(sorted(cache["tasks"]), ["KDP A", "KDP B"])
        tasks, err = kt.from_cache(root, now=NOW)
        self.assertEqual(len(tasks), 2)
        state["ok"] = False
        cache = kt.refresh(root, ["KDP A", "KDP B"], budget=1, now=NOW + dt.timedelta(minutes=10), run=run)
        kt.save_cache(root, cache)
        stale = [t for t in cache["tasks"].values() if t.get("error")]
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["last_result"], 0)                       # kept, but marked
        self.assertTrue(stale[0]["stale_since"])
        tasks, err = kt.from_cache(root, now=NOW + dt.timedelta(minutes=10))
        self.assertIsNone(tasks)                                           # one unreadable task: no partial list
        self.assertIn("1 of 2", err)
        self.assertIsNone(kt.from_cache(root, now=NOW + dt.timedelta(hours=9))[0])
        put(root, "data/supervisor/tasks_cache.json", "{broken")
        self.assertIsNone(kt.from_cache(root, now=NOW)[0])


class Run(Fleet):
    def test_healthy_fleet(self):
        r = self.go()
        self.assertEqual(self.fails(r), [])
        self.assertEqual(self.calls + self.jira_calls + self.shell_calls, [])
        s = json.loads((self.root / "data/state/g0_supervisor.json").read_text(encoding="utf-8"))
        self.assertEqual((s["status"], s["last_result"], s["metrics"]["problems"]), ("LIVE", "OK", 0))
        self.assertEqual(self.needs(), [])
        self.assertEqual(len(sv.read_jsonl(self.root / "data/supervisor/runs.jsonl")), 2)     # the run ledger
        self.go(now=NOW + dt.timedelta(minutes=10))
        self.assertEqual(len(sv.read_jsonl(self.root / "data/supervisor/runs.jsonl")), 2)     # no new run, no new row

    def test_missed_run_safe_task_is_rerun_poster_is_never_rerun(self):
        for stem in ("g6_reader", "g6_poster"):
            put(self.root, f"data/state/{stem}.json", {"last_run": ago(40)})
        for t in self.sched.values():
            t["last_run"] = "2026-11-11 10:00:01 PM"
        r = self.go()
        self.assertIn("deadman", self.fails(r))
        self.assertEqual(self.calls, [["/Run", "/TN", "KDP Reader"]])
        cards = self.needs()
        self.assertEqual(len(cards), 1)
        self.assertIn("KDP Poster", cards[0]["what"])
        self.assertIn("posts to social", cards[0]["why"])
        self.go(now=NOW + dt.timedelta(minutes=10))                       # still overdue: not re-run a second time today
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.needs()), 1)

    def test_a_job_paused_on_purpose_never_misses_a_run(self):
        for stem in ("g6_reader", "g6_poster"):
            put(self.root, f"data/state/{stem}.json", {"last_run": ago(40)})
        for t in self.sched.values():
            t["last_run"] = "2026-11-11 10:00:01 PM"
        for t in ("KDP Reader", "KDP Poster"):
            self.reg["tasks"][t]["may_be_off"] = "paused by the owner"
            self.sched[t]["state"] = "Disabled"
        self.save()
        self.assertNotIn("deadman", self.fails(self.go()))
        self.assertEqual((self.calls, self.needs()), ([], []))
        for t in ("KDP Reader", "KDP Poster"):                                        # switched back on: watched again
            self.sched[t]["state"] = "Ready"
        self.assertIn("deadman", self.fails(self.go(now=NOW + dt.timedelta(minutes=10))))

    def test_a_quiet_log_is_not_a_missed_run_when_the_scheduler_shows_a_clean_one(self):
        put(self.root, "data/state/g6_reader.json", {"last_run": ago(40)})            # its own proof is old...
        t = (NOW - dt.timedelta(minutes=5)).astimezone()                               # ...but Windows ran it cleanly 5 min ago
        self.sched["KDP Reader"]["last_run"] = t.strftime("%Y-%m-%d %I:%M:%S %p")
        self.assertNotIn("deadman", self.fails(self.go()))
        self.sched["KDP Reader"]["result"] = 1                                         # a FAILED run is not proof
        self.assertIn("deadman", self.fails(self.go(now=NOW + dt.timedelta(minutes=10))))

    def test_even_a_direct_rerun_of_a_poster_is_refused_by_the_gate(self):
        p, _ = pol.load(self.root)
        facts = {"rerun_class": {"KDP Poster": "never", "KDP Reader": "safe", "KDP New": "ask"}}
        self.assertEqual(pol.decide(p, {"type": "rerun_task", "task": "KDP Poster"}, facts)["rule"], "rerun_side_effect")
        self.assertEqual(pol.decide(p, {"type": "rerun_task", "task": "KDP New"}, facts)["verdict"], "ask")
        self.assertEqual(pol.decide(p, {"type": "rerun_task", "task": "KDP Unlisted"}, facts)["verdict"], "ask")
        self.assertEqual(pol.decide(p, {"type": "rerun_task", "task": "KDP Reader"}, facts)["verdict"], "alone")
        self.assertEqual(pol.decide(p, {"type": "promote_check", "check": "x"}, {"proven_checks": []})["verdict"], "never")
        self.assertEqual(pol.decide(p, {"type": "promote_check", "check": "x"}, {"proven_checks": ["x"]})["verdict"], "alone")
        self.assertEqual(pol.decide(p, {"type": "fix_task_settings", "task": "PRV-Morning"})["verdict"], "never")

    def test_battery_setting_is_fixed_in_place_never_by_re_registering(self):
        self.sched["KDP Reader"]["settings"] = "<WakeToRun>true</WakeToRun><Priority>4</Priority>"   # Windows defaults: no start on battery
        self.sched["KDP Reader"]["result"] = 2147750692                   # blocked by a task condition
        r = self.go()
        self.assertTrue({"task-settings", "result-code"} <= set(self.fails(r)))
        self.assertEqual(len(self.shell_calls), 1)
        cmd = " ".join(self.shell_calls[0])
        self.assertIn("Set-ScheduledTask", cmd)                          # changed in place...
        self.assertIn("'KDP Reader'", cmd)
        for never in ("Register-ScheduledTask", "Unregister", "install_", "-File", "Principal", "LogonType"):
            self.assertNotIn(never, cmd)                                  # ...never re-created, sign-in type never touched
        self.go(now=NOW + dt.timedelta(minutes=10))                       # still wrong: not hammered, once a day
        self.assertEqual(len(self.shell_calls), 1)
        done = [d for d in self.decisions() if d["action"]["type"] == "fix_task_settings"]
        self.assertEqual(done[0]["source"], "supervisor")

    def test_in_place_change_refused_without_admin_becomes_a_card(self):
        self.sched["KDP Reader"]["settings"] = "<WakeToRun>true</WakeToRun><Priority>4</Priority>"
        refused = lambda args, **kw: (self.shell_calls.append(args) or  # noqa: E731
                                      type("R", (), {"returncode": 1, "stdout": "", "stderr": "Set-ScheduledTask : Access is denied."})())
        sv.cmd_run(self.root, dry=False, offline=False, now=NOW, read=self.read, jira=self.jira, sched=self.schtasks, shell=refused, preflight=False, usage_read=lambda r, n: None)
        self.assertEqual(self.needs(), [])
        sv.cmd_run(self.root, dry=False, offline=False, now=NOW + dt.timedelta(minutes=10), read=self.read, jira=self.jira,
                   sched=self.schtasks, shell=refused, preflight=False, usage_read=lambda r, n: None)
        cards = self.needs()
        self.assertEqual(len(cards), 1)
        self.assertIn("KDP Reader", cards[0]["what"])
        self.assertEqual(len(self.shell_calls), 1)                        # not retried the same day

    def test_signed_in_only_tasks_raise_one_card_for_all(self):
        bad = XML.replace("<LogonType>S4U</LogonType>", "<LogonType>InteractiveToken</LogonType>")
        self.add("KDP Extra", rerun="safe")
        self.sched["KDP Poster"]["settings"] = GOOD.replace("<Priority>4</Priority>", "")      # priority falls back to 7
        orig = XML
        globals()["XML"] = bad                                            # every task now reads as signed-in only
        self.addCleanup(lambda: globals().__setitem__("XML", orig))
        r = self.go()
        f = [x for x in r["findings"] if x["check"] == "task-logon"]
        self.assertEqual([x["status"] for x in f], ["fail"])
        self.assertIn("3 KDP task(s)", f[0]["what"])
        cards = self.needs()
        self.assertEqual(len(cards), 1)                                   # ONE card, not one per task
        self.assertIn("2-FIX-run-when-signed-out.cmd", cards[0]["what"])
        self.assertEqual(self.shell_calls, [])                            # nothing is changed by the Supervisor itself
        self.assertFalse([c for c in self.calls if "PRV" in json.dumps(c)])
        globals()["XML"] = orig
        r = self.go(now=NOW + dt.timedelta(minutes=5))
        self.assertIn("KDP Poster (priority 7)", [x for x in r["findings"] if x["check"] == "task-logon"][0]["what"])  # priority alone counts too
        self.sched["KDP Poster"]["settings"] = GOOD
        r = self.go(now=NOW + dt.timedelta(minutes=10))
        self.assertEqual([x["status"] for x in r["findings"] if x["check"] == "task-logon"], ["pass"])
        self.assertEqual(self.needs(), [])                                # the card goes away by itself

    def test_three_failures_quarantine_a_normal_task_never_a_critical_one(self):
        self.add("KDP Core", rerun="safe", critical=True)
        for i in range(3):
            for name in ("KDP Reader", "KDP Core"):
                self.sched[name].update(result=1, last_run=f"2026-11-13 {7 + i}:30:01 AM")
            self.go(now=NOW + dt.timedelta(hours=i))
        self.assertIn(["/Change", "/TN", "KDP Reader", "/DISABLE"], self.calls)
        self.assertNotIn(["/Change", "/TN", "KDP Core", "/DISABLE"], self.calls)
        self.assertTrue(any("KDP Core" in c["what"] for c in self.needs()))
        self.sched["KDP Reader"]["settings"] = GOOD + "<Enabled>false</Enabled>"
        r = self.go(now=NOW + dt.timedelta(hours=4))
        self.assertIn("quarantine", self.fails(r))

    def test_unreadable_scheduler_is_unknown_never_fine(self):
        for t in self.sched.values():
            t["fail"] = "no answer in 30 s"
        r = self.go()
        st = {f["check"]: f["status"] for f in r["findings"]}
        self.assertEqual(st["task-read"], "unknown")
        self.assertNotEqual(st.get("wiring"), "pass")
        self.assertEqual(self.calls + self.shell_calls, [])
        s = json.loads((self.root / "data/state/g0_supervisor.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(s["metrics"]["could_not_check"], 1)

    def test_task_missing_from_scheduler(self):
        del self.sched["KDP Poster"]
        r = self.go()
        self.assertTrue(any(f["check"] == "task-settings" and "not registered" in f["what"] for f in r["findings"]))
        self.assertEqual(len(self.jira_calls), 1)

    def test_non_kdp_task_in_the_registry_is_never_touched(self):
        self.reg["tasks"]["PRV-Morning"] = {"max_gap_h": 1, "evidence": [{"state": "nope"}], "rerun": "safe", "critical": False,
                                            "installer": "tools/install_g6_reader.ps1"}
        put(self.root, "data/state/nope.json", {"last_run": ago(50)})
        self.save()
        self.go()
        self.assertFalse([a for a in self.reads if "PRV-Morning" in a])
        self.assertFalse([c for c in self.calls + self.shell_calls if "PRV-Morning" in json.dumps(c)])
        self.assertTrue(any(d["verdict"] == "never" for d in self.decisions()))

    def test_built_but_not_wired(self):
        put(self.root, "tools/agents/g6_orphan.py", "x=1\n")
        put(self.root, "data/state/g6_orphan.json", {"last_run": None})
        r = self.go()
        self.assertTrue(any(f["check"] == "wiring" and f["subject"] == "g6_orphan" and f["status"] == "fail" for f in r["findings"]))
        self.reg["on_demand"]["g6_orphan"] = "run by hand once a year"
        self.save()
        self.assertNotIn("wiring", self.fails(self.go(now=NOW + dt.timedelta(minutes=10))))

    def test_sleep_gap_stale_lock_and_silent_auditor(self):
        self.go()
        lock = put(self.root, "data/ai_runtime.lock", "x")
        old = (NOW + dt.timedelta(hours=7)).timestamp() - 3 * 3600
        os.utime(lock, (old, old))
        put(self.root, "data/state/g0_truth_auditor.json", {"last_run": ago(5)})
        r = self.go(now=NOW + dt.timedelta(hours=7))
        self.assertTrue({"pulse", "stale-lock", "mutual-watch"} <= set(self.fails(r)))
        self.assertFalse(lock.exists())
        gap = json.loads((self.root / "data/supervisor/findings.json").read_text(encoding="utf-8"))["last_gap"]
        self.assertEqual(gap["hours"], 7.0)

    def test_alert_budget(self):
        for i in range(6):
            self.add(f"KDP Poster{i}", rerun="never", last_run_h=40)
        self.go()
        self.assertEqual(len(self.needs()), 3)

    def test_a_problem_that_recovers_and_returns_is_raised_again(self):
        del self.sched["KDP Poster"]
        self.go()
        self.sched["KDP Poster"] = {"settings": GOOD, "result": 0, "last_run": "2026-11-13 7:30:01 AM", "stem": "g6_poster", "fail": None}
        self.go(now=NOW + dt.timedelta(minutes=10))
        del self.sched["KDP Poster"]
        self.go(now=NOW + dt.timedelta(minutes=20))
        self.assertEqual(len(self.jira_calls), 2)

    def test_damaged_registry_and_rules(self):
        put(self.root, "data/supervisor/registry.json", "{broken")
        r = self.go()
        self.assertIn("registry", self.fails(r))
        s = json.loads((self.root / "data/state/g0_supervisor.json").read_text(encoding="utf-8"))
        self.assertEqual(s["status"], "PARTLY BUILT")
        self.save()
        put(self.root, "data/ceo/policy.json", "{broken")
        put(self.root, "data/state/g6_reader.json", {"last_run": ago(40)})
        self.go(now=NOW + dt.timedelta(minutes=10))
        self.assertEqual(self.calls, [])                                   # no rules, nothing done alone

    def test_dry_run_writes_nothing(self):
        put(self.root, "data/state/g6_reader.json", {"last_run": ago(40)})
        self.go(dry=True)
        self.assertFalse((self.root / "data/state/g0_supervisor.json").exists())
        self.assertFalse((self.root / "data/supervisor/tasks_cache.json").exists())
        self.assertEqual(self.calls, [])


class NeverStalls(Fleet):
    """13 Nov 2026: the first real run did the slow preflight inline, overran its 9-minute limit and wrote nothing."""

    def test_slow_scheduler_is_cut_off_and_the_run_still_reports(self):
        ticks = iter(range(0, 100000, 50))                                 # every look at the clock is 50 s later
        cache = kt.refresh(self.root, list(self.reg["tasks"]), budget=10, now=NOW, run=self.read, seconds=120,
                           clock=lambda: next(ticks))
        self.assertEqual(len(cache["tasks"]), 2 - cache["skipped"])
        self.assertGreaterEqual(cache["skipped"], 0)
        for i in range(8):
            self.add(f"KDP Extra{i}")
        ticks = iter(range(0, 100000, 50))
        cache = kt.refresh(self.root, list(self.reg["tasks"]), budget=10, now=NOW, run=self.read, seconds=120, clock=lambda: next(ticks))
        self.assertLess(len(cache["tasks"]), 10)                           # stopped early
        self.assertGreater(cache["skipped"], 0)
        r = self.go()                                                      # and a normal run still writes everything
        self.assertTrue((self.root / "data/state/g0_supervisor.json").exists())
        self.assertTrue((self.root / "data/supervisor/findings.json").exists())

    def test_preflight_is_started_as_its_own_task_never_run_inline(self):
        ran = []
        orig = sv.cmd_preflight
        sv.cmd_preflight = lambda *a, **k: ran.append(1)
        self.addCleanup(setattr, sv, "cmd_preflight", orig)
        r = self.go(preflight=True)
        self.assertEqual(ran, [])
        self.assertEqual(self.calls, [["/Run", "/TN", "KDP Supervisor preflight"]])
        self.assertTrue(any(f["check"] == "preflight-fresh" and f["status"] == "unknown" for f in r["findings"]))
        asked = lambda: [c for c in self.calls if c[-1] == "KDP Supervisor preflight"]  # noqa: E731
        self.go(now=NOW + dt.timedelta(minutes=10), preflight=True)        # asked once, not every 10 minutes
        self.assertEqual(len(asked()), 1)
        put(self.root, "data/supervisor/preflight.json", {"at": ago(-0.3), "findings": []})
        self.go(now=NOW + dt.timedelta(hours=2), preflight=True)           # a fresh preflight exists: nothing to ask
        self.assertEqual(len(asked()), 1)
        r = self.go(now=NOW + dt.timedelta(hours=80), preflight=True)
        self.assertEqual(len(asked()), 2)
        self.assertTrue(any(f["check"] == "preflight-fresh" and f["status"] == "fail" for f in r["findings"]))


class Posts(Fleet):
    """Slice 4: did it really happen in the outside world?"""

    def setUp(self):
        super().setUp()
        import g0_supervisor_posts as pm
        self.pm = pm

    def posts(self, events, text="A cosy page to colour tonight.", draft=None):
        rp._posts(self.root, events, text=text)
        if draft is not None:                                             # only the draft file has words
            rows = [r for r in sv.read_jsonl(self.root / "data/g6/post_ledger.jsonl") if "text" not in r]
            put(self.root, "data/g6/post_ledger.jsonl", "\n".join(json.dumps(r) for r in rows) + "\n")
            d = json.loads((self.root / "out/cottage-kitchen/marketing/posts/posts.json").read_text(encoding="utf-8"))
            for p in d["posts"]:
                p["text"] = draft
            put(self.root, "out/cottage-kitchen/marketing/posts/posts.json", d)
        put(self.root, "data/g6/outcomes.json", {"checked_at": ago(1), "ok": True})

    def st(self, fetch=lambda u: 200):
        return {f["check"]: f["status"] for f in self.pm.run_checks(self.root, {}, NOW, fetch=fetch) if f["status"] != "pass"}

    def test_no_ledger_is_unknown(self):
        self.assertEqual(self.st(), {"posts": "unknown"})

    def test_a_corrected_post_is_not_accused_from_a_stale_draft(self):
        # the real case of 13 Nov: the draft file still said "herb garden", the ledger had the corrected words
        ev = [("cottage-kitchen:pinterest:2026-11-14:01", "sent", 3, {})]
        self.posts(ev, text="Cottage Kitchen is a cottage kitchen coloring book for adults.")
        d = json.loads((self.root / "out/cottage-kitchen/marketing/posts/posts.json").read_text(encoding="utf-8"))
        d["posts"][0]["text"] = "Cottage Kitchen is a herb garden coloring book."
        put(self.root, "out/cottage-kitchen/marketing/posts/posts.json", d)
        self.assertEqual(self.st(), {})
        self.posts(ev, draft="Cottage Kitchen is a herb garden coloring book.")       # no words in the ledger at all
        self.assertEqual(self.st(), {"post-facts": "unknown"})                        # can't tell: never an accusation

    def test_final_file_and_words_sent_are_trusted_the_draft_never(self):
        bad, good = "Cottage Kitchen is a herb garden coloring book.", "Cottage Kitchen is a cottage kitchen coloring book for adults."
        ev = [("cottage-kitchen:pinterest:2026-11-14:01", "scheduled", 3, {})]
        self.posts(ev, draft=bad)                                                      # only the stale draft: can't tell
        self.assertEqual(self.st(), {"post-facts": "unknown"})
        final = {"posts": [{"post_id": ev[0][0], "platform": "pinterest", "date": "2026-11-14", "title": None, "text": good}]}
        put(self.root, "out/cottage-kitchen/marketing/posts/posts.final.json", final)  # approved revisions applied
        self.assertEqual(self.st(), {})
        final["posts"][0]["text"] = bad
        put(self.root, "out/cottage-kitchen/marketing/posts/posts.final.json", final)  # the final words are wrong: accuse
        self.assertEqual(self.st(), {"post-facts": "fail"})
        rows = sv.read_jsonl(self.root / "data/g6/post_ledger.jsonl")
        rows.append({"post_id": ev[0][0], "event": "sending", "at": ago(1), "sent_text": good, "sent_title": None})
        put(self.root, "data/g6/post_ledger.jsonl", "\n".join(json.dumps(r) for r in rows) + "\n")
        self.assertEqual(self.st(), {})                                                # what was really handed over wins
        p = [x for x in self.pm.load_posts(self.root)[0]][0]
        self.assertEqual((p["words_from"], p["asset_path"]), ("ledger (words sent)", "pins\\pin_01.jpg"))

    def test_unreadable_book_facts_are_unknown_not_fine(self):
        self.posts([("cottage-kitchen:pinterest:2026-11-14:01", "scheduled", 3, {})], text="Cottage Kitchen is a herb garden coloring book.")
        put(self.root, "out/cottage-kitchen/concept.json", "{broken")
        self.assertEqual(self.st(), {"post-facts": "unknown"})

    def test_media_site_down_is_unknown_and_results_are_cached(self):
        self.posts([("cottage-kitchen:pinterest:2026-11-14:01", "scheduled", 3, {})])   # AK-226: handed over, so checked
        self.assertEqual(self.st(fetch=lambda u: None), {"post-media": "unknown"})
        asked, mem = [], {}
        fetch = lambda u: asked.append(u) or 200  # noqa: E731
        self.pm.run_checks(self.root, mem, NOW, fetch=fetch)
        self.pm.run_checks(self.root, mem, NOW + dt.timedelta(minutes=10), fetch=fetch)      # within the hour: not asked again
        self.pm.run_checks(self.root, mem, NOW + dt.timedelta(hours=2), fetch=fetch)         # known good for 6 h: not asked again
        self.assertEqual(asked, ["https://www.example.test/media/cottage-kitchen/pins/pin_01.jpg"])
        (self.root / ".env").unlink()
        self.assertEqual({f["status"] for f in self.pm.check_media(self.root, self.pm.load_posts(self.root)[0], {}, NOW)}, {"unknown"})

    def test_post_far_in_the_future_or_on_youtube_is_not_fetched(self):
        self.posts([("cottage-kitchen:pinterest:2026-11-25:01", "planned", 3, {}), ("cottage-kitchen:youtube_shorts:2026-11-14:02", "scheduled", 3, {})])
        self.assertEqual(self.st(fetch=lambda u: self.fail("should not fetch")), {})

    def test_outcome_sync_missing_or_failed(self):
        self.posts([("cottage-kitchen:instagram:2026-11-14:01", "scheduled", 3, {})])
        (self.root / "data/g6/outcomes.json").unlink()
        self.assertEqual(self.st(), {"post-outcome": "fail"})
        put(self.root, "data/g6/outcomes.json", {"checked_at": ago(1), "ok": False})
        self.assertEqual(self.st(), {"post-outcome": "fail"})
        put(self.root, "data/g6/outcomes.json", "{broken")
        self.assertEqual(self.st(), {"post-outcome": "fail"})

    def test_wrong_account_is_masked_and_goes_to_owner_never_fixed_alone(self):
        f = self.pm.check_identity(self.root, {"Email inbox (Gmail)": lambda r: ("owner.private@gmail.com", None),
                                               "Nightly backup (Google Drive)": lambda r: (None, "rclone was not found"),
                                               "Broken": lambda r: 1 / 0})
        by = {x["subject"]: x for x in f}
        self.assertEqual([by[k]["status"] for k in ("Email inbox (Gmail)", "Nightly backup (Google Drive)", "Broken")], ["fail", "unknown", "unknown"])
        self.assertNotIn("owner.private", json.dumps(f))
        self.assertEqual(by["Email inbox (Gmail)"]["action"]["type"], "ask_owner")

    def test_a_crash_in_the_post_checks_does_not_stop_the_run(self):
        put(self.root, "data/g6/post_ledger.jsonl", json.dumps({"post_id": "x", "event": "planned", "at": ago(1)}) + "\n")
        orig = self.pm.check_failed
        self.pm.check_failed = lambda *a: 1 / 0
        self.addCleanup(setattr, self.pm, "check_failed", orig)
        r = self.go()
        self.assertTrue(any(f["check"] == "posts" and f["status"] == "unknown" for f in r["findings"]))
        self.assertTrue((self.root / "data/state/g0_supervisor.json").exists())

    def test_shadowed_code_check_logs_but_never_acts(self):
        self.posts([("cottage-kitchen:instagram:2026-11-13:02", "failed", 6, {"kind": "media", "why": "404"})])
        self.reg["limits"]["shadow_checks"] = ["post-failed"]
        self.save()
        r = self.go()
        f = [x for x in r["findings"] if x["check"] == "post-failed"][0]
        self.assertEqual((f["status"], f["mode"], f["action"]), ("fail", "shadow", None))
        self.assertEqual(self.jira_calls, [])
        self.reg["limits"]["shadow_checks"] = []
        self.save()
        self.go(now=NOW + dt.timedelta(minutes=10))
        self.assertEqual(len(self.jira_calls), 1)


class ProPlan(Fleet):
    def usage(self, rows):
        put(self.root, "data/ai_usage.jsonl", "\n".join(json.dumps(r) for r in rows) + "\n")

    def limit(self, h, agent="g6_content_reviewer"):
        return {"agent_id": agent, "status": "invalid", "at": ago(h), "why": "claude reported error: Claude usage limit reached"}

    def test_one_night_at_the_limit_is_quiet(self):
        put(self.root, "data/supervisor/checks.json", (REPO / "data" / "supervisor" / "checks.json").read_text(encoding="utf-8"))
        self.usage([self.limit(1 + i * 0.2) for i in range(8)])
        r = self.go()
        f = [x for x in r["findings"] if x["check"] == "ai-usage-limit"]
        self.assertEqual([(x["status"], x["action"]) for x in f], [("pass", None)])
        self.assertEqual([x["status"] for x in r["findings"] if x["check"] == "ai-skip-rate"], ["pass"])   # not a ticket either
        self.assertEqual(self.jira_calls + self.needs(), [])

    def test_three_nights_running_with_nothing_through_is_one_card(self):
        self.usage([self.limit(2), self.limit(26), self.limit(50)])
        self.go()
        cards = self.needs()
        self.assertEqual(len(cards), 1)
        self.assertIn("usage limit", cards[0]["what"])
        self.go(now=NOW + dt.timedelta(minutes=10))
        self.assertEqual(len(self.needs()), 1)                                # one card, not one per run

    def test_breaker_in_force_is_reported_quietly(self):
        put(self.root, "data/ai_usage_limit.json", {"at": ago(1), "until": ago(-3), "agent_id": "g6_content_reviewer", "why": "usage limit reached"})
        self.usage([{"agent_id": "g6_content_reviewer", "status": "usage_limit", "at": ago(1), "why": "usage limit reached"}])
        r = self.go()
        f = [x for x in r["findings"] if x["check"] == "ai-usage-limit"]
        self.assertEqual([(x["status"], x["action"]) for x in f], [("pass", None)])
        self.assertIn("paused", f[0]["what"])
        self.assertEqual(self.jira_calls + self.needs(), [])

    def test_deferred_jobs_are_quiet_like_the_usage_limit(self):
        # AK-86: the usage governor postpones a job to the next window ("deferred"). Not a skip, not a failure.
        put(self.root, "data/supervisor/checks.json", (REPO / "data" / "supervisor" / "checks.json").read_text(encoding="utf-8"))
        self.usage([{"agent_id": "g6_content_reviewer", "status": "deferred", "at": ago(1 + i * 0.2), "why": "next usage window"} for i in range(8)])
        r = self.go()
        self.assertEqual([x["status"] for x in r["findings"] if x["check"] == "ai-skip-rate"], ["pass"])
        self.assertEqual(self.jira_calls + self.needs(), [])
        self.usage([{"agent_id": "g6_content_reviewer", "status": "deferred", "at": ago(h), "why": "next usage window"} for h in (2, 26, 50)])
        self.go(now=NOW + dt.timedelta(minutes=10))
        self.assertEqual(len(self.needs()), 1)                                # held back 3 days running: one card, like usage_limit

    def test_a_night_where_work_got_through_breaks_the_streak(self):
        self.usage([self.limit(2), self.limit(26), {"agent_id": "g0_ceo", "status": "ok", "at": ago(27)}, self.limit(50)])
        self.go()
        self.assertEqual(self.needs(), [])

    def test_probe_says_plainly_whether_the_model_is_usable(self):
        put(self.root, "docs/agents/g0_supervisor.md", "brief")
        for why, ok, want in (("", True, "usable"), ("claude reported error: model claude-opus-5-5 is not available on your plan", False, "not available on this plan"),
                              ("claude reported error: usage limit reached", False, "usage limit reached: try again another night"),
                              ("low memory: 280 MB available, a job needs 750 MB", False, "could not run: low memory: 280 MB available, a job needs 750 MB")):
            rec = sv.cmd_probe(self.root, "claude-opus-5-5", now=NOW, run_job=lambda *a, **k: {
                "status": "ok" if ok else "unavailable", "ok": ok, "answer": {"risks": [], "shared_cause": "x"} if ok else None, "why": why,
                "cost_usd": 0.2, "duration_ms": 9000, "attempts": 1})
            self.assertEqual(rec["verdict"], want)


class ModelCeiling(Fleet):
    def test_config_above_the_ceiling_is_a_critical_finding_and_a_ticket(self):
        put(self.root, "data/ai_config.json", {"enabled": True, "model": "sonnet", "models": {"g0_supervisor": "claude-fable-5-2"}})
        r = self.go()
        f = [x for x in r["findings"] if x["check"] == "model-ceiling"][0]
        self.assertEqual((f["status"], f["severity"]), ("fail", "critical"))
        self.assertIn("g0_supervisor", f["what"])
        self.assertEqual(len(self.jira_calls), 1)
        put(self.root, "data/ai_config.json", {"enabled": True, "model": "sonnet", "models": {"g0_supervisor": "claude-opus-5-5"}})
        r = self.go(now=NOW + dt.timedelta(minutes=10))
        self.assertEqual([x["status"] for x in r["findings"] if x["check"] == "model-ceiling"], ["pass"])

    def test_no_file_in_the_repo_offers_fable(self):
        for p in list((REPO / "tools").rglob("*.py")) + list((REPO / "tools").glob("*.ps1")):
            if p.name in ("g0_ceo_policy.py",):
                continue                                                  # the rule itself names what it refuses
            self.assertNotIn("claude-fable", p.read_text(encoding="utf-8", errors="replace").lower(), p.name)


class Analyst(Fleet):
    def setUp(self):
        super().setUp()
        import g0_supervisor_analyst as an
        self.an = an
        put(self.root, "docs/agents/g0_supervisor.md", "brief")
        put(self.root, "data/ai_config.json", {"enabled": True, "model": "sonnet"})
        put(self.root, "data/supervisor/incidents.jsonl", json.dumps({"id": "INC-01", "title": "battery", "symptom": "s", "detect": ["deadman"]}) + "\n")
        put(self.root, "data/supervisor/checks.json", {"checks": []})
        self.calls = []

    def fail_log(self, *rows):
        put(self.root, "data/supervisor/failures.jsonl", "\n".join(json.dumps(r) for r in rows) + "\n")

    def row(self, check="deadman", subject="KDP Reader", h=1):
        return {"at": ago(h), "id": f"{check}-{subject}", "check": check, "subject": subject, "what": f"{subject} broke", "severity": "high"}

    def job(self, answer, ok=True, why=""):
        def run_job(root, agent, job_id, brief, task, schema, files=None, check=None):
            self.calls.append({"files": files, "problems": check(answer) if (check and answer) else []})
            return {"status": "ok" if ok else "unavailable", "ok": ok, "answer": answer, "why": why, "model": "sonnet", "cost_usd": 0.03}
        return run_job

    def run_an(self, answer=None, **kw):
        return self.an.cmd_analyst(self.root, now=NOW, run_job=self.job(answer, **kw), jira=self.jira, sched=self.schtasks)

    def item(self, fid, cls="new", inc="", kind="none", params="{}", title=""):
        return {"failure_id": fid, "classification": cls, "incident_id": inc, "what_happened": "w", "how_it_got_through": "h",
                "evidence": "e", "check_kind": kind, "check_title": title, "check_params_json": params}

    def test_no_news_no_ai(self):
        self.assertEqual(self.run_an()["status"], "skipped_no_news")
        self.assertEqual(self.calls, [])

    def test_a_new_problem_becomes_an_incident_a_shadow_check_and_a_replay_ticket(self):
        r = self.row("posts-stuck", "out/x")
        self.fail_log(r)
        key = f"{r['id']}@{r['at']}"
        params = json.dumps({"state": "g6_reader", "max_age_h": 30})
        rec = self.run_an({"summary": "One new problem.", "improvements": ["x"],
                           "items": [self.item(key, "new", kind="fresh", params=params, title="Reader stays fresh")]})
        self.assertEqual((rec["status"], rec["new"], rec["proposed"]), ("ok", 1, 1))
        inc = sv.read_jsonl(self.root / "data/supervisor/incidents.jsonl")
        self.assertEqual((inc[-1]["id"], inc[-1]["found_by"]), ("INC-02", "system"))
        checks = json.loads((self.root / "data/supervisor/checks.json").read_text(encoding="utf-8"))["checks"]
        self.assertEqual([(c["id"], c["mode"], c["proposed_by"]) for c in checks], [("an-inc-02", "shadow", "analyst")])
        self.assertEqual(self.jira_calls, ["Write the replay for INC-02 so its check can go live"])
        self.assertEqual(self.run_an()["status"], "skipped_no_news")                     # never asked twice
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(sv.incident_status(self.root)[-1]["status"], "open")            # unproven: the incident stays open

    def test_a_proposed_check_goes_live_only_when_proven_and_after_3_days(self):
        put(self.root, "data/supervisor/checks.json", {"checks": [{"id": "an-inc-02", "kind": "fresh", "mode": "shadow", "proposed_by": "analyst",
                                                                   "since": "2026-11-12", "title": "t", "params": {"state": "g6_reader", "max_age_h": 30}}]})
        self.go()
        self.assertEqual(json.loads((self.root / "data/supervisor/checks.json").read_text(encoding="utf-8"))["checks"][0]["mode"], "shadow")
        put(self.root, "data/supervisor/proofs.json", {"checks": {"an-inc-02": {"incident": "INC-02"}}})
        self.go(now=NOW + dt.timedelta(minutes=10))                                       # proven, but only 1 day in shadow
        self.assertEqual(json.loads((self.root / "data/supervisor/checks.json").read_text(encoding="utf-8"))["checks"][0]["mode"], "shadow")
        self.go(now=NOW + dt.timedelta(days=3))
        self.assertEqual(json.loads((self.root / "data/supervisor/checks.json").read_text(encoding="utf-8"))["checks"][0]["mode"], "live")

    def test_known_problems_are_matched_by_code_the_second_time(self):
        a, b = self.row(h=30), self.row(h=1)
        self.fail_log(a)
        rec = self.run_an({"summary": "s", "improvements": [], "items": [self.item(f"{a['id']}@{a['at']}", "known", "INC-01")]})
        self.assertEqual(rec["known"], 1)
        self.fail_log(a, b)
        rec = self.run_an()
        self.assertEqual((rec["status"], rec["known"], len(self.calls)), ("skipped_no_news", 1, 1))

    def test_bad_answers_are_rejected_by_the_check(self):
        a = self.row()
        self.fail_log(a)
        key = f"{a['id']}@{a['at']}"
        ans = {"summary": "s", "improvements": [], "items": [self.item("made-up", "known", "INC-99"),
                                                             self.item(key, "new", kind="fresh", params='{"command": "del *"}'),
                                                             self.item(key, "new", kind="fresh", params="not json")]}
        self.run_an(ans)
        self.assertEqual(len(self.calls[0]["problems"]), 4)                              # the runtime would refuse this answer...
        self.assertEqual(json.loads((self.root / "data/supervisor/checks.json").read_text(encoding="utf-8"))["checks"], [])  # ...and nothing unsafe lands

    def test_an_unanswered_problem_is_recorded_unknown_not_retried_forever(self):
        a = self.row()
        self.fail_log(a)
        rec = self.run_an({"summary": "s", "improvements": [], "items": []})
        self.assertEqual(rec["unknown"], 1)
        self.assertEqual(self.run_an()["status"], "skipped_no_news")

    def test_model_ceiling_breaker_and_failures(self):
        self.fail_log(self.row())
        put(self.root, "data/ai_config.json", {"enabled": True, "model": "claude-fable-5-2"})
        self.assertEqual(self.run_an()["status"], "refused_model")
        put(self.root, "data/ai_config.json", {"enabled": True, "model": "sonnet"})
        put(self.root, "data/ai_usage_limit.json", {"at": ago(1), "until": ago(-2), "why": "usage limit"})
        self.assertEqual(self.run_an()["status"], "usage_limit")
        (self.root / "data/ai_usage_limit.json").unlink()
        rec = self.run_an(None, ok=False, why="Claude usage limit reached")
        self.assertEqual(rec["status"], "usage_limit")
        self.assertEqual(self.run_an(None, ok=False, why="low memory: 300 MB")["status"], "unavailable")
        self.assertEqual(json.loads((self.root / "data/supervisor/incidents.jsonl").read_text(encoding="utf-8").splitlines()[-1])["id"], "INC-01")

    def test_the_failure_log_records_each_problem_once_and_again_after_it_recovers(self):
        put(self.root, "data/state/g6_reader.json", {"last_run": ago(40)})
        self.sched["KDP Reader"]["last_run"] = "2026-11-11 10:00:01 PM"
        self.go()
        self.go(now=NOW + dt.timedelta(minutes=10))
        log = sv.read_jsonl(self.root / "data/supervisor/failures.jsonl")
        self.assertEqual(len([r for r in log if r["check"] == "deadman"]), 1)
        self.assertFalse([r for r in log if r["check"] == "pulse"])
        put(self.root, "data/state/g6_reader.json", {"last_run": ago(-0.3)})
        self.go(now=NOW + dt.timedelta(minutes=20))
        put(self.root, "data/state/g6_reader.json", {"last_run": ago(40)})
        self.go(now=NOW + dt.timedelta(minutes=30))
        self.assertEqual(len([r for r in sv.read_jsonl(self.root / "data/supervisor/failures.jsonl") if r["check"] == "deadman"]), 2)


class LaterSuccess(unittest.TestCase):
    """A failed scheduled run counts as resolved only when the agent's own state shows a strictly later, clearly
    successful run. Anything stale or ambiguous keeps the finding."""

    NOW = dt.datetime(2026, 11, 15, 1, 43, tzinfo=dt.timezone.utc)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="sup_later_"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        real = json.loads((REPO / "data" / "supervisor" / "registry.json").read_text(encoding="utf-8"))
        self.spec = real["tasks"]["KDP Book factory daily"]                          # the real registry entry
        self.reg = {"tasks": {"KDP Book factory daily": self.spec}, "on_demand": {}, "limits": {"quarantine_after_failures": 3}}

    def run_check(self, state, failed_at="2026-11-15T00:15:01Z", result=1):
        if state is not None:
            put(self.root, "data/state/g0_book_factory.json", state)
        cache = {"tasks": {"KDP Book factory daily": {"name": "KDP Book factory daily", "exists": True, "error": None, "enabled": True,
                                                      "no_start_on_battery": False, "stop_on_battery": False, "start_when_available": True,
                                                      "logon_type": "S4U", "priority": 4, "last_result": result, "last_run": failed_at}}}
        f = [x for x in sv.check_tasks(self.root, self.reg, cache, {}, self.NOW) if x["check"] == "result-code"]
        return f[0] if f else None

    def toadstool(self, **kw):
        s = {"agent_id": "g0_book_factory", "status": "LIVE", "last_run": "2026-11-15T00:20:51Z", "last_result": "SKIPPED",
             "reason": "1 book(s): toadstool-hollow at Page review (waiting)"}
        s.update(kw)
        return s

    def test_the_real_toadstool_case_gives_no_ticket(self):
        f = self.run_check(self.toadstool())
        self.assertEqual((f["status"], f["action"]), ("pass", None))
        self.assertIn("later run", f["what"])
        self.assertIn("Page review", f["what"])

    def test_anything_stale_or_ambiguous_keeps_the_finding(self):
        cases = {
            "state older than the failure": self.toadstool(last_run="2026-11-15T00:10:00Z"),
            "state at the same moment": self.toadstool(last_run="2026-11-15T00:15:01Z"),
            "state in the future": self.toadstool(last_run="2026-11-16T00:20:51Z"),
            "state failed": self.toadstool(last_result="FAILED"),
            "status failed": self.toadstool(status="FAILED"),
            "no last_run": self.toadstool(last_run=None),
            "result not declared a success": self.toadstool(last_result="ERROR"),
        }
        for why, state in cases.items():
            f = self.run_check(state)
            self.assertEqual(f["status"], "fail", why)
            self.assertIsNotNone(f["action"], why)
        self.assertEqual(self.run_check(self.toadstool(), failed_at=None)["status"], "fail")      # failure time unknown
        put(self.root, "data/state/g0_book_factory.json", "{broken")
        self.assertEqual(self.run_check(None)["status"], "fail")                                  # unreadable state

    def test_skipped_counts_only_where_the_task_declares_it(self):
        self.spec.pop("ok_results")                                                               # default: only OK
        self.assertEqual(self.run_check(self.toadstool())["status"], "fail")
        self.assertEqual(self.run_check(self.toadstool(last_result="OK"))["status"], "pass")


class WaitingTicketLoggedOnce(Fleet):
    def test_a_ticket_held_by_the_daily_limit_is_logged_once(self):
        import g0_ceo as ceo
        day = f"{NOW.astimezone(ceo.TZ):%Y-%m-%d}"
        rows = [json.dumps({"day": day, "done": "executed", "action": {"type": "open_ticket"}}) for _ in range(3)]
        put(self.root, "data/ceo/decisions.jsonl", "".join(r + chr(10) for r in rows))
        p, _ = pol.load(self.root)
        f = sv.finding("result-code", "KDP X", "fail", "x failed", "medium", {"type": "open_ticket", "title": "x", "text": "y"})
        mem = {}
        for minutes in (0, 10, 20, 30):
            ceo.process(self.root, p, [(f, f["action"])], mem, NOW + dt.timedelta(minutes=minutes), source="supervisor",
                        dry=False, offline=False, jira=self.jira, sched=self.schtasks)
        rows = sv.read_jsonl(self.root / "data/ceo/decisions.jsonl")
        self.assertEqual([r.get("done") for r in rows], ["executed"] * 3 + ["queued"])            # one row, not four
        ceo.process(self.root, p, [(f, f["action"])], mem, NOW + dt.timedelta(days=1), source="supervisor",
                    dry=False, offline=False, jira=self.jira, sched=self.schtasks)                # next day: opened
        self.assertEqual(sv.read_jsonl(self.root / "data/ceo/decisions.jsonl")[-1]["done"], "executed")
        self.assertEqual(len(self.jira_calls), 1)


class Checks(Fleet):
    def one(self, kind, **params):
        return sv.run_one(self.root, {"id": "t", "kind": kind, "params": params}, NOW)[0]

    def test_kinds(self):
        put(self.root, "data/a.json", {"m": {"posted": 2}})
        put(self.root, "data/l.jsonl", "\n".join(json.dumps({"event": e, "at": ago(1)}) for e in ("sent", "sent", "error")) + "\nnot json\n")
        eq = dict(a={"json": "data/a.json", "path": "m.posted", "label": "dashboard"}, b={"jsonl": "data/l.jsonl", "match": {"event": "sent"}, "label": "ledger"})
        self.assertEqual(self.one("equal_between", **eq), "pass")
        put(self.root, "data/a.json", {"m": {"posted": 0}})                # INC-06 / INC-09 shape: "0 posted" vs 2 sent
        self.assertEqual(self.one("equal_between", **eq), "fail")
        eq["a"]["json"] = "data/missing.json"
        self.assertEqual(self.one("equal_between", **eq), "unknown")
        self.assertEqual(self.one("volume_at_least", file="data/l.jsonl", match={"event": "sent"}, min=3), "fail")
        self.assertEqual(self.one("volume_at_least", file="data/l.jsonl", match={"event": "sent"}, min=2), "pass")
        self.assertEqual(self.one("fresh", state="g6_reader", max_age_h=3), "pass")
        self.assertEqual(self.one("fresh", state="g6_reader", max_age_h=1), "fail")
        self.assertEqual(self.one("fresh", file="nope.txt", max_age_h=1), "unknown")
        put(self.root, "out/x.log", "ok line\n")
        self.assertEqual(self.one("absent", glob="out/*.log", pattern="SECRET"), "pass")
        put(self.root, "out/x.log", "token sk-" + "a1B2c3D4e5F6g7H8i9J0\n")
        self.assertEqual(self.one("absent", glob="out/*.log", pattern="SECRET"), "fail")
        self.assertEqual(self.one("made_up_kind"), "unknown")
        self.assertEqual(self.one("replay_yields", replay="nope"), "unknown")

    def test_broken_check_file_and_shadow_mode(self):
        put(self.root, "data/supervisor/checks.json", {"checks": [
            {"id": "bad", "kind": "fresh", "mode": "live", "params": {}},                       # missing params
            "not a check",
            {"id": "quiet", "kind": "fresh", "mode": "shadow", "title": "shadow one", "params": {"state": "g6_reader", "max_age_h": 0.1}},
            {"id": "loud", "kind": "fresh", "mode": "live", "title": "live one", "params": {"state": "g6_reader", "max_age_h": 0.1}}]})
        r = self.go()
        by = {f["check"]: f for f in r["findings"]}
        self.assertEqual(by["bad"]["status"], "unknown")
        self.assertEqual((by["quiet"]["status"], by["quiet"]["action"]), ("fail", None))        # shadow: logs, never acts
        self.assertEqual(self.jira_calls, ["live one"])
        put(self.root, "data/supervisor/checks.json", "{broken")
        self.assertTrue(any(f["check"] == "checks-file" and f["status"] == "unknown" for f in self.go(now=NOW + dt.timedelta(minutes=10))["findings"]))

    def test_preflight_reports_a_missing_library_and_a_dead_python(self):
        put(self.root, "tools/agents/g6_reader.py", "import json\nimport cv2\ntry:\n    import scipy\nexcept ImportError:\n    scipy = None\n")
        libs = sv.third_party_imports(self.root)
        self.assertEqual((libs["cv2"]["top"], libs["scipy"]["top"]), (True, False))
        self.assertNotIn("json", libs)
        self.assertNotIn("g6_poster", libs)

        def fake(args, **kw):
            out = {"version": "3.13.1", "exe": args[0], "imports": {"cv2": "ModuleNotFoundError: No module named cv2", "scipy": None, "__tz__": "ZoneInfoNotFoundError: x"}}
            return type("R", (), {"returncode": 0, "stdout": json.dumps(out), "stderr": ""})()
        f = sv.check_imports("C:\\py\\pythonw.exe", libs, fake)
        self.assertEqual(sorted(x["subject"] for x in f if x["status"] == "fail"), ["cv2", "tzdata"])

        def dead(args, **kw):
            raise FileNotFoundError(args[0])
        self.assertEqual(sv.check_imports("C:\\gone\\python.exe", libs, dead)[0]["status"], "unknown")
        self.assertEqual(sv.check_pip("C:\\gone\\python.exe", dead)[0]["status"], "unknown")

    def test_model_probe_records_what_happened_and_restores_the_config(self):
        import ai_runtime as AI
        put(self.root, "docs/agents/g0_supervisor.md", "brief")
        before = AI.config
        seen = {}

        def run_job(root, agent, job, brief, task, schema, files=None, **kw):
            seen["model"] = AI.config(root)[0]["models"][agent]
            return {"status": "unavailable", "ok": False, "answer": None, "why": "low memory: 280 MB available", "cost_usd": 0.0, "duration_ms": 0, "attempts": 0}
        rec = sv.cmd_probe(self.root, "sonnet", now=NOW, run_job=run_job)
        self.assertEqual((seen["model"], rec["status"], rec["answer"]), ("sonnet", "unavailable", None))
        self.assertIs(AI.config, before)
        self.assertTrue((self.root / "data/supervisor/model_probe_sonnet.json").exists())
        for bad in ("claude-fable-5-2", "claude-mythos-5-2", "claude-opus-6", "opus", "gpt-5"):      # the owner, 14 Nov: never above Opus 5.5
            rec = sv.cmd_probe(self.root, bad, now=NOW, run_job=lambda *a, **k: self.fail("must not run"))
            self.assertEqual(rec["status"], "refused_model", bad)


class KdpInboxImport(unittest.TestCase):
    """AK-181: a KDP report dropped in the inbox is imported by the 10-minute Supervisor run, no command."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.inbox = self.root / "data" / "kdp_reports" / "inbox"
        self.calls = []
        sys.path.insert(0, str(REPO / "tools"))
        import g7_outcome_sampler as O
        self.O, self.saved = O, (O.REPORTS, O.LEDGER)     # g7_daily points REPORTS at the run's root

    def tearDown(self):
        self.O.REPORTS, self.O.LEDGER = self.saved
        self.tmp.cleanup()

    def drop(self, name, text="x", age=120):
        self.inbox.mkdir(parents=True, exist_ok=True)
        p = self.inbox / name
        p.write_text(text, encoding="utf-8")
        t = dt.datetime.now().timestamp() - age
        os.utime(p, (t, t))
        return p

    def run_it(self):
        return sv.import_kdp_inbox(self.root, run=lambda root, log=None: self.calls.append(root))

    def test_no_inbox_or_empty_inbox_does_nothing(self):
        self.assertFalse(self.run_it())
        self.inbox.mkdir(parents=True)
        self.assertFalse(self.run_it())
        self.assertEqual(self.calls, [])

    def test_lock_files_and_files_still_being_written_wait(self):
        self.drop("~$report.xlsx")
        self.drop("report.xlsx", age=0)
        self.assertFalse(self.run_it())

    def test_a_dropped_report_is_imported(self):
        self.drop("KDP_Royalties_Estimator.xlsx")
        self.assertTrue(self.run_it())
        self.assertEqual(self.calls, [self.root])

    def test_broken_and_empty_files_go_through_the_real_import_and_are_rejected(self):
        # the real chain: the sampler refuses both and moves them to rejected/ with a reason; nothing crashes
        self.drop("broken.xlsx", "PK not really a zip")
        self.drop("empty.xlsx", "")
        (self.root / "data" / "state").mkdir(parents=True)
        (self.root / "data" / "needs").mkdir(parents=True)
        self.O.LEDGER = self.root / "data" / "slot_ledger.jsonl"      # not the real ledger
        self.assertTrue(sv.import_kdp_inbox(self.root))
        rejected = sorted(p.name for p in (self.root / "data" / "kdp_reports" / "rejected").glob("*.xlsx"))
        self.assertEqual(len(rejected), 2, rejected)
        self.assertEqual(list(self.inbox.iterdir()), [])
        st = json.loads((self.root / "data" / "state" / "g7_outcome_sampler.json").read_text(encoding="utf-8"))
        self.assertEqual(st["last_result"], "FAILED")
        self.assertEqual(st["metrics"]["reports_rejected"], 2)

    def test_a_crash_is_a_finding_not_a_stopped_run(self):
        self.drop("report.xlsx")
        import types
        from unittest import mock
        stubs = {"resource_meters": types.SimpleNamespace(write_state=lambda *a: None),   # no network, no meters
                 "g0_domain": types.SimpleNamespace(check_if_due=lambda *a: None)}
        with mock.patch.dict(sys.modules, stubs),                 mock.patch.object(sv, "import_kdp_inbox", side_effect=RuntimeError("boom")):
            out = sv.run_side_meters(self.root, dt.datetime.now(dt.timezone.utc))
        self.assertTrue(any(f.get("subject") == "g7_outcome_sampler" for f in out), out)


if __name__ == "__main__":
    unittest.main()
