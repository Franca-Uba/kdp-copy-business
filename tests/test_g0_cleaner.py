"""AK-259 Cleaner: mostly files it must NOT touch. Temp folders and real git; no real caches, no real home."""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "agents"))
import g0_cleaner as g  # noqa: E402

NOW = dt.datetime(2026, 12, 27, 18, 0, tzinfo=dt.timezone.utc)      # a Sunday
OLD = (NOW - dt.timedelta(days=400)).timestamp()
IDLE_PS = "explorer.exe|c:\\windows\\explorer.exe|\n"


def git(cwd, *a):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True, capture_output=True)


class Base(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.home = Path(os.path.realpath(self._d.name))
        self.root = self.home / "biz"
        self.cuts = self.root / "out" / "book" / "marketing" / "video" / "cuts"
        self.cuts.mkdir(parents=True)
        (self.root / "data" / "g6").mkdir(parents=True)
        self.ledger([])
        self._ask, g.ASK_MIN_BYTES = g.ASK_MIN_BYTES, 1

    def tearDown(self):
        g.ASK_MIN_BYTES = self._ask
        self._d.cleanup()

    def c(self, now=NOW, dry=False, ps=IDLE_PS):
        c = g.Cleaner(self.root, self.home, now, dry)
        c.processes = lambda: ps
        c.task_text = lambda: "<tasks/>"
        c.ran = []
        return c

    def f(self, p, old=True, data="x" * 50):
        p = Path(p)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(data, encoding="utf-8")
        if old:
            os.utime(p, (OLD, OLD))
        return p

    def ledger(self, rows):
        base = {"schema": "g6.post_ledger/v1", "at": "2026-11-20T00:00:00Z"}
        (self.root / "data" / "g6" / "post_ledger.jsonl").write_text(
            "".join(json.dumps({**base, **r}) + "\n" for r in rows), encoding="utf-8")

    def post(self, pid, name, event="sent", sent="2026-11-20T00:00:00Z"):
        return [{"post_id": pid, "event": "planned", "asset_path": f"video\\cuts\\{name}"},
                {"post_id": pid, "event": event, "sent_at": sent}]

    def answer(self, nid, text="", done=True, at="2026-12-28T00:00:00Z"):
        p = self.root / "data" / "inbox" / "replies.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps({"need_id": nid, "at": at, "text": text, "done": done}) + "\n")

    def cards(self):
        return json.loads((self.root / "data" / "needs" / "g0_cleaner.json").read_text(encoding="utf-8"))


class Videos(Base):
    def test_only_a_confirmed_old_post_is_moved(self):
        rows = (self.post("a", "sent.mp4") + self.post("b", "sched.mp4", "scheduled") + self.post("c", "failed.mp4", "failed")
                + self.post("d", "fresh.mp4", sent="2026-12-26T00:00:00Z") + self.post("e", "both.mp4")
                + self.post("f", "both.mp4", "planned") + self.post("h", "replay.mp4"))
        self.ledger(rows)
        for n in ("sent", "sched", "failed", "fresh", "both", "replay", "draft"):
            self.f(self.cuts / f"{n}.mp4")
        self.f(self.cuts.parent / "source.mp4")
        self.f(self.root / "out/book/marketing/posts/posts.json", data=json.dumps(
            {"posts": [{"date": "2026-12-30", "asset_path": "video\\cuts\\replay.mp4"}]}))
        self.c().run()
        gone = {n for n in ("sent", "sched", "failed", "fresh", "both", "replay", "draft") if not (self.cuts / f"{n}.mp4").exists()}
        self.assertEqual(gone, {"sent"})
        self.assertTrue((self.cuts.parent / "source.mp4").exists())

    def test_damaged_posting_record_or_plan_moves_nothing(self):
        self.ledger(self.post("a", "sent.mp4"))
        self.f(self.cuts / "sent.mp4")
        lp = self.root / "data/g6/post_ledger.jsonl"
        good = lp.read_text()
        lp.write_text(good + "{broken\n")
        self.c().run()
        self.assertTrue((self.cuts / "sent.mp4").exists())
        lp.write_text(good)
        self.f(self.root / "out/book/marketing/posts/posts.json", data="{oops")
        self.c().run(force=True)
        self.assertTrue((self.cuts / "sent.mp4").exists())
        lp.unlink()
        self.c().run(force=True)
        self.assertTrue((self.cuts / "sent.mp4").exists())

    def test_dry_run_changes_nothing(self):
        self.ledger(self.post("a", "sent.mp4"))
        self.f(self.cuts / "sent.mp4")
        before = sorted(str(p) for p in self.home.rglob("*"))
        c = self.c(dry=True)
        c.run(force=True)
        self.assertEqual(len(c.moved), 1)
        self.assertEqual(before, sorted(str(p) for p in self.home.rglob("*")))


class Holding(Base):
    def hold_one(self):
        self.ledger(self.post("a", "sent.mp4"))
        self.f(self.cuts / "sent.mp4")
        self.c().run()
        return self.c().held()[0]

    def test_kept_14_days_then_removed(self):
        at = Path(self.hold_one()["at"])
        self.c(NOW + dt.timedelta(days=13, hours=23)).run()
        self.assertTrue(at.exists())
        self.c(NOW + dt.timedelta(days=14, hours=1)).run()
        self.assertFalse(at.exists())
        self.assertEqual(self.c().held(), [])

    def test_restore_puts_it_back_and_never_overwrites(self):
        it = self.hold_one()
        self.f(self.cuts / "sent.mp4", data="newer")
        self.assertIn("already exists", self.c().restore(it["id"]))
        self.assertEqual((self.cuts / "sent.mp4").read_text(), "newer")
        (self.cuts / "sent.mp4").unlink()
        self.assertIn("restored", self.c().restore(it["id"]))
        self.assertTrue((self.cuts / "sent.mp4").exists())

    def test_damaged_list_removes_nothing(self):
        at = Path(self.hold_one()["at"])
        (self.home / "Cleaner holding/manifest.json").write_text("{broken")
        with self.assertRaises(ValueError):
            self.c(NOW + dt.timedelta(days=30)).run()
        self.assertTrue(at.exists())

    def test_list_pointing_outside_holding_is_refused(self):
        self.hold_one()
        precious = self.f(self.home / "Documents/tax.pdf")
        m = self.home / "Cleaner holding/manifest.json"
        d = json.loads(m.read_text())
        d["items"].append({"id": "9-x", "name": "tax.pdf", "at": str(precious), "from": "x", "held_at": "2020-01-01T00:00:00Z"})
        d["items"].append({"id": "10-x", "name": "up", "at": str(self.home / "Cleaner holding" / ".." / "Documents"),
                           "from": "x", "held_at": "2020-01-01T00:00:00Z"})
        m.write_text(json.dumps(d))
        self.c().purge()
        self.assertTrue(precious.exists())


class Guard(Base):
    def test_refuses_private_data_links_and_anything_outside(self):
        c = self.c()
        dl = self.home / "Downloads"
        for p in ("files/prv/engine.py", "PRV_acceptance/x", "XX5_Bot/x", "PrivateApp.Install.msi", "PrivateIntel/x"):
            self.f(dl / p)
        for bad in ("files", "files/prv", "files/prv/engine.py", "PRV_acceptance", "XX5_Bot", "PrivateApp.Install.msi", "PrivateIntel"):
            with self.assertRaises(g.Refused, msg=bad):
                c.guard(dl / bad, self.home)
        for bad, inside in ((self.root / "data", self.home), (self.root, self.home), (self.home, self.home),
                            (dl / ".." / "biz", dl), (dl / "missing", dl)):
            with self.assertRaises(g.Refused, msg=str(bad)):
                c.guard(bad, inside)
        c.guard(self.f(dl / "setup.exe"), dl)          # and an ordinary file passes

    def test_refuses_a_junction(self):
        real = self.home / "real"
        real.mkdir()
        j = self.home / "Downloads" / "j"
        j.parent.mkdir()
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(j), str(real)], capture_output=True)
        if r.returncode:
            self.skipTest("cannot make a junction here")
        with self.assertRaises(g.Refused):
            self.c().guard(j, self.home)


class BuildFolders(Base):
    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("out/\n.env\ndata/\n")
        git(self.root, "init", "-b", "main")
        git(self.root, "add", ".gitignore")
        git(self.root, "commit", "-m", "x")
        self.wt = self.root / ".claude" / "worktrees"

    def make(self, name):
        git(self.root, "worktree", "add", str(self.wt / name), "-b", name)
        return self.wt / name

    def later(self, **k):
        return self.c(dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=20), **k)

    def test_only_finished_folders_move_and_the_branch_survives(self):
        done, unmerged, edited, unique, locked = (self.make(n) for n in ("done", "unmerged", "edited", "unique", "locked"))
        (done / "AGENTS.md").write_text("tool file")
        (unmerged / "new.py").write_text("work")
        git(unmerged, "add", ".")
        git(unmerged, "commit", "-m", "work")
        (edited / ".gitignore").write_text("changed")
        self.f(unique / "out" / "only-copy.png")
        git(self.root, "worktree", "lock", str(locked))
        c = self.later()
        c.run(force=True)
        self.assertEqual({p.name for p in self.wt.iterdir()}, {"unmerged", "edited", "unique", "locked"}, c.notes)
        git(self.root, "rev-parse", "--verify", "done")
        it = c.held()[0]
        self.assertIn("restored", c.restore(it["id"]))
        self.assertEqual(subprocess.run(["git", "status"], cwd=done, capture_output=True).returncode, 0)

    def test_recent_or_scheduled_or_unknown_tasks_stay(self):
        self.make("fresh")
        c = self.c(dt.datetime.now(dt.timezone.utc))
        self.assertEqual(c.worktrees(), [])
        for text in ("...\\worktrees\\fresh\\x.py", None):
            c = self.later()
            c.task_text = lambda t=text: t
            self.assertEqual(c.worktrees(), [])

    def test_removed_for_good_after_14_days(self):
        self.make("done")
        t = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=20)
        self.c(t).run(force=True)
        c = self.c(t + dt.timedelta(days=15))
        c.run()
        self.assertEqual(c.held(), [])
        git(self.root, "rev-parse", "--verify", "done")


class Asking(Base):
    def test_yes_moves_only_what_the_card_listed(self):
        a = self.f(self.home / "Downloads/old-setup.exe")
        self.f(self.home / "Downloads/new-setup.exe", old=False)
        self.f(self.home / "Downloads/thesis.docx")
        self.f(self.home / "Downloads/prv_installer.exe")
        self.c().run()
        card = self.cards()[0]
        self.assertIn("1 old installers", card["what"])
        later = self.f(self.home / "Downloads/other-old.exe")
        self.answer(card["id"])
        self.c(NOW + dt.timedelta(days=1)).run()
        self.assertFalse(a.exists())
        for n in ("new-setup.exe", "thesis.docx", "prv_installer.exe"):
            self.assertTrue((self.home / "Downloads" / n).exists(), n)
        self.assertTrue(later.exists())

    def test_each_question_is_its_own_card(self):
        self.f(self.home / "Old PC copy/photo.jpg")
        self.f(self.home / "Downloads/old-setup.exe")
        self.c().run()             # the dashboard folds cards that share a task into one
        self.assertEqual(len({c["task"] for c in self.cards()}), 2)

    def test_no_keeps_it_and_never_asks_again(self):
        a = self.f(self.home / "Old PC copy/photo.jpg")
        self.c().run()
        self.answer(self.cards()[0]["id"], "No")
        self.c(NOW + dt.timedelta(days=1)).run()
        self.c(NOW + dt.timedelta(days=60)).run(force=True)
        self.assertTrue(a.exists())
        self.assertEqual(self.cards(), [])

    def test_a_note_or_no_answer_moves_nothing(self):
        a = self.f(self.home / "Old PC copy/photo.jpg")
        self.c().run()
        self.answer(self.cards()[0]["id"], "what is in it?", done=False)
        self.c(NOW + dt.timedelta(days=30)).run(force=True)
        self.assertTrue(a.exists())
        self.assertEqual(len(self.cards()), 1)

    def test_yes_collected_by_the_desk_lead_still_counts(self):
        import owner_answers as fa
        a = self.f(self.home / "Old PC copy/photo.jpg")
        self.c().run()
        self.answer(self.cards()[0]["id"])
        fa.apply_to_files(self.root, "g0_cleaner", by="g0_desk_lead")
        self.assertEqual(self.cards(), [])
        self.c(NOW + dt.timedelta(days=1)).run()
        self.assertFalse(a.exists())

    def test_in_use_is_kept_and_tried_again(self):
        a = self.f(self.home / "Old PC copy/photo.jpg")
        self.c().run()
        self.answer(self.cards()[0]["id"])
        with open(a):
            self.c(NOW + dt.timedelta(days=1)).run()
            self.assertTrue(a.exists())
            self.assertEqual(self.c().held(), [])
        self.c(NOW + dt.timedelta(days=2)).run()
        self.assertFalse(a.exists())


class Tools(Base):
    def cleared(self, ps):
        self.f(self.home / ".local/bin/uv.exe")
        c, calls, orig = self.c(ps=ps), [], g._run
        g._run = lambda a, *k, **kw: (calls.append(a), (0, ""))[1]
        try:
            return c.caches(), calls
        finally:
            g._run = orig

    def test_waits_for_private_and_for_the_tool_itself(self):
        self.assertEqual(self.cleared(None)[0], [])
        self.assertEqual(self.cleared("python.exe|x|c:\\users\\f\\downloads\\files\\prv\\run.py"), ([], []))
        self.assertEqual(self.cleared("privateapp.exe|c:\\nt|"), ([], []))
        self.assertNotIn("uv", self.cleared("uvx.exe|c:\\x\\uvx.exe|uvx chroma")[0])
        done, calls = self.cleared(IDLE_PS)
        self.assertIn("uv", done)
        self.assertNotIn("--force", next(a for a in calls if "prune" in a))


if __name__ == "__main__":
    unittest.main()
