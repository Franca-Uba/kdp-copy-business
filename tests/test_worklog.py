"""Work & fixes log (AK-82), mostly broken input.

    python -m unittest tests/test_worklog.py -v
"""
import datetime as dt
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
import worklog as W  # noqa: E402
import dashboard as D  # noqa: E402

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 13, 20, 0, tzinfo=UTC)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "tools").mkdir()
        W._git_cache.clear()

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, **kw):
        kw.setdefault("commit", None)
        kw.setdefault("now", NOW)
        return W.add(self.root, **kw)


class Notes(Base):
    def test_add_then_update_by_id_latest_wins(self):
        a = self.add(what="Fixing the Pinterest video", status="doing", ticket="AK-72")
        self.add(what="Pinterest videos post again", why="Buffer refused links on video pins", status="done",
                 ticket="AK-72", note_id=a["id"], now=NOW + dt.timedelta(hours=2))
        notes, bad = W.load(self.root)
        self.assertEqual((len(notes), bad), (1, 0))
        self.assertEqual((notes[0]["status"], notes[0]["what"], notes[0]["_n"]), ("done", "Pinterest videos post again", 2))
        self.assertEqual(notes[0]["area"], "marketing")
        self.assertEqual(len(W.path_of(self.root).read_text(encoding="utf-8").splitlines()), 2, "append-only")

    def test_refusals_write_nothing(self):
        for kw, word in (({"what": " ", "status": "done"}, "empty"),
                         ({"what": "x", "status": "finished"}, "status"),
                         ({"what": "x", "status": "done", "ticket": "72"}, "ticket"),
                         ({"what": "x", "status": "done", "area": "everything"}, "area"),
                         ({"what": "x" * 400, "status": "done"}, "long"),
                         ({"what": "set api_key=abc123def456ghi", "status": "done"}, "key"),
                         ({"what": "ok", "why": "token sk-ant-REDACTED", "status": "done"}, "key")):
            with self.assertRaises(ValueError) as cm:
                self.add(**kw)
            self.assertIn(word, str(cm.exception))
        self.assertFalse(W.path_of(self.root).exists())
        self.assertEqual(W.main(["--root", str(self.root), "add", "--what", "password: hunter2222", "--status", "done"]), 2)

    def test_plain_long_words_and_paths_are_not_secrets(self):
        self.add(what="Moved tools/agents/g6_content_writer_ai_very_long_name_here.py checks", status="done")
        self.assertEqual(len(W.load(self.root)[0]), 1)

    def test_damaged_lines_are_skipped_and_counted(self):
        self.add(what="Good one", status="done")
        with W.path_of(self.root).open("a", encoding="utf-8") as f:
            f.write("{not json\n[1,2]\n\n" + json.dumps({"id": "a", "what": "", "status": "done", "at": "2026-11-13T00:00:00Z"}) + "\n"
                    + json.dumps({"id": "b", "what": "no time", "status": "done"}) + "\n"
                    + json.dumps({"id": "c", "what": "bad status", "status": "LIVE", "at": "2026-11-13T00:00:00Z"}) + "\n")
        notes, bad = W.load(self.root)
        self.assertEqual((len(notes), bad), (1, 5))

    def test_no_file_no_git_is_not_an_error(self):
        f = W.feed(self.root, None, NOW)
        self.assertEqual(f["items"], [])
        self.assertTrue(f["git_note"], "a folder that is not a git checkout says so instead of showing nothing silently")

    def test_stale_doing_and_jira_in_progress(self):
        self.add(what="Fixing backup", status="doing", ticket="AK-63", now=NOW - dt.timedelta(hours=60))
        jira = {"AK-63": {"summary": "Backup", "status": "In Progress"}, "AK-90": {"summary": "New marketing videos", "status": "In Progress"},
                "AK-1": {"summary": "Done thing", "status": "Done"}, "AK-2": "garbage"}
        f = W.feed(self.root, jira, NOW, use_git=False)
        doing = [i for i in f["items"] if i["status"] == "doing"]
        self.assertEqual(sorted(i["ticket"] for i in doing), ["AK-63", "AK-90"], "a noted ticket is not listed twice")
        self.assertTrue(next(i for i in doing if i["ticket"] == "AK-63")["stale"])
        self.assertEqual(next(i for i in doing if i["ticket"] == "AK-90")["kind"], "ticket")


class Git(Base):
    def git(self, *a):
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.com", "-c",
                        "commit.gpgsign=false", *a], check=True, capture_output=True)

    def merge(self, branch, msg):
        self.git("checkout", "-q", "-b", branch)
        (self.root / f"{branch}.txt").write_text("x", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", f"work on {branch}")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", msg, branch)

    def setUp(self):
        super().setUp()
        self.git("init", "-q", "-b", "main")
        (self.root / "a.txt").write_text("a", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "Agent state snapshot")

    def test_merge_without_note_shows_and_fails_check_until_noted(self):
        self.merge("m1", "Merge AK-72: Pinterest video pins without link from claude/ak-72-marketing-rethink")
        f = W.feed(self.root, None)
        self.assertEqual([(i["kind"], i["ticket"], i["what"]) for i in f["items"]],
                         [("merge", "AK-72", "Pinterest video pins without link")])
        far = W.utcnow() + dt.timedelta(hours=5)
        self.addCleanup(setattr, W, "TRACK_FROM", W.TRACK_FROM)
        W.TRACK_FROM = "2020-01-01T00:00:00Z"
        self.assertEqual(len(W.gaps(self.root, far)["unnoted"]), 1)
        W.add(self.root, what="Pinterest videos post again", status="done", ticket="AK-72")   # records HEAD itself
        W._git_cache.clear()
        f = W.feed(self.root, None)
        self.assertEqual([(i["kind"], i["what"]) for i in f["items"]], [("note", "Pinterest videos post again")])
        self.assertEqual(W.gaps(self.root, far)["unnoted"], [])
        self.assertEqual(W.main(["--root", str(self.root), "check"]), 0)

    def test_gaps_only_count_merges_after_tracking_started_and_past_the_grace(self):
        self.merge("m3", "Merge AK-90: new thing from claude/x")
        far = W.utcnow() + dt.timedelta(hours=5)
        orig = W.TRACK_FROM
        try:
            W.TRACK_FROM = "2020-01-01T00:00:00Z"
            self.assertEqual(W.gaps(self.root)["unnoted"], [], "inside the 2-hour grace nothing is reported")
            self.assertEqual([i["ticket"] for i in W.gaps(self.root, far)["unnoted"]], ["AK-90"])
            W.TRACK_FROM = W.iso(far)
            self.assertEqual(W.gaps(self.root, far)["unnoted"], [], "merges from before the rule started are history")
        finally:
            W.TRACK_FROM = orig

    def test_truth_auditor_reports_unnoted_merges_quiet_notes_and_no_git(self):
        sys.path.insert(0, str(HERE.parent / "tools" / "agents"))
        import g0_truth_auditor as ta
        self.merge("m4", "Merge AK-91: another thing from claude/y")
        W.add(self.root, what="Fixing the backup", status="doing", ticket="AK-63", commit=None,
              now=W.utcnow() - dt.timedelta(hours=60))
        orig = W.TRACK_FROM
        W.TRACK_FROM = "2020-01-01T00:00:00Z"
        try:
            a = ta.Audit(self.root, W.utcnow() + dt.timedelta(hours=5), 0, [], None, None, None)
            W._git_cache.clear()
            a.run_check("work_log", a.check_work_log)
            got = [(f["subject"], f["real"]) for f in a.findings if f["check"] == "work_log"]
            self.assertTrue(any("1 merge(s) have none" in r and "AK-91" in r for _, r in got), got)
            self.assertTrue(any(s == "AK-63" for s, _ in got), got)
            self.assertEqual(a.checks[-1]["status"], "fail")
        finally:
            W.TRACK_FROM = orig

    def test_snapshots_and_merges_of_main_are_noise(self):
        self.merge("m2", "Merge main into claude/x")
        rows, why = W.merges(self.root)
        self.assertEqual((rows, why), ([], None))

    def test_plain_subject(self):
        for raw, want in (("Merge AK-77 slice 4: post outcome checks from claude/ceo-agent-ca9b3c", "Post outcome checks"),
                          ("Merge claude/ak-80-usage-limit (AK-80 usage-limit breaker)", "AK-80 usage-limit breaker"),
                          ("HANDOVER: website is www", "HANDOVER: website is www")):
            self.assertEqual(W.plain_subject(raw), want)


class OnTheDashboard(Base):
    def s(self):
        return D.collect(self.root, allow_jira=False)

    def test_pages_render_with_no_log_a_damaged_log_and_a_full_one(self):
        for pg in D.RENDER:
            self.assertNotIn("hit an error", D.render(pg, self.s()))
        W.path_of(self.root).parent.mkdir(parents=True, exist_ok=True)
        W.path_of(self.root).write_bytes(b"\xff\xfe{{{\n")
        self.assertIn("damaged line", D.render("today", self.s()))
        W.path_of(self.root).unlink()
        W.add(self.root, what="Fixing <b>backup</b> & more", why='It "failed" last night', status="doing", ticket="AK-63", commit=None)
        W.add(self.root, what="Approve the new cover", status="waiting", area="books", commit=None)
        W.add(self.root, what="Old finished thing", status="done", area="cost", commit=None, now=W.utcnow() - dt.timedelta(days=5))
        html = D.render("today", self.s())
        self.assertIn("Fixing &lt;b&gt;backup&lt;/b&gt; &amp; more", html)
        self.assertNotIn("<b>backup</b>", html)
        self.assertIn("Being worked on · 1", html)
        self.assertRegex(html, r"Waiting on you · \d+", "the lane counts waiting notes plus open Needs-you cards")
        self.assertIn("Approve the new cover", html)
        self.assertIn("card(s) in Needs you", html)
        self.assertIn("Finished · 0", html, "a 5-day-old done note is folded away, not counted as recent")
        self.assertIn("1 earlier", html)
        self.assertIn("Approve the new cover", D.render("books", self.s()))
        self.assertNotIn("Approve the new cover", D.render("cost", self.s()))
        self.assertIn("Jira is not", html, "without live Jira the page says in-progress tickets are not being read")

    def test_feed_that_crashes_never_takes_the_page_down(self):
        orig = W.feed
        W.feed = lambda *a, **k: 1 / 0
        try:
            html = D.render("today", self.s())
        finally:
            W.feed = orig
        self.assertNotIn("hit an error", html)
        self.assertIn("work log cannot", html)


if __name__ == "__main__":
    unittest.main()
