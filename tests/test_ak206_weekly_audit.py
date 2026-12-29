"""AK-206: repeated rescues become ONE ticket; the weekly self-audit writes a report from code-counted facts.

Broken input on purpose: missing and garbled ledgers, a garbled repairs log, an AI answer that invents a problem,
the AI being unavailable, Jira being down, a second run in the same week (no duplicate tickets).

    python -m unittest tests.test_ak206_weekly_audit -v
"""
import datetime as dt
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "agents"))
import g0_self_repair as SR  # noqa: E402
import g0_weekly_audit as WA  # noqa: E402
import g0_truth_auditor as TA  # noqa: E402

NOW = dt.datetime(2026, 12, 13, 16, 0, tzinfo=dt.timezone.utc)      # Sunday 11:00 Toronto


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def rescue(at, pb="post-outcome", task="book:pinterest:2026-12-04:08", outcome="fixed"):
    return {"at": iso(at), "sig": "x", "task": task, "finding": "f1", "tier": "playbook", "playbook": pb,
            "outcome": outcome, "why": "ok", "plain_what": "a post's outcome was never recorded"}


class FakeJira:
    def __init__(self, fail=None):
        self.calls, self.fail, self.n = [], fail, 300

    def __call__(self, root, title, text):
        self.calls.append((title, text))
        if self.fail:
            return None, self.fail
        self.n += 1
        return f"AK-{self.n}", None


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for d in ("data/self_repair", "data/supervisor", "data/needs", "data/state", "data/g6", "out", "data/truth"):
            (self.root / d).mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def w(self, rel, rows):
        p = self.root / rel
        p.write_text("".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows), encoding="utf-8")


# ------------------------------------------------------------------ part 1: recurring rescues -----

class Recurring(Base):
    def test_three_runs_in_a_week_is_recurring_two_is_not(self):
        rows = [rescue(NOW - dt.timedelta(days=d)) for d in (1, 2)]
        self.assertEqual(SR.recurring(rows, NOW), [])
        rows.append(rescue(NOW - dt.timedelta(days=3)))
        g = SR.recurring(rows, NOW)
        self.assertEqual((g[0]["playbook"], g[0]["runs"]), ("post-outcome", 3))

    def test_old_runs_and_other_tiers_do_not_count(self):
        rows = [rescue(NOW - dt.timedelta(days=d)) for d in (1, 8, 9)]
        rows.append({**rescue(NOW - dt.timedelta(days=1)), "tier": "ai"})
        self.assertEqual(SR.recurring(rows, NOW), [])

    def test_garbled_rows_are_skipped(self):
        rows = [rescue(NOW - dt.timedelta(days=1)), {"at": "not a time", "tier": "playbook", "playbook": "post-outcome"},
                "junk", None, {"tier": "playbook"}, rescue(NOW - dt.timedelta(days=2))]
        self.assertEqual(SR.recurring(rows, NOW), [])

    def test_one_ticket_then_quiet(self):
        self.w("data/self_repair/repairs.jsonl", [rescue(NOW - dt.timedelta(hours=h)) for h in (1, 5, 30, 50)] + ["{garbled"])
        jira, mem = FakeJira(), {}
        rows = SR.raise_recurring(self.root, mem, NOW, jira=jira)
        self.assertEqual([r["outcome"] for r in rows], ["ticket"])
        self.assertEqual(len(jira.calls), 1)
        self.assertIn("4 times", jira.calls[0][0])
        self.assertIn("repairs.jsonl", jira.calls[0][1])
        for _ in range(3):                                   # every 30-minute pass after: no new ticket
            rows = SR.raise_recurring(self.root, mem, NOW + dt.timedelta(hours=1), jira=jira)
        self.assertEqual(len(jira.calls), 1)
        self.assertEqual(rows[0]["outcome"], "ticket_open")
        rows = SR.raise_recurring(self.root, mem, NOW + dt.timedelta(days=SR.RECUR_QUIET_DAYS, hours=1), jira=jira)
        self.assertEqual(rows, [])                           # the old runs aged out: nothing recurring any more

    def test_jira_down_gives_a_card_then_the_ticket_replaces_it(self):
        self.w("data/self_repair/repairs.jsonl", [rescue(NOW - dt.timedelta(hours=h)) for h in (1, 2, 3)])
        mem = {}
        rows = SR.raise_recurring(self.root, mem, NOW, jira=FakeJira(fail="Jira HTTP 503"))
        self.assertEqual(rows[0]["outcome"], "card")
        self.assertEqual(len(mem["cards"]), 1)
        card = next(iter(mem["cards"].values()))
        self.assertEqual(card["check"], {"agent": SR.AGENT_ID})
        rows = SR.raise_recurring(self.root, mem, NOW, jira=FakeJira())
        self.assertEqual(rows[0]["outcome"], "ticket")
        self.assertEqual(mem["cards"], {})

    def test_an_item_already_in_another_needs_file_is_not_duplicated(self):
        self.w("data/self_repair/repairs.jsonl", [rescue(NOW - dt.timedelta(hours=h)) for h in (1, 2, 3)])
        nid = f"{SR.AGENT_ID}-recur{SR.sig_of('recur', 'post-outcome')}"
        (self.root / "data/needs/g0_lead_session.json").write_text(json.dumps([{"id": nid}]), encoding="utf-8")
        jira = FakeJira()
        rows = SR.raise_recurring(self.root, {}, NOW, jira=jira)
        self.assertEqual(rows[0]["outcome"], "listed")
        self.assertEqual(jira.calls, [])

    def test_missing_repairs_log_is_quiet(self):
        self.assertEqual(SR.raise_recurring(self.root, {}, NOW, jira=FakeJira()), [])

    def test_wired_into_the_pass_and_never_crashes_it(self):
        (self.root / "data/supervisor/findings.json").write_text(json.dumps({"fail": []}), encoding="utf-8")
        self.w("data/self_repair/repairs.jsonl", [rescue(NOW - dt.timedelta(hours=h)) for h in (1, 2, 3)])
        st = SR.cmd_run(self.root, now=NOW, jira=FakeJira())
        self.assertTrue(any(a.get("tier") == "recurring" and a.get("outcome") == "ticket" for a in st["actions"]))

        def boom(*a):
            raise RuntimeError("jira exploded")
        st = SR.cmd_run(self.root, now=NOW + dt.timedelta(days=20), jira=boom)
        self.assertEqual(st["last_result"], "OK")


# ------------------------------------------------------------------ part 2: the weekly audit -----

def ledger_rows(day, sent, expired):
    rows = []
    for i in range(sent + expired):
        pid = f"b:pinterest:{day}:r{i}"
        rows.append({"post_id": pid, "event": "planned", "at": f"{day}T10:00:00Z", "due_at": f"{day}T17:00:00Z"})
        rows.append({"post_id": pid, "event": "sent" if i < sent else "expired", "at": f"{day}T17:01:00Z"})
    return rows


class Audit(Base):
    def full_data(self):
        led = []
        for i in range(1, 8):
            day = (NOW.astimezone(WA.TZ).date() - dt.timedelta(days=i)).isoformat()
            led += ledger_rows(day, 6 if i > 2 else 2, 0 if i > 2 else 3)
        self.w("data/g6/post_ledger.jsonl", led)
        (self.root / "out/truth_auditor.log").write_text("".join(
            f"{iso(NOW - dt.timedelta(minutes=15 * k))} trust {40} untrusted {{'high': 2}} unknown=[] 8s\n" for k in range(500)),
            encoding="utf-8")
        self.w("data/self_repair/repairs.jsonl", [rescue(NOW - dt.timedelta(hours=h)) for h in (1, 5, 30)])
        self.w("data/supervisor/failures.jsonl", [{"at": iso(NOW - dt.timedelta(hours=1)), "check": "deadman", "what": "x"}])
        self.w("data/ai_usage.jsonl", [{"at": iso(NOW - dt.timedelta(hours=1)), "called": True, "status": "ok",
                                        "agent_id": "g6_content_writer", "day": "2026-12-13", "cost_usd": 0.1}])
        con = sqlite3.connect(self.root / "data" / "archive.db")
        con.executescript("CREATE TABLE canopy_requests (at TEXT, purpose TEXT, asin TEXT, ok INTEGER, note TEXT, paid INTEGER);"
                          "CREATE TABLE kdp_sales (sale_date TEXT, net_units INTEGER);"
                          "CREATE TABLE kdp_imports (at TEXT, file TEXT, status TEXT, last_day TEXT);")
        con.execute("INSERT INTO canopy_requests VALUES (?, 'gate1', NULL, 1, '', 0)", (iso(NOW - dt.timedelta(days=1)),))
        con.execute("INSERT INTO kdp_imports VALUES (?, 'r.xlsx', 'imported', '2026-12-07')", (iso(NOW - dt.timedelta(days=6)),))
        con.commit()
        con.close()

    def ai(self, answer=None, ok=True, status="ok"):
        calls = []

        def run_job(root, agent_id, job_id, brief, task, schema, files=None, check=None, priority=None):
            calls.append({"agent": agent_id, "priority": priority, "files": files, "check": check})
            a = answer if answer is not None else {"headline": "watch", "verdict": "Mostly fine.",
                                                   "problems": [{"candidate_id": "posts-expired", "title": "Posts expired",
                                                                 "why": "Lost reach.", "next_step": "Read the ledger."}]}
            if check and check(a):
                return {"ok": False, "status": "unavailable", "why": "; ".join(check(a)), "model": "sonnet"}
            return {"ok": ok, "status": status, "answer": a if ok else None, "why": "" if ok else "usage limit",
                    "model": "sonnet", "cost_usd": 0.05}
        run_job.calls = calls
        return run_job

    def test_full_week_report_tickets_state(self):
        self.full_data()
        jira, rj = FakeJira(), self.ai()
        r = WA.cmd_run(self.root, now=NOW, run_job=rj, jira=jira)
        self.assertEqual(r["report"], "docs/reports/weekly-audit-2026-12-13.md")
        md = (self.root / r["report"]).read_text(encoding="utf-8")
        self.assertIn("Mostly fine.", md)
        self.assertIn("| 2026-12-12 | 2 | 3 |", md)
        self.assertEqual(len(rj.calls), 1)                  # ONE AI call
        self.assertEqual(rj.calls[0]["agent"], WA.AGENT_ID)
        self.assertEqual([p["ticket"] for p in r["problems"]], ["AK-301"])
        st = json.loads((self.root / "data/state/g0_weekly_audit.json").read_text(encoding="utf-8"))
        self.assertEqual((st["status"], st["last_result"], st["latest_report"]), ("LIVE", "OK", r["report"]))
        self.assertEqual(json.loads((self.root / "data/needs/g0_weekly_audit.json").read_text(encoding="utf-8")), [])
        f = json.loads((self.root / "data/weekly_audit/facts.json").read_text(encoding="utf-8"))
        self.assertEqual((f["posts"]["sent"], f["posts"]["expired"]), (34, 6))
        self.assertEqual(f["self_repair"]["recurring"][0]["runs"], 3)

    def test_second_run_same_week_opens_no_duplicate_ticket(self):
        self.full_data()
        jira = FakeJira()
        WA.cmd_run(self.root, now=NOW, run_job=self.ai(), jira=jira)
        r = WA.cmd_run(self.root, now=NOW + dt.timedelta(hours=1), run_job=self.ai(), jira=jira)
        self.assertEqual(len(jira.calls), 1)
        self.assertEqual(r["problems"][0]["ticket_status"], "existing")

    def test_recurring_problem_reuses_self_repairs_ticket(self):
        self.full_data()
        (self.root / "data/self_repair/memory.json").write_text(
            json.dumps({"recurring": {"post-outcome": {"ticket": "AK-250", "at": iso(NOW)}}}), encoding="utf-8")
        ans = {"headline": "watch", "verdict": "v", "problems": [
            {"candidate_id": "recurring-post-outcome", "title": "t", "why": "w", "next_step": "n"}]}
        jira = FakeJira()
        r = WA.cmd_run(self.root, now=NOW, run_job=self.ai(ans), jira=jira)
        self.assertEqual((r["problems"][0]["ticket"], jira.calls), ("AK-250", []))

    def test_ai_inventing_a_problem_falls_back_to_code(self):
        self.full_data()
        ans = {"headline": "healthy", "verdict": "All good!", "problems": [
            {"candidate_id": "spend-more-money", "title": "Buy ads", "why": "w", "next_step": "n"}]}
        r = WA.cmd_run(self.root, now=NOW, run_job=self.ai(ans), jira=FakeJira())
        self.assertTrue(r["by"].startswith("code only"))
        self.assertNotIn("All good!", (self.root / r["report"]).read_text(encoding="utf-8"))
        self.assertNotIn("spend-more-money", [p["id"] for p in r["problems"]])
        self.assertLessEqual(len(r["problems"]), WA.MAX_PROBLEMS)

    def test_ai_unavailable_still_writes_a_code_report(self):
        self.full_data()
        r = WA.cmd_run(self.root, now=NOW, run_job=self.ai(ok=False, status="usage_limit"), jira=FakeJira())
        self.assertTrue((self.root / r["report"]).exists())
        self.assertIn("usage_limit", r["by"])
        self.assertEqual(r["headline"], "unhealthy")           # posts expired -> a high candidate

    def test_no_data_at_all_is_reported_not_crashed(self):
        r = WA.cmd_run(self.root, now=NOW, run_job=self.ai({"headline": "watch", "verdict": "v", "problems": []}),
                       jira=FakeJira())
        self.assertEqual(set(r["sources_unreadable"]), {"posts", "trust", "incidents", "ai", "canopy", "sales"})
        md = (self.root / r["report"]).read_text(encoding="utf-8")
        self.assertIn("could not be read", md)

    def test_garbled_ledgers_are_counted_not_fatal(self):
        self.full_data()
        with open(self.root / "data/g6/post_ledger.jsonl", "a", encoding="utf-8") as fh:
            fh.write("{not json\n\x00\x01garbage\n[1,2]\n")
        with open(self.root / "data/ai_usage.jsonl", "a", encoding="utf-8") as fh:
            fh.write("{\"at\": \n")
        (self.root / "data/supervisor/failures.jsonl").write_bytes(b"\xff\xfe\x00 binary junk\n")
        (self.root / "out/truth_auditor.log").write_text("garbage line\n2026-13-99 trust x\n", encoding="utf-8")
        (self.root / "data/archive.db").write_bytes(b"this is not a database")
        f = WA.collect(self.root, NOW)
        self.assertTrue(f["posts"]["ok"])
        self.assertGreater(f["posts"]["damaged_lines"], 0)
        self.assertEqual(f["ai"]["damaged_lines"], 1)
        self.assertEqual(f["trust"]["runs"], 0)
        self.assertFalse(f["canopy"]["ok"])
        ids = {c["id"] for c in WA.candidates(f)}
        self.assertTrue({"damaged-posts", "damaged-ai", "unreadable-canopy", "unreadable-sales"} <= ids)
        r = WA.cmd_run(self.root, now=NOW, run_job=self.ai({"headline": "watch", "verdict": "v", "problems": []}),
                       jira=FakeJira())
        self.assertTrue((self.root / r["report"]).exists())

    def test_jira_down_raises_one_info_card_and_retries(self):
        self.full_data()
        r = WA.cmd_run(self.root, now=NOW, run_job=self.ai(), jira=FakeJira(fail="Jira unreachable (URLError)"))
        self.assertEqual(r["problems"][0]["ticket_status"], "queued")
        cards = json.loads((self.root / "data/needs/g0_weekly_audit.json").read_text(encoding="utf-8"))
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["check"], {"agent": WA.AGENT_ID})
        jira = FakeJira()
        r = WA.cmd_run(self.root, now=NOW + dt.timedelta(hours=1), run_job=self.ai(), jira=jira)
        self.assertEqual((r["problems"][0]["ticket_status"], len(jira.calls)), ("new", 1))
        self.assertEqual(json.loads((self.root / "data/needs/g0_weekly_audit.json").read_text(encoding="utf-8")), [])

    def test_dry_run_writes_nothing_and_calls_nothing(self):
        self.full_data()
        rj, jira = self.ai(), FakeJira()
        r = WA.cmd_run(self.root, now=NOW, dry=True, run_job=rj, jira=jira)
        self.assertIn("# Weekly self-audit", r["markdown"])
        self.assertEqual((rj.calls, jira.calls), ([], []))
        self.assertFalse((self.root / "docs").exists())
        self.assertFalse((self.root / "data/state/g0_weekly_audit.json").exists())

    def test_validator_rejects_unknown_and_duplicate_ids(self):
        chk = WA.validator({"a", "b"})
        self.assertEqual(chk({"problems": [{"candidate_id": "a"}]}), [])
        self.assertEqual(len(chk({"problems": [{"candidate_id": "z"}, {"candidate_id": "a"}, {"candidate_id": "a"}]})), 2)

    def test_merge_gate_blocked_timed_out_and_bypassed_are_facts(self):
        t = iso(NOW - dt.timedelta(hours=3))
        self.w("data/merge_gate.jsonl", [{"at": t, "verdict": "pass", "why": "ok"},
                                         {"at": t, "verdict": "blocked", "why": "2 failed", "merge_head": "abc"},
                                         {"at": t, "verdict": "pass", "timeout": True, "why": "tests ran out of time"},
                                         {"at": t, "verdict": "bypassed"}, "{garbled",
                                         {"at": iso(NOW - dt.timedelta(days=9)), "verdict": "blocked"}])
        f = WA.collect(self.root, NOW)
        m = f["merge_gate"]
        self.assertEqual((m["runs"], m["timed_out"], m["damaged_lines"]), (4, 1, 1))
        self.assertEqual(m["verdicts"], {"pass": 2, "blocked": 1, "bypassed": 1})
        ids = {c["id"] for c in WA.candidates(f)}
        self.assertTrue({"merge-gate-timeouts", "merge-gate-bypassed", "merge-gate-blocked"} <= ids)

    def test_canopy_inside_cap_is_low_near_cap_is_high(self):
        f = {"canopy": {"ok": True, "week_paid": 10, "month_paid": 88, "month_calls": 188, "month": "2026-12",
                        "week_by_purpose": {}}}
        self.assertEqual([c["severity"] for c in WA.candidates(f) if c["id"].startswith("canopy")], ["low"])
        f["canopy"]["month_paid"] = 450
        self.assertEqual([c["id"] for c in WA.candidates(f) if c["id"].startswith("canopy")], ["canopy-near-cap"])


# ------------------------------------------------------------------ the Truth Auditor traces it -----

class Traced(Base):
    def audit(self):
        return TA.Audit(self.root, NOW, 8770, [], None, None, None)

    def test_missing_report_is_a_finding_once_the_agent_is_registered(self):
        a = self.audit()
        self.assertIn("not run yet", a.check_weekly_audit())
        (self.root / "data/state/g0_weekly_audit.json").write_text(json.dumps(
            {"last_run": iso(NOW - dt.timedelta(days=9)), "last_result": "OK", "latest_report": "docs/reports/x.md"}),
            encoding="utf-8")
        a = self.audit()
        a.check_weekly_audit()
        whats = " ".join(f["real"] for f in a.findings)
        self.assertIn("days ago", whats)
        self.assertIn("missing", whats)

    def test_fresh_report_is_clean(self):
        (self.root / "docs/reports").mkdir(parents=True)
        (self.root / "docs/reports/weekly-audit-2026-12-13.md").write_text("# r", encoding="utf-8")
        (self.root / "data/state/g0_weekly_audit.json").write_text(json.dumps(
            {"last_run": iso(NOW - dt.timedelta(days=1)), "last_result": "OK",
             "latest_report": "docs/reports/weekly-audit-2026-12-13.md"}), encoding="utf-8")
        a = self.audit()
        a.check_weekly_audit()
        self.assertEqual(a.findings, [])


if __name__ == "__main__":
    unittest.main()
