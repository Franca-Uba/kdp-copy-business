"""Tests for the G0 Truth Auditor (AK-50). Run: python -m unittest tests/test_g0_truth_auditor.py

Every broken input must give a finding (or an "unknown" check), never a crash and never "trusted".
"""
import datetime as dt
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools" / "agents"))
import g0_truth_auditor as ta  # noqa: E402

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 10, 1, 0, tzinfo=UTC)
PY = str(Path(tempfile.gettempdir()) / "kdp_truth_test_pythonw.exe")  # a regular (non-Store) python path
Path(PY).touch()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeServer:
    """A tiny local server: the dashboard (/health + pages) and Jira's search endpoint."""

    def __init__(self, jira=None, health=ta.DASH_MARKER):
        jira = jira or {}

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith("/rest/api/3/search/jql"):
                    body = json.dumps({"issues": [{"key": k, "fields": {"status": {"name": v}}} for k, v in jira.items()]})
                elif self.path == "/health":
                    body = health
                else:
                    body = "<html>ok</html>"
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *a):
                pass

        self.port = free_port()
        self.srv = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def task(name, script, root, trigger=None, result=0, exe=PY, **kw):
    t = {"name": name, "state": "Ready", "last_result": result, "last_run": "2026-11-09T13:00:00Z",
         "next_run": "2026-11-10T13:00:00Z",
         "actions": [{"execute": exe, "arguments": f'"{root / script}"', "workdir": str(root)}],
         "triggers": [trigger or {"kind": "MSFT_TaskDailyTrigger", "days": 1, "enabled": True}]}
    t.update(kw)
    return t


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        for d in ("data/state", "data/needs", "data/inbox", "tools/agents"):
            (self.root / d).mkdir(parents=True)
        (self.root / "tools" / "dashboard.py").write_text("x = 1\n", encoding="utf-8")
        self.servers = []
        self.state("g0_desk_lead", status="LIVE", reason="14 needs", last_run="2026-11-09T13:00:03Z", ticket="AK-26")
        self.script("tools/agents/g0_desk_lead.py")
        os.environ.pop("JIRA_BASE", None)

    def tearDown(self):
        for s in self.servers:
            s.close()
        os.environ.pop("JIRA_BASE", None)
        shutil.rmtree(self.root, ignore_errors=True)

    def state(self, aid, **kw):
        d = {"agent_id": aid, "name": aid, "status": "LIVE", "reason": "ok", "last_run": "2026-11-09T20:00:00Z",
             "last_result": "OK", "honesty": "live"}
        d.update(kw)
        (self.root / "data" / "state" / f"{aid}.json").write_text(json.dumps(d), encoding="utf-8")

    def script(self, rel):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("", encoding="utf-8")

    def all_tasks(self, **override):
        ts = []
        for name in ta.EXPECTED_TASKS:
            ts.append(override.get(name) or task(name, "tools/agents/g0_desk_lead.py" if "Desk" in name else "tools/x.py",
                                                  self.root))
        self.script("tools/x.py")
        return ts

    def run_audit(self, tasks=None, dash=True, jira=None, jira_live=False):
        tp = self.root / "tasks.json"
        tp.write_text(json.dumps(self.all_tasks() if tasks is None else tasks), encoding="utf-8")
        port = free_port()
        if dash:
            s = FakeServer(jira=jira)
            self.servers.append(s)
            port = s.port
            if jira_live:
                os.environ["JIRA_BASE"] = f"http://127.0.0.1:{s.port}"
        if jira_live or jira is not None:
            (self.root / ".env").write_text("JIRA_EMAIL=a@b.c\nJIRA_API_TOKEN=tok\n", encoding="utf-8")
        return ta.run(self.root, now=NOW, dash_port=port, tasks_mock=tp, offline_jira=not jira_live)

    def has(self, rep, check, severity=None, text=""):
        return [f for f in rep["findings"] if f["check"] == check and (severity is None or f["severity"] == severity)
                and text in (f["real"] + f["claim"] + f["subject"])]


class TestGoodInput(Base):
    def test_clean_world_is_trusted(self):
        rep = self.run_audit(jira={"AK-26": "Done"}, jira_live=True)
        self.assertEqual([f for f in rep["findings"] if f["severity"] != "info"], [], rep["findings"])
        self.assertEqual(rep["trust"]["verdict"], "trusted", rep["checks"])
        self.assertEqual(rep["trust"]["score"], 100)
        st = json.loads((self.root / "data" / "state" / "g0_truth_auditor.json").read_text(encoding="utf-8"))
        self.assertEqual(st["metrics"]["trust_score"], 100)
        self.assertEqual(json.loads((self.root / "data" / "needs" / "g0_truth_auditor.json").read_text()), [])

    def test_report_schema(self):
        rep = self.run_audit()
        for k in ("schema", "generated_at", "trust", "counts", "checks", "findings", "next_due"):
            self.assertIn(k, rep)
        saved = json.loads((self.root / "data" / "truth" / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["schema"], "g0.truth_report/v1")


class TestWiringExport(Base):
    """AK-69 S5: the report carries the wiring map so the dashboard can show 'what triggers me'."""

    def test_report_lists_how_each_agent_is_run(self):
        self.script("tools/agents/g0_desk_lead.py")
        self.state("g0_desk_lead")
        rep = self.run_audit()
        self.assertIsInstance(rep["wiring"], dict)
        self.assertIn("KDP Desk Lead daily", rep["wiring"].get("g0_desk_lead", ""))
        saved = json.loads((self.root / "data" / "truth" / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["wiring"], rep["wiring"])
        self.assertNotIn("dashboard", rep["wiring"])  # the dashboard never counts as a trigger

    def test_an_agent_whose_job_is_paused_on_purpose_is_not_called_unwired(self):
        self.state("g0_desk_lead")
        off = [{**t, "state": "Disabled"} if t["name"] == "KDP Desk Lead daily" else t for t in self.all_tasks()]
        p = self.root / "data" / "supervisor" / "registry.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        for spec, reported in (({"may_be_off": "the owner paused it"}, False), ({}, True)):
            p.write_text(json.dumps({"tasks": {"KDP Desk Lead daily": spec}}), encoding="utf-8")
            rep = self.run_audit(tasks=off)
            self.assertEqual(any(f["check"] == "wiring" and f["subject"] == "g0_desk_lead" and f["severity"] == "high"
                                 for f in rep["findings"]), reported)

    def test_wiring_is_null_when_tasks_cannot_be_read(self):
        (self.root / "tasks.json").write_text("{broken", encoding="utf-8")
        rep = ta.run(self.root, now=NOW, dash_port=free_port(), tasks_mock=self.root / "tasks.json", offline_jira=True)
        self.assertIsNone(rep["wiring"])


class TestBrokenInput(Base):
    def test_corrupt_state_file(self):
        (self.root / "data" / "state" / "g9_bad.json").write_text("{not json", encoding="utf-8")
        rep = self.run_audit()
        self.assertTrue(self.has(rep, "contract", "high", "g9_bad"))
        self.assertNotEqual(rep["trust"]["verdict"], "trusted")

    def test_no_state_files_at_all_is_unknown_not_pass(self):
        for p in (self.root / "data" / "state").glob("*.json"):
            p.unlink()
        rep = self.run_audit()
        self.assertIn("contract", rep["trust"]["unknown_checks"])
        self.assertNotEqual(rep["trust"]["verdict"], "trusted")

    def test_missing_task(self):
        ts = [t for t in self.all_tasks() if t["name"] != "KDP Truth Auditor"]
        rep = self.run_audit(tasks=ts)
        self.assertTrue(self.has(rep, "tasks", "high", "not registered"))

    def test_task_points_at_deleted_worktree(self):
        gone = self.root / ".claude" / "worktrees" / "old-123" / "tools" / "agents" / "g0_desk_lead.py"
        t = task("KDP Desk Lead daily", "", self.root)
        t["actions"] = [{"execute": PY, "arguments": f'"{gone}"', "workdir": str(gone.parent)}]
        rep = self.run_audit(tasks=self.all_tasks(**{"KDP Desk Lead daily": t}))
        self.assertTrue(self.has(rep, "tasks", "high", "worktree"))
        self.assertTrue(self.has(rep, "tasks", "critical", "script is missing"))
        self.assertEqual(rep["trust"]["verdict"], "untrusted")

    def test_task_failed_disabled_no_next_run_store_python(self):
        bad = task("KDP Keyword Scout", "tools/x.py", self.root, result=1, state="Disabled",
                   exe=r"C:\Users\x\AppData\Local\Microsoft\WindowsApps\PythonSoftwareFoundation.Python.3.13_q\python.exe")
        bad["next_run"] = None
        rep = self.run_audit(tasks=self.all_tasks(**{"KDP Keyword Scout": bad}))
        self.assertTrue(self.has(rep, "tasks", "high", "exited with an error"))
        self.assertTrue(self.has(rep, "tasks", "high", "disabled"))
        self.assertTrue(self.has(rep, "tasks", "medium", "Microsoft Store"))
        self.assertTrue(self.has(rep, "tasks", "critical", "program is missing"))

    def test_off_on_purpose_is_not_reported_as_broken(self):
        p = self.root / "data" / "supervisor" / "registry.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        off = task("KDP Keyword Scout", "tools/x.py", self.root, state="Disabled")
        for reg, reported in (({"tasks": {"KDP Keyword Scout": {"may_be_off": "the owner paused it"}}}, False),
                              ({"tasks": {"KDP Keyword Scout": {}}}, True)):
            p.write_text(json.dumps(reg), encoding="utf-8")
            rep = self.run_audit(tasks=self.all_tasks(**{"KDP Keyword Scout": off}))
            self.assertEqual(bool(self.has(rep, "tasks", "high", "disabled")), reported)

    def test_has_not_run_yet_is_not_a_failure(self):
        ok = task("KDP Backlog Builder", "tools/x.py", self.root, result=267011)
        rep = self.run_audit(tasks=self.all_tasks(**{"KDP Backlog Builder": ok}))
        self.assertFalse(self.has(rep, "tasks", None, "KDP Backlog Builder"))

    def test_task_scheduler_unreadable_is_unknown(self):
        (self.root / "tasks.json").write_text("garbage", encoding="utf-8")
        rep = ta.run(self.root, now=NOW, dash_port=free_port(), tasks_mock=self.root / "tasks.json", offline_jira=True)
        self.assertIn("tasks", rep["trust"]["unknown_checks"])

    def test_dashboard_down(self):
        rep = self.run_audit(dash=False)
        self.assertTrue(self.has(rep, "dashboard", "critical", "nothing answers"))
        self.assertEqual(rep["trust"]["verdict"], "untrusted")

    def test_port_held_by_something_else(self):
        s = FakeServer(health="some other app")
        self.servers.append(s)
        tp = self.root / "t.json"
        tp.write_text(json.dumps(self.all_tasks()), encoding="utf-8")
        rep = ta.run(self.root, now=NOW, dash_port=s.port, tasks_mock=tp, offline_jira=True)
        self.assertTrue(self.has(rep, "dashboard", "critical", "something else"))

    def test_never_probes_private_port(self):
        a = ta.Audit(self.root, NOW, 8765, [], None, None, "x")
        self.assertTrue(a.check_dashboard_live().startswith("UNKNOWN"))

    def test_jira_unreachable(self):
        (self.root / ".env").write_text("JIRA_EMAIL=a@b.c\nJIRA_API_TOKEN=tok\n", encoding="utf-8")
        os.environ["JIRA_BASE"] = f"http://127.0.0.1:{free_port()}"
        tp = self.root / "t.json"
        tp.write_text(json.dumps(self.all_tasks()), encoding="utf-8")
        s = FakeServer()
        self.servers.append(s)
        rep = ta.run(self.root, now=NOW, dash_port=s.port, tasks_mock=tp, offline_jira=False)
        self.assertIn("jira", rep["trust"]["unknown_checks"])
        self.assertNotEqual(rep["trust"]["verdict"], "trusted")
        self.assertIn("unreachable", [c for c in rep["checks"] if c["name"] == "jira"][0]["note"])

    def test_jira_done_but_agent_not_built(self):
        self.state("g6_coordinator", status="NOT BUILT YET", ticket="AK-37")
        rep = self.run_audit(jira={"AK-37": "Done", "AK-26": "Done"}, jira_live=True)
        self.assertTrue(self.has(rep, "jira", "high", "AK-37 is Done"))

    def test_stale_state(self):
        self.state("g0_desk_lead", last_run="2026-11-05T08:00:00Z", ticket="AK-26")
        rep = self.run_audit()
        f = self.has(rep, "freshness", "high", "not checked since 2026-11-05")
        self.assertTrue(f, rep["findings"])

    def test_last_run_in_future(self):
        self.state("g2_x", last_run="2026-11-12T00:00:00Z")
        rep = self.run_audit()
        self.assertTrue(self.has(rep, "contract", "medium", "FUTURE"))

    def test_corrupt_needs_and_replies_lines(self):
        (self.root / "data" / "needs" / "g2_x.json").write_text("[{oops", encoding="utf-8")
        (self.root / "data" / "inbox" / "replies.jsonl").write_text("not json\n{}\n", encoding="utf-8")
        rep = self.run_audit()
        self.assertTrue(self.has(rep, "needs", "high", "g2_x"))


class TestContradictions(Base):
    def test_accounts_not_connected_vs_publishers_ready(self):
        self.state("g6_publishers", status="PARTLY BUILT", reason="3 of 4 platforms ready.",
                   metrics={"platforms_ready": 3, "platforms_total": 4})
        self.state("g6_coordinator", status="WAITING", reason="Built and tested; nothing posts until your accounts are connected.")
        rep = self.run_audit()
        self.assertTrue(self.has(rep, "claims", "high", "3 of 4 platforms"))

    def test_owner_uploads_vs_answered_done(self):
        self.state("g6_brand_kit", status="WAITING", reason="brand kit made; the owner uploads the picture, banners and bios by hand")
        (self.root / "data" / "needs" / "g6_brand_kit.json").write_text(json.dumps(
            [{"id": "g6_brand_kit-upload-profile", "what": "Upload the profile picture and banners"}]), encoding="utf-8")
        (self.root / "data" / "inbox" / "replies.jsonl").write_text(json.dumps(
            {"need_id": "g6_brand_kit-upload-profile", "at": "2026-11-09T13:45:21Z", "text": "uploaded", "done": True}) + "\n",
            encoding="utf-8")
        rep = self.run_audit()
        self.assertTrue(self.has(rep, "claims", "high", "answered 'Upload"))
        self.assertTrue(self.has(rep, "claims", "medium", "every item"))
        self.assertTrue(self.has(rep, "needs", "info", "g6_brand_kit-upload-profile"))

    def test_answered_done_but_env_key_missing_becomes_a_need(self):
        (self.root / "data" / "needs" / "g6_brand_site.json").write_text(json.dumps(
            [{"id": "g6_brand_site-claim", "what": "Claim the site", "check": {"env": ["PINTEREST_SITE_VERIFY"]}}]),
            encoding="utf-8")
        (self.root / "data" / "inbox" / "replies.jsonl").write_text(json.dumps(
            {"need_id": "g6_brand_site-claim", "at": "2026-11-09T13:56:22Z", "done": True}) + "\n", encoding="utf-8")
        (self.root / ".env").write_text("PINTEREST_SITE_VERIFY=\nOTHER=secretvalue123\n", encoding="utf-8")
        rep = self.run_audit()
        self.assertTrue(self.has(rep, "needs", "high", "PINTEREST_SITE_VERIFY"))
        needs = json.loads((self.root / "data" / "needs" / "g0_truth_auditor.json").read_text(encoding="utf-8"))
        self.assertEqual(len(needs), 1)
        self.assertEqual(needs[0]["same_as"], "g6_brand_site-claim")
        blob = (self.root / "data" / "truth" / "report.json").read_text(encoding="utf-8")
        self.assertNotIn("secretvalue123", blob)

    def test_claim_tag_in_books_json_is_not_a_missing_key(self):
        # AK-52: the Pinterest tag lives in site/books.json (served in the page head), never in .env
        ta.LIVE_SITE_CHECK = False
        self.addCleanup(setattr, ta, "LIVE_SITE_CHECK", True)
        (self.root / "data" / "needs" / "g6_brand_site.json").write_text(json.dumps(
            [{"id": "g6_brand_site-claim", "what": "Claim the site", "check": {"env": ["PINTEREST_SITE_VERIFY"]}}]),
            encoding="utf-8")
        (self.root / "data" / "inbox" / "replies.jsonl").write_text(json.dumps(
            {"need_id": "g6_brand_site-claim", "at": "2026-11-09T13:56:22Z", "done": True}) + "\n", encoding="utf-8")
        (self.root / "site").mkdir()
        (self.root / "site" / "books.json").write_text('{"pinterest_verify": "a285ae08a7cf60dfc6d4e7eae04af0dd"}',
                                                       encoding="utf-8")
        rep = self.run_audit()
        self.assertFalse(self.has(rep, "needs", "high", "PINTEREST_SITE_VERIFY"))
        (self.root / "site" / "books.json").write_text('{"pinterest_verify": "<paste>"}', encoding="utf-8")
        rep = self.run_audit()
        self.assertTrue(self.has(rep, "needs", "high", "PINTEREST_SITE_VERIFY"))   # a placeholder is not a tag

    def test_dropped_item_still_checked_against_agent_text(self):
        # AK-52: once an agent drops an answered ask, a reason that still asks for it is still caught
        self.state("g6_brand_kit", status="WAITING", reason="brand kit made; the owner uploads the picture, banners and bios by hand")
        (self.root / "data" / "inbox" / "replies.jsonl").write_text(json.dumps(
            {"need_id": "g6_brand_kit-upload-profile", "at": "2026-11-09T13:45:21Z", "text": "uploaded", "done": True}) + "\n",
            encoding="utf-8")
        (self.root / "data" / "answers").mkdir(parents=True)
        (self.root / "data" / "answers" / "acted.json").write_text(json.dumps({"acted": {"k": {
            "need_id": "g6_brand_kit-upload-profile", "agent": "g6_brand_kit", "verdict": "done",
            "what": "Upload the profile picture and banners", "answer_at": "2026-11-09T13:45:21Z"}}}), encoding="utf-8")
        rep = self.run_audit()
        self.assertTrue(self.has(rep, "claims", None, "answered 'Upload"))
        # the agent re-ran after acting on it and now reports the answer: not a stale claim
        self.state("g6_brand_kit", status="LIVE", reason="the owner uploaded the profile picture and banners",
                   last_run="2026-11-10T00:00:00Z", answers={"acted_on": 1})
        led = json.loads((self.root / "data" / "answers" / "acted.json").read_text(encoding="utf-8"))
        led["acted"]["k"]["acted_at"] = "2026-11-09T23:00:00Z"
        (self.root / "data" / "answers" / "acted.json").write_text(json.dumps(led), encoding="utf-8")
        rep = self.run_audit()
        self.assertFalse(self.has(rep, "claims", None, "answered 'Upload"))

    def test_waits_on_key_that_is_present(self):
        self.state("g1_keyword_scout", status="WAITING", reason="Built, but it needs your Canopy key in .env.")
        (self.root / ".env").write_text("CANOPY_KEY=abc\n", encoding="utf-8")
        rep = self.run_audit()
        self.assertTrue(self.has(rep, "claims", "high", "CANOPY_KEY is set"))

    def test_live_but_failed_or_simulated(self):
        self.state("g4_a", status="LIVE", last_result="FAILED")
        self.state("g4_b", status="LIVE", honesty="simulated")
        rep = self.run_audit()
        self.assertTrue(self.has(rep, "claims", "high", "FAILED"))
        self.assertTrue(self.has(rep, "claims", "medium", "simulated"))

    def test_hard_coded_dashboard_string_vs_live_backlog(self):
        self.state("g1_backlog", status="LIVE", reason="1 ready")
        (self.root / "tools" / "dashboard.py").write_text(
            'def roster():\n    add("G1", "Backlog", "code", "NOT BUILT YET",\n        "not built yet")\n'
            'ROWS = [\n    ("Backlog", "G3", "NOT BUILT YET", "Not built yet: concepts live as files."),\n]\n'
            'LBL = "Weekly task not installed"\n', encoding="utf-8")
        rep = self.run_audit()
        hi = self.has(rep, "dashboard_code", "high")
        self.assertEqual([f["subject"] for f in hi], ["tools/dashboard.py:5"])   # roster add() lines skipped
        self.assertTrue(self.has(rep, "dashboard_code", "info"))

    def test_first_seen_survives_runs(self):
        (self.root / "data" / "state" / "g9_bad.json").write_text("{", encoding="utf-8")
        r1 = self.run_audit()
        f1 = self.has(r1, "contract", "high", "g9_bad")[0]
        r2 = ta.run(self.root, now=NOW + dt.timedelta(minutes=15), dash_port=free_port(),
                    tasks_mock=self.root / "tasks.json", offline_jira=True)
        f2 = [f for f in r2["findings"] if f["id"] == f1["id"]][0]
        self.assertEqual(f2["first_seen"], f1["first_seen"])

    def test_auditor_itself_late(self):
        (self.root / "data" / "truth").mkdir(parents=True)
        (self.root / "data" / "truth" / "report.json").write_text(json.dumps({"generated_at": "2026-11-09T18:00:00Z"}))
        rep = self.run_audit()
        self.assertTrue(self.has(rep, "self", "medium", "previous report"))

    def test_main_never_crashes_on_a_broken_root(self):
        missing = self.root / "nope"
        rc = ta.main(["--root", str(missing), "--no-jira", "--tasks-json", str(missing / "t.json"),
                      "--dashboard-port", str(free_port())])
        self.assertEqual(rc, 0)
        st = json.loads((missing / "data" / "state" / "g0_truth_auditor.json").read_text(encoding="utf-8"))
        self.assertIn("could not check", st["reason"])


if __name__ == "__main__":
    unittest.main()
