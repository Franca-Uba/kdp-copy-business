"""AK-133: dashboard trust. Each fix checked against broken input as well as good input.

    python -m unittest tests/test_ak133.py -v
"""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
sys.path.insert(0, str(HERE.parent / "tools" / "agents"))
import dashboard as D  # noqa: E402
import g0_domain as DOM  # noqa: E402
import g0_supervisor as SUP  # noqa: E402
import g0_truth_auditor as TA  # noqa: E402

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 22, 14, 0, tzinfo=UTC)


def write(p: Path, text: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


class Tmp(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name)

    def tearDown(self):
        self._t.cleanup()


# ---------------------------------------------------------------- pages never wait for a slow rebuild

class SlowRebuild(Tmp):
    def setUp(self):
        super().setUp()
        (self.root / "tools").mkdir()
        D.invalidate()
        self._wait, self._collect = D.SNAP_WAIT_S, D.collect

    def tearDown(self):
        D.SNAP_WAIT_S, D.collect = self._wait, self._collect
        for _ in range(100):
            if not D._snap["busy"]:
                break
            time.sleep(0.05)
        D.invalidate()
        super().tearDown()

    def test_very_old_snapshot_answers_in_time_when_the_rebuild_is_slow(self):
        old = D.snapshot(self.root, False)
        D._snap["at"] = time.time() - D.SNAP_MAX_S - 1
        D.SNAP_WAIT_S = 0.3
        D.collect = lambda *a, **k: (time.sleep(1.5), self._collect(*a, **k))[1]
        t0 = time.time()
        got = D.snapshot(self.root, False)
        self.assertLess(time.time() - t0, 1.2, "the page must not wait for the whole rebuild (Auditor: 10 s timeout)")
        self.assertIs(got, old, "the old snapshot answers; its age is shown in the header")
        for _ in range(100):
            if D._snap["s"] is not old:
                break
            time.sleep(0.05)
        self.assertIsNot(D._snap["s"], old, "the rebuild still finishes in the background")

    def test_very_old_snapshot_is_replaced_when_the_rebuild_is_quick(self):
        old = D.snapshot(self.root, False)
        D._snap["at"] = time.time() - D.SNAP_MAX_S - 1
        self.assertIsNot(D.snapshot(self.root, False), old)

    def test_failing_rebuild_of_a_very_old_snapshot_still_answers(self):
        old = D.snapshot(self.root, False)
        D._snap["at"] = time.time() - D.SNAP_MAX_S - 1
        D.collect = lambda *a, **k: 1 / 0
        self.assertIs(D.snapshot(self.root, False), old)


class TaskCache(unittest.TestCase):
    def setUp(self):
        self._rt = D.read_task
        D._task_cache.update(at=0.0, data=None)

    def tearDown(self):
        D.read_task = self._rt
        D._task_cache.update(at=0.0, data=None)

    def test_a_good_read_is_kept_and_a_failed_read_is_retried(self):
        calls = []
        D.read_task = lambda: calls.append(1) or {"checked": False, "found": False}
        D.read_task_cached()
        D.read_task_cached()
        self.assertEqual(len(calls), 2, "a read that failed (schtasks timed out) is not cached")
        D.read_task = lambda: calls.append(1) or {"checked": True, "found": True, "state": "Ready"}
        a = D.read_task_cached()
        b = D.read_task_cached()
        self.assertEqual(len(calls), 3)
        self.assertIs(a, b)
        D._task_cache["at"] = time.time() - D.TASK_TTL_S - 1
        D.read_task_cached()
        self.assertEqual(len(calls), 4, "an old reading is read again")


# ---------------------------------------------------------------- ages count live

class LiveAges(unittest.TestCase):
    def test_age_carries_its_exact_time_for_the_browser(self):
        t = dt.datetime.now(UTC) - dt.timedelta(minutes=12)
        h = D.ago_html(t)
        self.assertIn(f'datetime="{t.strftime("%Y-%m-%dT%H:%M:%SZ")}"', h)
        self.assertIn("12 min ago", h)
        self.assertEqual(D.ago_html(None), "never")

    def test_browser_wording_matches_the_server_wording(self):
        for word in ("just now", " min ago", " h ago", " days ago", "in the future (clock?)"):
            self.assertIn(word, D.AGO_JS)
        for secs in (89, 5399, 172799):          # the same thresholds on both sides
            self.assertIn(str(secs + 1), D.AGO_JS)

    def test_no_age_is_frozen_into_page_text(self):
        src = (HERE.parent / "tools" / "dashboard.py").read_text(encoding="utf-8")
        import re
        self.assertFalse(re.search(r"(?<![\w.])e\(ago\(", src), "every visible age goes through ago_html()")


# ---------------------------------------------------------------- Happening unless you say no

def need(nid, default=None, done=False):
    n = {"id": nid, "agent": "g0_ceo", "agent_name": "Chief of Staff", "what": f"We'll x on Mon unless you say no",
         "why": "w", "ticket": "AK-108", "done": done, "later": False, "default": default}
    return n


class DefaultsRow(unittest.TestCase):
    def s(self, needs):
        return {"needs": needs, "now": NOW, "jira": {"issues": {}}}

    def test_defaults_are_not_open_asks_and_get_their_own_row_with_a_no_button(self):
        ask = need("ask-1")
        dfl = need("dfl-1", {"will": "file the email under Handled", "due_at": "2026-11-24T12:00:00Z"})
        self.assertTrue(D.is_open(ask))
        self.assertFalse(D.is_open(dfl), "a notice is never counted as waiting on the owner")
        h = D.defaults_row(self.s([ask, dfl]))
        self.assertIn("Happening unless you say no", h)
        self.assertIn("file the email under Handled", h)
        self.assertIn('name="text" value="No"', h)
        self.assertIn('name="id" value="dfl-1"', h)
        self.assertNotIn("ask-1", h)

    def test_broken_defaults_say_so_and_never_crash(self):
        h = D.defaults_row(self.s([need("d1", {"will": None, "due_at": "garbage"}),
                                   need("d2", {"will": "None", "due_at": "2026-11-20T00:00:00Z"})]))
        self.assertIn("will not go ahead", h, "no readable time: fail closed, shown as such")
        self.assertIn("due now", h, "a past due time is shown as due, not hidden")
        self.assertNotIn("We&#39;ll None", h)

    def test_answered_defaults_and_empty_lists_show_no_row(self):
        self.assertEqual(D.defaults_row(self.s([])), "")
        self.assertEqual(D.defaults_row(self.s([need("d", {"will": "x", "due_at": "2026-11-24T12:00:00Z"}, done=True)])), "")


# ---------------------------------------------------------------- Truth Auditor reads the world correctly

class AuditorFixes(Tmp):
    def test_one_time_task_that_ran_cleanly_needs_no_next_run(self):
        done = {"triggers": [{"kind": "TimeTrigger", "rep": None}], "last_run": "2026-11-15T09:15:01Z", "last_result": 0}
        self.assertTrue(TA.is_one_time_done(done))
        self.assertTrue(TA.is_one_time_done(dict(done, triggers=[{"kind": "MSFT_TaskTimeTrigger", "rep": None}])))
        self.assertFalse(TA.is_one_time_done(dict(done, last_result=1)), "a failed one-shot is still a finding")
        self.assertFalse(TA.is_one_time_done(dict(done, last_run=None)), "never ran: still a finding")
        self.assertFalse(TA.is_one_time_done(dict(done, triggers=[{"kind": "DailyTrigger"}])))
        self.assertFalse(TA.is_one_time_done(dict(done, triggers=[{"kind": "TimeTrigger", "rep": "PT10M"}])))
        self.assertFalse(TA.is_one_time_done({"triggers": []}))

    def _audit(self, reason, what):
        write(self.root / "out" / "toadstool-hollow" / "art" / "x.txt", "")
        write(self.root / "data" / "state" / "g0_book_factory.json",
              json.dumps({"agent_id": "g0_book_factory", "status": "LIVE", "reason": reason,
                          "last_run": "2026-11-22T00:00:00Z", "last_result": "OK"}))
        write(self.root / "data" / "needs" / "g0_book_factory.json",
              json.dumps([{"id": "bf-1", "what": what, "done": True}]))
        write(self.root / "data" / "inbox" / "replies.jsonl",
              json.dumps({"need_id": "bf-1", "done": True, "text": "", "at": "2026-11-15T03:00:52Z"}) + "\n")
        a = TA.Audit(self.root, NOW, 0, [], None, None, None)
        a.states = {"g0_book_factory": json.loads((self.root / "data/state/g0_book_factory.json").read_text())}
        a.env = {}
        a.check_needs()
        return [f for f in a.findings if f["check"] == "claims"]

    def test_a_book_name_alone_is_not_an_unanswered_ask(self):
        got = self._audit("toadstool-hollow at Publish on KDP (finished)", "Look over the pages of Toadstool Hollow")
        self.assertEqual(got, [])

    def test_a_reason_still_asking_for_the_answered_thing_is_still_found(self):
        got = self._audit("toadstool-hollow: waiting for the owner to look over the pages and approve the proof",
                          "Look over the pages of Toadstool Hollow and approve the proof")
        self.assertTrue(got, "the book-name rule must not hide a real stale ask")


# ---------------------------------------------------------------- brand domain, now measured

class Domain(Tmp):
    def ok(self, url):
        return 200, "ok"

    def test_both_pages_up_and_mx_present_is_live(self):
        st = DOM.run(str(self.root), NOW, fetch=self.ok, mx=lambda: (["route1.mx.cloudflare.net"], "ok"))
        self.assertEqual((st["status"], st["last_result"]), ("LIVE", "OK"))
        self.assertIn("route1.mx.cloudflare.net", st["reason"])
        self.assertTrue((self.root / "data/state/g0_domain.json").exists())

    def test_a_down_page_offline_dns_or_no_mx_is_said_plainly(self):
        st = DOM.run(str(self.root), NOW, fetch=lambda u: (None, "URLError") if "tiktok" in u else (200, "ok"),
                     mx=lambda: (None, "OSError"))
        self.assertEqual((st["status"], st["last_result"]), ("PARTLY BUILT", "FAILED"))
        self.assertIn("TikTok callback page URLError", st["reason"])
        self.assertIn("mail routing not checked", st["reason"])
        st = DOM.run(str(self.root), NOW, fetch=lambda u: (404, "HTTP 404"), mx=lambda: ([], "ok"))
        self.assertIn("answers 404", st["reason"])
        self.assertIn("no MX records", st["reason"])

    def test_nslookup_output_is_parsed_and_a_missing_tool_is_not_a_crash(self):
        out = ("Server: x\n\nkettleandcrayon.com\tMX preference = 37, mail exchanger = route1.mx.cloudflare.net.\n"
               "kettleandcrayon.com\tMX preference = 2, mail exchanger = route2.mx.cloudflare.net\n")
        fake = lambda *a, **k: subprocess.CompletedProcess(a, 0, out, "")
        self.assertEqual(DOM.mx_hosts(run=fake)[0], ["route1.mx.cloudflare.net", "route2.mx.cloudflare.net"])

        def boom(*a, **k):
            raise OSError("no nslookup")
        self.assertEqual(DOM.mx_hosts(run=boom), (None, "OSError"))

    def test_check_if_due_waits_six_hours_and_survives_a_corrupt_state(self):
        calls = []
        f = lambda u: calls.append(u) or (200, "ok")
        mx = lambda: (["m"], "ok")
        DOM.check_if_due(str(self.root), NOW, fetch=f, mx=mx)
        self.assertIsNone(DOM.check_if_due(str(self.root), NOW + dt.timedelta(hours=1), fetch=f, mx=mx))
        self.assertIsNotNone(DOM.check_if_due(str(self.root), NOW + dt.timedelta(hours=7), fetch=f, mx=mx))
        write(self.root / "data/state/g0_domain.json", "{corrupt")
        self.assertIsNotNone(DOM.check_if_due(str(self.root), NOW, fetch=f, mx=mx))


class SupervisorSideMeters(Tmp):
    def test_a_crashing_meter_is_a_low_finding_never_a_crashed_run(self):
        import resource_meters
        orig_w, orig_c = resource_meters.write_state, DOM.check_if_due
        resource_meters.write_state = lambda *a, **k: 1 / 0
        DOM.check_if_due = lambda *a, **k: {}[1]
        try:
            got = SUP.run_side_meters(self.root, NOW)
        finally:
            resource_meters.write_state, DOM.check_if_due = orig_w, orig_c
        self.assertEqual(sorted(f["subject"] for f in got), ["g0_domain", "resource_meters"])
        self.assertTrue(all(f["severity"] == "low" for f in got))

    def test_the_wiring_check_sees_both_agents_called_by_the_supervisor(self):
        refs = TA.script_refs(HERE.parent / "tools" / "agents" / "g0_supervisor.py")
        self.assertIn("resource_meters", refs)
        self.assertIn("g0_domain", refs)


if __name__ == "__main__":
    unittest.main()
