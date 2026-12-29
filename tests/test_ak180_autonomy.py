"""AK-180 autonomy hardening: oversize media, the loop owner, the daily canary, P1 rewrites, the cap rule.

Run from tests/:  python -m unittest test_ak180_autonomy
"""
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools" / "agents"))
sys.path.insert(0, str(HERE.parent / "tools"))

import g6_brand_site as B          # noqa: E402
import g6_canary as K              # noqa: E402
import g6_content_writer_ai as W   # noqa: E402
import g6_creative_director as D   # noqa: E402
import g6_golive as G              # noqa: E402
import g6_loop_owner as LO         # noqa: E402

NOW = dt.datetime(2026, 12, 8, 11, 15, tzinfo=dt.timezone.utc)      # 06:15 Toronto, 8 Dec


class R:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


class OversizeMedia(unittest.TestCase):
    """1 Dec - 7 Dec: two ~30 MB calm videos (over Cloudflare's 25 MiB per-file limit) failed every deploy."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def big(self, name, size=B.MAX_ASSET_BYTES + 10):
        p = self.d / name
        with open(p, "wb") as f:
            f.truncate(size)
        return str(p)

    def test_small_file_untouched(self):
        p = self.big("a.mp4", 1000)
        self.assertIsNone(B.fit_asset(p, runner=lambda *a, **k: self.fail("no encode for a small file")))

    def test_oversize_video_is_reencoded_to_fit(self):
        p = self.big("a.mp4")

        def runner(cmd, **kw):
            if "ffprobe" in os.path.basename(cmd[0]).lower():
                return R(0, "30.0\n")
            with open(cmd[-1], "wb") as f:
                f.write(b"x" * 1000)
            return R(0)
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            self.skipTest("ffmpeg/ffprobe not on PATH")
        self.assertIsNone(B.fit_asset(p, runner=runner))
        self.assertEqual(os.path.getsize(p), 1000)

    def test_unfittable_file_is_left_out_alone_with_a_reason(self):
        p = self.big("a.jpg")
        why = B.fit_asset(p, runner=lambda *a, **k: R(1))
        self.assertIn("25 MiB", why)
        self.assertFalse(os.path.exists(p))

    def test_failed_reencode_leaves_the_file_out(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not on PATH")
        p = self.big("a.mp4")
        self.assertIn("could not", B.fit_asset(p, runner=lambda *a, **k: R(1, "", "boom")))
        self.assertFalse(os.path.exists(p))

    def test_fitted_copy_is_cached(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not on PATH")
        src = self.big("src.mp4")
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            if "ffprobe" in os.path.basename(cmd[0]).lower():
                return R(0, "30.0")
            with open(cmd[-1], "wb") as f:
                f.write(b"y" * 500)
            return R(0)
        for i in range(2):
            dst = str(self.d / f"dst{i}.mp4")
            shutil.copyfile(src, dst)
            self.assertIsNone(B.fit_cached(src, dst, str(self.d / "cache"), runner=runner))
            self.assertEqual(os.path.getsize(dst), 500)
        self.assertEqual(sum(1 for c in calls if "ffmpeg" in os.path.basename(c[0]).lower()
                             and "ffprobe" not in os.path.basename(c[0]).lower()), 1)


class LoopOwnerRules(unittest.TestCase):
    def test_standing_rules(self):
        ids = [r["id"] for r in LO.STANDING_RULES]
        self.assertEqual(ids[0], "money")
        for k in ("brand_look", "ai_advice", "ai_outage", "post_daily", "one_file"):
            self.assertIn(k, ids)
        self.assertEqual(LO.resolve("format_cap_vs_empty_day")["rule"], "post_daily")
        self.assertEqual(LO.resolve("look_note_vs_post")["rule"], "ai_advice")
        self.assertEqual(LO.resolve("something new")["rule"], "post_daily")
        self.assertFalse(LO.cap_may_empty_slot())

    def test_cap_never_drops_a_requested_slot(self):
        vids = [{"variant_id": f"v{i}", "type": "video_bloom", "template": "bloom", "platforms": ["tiktok"],
                 "design_ids": [f"d{i}"]} for i in range(3)]
        queues = {"tiktok": list(vids)}
        want = [{"platform": "tiktok", "date": f"2026-12-0{i + 1}"} for i in range(3)]
        report = {}
        got = D._fill_slots(want, queues, {}, {}, 0.35, 0, dt.date(2026, 12, 1), report)
        self.assertEqual(len(got), 3)          # 100% one format, but every day keeps its post
        self.assertFalse(report.get("unfilled"))


class WriterPriority(unittest.TestCase):
    def test_due_within_two_days_is_p1(self):
        now = dt.datetime(2026, 12, 8, 15, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(W.job_priority({"date": "2026-12-09"}, now), 1)
        self.assertEqual(W.job_priority({"date": "2026-12-10"}, now), 1)
        self.assertEqual(W.job_priority({"date": "2026-12-14"}, now), 2)
        self.assertEqual(W.job_priority({"date": "soon"}, now), 2)


def write(p: Path, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(obj, list) and p.suffix == ".jsonl":
        p.write_text("".join(json.dumps(x) + "\n" for x in obj), encoding="utf-8")
    else:
        p.write_text(json.dumps(obj), encoding="utf-8")


class Fixture(unittest.TestCase):
    """One live book with pins; a ledger; reviewer verdicts."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.saved = G.latest_verdicts
        self.verdicts = {}
        G.latest_verdicts = lambda root: self.verdicts
        import brand_palette as BP
        self.mdir = self.root / "out" / "bk" / "marketing"
        assets = [{"variant_id": f"bk:pin:{i}", "type": "pinterest_pin", "look": BP.LOOK,
                   "fill_look": getattr(BP, "FILL_LOOK", None), "path": f"pins/p{i}.jpg"} for i in range(4)]
        write(self.mdir / "manifest.json", {"book": {"slug": "bk", "title": "Book"}, "assets": assets})
        write(self.root / "out" / "bk" / "live.json", {"live": True})
        write(self.root / "data" / "g6" / "post_ledger.jsonl", [])

    def tearDown(self):
        G.latest_verdicts = self.saved
        shutil.rmtree(self.root, ignore_errors=True)

    def posts(self, rows):
        write(self.mdir / "posts" / "posts.json", {"posts": rows})

    def pin(self, i, date, verdict="approve"):
        pid = f"bk:pinterest:{date}:{i:02d}"
        self.verdicts[pid] = {"verdict": verdict}
        return {"post_id": pid, "platform": "pinterest", "date": date, "asset_variant_id": f"bk:pin:{i}",
                "text": "words", "status": "ok"}


class LoopOwnerFill(Fixture):
    def test_coverage_finds_empty_days(self):
        self.posts([self.pin(0, "2026-12-09"), self.pin(1, "2026-12-12", verdict="revise")])
        cov = {r["date"]: r for r in LO.coverage(str(self.root), NOW, days=6)}
        self.assertFalse(cov["2026-12-09"]["empty"])
        self.assertTrue(cov["2026-12-10"]["empty"])
        self.assertTrue(cov["2026-12-12"]["empty"])      # only a held draft: nothing will go out

    def test_pull_forward_moves_the_furthest_approved_pin(self):
        self.posts([self.pin(0, "2026-12-09"), self.pin(1, "2026-12-14"), self.pin(2, "2026-12-20")])
        out = LO.fill(str(self.root), NOW, runner=lambda *a, **k: self.fail("no drafting needed"), days=2)
        moved = {f["post_id"]: f["to"] for f in out["filled"]}
        self.assertEqual(moved, {"bk:pinterest:2026-12-20:02": "2026-12-08", "bk:pinterest:2026-12-14:01": "2026-12-10"})
        doc = json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))
        p2 = next(p for p in doc["posts"] if p["post_id"].endswith(":02"))
        self.assertEqual((p2["date"], p2["moved_by"], p2["moved_from"]), ("2026-12-08", "AK-180", "2026-12-20"))
        self.assertTrue((self.root / "data" / "g6" / "loop_owner.json").exists())

    def test_old_look_or_unapproved_pin_never_moves(self):
        p = self.pin(3, "2026-12-15")
        man = json.loads((self.mdir / "manifest.json").read_text(encoding="utf-8"))
        man["assets"][3]["look"] = "old"
        write(self.mdir / "manifest.json", man)
        self.posts([self.pin(0, "2026-12-09"), p, self.pin(1, "2026-12-16", verdict="revise")])
        seen = []
        out = LO.fill(str(self.root), NOW, runner=lambda cmd, **k: seen.append(cmd) or R(1, "no brief"), days=1)
        self.assertFalse(out["filled"])
        self.assertTrue(seen)              # it went on to fallback b, the fresh-pin draft
        self.assertTrue(out["unfilled"])
        self.assertFalse(out["ok"])

    def test_dry_run_writes_nothing(self):
        self.posts([self.pin(0, "2026-12-14")])
        before = (self.mdir / "posts" / "posts.json").read_text(encoding="utf-8")
        out = LO.fill(str(self.root), NOW, dry_run=True, days=1)
        self.assertTrue(out["filled"][0]["dry_run"])
        self.assertEqual(before, (self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))
        self.assertFalse((self.root / "data" / "g6" / "loop_owner.json").exists())

    def test_fresh_clip_when_video_slots_ran_out(self):
        write(self.root / "data" / "g6" / "replan.json", {"books": [{"book": "bk", "weeks": [{"unfilled": [
            {"platform": "tiktok", "date": "2026-12-09",
             "why": "no tiktok asset left that isn't already planned or posted there"}]}]}]})
        self.posts([])
        self.assertEqual(LO.video_short(str(self.root), dt.date(2026, 12, 8)), ["bk"])
        calls = []
        books = LO.live_books(str(self.root))
        out = LO.fresh_clip(str(self.root), books, dt.date(2026, 12, 8),
                            runner=lambda cmd, **k: calls.append(cmd) or R(0), budget={"renders": 0})
        self.assertTrue(any("g6_bloom_video.py" in str(c) for c in calls[0]))
        self.assertFalse(out["ok"])        # the stub made nothing: said, retried next run
        busy = LO.fresh_clip(str(self.root), books, dt.date(2026, 12, 8), runner=None, budget={"renders": 1})
        self.assertIn("already rendered", busy["why"])


class Canary(Fixture):
    def ledger(self, rows):
        write(self.root / "data" / "g6" / "post_ledger.jsonl", rows)

    def test_yesterday_counts_expired_even_if_replanned(self):
        self.ledger([
            {"post_id": "a", "event": "planned", "due_at": "2026-12-07T14:00:00Z", "at": "x"},
            {"post_id": "a", "event": "expired", "at": "y"},
            {"post_id": "a", "event": "planned", "due_at": "2026-12-08T14:00:00Z", "at": "z"},
            {"post_id": "b", "event": "planned", "due_at": "2026-12-07T17:00:00Z", "at": "x"},
            {"post_id": "b", "event": "sending", "at": "x"},
            {"post_id": "b", "event": "scheduled", "at": "x"},
            {"post_id": "b", "event": "sent", "at": "x"},
        ])
        o = K.day_outcome(str(self.root), dt.date(2026, 12, 7))
        self.assertEqual((o["sent"], o["expired"]), (1, 1))

    def test_scheduled_but_never_confirmed_is_not_sent(self):
        # the canary once said 6 sent on 12 Dec when only 4 were confirmed: scheduled is not sent
        self.ledger([
            {"post_id": "b", "event": "planned", "due_at": "2026-12-07T17:00:00Z", "at": "x"},
            {"post_id": "b", "event": "scheduled", "at": "x"},
            {"post_id": "c", "event": "planned", "due_at": "2026-12-07T18:00:00Z", "at": "x"},
            {"post_id": "c", "event": "released", "at": "x"},
            {"post_id": "d", "event": "planned", "due_at": "2026-12-07T19:00:00Z", "at": "x"},
            {"post_id": "d", "event": "scheduled", "at": "x"},
            {"post_id": "d", "event": "sent", "at": "x"},
        ])
        o = K.day_outcome(str(self.root), dt.date(2026, 12, 7))
        self.assertEqual((o["sent"], o["scheduled_unconfirmed"]), (1, 2))
        self.assertEqual(o["sent_ids"], ["d"])

    def test_only_scheduled_day_does_not_pass(self):
        self.ledger([{"post_id": "b", "event": "planned", "due_at": "2026-12-07T17:00:00Z", "at": "x"},
                     {"post_id": "b", "event": "scheduled", "at": "x"}])
        rec = K.run(str(self.root), NOW, publishers=object(),
                    media_fn=lambda *a, **k: {"ok": True, "deployed": "ok"},
                    owner_fill=lambda *a, **k: {"ok": True, "filled": []},
                    jira=lambda t, x: ("AK-999", None))
        self.assertEqual(rec["sent"], 0)
        self.assertNotEqual(rec["verdict"], "pass")

    def test_pass_writes_state_and_history(self):
        self.ledger([{"post_id": "b", "event": "planned", "due_at": "2026-12-07T17:00:00Z", "at": "x"},
                     {"post_id": "b", "event": "scheduled", "at": "x"},
                     {"post_id": "b", "event": "sent", "at": "x"}])
        rec = K.run(str(self.root), NOW, media_fn=lambda *a, **k: self.fail("no fallback on a pass"))
        self.assertEqual(rec["verdict"], "pass")
        st = json.loads((self.root / "data" / "state" / "g6_canary.json").read_text(encoding="utf-8"))
        self.assertEqual(st["metrics"]["yesterday_ok"], 1)
        self.assertEqual(json.loads((self.root / "data" / "needs" / "g6_canary.json").read_text()), [])
        self.assertEqual(len(K.history(str(self.root))), 1)

    def test_fail_applies_fallback_and_only_tickets_when_it_fails_too(self):
        self.ledger([{"post_id": "a", "event": "planned", "due_at": "2026-12-07T14:00:00Z", "at": "x"},
                     {"post_id": "a", "event": "expired", "at": "y"}])
        good = dict(publishers=object(), media_fn=lambda *a, **k: {"ok": True, "deployed": "ok"},
                    owner_fill=lambda *a, **k: {"ok": True, "filled": [{"how": "pull_forward"}]})
        tickets = []
        rec = K.run(str(self.root), NOW, jira=lambda t, x: tickets.append(t) or ("AK-999", None), **good)
        # AK-196: an expired post is lost, so the day FAILS and is escalated even though the fallback worked
        self.assertEqual(rec["verdict"], "fail")
        self.assertEqual(len(tickets), 1)
        tickets.clear()
        (self.root / "data" / "state" / "g6_canary.json").unlink()      # a new day's escalation memory
        bad = dict(publishers=object(), media_fn=lambda *a, **k: {"ok": False, "deployed": "failed: x", "missing": [1]},
                   owner_fill=lambda *a, **k: {"ok": True, "filled": []})
        rec = K.run(str(self.root), NOW, jira=lambda t, x: tickets.append(t) or ("AK-999", None), **bad)
        self.assertEqual(rec["verdict"], "fail")
        self.assertEqual(len(tickets), 1)
        needs = json.loads((self.root / "data" / "needs" / "g6_canary.json").read_text(encoding="utf-8"))
        self.assertEqual(needs[0]["ticket"], "AK-999")
        K.run(str(self.root), NOW, jira=lambda t, x: tickets.append(t) or ("AK-1000", None), **bad)
        self.assertEqual(len(tickets), 1)      # one ticket a day at most
        hist = K.history(str(self.root))
        self.assertEqual([h["date"] for h in hist], ["2026-12-07"])     # one line per day, latest wins

    def test_dry_run_writes_nothing(self):
        self.ledger([])
        rec = K.run(str(self.root), NOW, dry_run=True, publishers=object(),
                    media_fn=lambda *a, **k: {"ok": True}, owner_fill=lambda *a, **k: {"ok": True})
        self.assertEqual(rec["verdict"], "fixed")
        self.assertFalse((self.root / "data" / "state" / "g6_canary.json").exists())

    def test_coordinator_not_running_is_a_problem(self):
        (self.root / "out").mkdir(exist_ok=True)
        (self.root / "out" / "marketing.log").write_text("--- 2026-12-05T12:30:00Z daily\n", encoding="utf-8")
        self.ledger([])
        c = K.check(str(self.root), NOW)
        self.assertFalse(c["coordinator_ran"])
        self.assertTrue(any("did not run" in p for p in c["problems"]))


if __name__ == "__main__":
    unittest.main()
