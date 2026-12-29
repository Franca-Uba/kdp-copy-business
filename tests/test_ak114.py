"""AK-114: media race, disabled tasks, fresh usage reading, governed AI cap, live book on the site, robust
video move. Against broken input. No network, no Claude usage, no Task Scheduler changes."""
import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import g6_fixtures as F  # noqa: F401  (sets sys.path; zeroes the media waits)
import g6_brand_site as S
import g6_coordinator as C
import g6_publishers as P
from test_ai_runtime import NOW, Fake, Root, envelope
import ai_runtime as AI
import usage_governor as UG
import kdp_tasks
import g0_supervisor as sv

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import video_sound as VS  # noqa: E402

UTC = dt.timezone.utc
CNOW = dt.datetime(2026, 11, 16, 13, 0, tzinfo=UTC)
TOKEN = "sk-ant-oat01-SECRET-never-print-me"


# ------------------------------------------------------------- 1. media race ----
class OnceMissing(P.MockBuffer):
    """The site's media 404s on the first try for each post, then is there (a deploy still settling)."""
    def __init__(self, always=False):
        super().__init__()
        self.tried, self.always = set(), always

    def create_post(self, inp):
        key = inp.get("text")
        if self.always or key not in self.tried:
            self.tried.add(key)
            self.requests += 1
            raise P.PublishError("media", "media URL returned 404: https://www.kettleandcrayon.com/media/x.jpg")
        return super().create_post(inp)


class MediaRace(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.manifest = F.make_book(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def run_(self, buf, pre_send=None, sleep=None):
        pubs = P.Publishers({}, mock=True, channels=F.CHANNELS, buffer=buf)
        return C.run(str(self.root), [str(self.manifest)], [F.copy_doc(self.manifest)], CNOW, pubs,
                     pre_send=pre_send, sleep=sleep)

    def test_media_is_checked_after_planning_and_before_any_send(self):
        order = []
        buf = P.MockBuffer()
        real = buf.create_post
        buf.create_post = lambda inp: (order.append("send"), real(inp))[1]

        def pre():
            led, _ = C.read_ledger(str(self.root / "data" / "g6" / "post_ledger.jsonl"))
            order.append(("check", sum(r.get("status") == "planned" for r in led.values())))
            return {"ok": True, "missing": []}
        rep = self.run_(buf, pre_send=pre)
        self.assertTrue(rep["sent"])
        self.assertEqual(order[0][0], "check")
        self.assertGreater(order[0][1], 0)              # this run's new posts were already planned when checked
        self.assertEqual(rep["media"], {"ok": True, "missing": []})

    def test_a_404_is_retried_once_after_one_wait_and_then_goes_out(self):
        waits = []
        rep = self.run_(OnceMissing(), sleep=waits.append)
        self.assertTrue(rep["sent"])
        self.assertFalse(rep.get("media_wait"))
        self.assertEqual(rep["result"], "OK")
        self.assertEqual(waits, [C.MEDIA_RETRY_WAIT_S])  # one wait for the whole run, not one per post

    def test_still_missing_after_the_retry_waits_for_next_run_not_a_failed_run(self):
        rep = self.run_(OnceMissing(always=True), sleep=lambda s: None)
        self.assertTrue(rep["media_wait"])
        self.assertEqual(rep["result"], "OK")
        led, _ = C.read_ledger(str(self.root / "data" / "g6" / "post_ledger.jsonl"))
        self.assertTrue(all(led[m["post_id"]]["status"] == "planned" for m in rep["media_wait"]))

    def test_a_crashing_media_check_does_not_stop_sending_or_hide_itself(self):
        def boom():
            raise RuntimeError("site down")
        rep = self.run_(P.MockBuffer(), pre_send=boom)
        self.assertTrue(any("media check before sending failed" in e for e in rep["errors"]))
        self.assertEqual(rep["result"], "FAILED")


class EnsureMediaSettles(unittest.TestCase):
    def test_after_a_deploy_it_waits_and_confirms_200_before_sending(self):
        import g6_golive as G
        calls = {"n": 0}

        def missing(pubs, due):
            calls["n"] += 1
            return due if calls["n"] <= 2 else []          # 404 before deploy, 404 just after, then 200
        waits = []
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(G, "media_due", return_value=[{"post_id": "p", "media_path": "m.jpg", "want": "image"}]), \
                mock.patch.object(G, "media_missing", side_effect=missing):
            pubs = mock.Mock(mock=False)
            out = G.ensure_media(d, pubs, CNOW, runner=lambda *a, **k: mock.Mock(returncode=0, stdout="ok", stderr=""),
                                 sleep=waits.append)
        self.assertTrue(out["ok"])
        self.assertEqual(out["deployed"], "ok")
        self.assertEqual(waits, [G.MEDIA_SETTLE_S[0]])


# ---------------------------------------------------------- 2. disabled tasks ----
class TaskStates(unittest.TestCase):
    def test_list_reads_only_top_level_kdp_tasks(self):
        out = ('"\\KDP Book factory daily","N/A","Disabled"\n"\\KDP Supervisor","18/11/2026 10:00:00","Ready"\n'
               '"\\PRV-trader","N/A","Disabled"\n"\\Folder\\KDP Hidden","N/A","Disabled"\nINFO: garbage\n'
               '"\\KDP Bad|name","N/A","Disabled"\n')
        st, err = kdp_tasks.list_states(run=lambda a, t: (out, None))
        self.assertIsNone(err)
        self.assertEqual(st, {"KDP Book factory daily": "Disabled", "KDP Supervisor": "Ready"})
        self.assertEqual(kdp_tasks.list_states(run=lambda a, t: (None, "no answer in 30 s")), (None, "no answer in 30 s"))

    def findings(self, cache, reg_tasks, mem=None):
        reg = {"tasks": reg_tasks, "limits": {}}
        return sv.check_tasks(Path("."), reg, cache, mem or {}, NOW)

    def test_a_disabled_task_nobody_switched_off_is_switched_back_on(self):
        cache = {"tasks": {"KDP Book factory daily": {"enabled": True, "exists": True}},
                 "states": {"KDP Book factory daily": "Disabled"}}          # this run's fresh read wins
        f = [x for x in self.findings(cache, {"KDP Book factory daily": {}}) if x["subject"].endswith(":off")]
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0]["severity"], "high")
        self.assertEqual(f[0]["action"]["type"], "fix_task_settings")
        self.assertTrue(f[0]["action"]["enable"])

    def test_quarantined_or_on_purpose_tasks_are_not_switched_on(self):
        cache = {"tasks": {"KDP A": {"enabled": False, "exists": True}, "KDP B": {"enabled": False, "exists": True}}}
        f = self.findings(cache, {"KDP A": {}, "KDP B": {"may_be_off": "seasonal"}},
                          mem={"paused": {"KDP A": "2026-11-17T00:00:00Z"}})
        acts = {x["subject"]: (x["action"] or {}).get("type") for x in f}
        self.assertEqual(acts["KDP A"], "note")              # quarantine stays
        self.assertEqual(acts["KDP B:off"], "note")          # off on purpose
        self.assertEqual(next(x["status"] for x in f if x["subject"] == "KDP B:off"), "pass")   # and not shown as broken

    def test_a_task_the_chief_of_staff_paused_is_shown_paused_not_switched_back_on(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "data", "ceo"))
            with open(os.path.join(d, "data", "ceo", "memory.json"), "w") as f:
                json.dump({"paused": {"KDP Trend Watcher": "2026-11-17T13:20:02Z"}}, f)
            f2 = sv.check_tasks(Path(d), {"tasks": {"KDP Trend Watcher": {}}, "limits": {}},
                                {"tasks": {"KDP Trend Watcher": {"enabled": False, "exists": True}}}, {}, NOW)
            q = [x for x in f2 if x["check"] == "quarantine"]
            self.assertEqual(len(q), 1)
            self.assertIn("by the Chief of Staff", q[0]["what"])
            self.assertFalse([x for x in f2 if (x.get("action") or {}).get("enable")])
            with open(os.path.join(d, "data", "ceo", "memory.json"), "w") as f:
                f.write("{broken")                                         # a broken CEO memory never stops the check
            f3 = sv.check_tasks(Path(d), {"tasks": {"KDP Trend Watcher": {}}, "limits": {}},
                                {"tasks": {"KDP Trend Watcher": {"enabled": False, "exists": True}}}, {}, NOW)
            self.assertTrue([x for x in f3 if (x.get("action") or {}).get("enable")])

    def test_an_unregistered_disabled_kdp_task_is_flagged_not_touched(self):
        f = self.findings({"tasks": {}, "states": {"KDP New thing": "Disabled", "KDP Other": "Ready"}}, {})
        off = [x for x in f if x["subject"] == "KDP New thing:off"]
        self.assertEqual((off[0]["severity"], off[0]["action"]["type"]), ("high", "open_ticket"))
        self.assertFalse([x for x in f if "KDP Other" in x["subject"]])

    def enable(self, rc=0, err="", readback=None, task="KDP Book factory daily"):
        calls = []

        def shell(cmd, **kw):
            calls.append(cmd)
            return mock.Mock(returncode=rc, stderr=err, stdout="")
        xml = readback if readback is not None else "<Settings><Enabled>true</Enabled></Settings><LogonType>S4U</LogonType>"
        mem = {}
        got = sv._enable_task(Path("."), task, task, mem, {}, "2026-11-18", shell, read=lambda a, t: (xml, None))
        return got, calls, mem

    def test_enable_in_place_and_prove_it_by_reading_back(self):
        (done, why), calls, _ = self.enable()
        self.assertEqual(done, "executed")
        self.assertIn("Enable-ScheduledTask", calls[0][-1])
        self.assertNotIn("Register-ScheduledTask", calls[0][-1])
        self.assertIn("still runs whether signed in or not", why)

    def test_enable_refused_or_not_sticking_is_reported(self):
        (done, why), _, mem = self.enable(rc=1, err="Access is denied.")
        self.assertEqual(done, "queued")
        self.assertIn("KDP Book factory daily", mem["settings_refused"])
        (done, why), _, _ = self.enable(readback="<Settings><Enabled>false</Enabled></Settings><LogonType>S4U</LogonType>")
        self.assertEqual(done, "queued")
        (done, why), _, _ = self.enable(readback="<Settings><Enabled>true</Enabled></Settings>")
        self.assertIn("S4U fix script", why)

    def test_executor_refuses_non_kdp_and_worktree_roots(self):
        mem = {}
        self.assertEqual(sv.executor(Path("C:/main"), {"type": "fix_task_settings", "task": "PRV-trader", "enable": True},
                                     mem, dry=False, offline=True, source="t")[1], "refused: not a KDP task")
        self.assertEqual(sv.executor(Path("C:/x/.claude/worktrees/y"), {"type": "fix_task_settings", "task": "KDP A",
                                                                        "enable": True},
                                     mem, dry=False, offline=True, source="t")[1], "not done from a work folder")


# ------------------------------------------------------------- 3. usage reading ----
class Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


GOOD = {"five_hour": {"utilization": 20.0, "resets_at": "2026-11-10T19:00:00.5+00:00"},
        "seven_day": {"utilization": 78.0, "resets_at": "2026-11-13T17:00:00.5+00:00"}, "seven_day_opus": None}


class UsageReading(Root):
    def creds(self, tok=TOKEN, exp_min=60, raw=None):
        self.n = getattr(self, "n", 0) + 1
        p = os.path.join(self.root, f"creds{self.n}.json")
        with open(p, "w") as f:
            f.write(raw if raw is not None else json.dumps(
                {"claudeAiOauth": {"accessToken": tok, "expiresAt": int((NOW.timestamp() + exp_min * 60) * 1000)}}))
        return p

    def read(self, opener, **kw):
        return UG.read_now(self.root, NOW, opener=opener, cred_path=kw.get("cred") or self.creds())

    def test_a_good_reading_is_stored_and_costs_no_model_call(self):
        seen = []

        def opener(req, timeout):
            seen.append(req)
            return Resp(json.dumps(GOOD).encode())
        r = self.read(opener)
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["view"]["five_hour"]["used_pct"], r["view"]["seven_day"]["used_pct"]), (20.0, 78.0))
        self.assertEqual(r["view"]["five_hour"]["label"], "measured")
        self.assertEqual(seen[0].full_url, UG.USAGE_URL)                 # Anthropic's own host only
        self.assertEqual(AI.read_usage(self.root)[0], [])                 # no AI job ran

    def test_broken_inputs_never_store_a_reading_or_leak_the_token(self):
        def http(code):
            def o(req, timeout):
                raise urllib.error.HTTPError(UG.USAGE_URL, code, "x", {}, io.BytesIO(b""))
            return o
        cases = [
            (self.creds(exp_min=-5), lambda r, timeout: Resp(json.dumps(GOOD).encode()), "expired"),
            (self.creds(tok=""), lambda r, timeout: Resp(b"{}"), "not signed in"),
            (self.creds(raw="{broken"), lambda r, timeout: Resp(b"{}"), "could not be read"),
            (os.path.join(self.root, "nope.json"), lambda r, timeout: Resp(b"{}"), "could not be read"),
            (self.creds(), http(401), "HTTP 401"),
            (self.creds(), lambda r, timeout: Resp(b"<html>"), "not JSON"),
            (self.creds(), lambda r, timeout: Resp(json.dumps({"five_hour": None, "seven_day": "x"}).encode()), "format changed"),
            (self.creds(), lambda r, timeout: (_ for _ in ()).throw(TimeoutError()), "could not be reached"),
        ]
        for cred, opener, want in cases:
            r = UG.read_now(self.root, NOW, opener=opener, cred_path=cred)
            self.assertFalse(r["ok"], want)
            self.assertIn(want, r["why"])
            self.assertEqual(r["view"]["five_hour"]["label"], "unknown")
        for p in (UG.reading_path(self.root), UG.state_path(self.root)):
            with open(p) as f:
                self.assertNotIn("SECRET", f.read())

    def test_read_if_due_skips_a_fresh_reading_and_reads_an_old_one(self):
        UG.record(self.root, {"used_pct": 10, "resets_at": "2026-11-10T19:00:00Z"},
                  {"used_pct": 50, "resets_at": "2026-11-13T17:00:00Z"}, "test", NOW - dt.timedelta(minutes=5))
        calls = []
        op = lambda r, timeout: (calls.append(1), Resp(json.dumps(GOOD).encode()))[1]  # noqa: E731
        self.assertIsNone(UG.read_if_due(self.root, NOW, opener=op, cred_path=self.creds()))
        self.assertTrue(UG.read_if_due(self.root, NOW + dt.timedelta(minutes=30), opener=op, cred_path=self.creds())["ok"])
        self.assertEqual(len(calls), 1)

    def test_a_20_hour_old_reading_is_stale_not_allowed(self):
        # 18 Nov: the newest reading was 20 h old (9% / 74%) while the dashboard said "just now"
        UG.record(self.root, {"used_pct": 9, "resets_at": "2026-11-11T10:00:00Z"},
                  {"used_pct": 76, "resets_at": "2026-11-13T17:00:00Z"}, "ai_runtime", NOW - dt.timedelta(hours=20))
        v = UG.view(self.root, NOW)
        self.assertTrue(v["seven_day"]["stale"])
        self.assertEqual(v["seven_day"]["age_text"], "20 h ago")        # computed now, not when it was written
        self.assertFalse(UG.decide(self.root, "g0_supervisor", now=NOW)["allow"])          # P3 waits
        w = UG.decide(self.root, "g6_content_writer", now=NOW)                               # P2: 76 + 6 >= 80
        self.assertFalse(w["allow"])
        self.assertIn("counted +6 for safety", w["why"])
        self.assertFalse(w["fresh"])
        self.assertTrue(UG.decide(self.root, "g6_content_reviewer", now=NOW)["allow"])     # P1 still posts


# ------------------------------------------------------------ 4. governed cap ----
class GovernedCap(Root):
    def fresh(self, five=20, week=40, at=None):
        UG.record(self.root, {"used_pct": five, "resets_at": "2026-11-10T19:00:00Z"},
                  {"used_pct": week, "resets_at": "2026-11-13T17:00:00Z"}, "test", at or NOW)

    def run_as(self, agent, n):
        out = []
        for i in range(n):
            out.append(AI.run_job(self.root, agent, f"{agent}-{i}", self.brief, "task", {"type": "object"}, now=NOW,
                                  runner=Fake(envelope({"v": "a"}), ), exe="claude")["status"])
        return out

    def test_fresh_reading_lifts_the_fixed_count_to_the_governed_ceiling(self):
        # AK-180: a P1 agent (the AI editor) gets a reserve past the cap; these check the cap itself, so a P2 agent
        self.cfg({"enabled": True, "daily_cap_runs": 2, "governed_cap_runs": 5, "max_agent_share": 0.6})
        self.fresh()
        self.assertEqual(self.run_as("g2_concept_ai", 5).count("ok"), 5)   # alone: the whole day is its
        self.assertEqual(self.run_as("g2_concept_ai", 1), ["capped"])
        s = AI.summary(self.root, NOW)
        self.assertTrue(s["cap"]["governed"])
        self.assertEqual(s["cap"]["runs"], 5)

    def test_stale_reading_falls_back_to_the_fixed_cap(self):
        self.cfg({"enabled": True, "daily_cap_runs": 2, "governed_cap_runs": 50})
        self.fresh(at=NOW - dt.timedelta(hours=3))
        self.assertEqual(self.run_as("g2_concept_ai", 3), ["ok", "ok", "capped"])
        self.assertFalse(AI.summary(self.root, NOW)["cap"]["governed"])

    def test_the_editor_cannot_starve_the_writer(self):
        # 17-18 Nov: the reviewer took all 40 runs and every writer job was capped
        self.cfg({"enabled": True, "daily_cap_runs": 10, "governed_cap_runs": 10, "max_agent_share": 0.6})
        self.fresh()
        self.run_as("g6_content_writer", 1)
        got = self.run_as("g6_content_reviewer", 9)
        self.assertEqual(got.count("ok"), 6)                                     # 60% of 10
        rows = [r for r in AI.read_usage(self.root)[0] if r["status"] == "capped"]
        self.assertIn("share", rows[-1]["why"])
        self.assertEqual(self.run_as("g6_content_writer", 3), ["ok", "ok", "ok"])  # the writer still gets room

    def test_the_share_holds_even_when_the_editor_runs_before_the_writer_wakes(self):
        # live order: the editor runs from 05:00, the writer later; yesterday's writer request counts
        self.cfg({"enabled": True, "daily_cap_runs": 10, "governed_cap_runs": 10, "max_agent_share": 0.6})
        AI.log_usage(self.root, {"agent_id": "g6_content_writer", "job_id": "w", "day": "2026-11-09",
                                 "at": "2026-11-09T20:00:00Z", "status": "capped", "called": False})
        self.assertEqual(self.run_as("g6_content_reviewer", 8).count("ok"), 6)

    def test_the_governor_still_defers_when_the_week_is_nearly_used(self):
        self.cfg({"enabled": True, "governed_cap_runs": 100})
        self.fresh(week=85)
        self.assertEqual(self.run_as("g6_content_writer", 1), ["deferred"])      # P2 line is 80%

    def test_bad_config_values_are_ignored(self):
        self.cfg({"enabled": True, "governed_cap_runs": "lots", "max_agent_share": -1})
        cfg, notes = AI.config(self.root)
        self.assertEqual(cfg["governed_cap_runs"], AI.DEFAULTS["governed_cap_runs"])
        self.assertTrue(any("governed_cap_runs" in n for n in notes))
        self.assertTrue(any("max_agent_share" in n for n in notes))

    def test_live_config_is_sized_to_the_workload(self):
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(repo, "data", "ai_config.json")) as f:
            live = json.load(f)
        # measured 17-18 Nov: ~40 editor checks/day plus a rewrite queue of ~46
        self.assertGreaterEqual(live["governed_cap_runs"], 100)
        self.assertLessEqual(live["max_agent_share"], 0.7)


# --------------------------------------------------------- 5. live book on site ----
class LiveBookOnSite(unittest.TestCase):
    def setUp(self):
        from PIL import Image
        self.tmp = tempfile.mkdtemp()
        self.src = os.path.join(self.tmp, "site")
        shutil.copytree(S.SITE_SRC, self.src)
        # AK-133: the copy is a temp root that must not depend on the live site. Once Toadstool Hollow went live
        # the real books.json listed it, and "added" became "link set". Start from a books.json without it.
        bj = os.path.join(self.src, "books.json")
        with open(bj, encoding="utf-8") as f:
            data = json.load(f)
        data["books"] = [x for x in data.get("books") or [] if x.get("slug") != "toadstool-hollow"]
        with open(bj, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        self.real_books = open(os.path.join(S.SITE_SRC, "books.json"), "rb").read()
        self.root = os.path.join(self.tmp, "root")
        b = os.path.join(self.root, "out", "toadstool-hollow")
        for sub in ("handoff", "cover", "final-art", "marketing"):
            os.makedirs(os.path.join(b, sub))
        Image.new("RGB", (850, 1100), "white").save(os.path.join(b, "cover", "cover-option-B.png"))
        for i in range(5):
            im = Image.new("L", (850, 1100), 255)
            for x in range(100, 700):
                for w in range(i + 2):
                    im.putpixel((x, 200 + w), 0)
            im.save(os.path.join(b, "final-art", f"{i:03d}-page.png"))
        self.write(b, "factory.json", json.dumps({"checkpoints": {"cover": "cover-option-B.png"}}))
        self.write(b, "marketing/manifest.json", json.dumps({"book": {"title": "Toadstool Hollow",
                                                                       "tagline": "Tiny Mushroom Houses"}}))
        self.checklist = ("| Title | `Toadstool Hollow` |\n| Subtitle | `Tiny Mushroom Houses - Bold and Easy` |\n"
                          "| List price (US) | **$9.99** |\n")
        self.write(b, "handoff/00-CHECKLIST.md", self.checklist)
        self.write(b, "handoff/description.txt", "Step into Toadstool Hollow.\n\nA snail in every scene.\n\n"
                   "- 54 original designs\n- Thick, bold outlines")
        self.book = b
        self.url = "https://www.amazon.com/dp/B0HRZZX2TB"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.assertEqual(open(os.path.join(S.SITE_SRC, "books.json"), "rb").read(), self.real_books,
                         "the real site/books.json was changed by a test")

    def write(self, b, rel, text):
        with open(os.path.join(b, *rel.split("/")), "w", encoding="utf-8") as f:
            f.write(text)

    def books(self):
        with open(os.path.join(self.src, "books.json"), encoding="utf-8") as f:
            return json.load(f)["books"]

    @unittest.skip("needs private files that are not in this copy")
    def test_a_live_book_missing_from_the_site_is_added_from_its_own_files(self):
        self.assertEqual(S.add_book("toadstool-hollow", self.url, root=self.root, src=self.src), "added")
        b = next(x for x in self.books() if x["slug"] == "toadstool-hollow")
        self.assertEqual((b["title"], b["price"], b["amazon_url"]), ("Toadstool Hollow", "$9.99", self.url))
        self.assertEqual(b["cover"]["source"], "out/toadstool-hollow/cover/cover-option-B.png")
        self.assertEqual(len(b["samples"]), 4)
        self.assertEqual(b["details"], ["54 original designs", "Thick, bold outlines"])
        out = os.path.join(self.tmp, "out")
        S.build(out, "https://www.kettleandcrayon.com", {}, root=self.root, src=self.src)
        page = open(os.path.join(out, "books", "toadstool-hollow", "index.html"), encoding="utf-8").read()
        self.assertIn(self.url, page)
        self.assertIn("$9.99", page)
        # second time: only the link is set, nothing duplicated
        self.assertEqual(S.add_book("toadstool-hollow", self.url, root=self.root, src=self.src), "link set")
        self.assertEqual(sum(x["slug"] == "toadstool-hollow" for x in self.books()), 1)

    def test_broken_book_files_leave_books_json_untouched(self):
        before = open(os.path.join(self.src, "books.json"), encoding="utf-8").read()
        cases = [("handoff/00-CHECKLIST.md", self.checklist.replace("**$9.99**", "")), ]
        for rel, text in cases:
            self.write(self.book, rel, text)
            with self.assertRaises(S.SiteError):
                S.add_book("toadstool-hollow", self.url, root=self.root, src=self.src)
        self.write(self.book, "handoff/00-CHECKLIST.md", self.checklist)
        self.write(self.book, "handoff/description.txt", "Colouring that reduces anxiety.")
        with self.assertRaises(S.SiteError) as e:
            S.add_book("toadstool-hollow", self.url, root=self.root, src=self.src)
        self.assertIn("health claims", str(e.exception))
        self.write(self.book, "handoff/description.txt", "Fine words.")
        shutil.rmtree(os.path.join(self.book, "final-art"))
        with self.assertRaises(S.SiteError):
            S.add_book("toadstool-hollow", self.url, root=self.root, src=self.src)
        for bad in (("toadstool-hollow", "http://evil.example/x"), ("../x", self.url), ("no-such-book", self.url)):
            with self.assertRaises(S.SiteError):
                S.add_book(*bad, root=self.root, src=self.src)
        self.assertEqual(open(os.path.join(self.src, "books.json"), encoding="utf-8").read(), before)

    def test_verify_live_needs_the_page_its_link_and_its_cover(self):
        page = f'<a href="{self.url}">Buy</a><img src="../../img/toadstool-hollow/cover.jpg">'.encode()

        def opener_for(page_code=200, body=page, img_code=200):
            def o(req, timeout):
                if req.get_method() == "HEAD":
                    if img_code != 200:
                        raise urllib.error.HTTPError(req.full_url, img_code, "x", {}, io.BytesIO(b""))
                    return Resp(b"")
                if page_code != 200:
                    raise urllib.error.HTTPError(req.full_url, page_code, "x", {}, io.BytesIO(b""))
                return Resp(body)
            return o
        base = "https://www.kettleandcrayon.com"
        v = lambda o: S.verify_live(base, "toadstool-hollow", self.url, opener=o, sleep=lambda s: None)  # noqa: E731
        self.assertIsNone(v(opener_for()))
        self.assertIn("HTTP 404", v(opener_for(page_code=404)))
        self.assertIn("no Buy on Amazon link", v(opener_for(body=b"<html>coming soon</html>")))
        self.assertIn("shows no cover", v(opener_for(body=f'<a href="{self.url}">'.encode())))
        self.assertIn("cover", v(opener_for(img_code=404)))


# ------------------------------------------------------------ 6. robust move ----
class RobustMove(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.src, self.dst = os.path.join(self.d, "out.mp4"), os.path.join(self.d, "video.mp4")
        for p, b in ((self.src, b"new"), (self.dst, b"old")):
            with open(p, "wb") as f:
                f.write(b)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_a_brief_lock_is_waited_out(self):
        real, n = os.replace, {"i": 0}

        def flaky(a, b):
            n["i"] += 1
            if n["i"] <= 2:
                raise PermissionError(5, "Access is denied")
            return real(a, b)
        with mock.patch.object(VS.os, "replace", flaky):
            how = VS.robust_replace(self.src, self.dst, sleep=lambda s: None)
        self.assertEqual(how, "renamed after 2 retries")
        self.assertEqual(open(self.dst, "rb").read(), b"new")

    def test_rename_always_refused_falls_back_to_copy(self):
        with mock.patch.object(VS.os, "replace", side_effect=PermissionError(5, "Access is denied")):
            how = VS.robust_replace(self.src, self.dst, tries=2, sleep=lambda s: None)
        self.assertEqual(how, "copied over it")
        self.assertEqual(open(self.dst, "rb").read(), b"new")
        self.assertFalse(os.path.exists(self.dst + ".new"))

    def test_the_work_folder_is_beside_the_video_not_in_temp(self):
        # a file renamed in from %TEMP% keeps %TEMP%'s permissions (17 Nov: 10 videos the owner's session can't open)
        seen = {}

        def stop(prefix, dir=None):     # AK-130: the folder now comes from safe_tmp, not tempfile.mkdtemp
            seen.update(prefix=prefix, dir=dir)
            raise RuntimeError("stop here")
        with mock.patch.object(VS, "duration", return_value=5.0), \
                mock.patch.object(VS, "load_library", return_value=({}, [])), \
                mock.patch.object(VS.ST, "make_tmp_dir", side_effect=stop), \
                mock.patch.dict(VS.PLANS, {"closeup": VS.PLANS.get("closeup") or {"mood": "x"}}):
            with self.assertRaises(RuntimeError):
                VS.apply_sound(self.dst, "closeup")
        self.assertEqual(os.path.normcase(seen["dir"]), os.path.normcase(self.d))

    def test_nothing_works_raises(self):
        with mock.patch.object(VS.os, "replace", side_effect=PermissionError(5, "denied")), \
                mock.patch.object(VS.shutil, "copyfile", side_effect=PermissionError(5, "denied")):
            with self.assertRaises(PermissionError):
                VS.robust_replace(self.src, self.dst, tries=1, sleep=lambda s: None)


if __name__ == "__main__":
    unittest.main()
