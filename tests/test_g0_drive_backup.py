"""AK-63 Drive backup: the honest-report logic, with a fake rclone (no network, no Google)."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "agents"))
import g0_drive_backup as g  # noqa: E402

FAKE_EXE = sys.executable  # exists on disk; every call goes through the patched _run


def _state(root):
    return json.loads((root / "data" / "state" / "g0_drive_backup.json").read_text(encoding="utf-8"))


def _needs(root):
    return json.loads((root / "data" / "needs" / "g0_drive_backup.json").read_text(encoding="utf-8"))


def fake(tc, root, *, remotes=f"{g.REMOTE}:\n", sync_code=0, log_lines=(), about=None, size=None,
         email=g.DEFAULT_EXPECT_EMAIL):
    calls = []
    tc._orig_email = getattr(tc, "_orig_email", g.drive_email)
    g.drive_email = lambda *a, **k: email
    conf = Path(root) / "rclone.conf"
    conf.write_text("".join(f"[{r.rstrip(':')}]\ntype = drive\ntoken = {{\"x\":1}}\n" for r in remotes.split()),
                    encoding="utf-8")
    tc._env = getattr(tc, "_env", os.environ.get("RCLONE_CONFIG"))
    os.environ["RCLONE_CONFIG"] = str(conf)

    def run(args, timeout=600):
        calls.append(args)
        if args[1] == "listremotes":
            return 0, remotes, ""
        if args[1] == "about":
            return (0, json.dumps(about), "") if about is not None else (1, "", "boom")
        if args[1] == "sync":
            Path(args[args.index("--log-file") + 1]).write_text("\n".join(log_lines), encoding="utf-8")
            return sync_code, "", "" if sync_code == 0 else "Failed to sync: bad"
        if args[1] == "size":
            return (0, json.dumps(size), "") if size is not None else (0, "not json", "")
        return 1, "", "unexpected"
    tc._orig = getattr(tc, "_orig", g._run)
    g._run = run
    return calls


STATS = json.dumps({"level": "notice", "msg": "stats", "stats": {"transfers": 12, "bytes": 3000, "checks": 40, "errors": 0}})


class DriveBackup(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.tmp = Path(self._d.name)

    def tearDown(self):
        if hasattr(self, "_orig"):
            g._run = self._orig
        if hasattr(self, "_orig_email"):
            g.drive_email = self._orig_email
        if hasattr(self, "_env"):
            if self._env is None:
                os.environ.pop("RCLONE_CONFIG", None)
            else:
                os.environ["RCLONE_CONFIG"] = self._env
        self._d.cleanup()

    def test_ok_run_reports_live_with_numbers(self):
        tmp_path = self.tmp
        calls = fake(self, tmp_path, log_lines=["garbage", STATS],
                     about={"total": 15 * 1024**3, "free": 10 * 1024**3}, size={"count": 900, "bytes": 1800000000})
        assert g.run(tmp_path, FAKE_EXE) == 0
        s = _state(tmp_path)
        assert s["status"] == "LIVE" and s["last_result"] == "OK" and s["honesty"] == "live"
        assert s["metrics"]["files_uploaded"] == 12 and s["metrics"]["backup_files"] == 900
        assert "schedule" in s["trigger"] or "03:00" in s["trigger"]
        assert _needs(tmp_path) == []
        sync = next(c for c in calls if c[1] == "sync")
        assert "--backup-dir" in sync and sync[sync.index("--transfers") + 1] == "2"
        assert sync[sync.index("--checkers") + 1] == "4"
        assert "OK exit=0" in (tmp_path / "out" / "drive_backup.log").read_text(encoding="utf-8")

    def test_excludes_never_drop_secrets_books_or_git(self):
        ex = " ".join(g.EXCLUDES)
        for must_keep in (".env", ".git", "data/", "out/*.pdf", ".claude/settings", ".claude/**", "*.pdf", "*.png"):
            assert must_keep not in ex.replace("out/drive_", "")

    def test_not_connected_is_waiting_with_one_click_need(self):
        tmp_path = self.tmp
        calls = fake(self, tmp_path, remotes="")
        assert g.run(tmp_path, FAKE_EXE) == 0
        assert _state(tmp_path)["status"] == "WAITING"
        assert _state(tmp_path)["honesty"] == "not yet checked"
        assert _needs(tmp_path)[0]["id"] == "g0_drive_backup-connect-drive"
        assert not any(c[1] == "sync" for c in calls)

    def test_wrong_account_refuses_and_writes_nothing(self):
        calls = fake(self, self.tmp, email="someone.personal@gmail.com", about={"total": 1, "free": 1})
        self.assertEqual(g.run(self.tmp, FAKE_EXE), 3)
        self.assertFalse(any(c[1] in ("sync", "copy", "move", "mkdir") for c in calls))
        self.assertEqual([n["id"] for n in _needs(self.tmp)], ["g0_drive_backup-wrong-account"])
        s = _state(self.tmp)
        self.assertIn("REFUSED", s["reason"]); self.assertEqual(s["last_result"], "FAILED")
        dump = json.dumps(s) + json.dumps(_needs(self.tmp)) + (self.tmp / "out" / "drive_backup.log").read_text()
        self.assertNotIn("someone.personal", dump)          # never echo the other account's address

    def test_unverifiable_account_refuses(self):
        calls = fake(self, self.tmp, email=None)
        self.assertEqual(g.run(self.tmp, FAKE_EXE), 3)
        self.assertFalse(any(c[1] == "sync" for c in calls))
        self.assertIn("could not be checked", _state(self.tmp)["reason"])

    def test_expected_email_from_env_and_case(self):
        (self.tmp / ".env").write_text("DRIVE_BACKUP_EXPECT_EMAIL = Other@Example.com\n", encoding="utf-8")
        self.assertEqual(g.expected_email(self.tmp), "other@example.com")
        calls = fake(self, self.tmp, email=g.DEFAULT_EXPECT_EMAIL)
        self.assertEqual(g.run(self.tmp, FAKE_EXE), 3)       # default account no longer accepted
        self.assertFalse(any(c[1] == "sync" for c in calls))

    def test_access_token_read_only_from_own_section(self):
        conf = self.tmp / "c.conf"
        conf.write_text('[kdpdrive]\ntoken = {"access_token":"old"}\n'
                        f'[{g.REMOTE}]\ntype = drive\ntoken = {{"access_token":"new"}}\n', encoding="utf-8")
        self.assertEqual(g.remote_access_token(conf), "new")
        conf.write_text(f"[{g.REMOTE}]\ntoken = not-json\n", encoding="utf-8")
        self.assertIsNone(g.remote_access_token(conf))
        self.assertIsNone(g.remote_access_token(self.tmp / "missing"))

    def _old_remote(self, listing, old_email="personal.someone@gmail.com"):
        calls = fake(self, self.tmp, log_lines=[STATS], about={"total": 15 * 1024**3, "free": 10 * 1024**3},
                     size={"count": 1, "bytes": 1})
        g.drive_email = lambda rc, conf=None, remote=None: old_email if remote == g.OLD_REMOTE else g.DEFAULT_EXPECT_EMAIL
        conf = Path(os.environ["RCLONE_CONFIG"])
        conf.write_text(conf.read_text(encoding="utf-8") + f"[{g.OLD_REMOTE}]\ntype = drive\ntoken = {{}}\n",
                        encoding="utf-8")
        inner = g._run

        def run(args, timeout=600):
            if args[1] == "lsf":
                calls.append(args)
                return 0, listing, ""
            return inner(args, timeout)
        g._run = run
        return calls

    def test_old_personal_copy_card_until_folder_gone(self):
        calls = self._old_remote("KettleAndCrayon-backup/\nOther/\n")
        g.run(self.tmp, FAKE_EXE)
        self.assertIn("g0_drive_backup-old-personal-copy", [n["id"] for n in _needs(self.tmp)])
        self.assertIn("Delete forever", _needs(self.tmp)[0]["where"])
        old = [c for c in calls if any(str(a).startswith(g.OLD_REMOTE + ":") for a in c)]
        self.assertTrue(old and all(c[1] == "lsf" for c in old))   # old remote: listed only, never written
        calls = self._old_remote("Other/\n")
        g.run(self.tmp, FAKE_EXE)
        self.assertEqual(_needs(self.tmp), [])

    def test_old_remote_on_same_business_account_gives_no_card(self):
        # 2026-11-13: kdpdrive turned out to be kettleandcrayon too; a "delete from personal Drive" card was wrong
        self._old_remote("KettleAndCrayon-backup/\n", old_email=g.DEFAULT_EXPECT_EMAIL)
        g.run(self.tmp, FAKE_EXE)
        self.assertEqual(_needs(self.tmp), [])
        self._old_remote("KettleAndCrayon-backup/\n", old_email=None)     # unverifiable: no card either
        g.run(self.tmp, FAKE_EXE)
        self.assertEqual(_needs(self.tmp), [])

    def test_no_old_remote_no_card_no_listing(self):
        calls = fake(self, self.tmp, log_lines=[STATS], about={"total": 1, "free": 10 * 1024**3}, size={"count": 1, "bytes": 1})
        g.run(self.tmp, FAKE_EXE)
        self.assertEqual(_needs(self.tmp), [])
        self.assertFalse(any(c[1] == "lsf" and c[-1] != f"{g.DEST}/old" for c in calls))   # only the 14-day prune lists

    def test_similar_remote_name_does_not_count_as_connected(self):
        tmp_path = self.tmp
        fake(self, tmp_path, remotes=f"{g.REMOTE}2:\nother:\n")
        g.run(tmp_path, FAKE_EXE)
        assert _state(tmp_path)["status"] == "WAITING"

    def test_failed_sync_is_reported_not_hidden(self):
        tmp_path = self.tmp
        err = json.dumps({"level": "error", "object": "out/book.pdf", "msg": "quota exceeded"})
        fake(self, tmp_path, sync_code=7, log_lines=[err, STATS], about=None, size=None)
        assert g.run(tmp_path, FAKE_EXE) == 1
        s = _state(tmp_path)
        assert s["last_result"] == "FAILED" and "FAILED" in s["reason"] and "quota" in s["reason"]
        assert _needs(tmp_path)[0]["id"] == "g0_drive_backup-failed"
        assert "FAILED exit=7" in (tmp_path / "out" / "drive_backup.log").read_text(encoding="utf-8")

    def test_failed_sync_with_empty_log_still_has_a_reason(self):
        tmp_path = self.tmp
        fake(self, tmp_path, sync_code=1, log_lines=[])
        assert g.run(tmp_path, FAKE_EXE) == 1
        assert "Failed to sync" in _state(tmp_path)["reason"]

    def test_low_space_puts_up_a_card_and_deletes_nothing(self):
        tmp_path = self.tmp
        calls = fake(self, tmp_path, log_lines=[STATS], about={"total": 15 * 1024**3, "free": 500 * 1024**2},
                     size={"count": 1, "bytes": 1})
        g.run(tmp_path, FAKE_EXE)
        assert [n["id"] for n in _needs(tmp_path)] == ["g0_drive_backup-low-space"]
        assert not any(c[1] in ("delete", "purge", "rmdir", "rmdirs", "cleanup") for c in calls)

    def test_rclone_missing(self):
        tmp_path = self.tmp
        assert g.run(tmp_path, str(tmp_path / "nope.exe")) == 2
        assert _state(tmp_path)["status"] == "WAITING"

    def test_corrupt_previous_state_does_not_crash(self):
        tmp_path = self.tmp
        p = tmp_path / "data" / "state" / "g0_drive_backup.json"
        p.parent.mkdir(parents=True)
        p.write_text("{not json", encoding="utf-8")
        fake(self, tmp_path, remotes="")
        g.run(tmp_path, FAKE_EXE)
        assert _state(tmp_path)["status"] == "WAITING"

    def test_main_root_from_worktree(self):
        wt = Path(os.sep.join(["C:", "x", "kdp-business", ".claude", "worktrees", "drive-backup-5806c1"]))
        assert g.main_root(wt) == Path(os.sep.join(["C:", "x", "kdp-business"]))
        assert g.main_root(Path("C:/x/kdp-business")) == Path("C:/x/kdp-business")

    def test_last_stats_and_errors_ignore_junk(self):
        assert g.last_stats("x\n{bad\n[]\n") == {}
        assert g.error_lines('{"level":"error","object":"a","msg":"b"}\nnope') == ["a: b"]


    def test_remote_without_token_is_not_connected(self):
        conf = self.tmp / "c.conf"
        conf.write_text(f"[{g.REMOTE}]\ntype = drive\nscope = drive.file\n[kdpdrive]\ntoken = x\n", encoding="utf-8")
        self.assertFalse(g.is_connected("x", conf))          # the old personal-account remote doesn't count
        self.assertFalse(g.is_connected("x", self.tmp / "missing.conf"))
        conf.write_text(f"[{g.REMOTE}]\ntoken = {{}}\n", encoding="utf-8")
        self.assertTrue(g.is_connected("x", conf))

    def test_drive_api_off_gives_the_enable_card(self):
        tmp_path = self.tmp
        err = json.dumps({"level": "critical", "msg": "couldn't find root directory ID: googleapi: Error 403: "
                          "Google Drive API has not been used in project 1 before or it is disabled."})
        fake(self, tmp_path, sync_code=1, log_lines=[err])
        self.assertEqual(g.run(tmp_path, FAKE_EXE), 1)
        self.assertEqual([n["id"] for n in _needs(tmp_path)], ["g0_drive_backup-enable-drive-api"])
        self.assertIn("switched off", _state(tmp_path)["reason"])


class SpaceRules(unittest.TestCase):
    """2026-12-17: videos and build-session copies are not backed up; old versions keep 14 days."""

    def test_excludes_videos_and_worktrees(self):
        a = g.sync_args(FAKE_EXE, Path("."), "2026-12-17_0300")
        ex = [a[i + 1] for i, x in enumerate(a) if x == "--exclude"]
        for e in (".claude/worktrees/**", "*.mp4", "*.mov", "*.webm"):
            self.assertIn(e, ex)

    def test_prune_only_dated_folders_past_14_days(self):
        import datetime as dt
        today = dt.date(2026, 12, 17)
        names = ["2026-11-12_0741/", "2026-12-03_0832/", "2026-12-02_0632", "2026-12-16_0300/",
                 "current/", "notes", "2026-13-01_0300/", "2026-11-01_bad/", "", "2026-11-01"]
        self.assertEqual(g.old_to_prune(names, today), ["2026-11-12_0741", "2026-12-02_0632"])
        self.assertEqual(g.old_to_prune([], today), [])

    def test_prune_failure_never_raises(self):
        orig = g._run
        g._run = lambda args, timeout=600: (1, "", "boom")
        try:
            import datetime as dt
            self.assertEqual(g.prune_old(FAKE_EXE, dt.date(2026, 12, 17)), [])
        finally:
            g._run = orig


if __name__ == "__main__":
    unittest.main()
