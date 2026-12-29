"""AK-99 Seed Writer: research -> AI seeds -> code checks, against broken input.
The AI is always a fake here (no usage), and nothing calls Canopy."""
import datetime as dt
import functools
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools" / "agents"))
sys.path.insert(0, str(REPO / "tools"))
sys.path.insert(0, str(REPO / "tests"))
import g1_backlog as BL  # noqa: E402
import g1_seed_writer as SW  # noqa: E402

NOW = dt.datetime(2026, 11, 15, 14, 0, tzinfo=dt.timezone.utc)
PASS_EV = {"best_rank": 2181, "median_rank": 40000, "titles_at_viable_rank": 7, "titles_at_hit_rank": 5,
           "entrenched_incumbents": 1}
THEMES = [
    {"theme": "valentine", "score": 0.6, "status": "coming up", "moment": "Valentine's Day",
     "publish_by": "2026-12-20", "window_end": "2027-02-14", "feed_scout": True},
    {"theme": "spring", "score": 0.4, "status": "later", "moment": "Spring",
     "publish_by": "2027-01-25", "window_end": "2027-04-30", "feed_scout": False},
    {"theme": "winter", "score": 0.0, "status": "past publish-by", "publish_by": "2026-10-26",
     "window_end": "2026-12-21", "feed_scout": False},
]
SCOUT = [{"keyword": "valentine coloring book", "score": 1.25, "reasons": ["rising theme: valentine"]},
         {"keyword": "hearts coloring books f", "score": 1.1},
         {"keyword": "cozy coloring book coco wyo", "score": 0.9},
         {"keyword": "cat coloring book", "score": 0.8}]
MUSHROOM = {"keyword": "mushroom coloring book for adults", "theme": "mushroom", "evergreen": True,
            "title": "Toadstool Hollow", "subtitle": "Tiny Mushroom Houses - Bold and Easy Coloring Book for Adults",
            "summary": "One mossy hollow under an old oak where mushroom-cap houses sit side by side.",
            "differentiation": "Ranking mushroom books are botanical studies; this is one small village in bold lines."}

GOOD_SEED = {"keyword": "valentine coloring book for adults", "theme": "valentine", "evergreen": False,
             "title": "Love Notes and Teacups",
             "subtitle": "Cozy Valentine Tea Party Scenes - Bold and Easy Coloring Book for Adults",
             "summary": "One little tea room on Valentine's week where friends swap letters, bake heart biscuits "
                        "and decorate the windows, one table at a time.",
             "differentiation": "Ranking Valentine books are dense heart mandalas or kids' cartoons; this is one "
                                "cozy tea room with recurring tables and a resident cat, in bold low-detail lines.",
             "sources": ["trend:valentine", "scout:valentine coloring book"],
             "why": "Valentine's Day is in window (publish by 20 Dec) and the Scout ranks it first.",
             "text_ai_note": "Interior has no text beyond the title page."}
CAT_SEED = GOOD_SEED | {"keyword": "cat cafe coloring book for adults", "theme": "cats", "evergreen": True,
                        "title": "Whisker Lane Cafe",
                        "subtitle": "Cats in a Cozy Corner Cafe - Bold and Easy Coloring Book for Adults",
                        "summary": "One corner cafe where a family of cats naps on shelves, counters and window "
                                   "seats through a whole year of small moments.",
                        "differentiation": "Cat books that rank are busy zentangles; this keeps to one cafe with "
                                           "recurring cats, bold outlines and large open shapes.",
                        "sources": ["scout:cat coloring book"], "why": "Steady evergreen Scout demand for cats."}
GOOD_ANSWER = {"seeds": [GOOD_SEED, CAT_SEED],
               "skip": [{"keyword": "hearts coloring books f", "why": "truncated phrase",
                         "sources": ["scout:hearts coloring books f"]},
                        {"keyword": "cozy coloring book coco wyo", "why": "another artist's brand", "sources": []}],
               "note": "Valentine is the only in-window moment; cats are a steady evergreen."}


class FakeJob:
    """Stands in for ai_runtime.run_job. Applies the job's own check like the runtime does."""

    def __init__(self, *answers, status="ok", why=None):
        self.answers, self.status, self.why, self.calls = list(answers), status, why, []

    def __call__(self, root, agent_id, job_id, brief, task, schema, files=None, check=None, priority=None, **kw):
        self.calls.append({"agent_id": agent_id, "files": files, "task": task, "priority": priority, "brief": brief})
        if self.status != "ok":
            return {"status": self.status, "ok": False, "answer": None, "why": self.why or "fake " + self.status,
                    "model": "sonnet"}
        for f in (files or {}).values():
            assert os.path.exists(f), f
        if not self.answers:
            return {"status": "unavailable", "ok": False, "answer": None, "why": "fake: no more answers",
                    "model": "sonnet"}
        a = self.answers.pop(0)
        errs = list(check(a) or []) if check else []
        if errs and self.answers:
            a = self.answers.pop(0)
            errs = list(check(a) or [])
        if errs:
            return {"status": "unavailable", "ok": False, "answer": None, "why": "invalid twice: " + errs[0],
                    "model": "sonnet"}
        return {"status": "ok", "ok": True, "answer": a, "why": "", "model": "sonnet", "attempts": 1,
                "cost_usd": 0.03, "duration_ms": 9000}


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="seedw-"))
        self.w("data/trends/themes.json", {"themes": THEMES})
        self.w("data/scout/candidates.json", {"candidates": SCOUT})
        self.w("data/backlog_seeds.json", {"rules": "r", "seeds": [MUSHROOM]})
        self.w("data/g2/catalogue.jsonl", None, raw=json.dumps({"concept_id": "AK-C001", "title": "Cottagecore Kitchen",
                                                                "subtitle": "A Year of Cozy Scenes"}) + "\n")
        self.w("data/state/g7_outcome_sampler.json", {"titles": [{"title": "Cottagecore Kitchen", "days_live": 3,
                                                                  "copies_total": 0}]})
        self.w("data/performance/angle_scores.json", {"platforms": {"pinterest": {"angle": {
            "cosy_season": {"posts": 1, "verdict": "too early to tell"}}}}})
        self.db([("2026-11-08T04:00:59Z", "mushroom coloring book", "PASS", PASS_EV)])
        BL.run(self.root, now=NOW)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def w(self, name, obj, raw=None):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(raw if raw is not None else json.dumps(obj), encoding="utf-8")
        return p

    def db(self, rows):
        con = sqlite3.connect(self.root / "data" / "archive.db")
        con.execute("create table gate1_results (at text, keyword text, verdict text, requests_used int, "
                    "reasons text, evidence text)")
        con.executemany("insert into gate1_results values (?,?,?,?,?,?)",
                        [(at, kw, v, 9, json.dumps(["r"]), json.dumps(ev)) for at, kw, v, ev in rows])
        con.commit()
        con.close()

    def seeds(self):
        return json.loads((self.root / "data" / "backlog_seeds.json").read_text(encoding="utf-8"))

    def state(self):
        return json.loads((self.root / "data" / "state" / "g1_seed_writer.json").read_text(encoding="utf-8"))


class Happy(Base):
    def test_ai_seeds_written_grounded_and_locked_kept(self):
        job = FakeJob(GOOD_ANSWER)
        out = SW.run(self.root, now=NOW, job=job)
        self.assertEqual(out["result"], "OK", out)
        self.assertEqual(job.calls[0]["priority"], 2)                    # P2 daily work
        self.assertIn("digest.json", job.calls[0]["files"])
        doc = self.seeds()
        kws = [s["keyword"] for s in doc["seeds"]]
        self.assertEqual(kws[0], MUSHROOM["keyword"])                    # locked seed kept word for word
        self.assertEqual(doc["seeds"][0], MUSHROOM)
        self.assertIn(GOOD_SEED["keyword"], kws)
        self.assertEqual(len(doc["skip"]), 2)
        self.assertIn("digest_hash", doc)
        self.assertTrue((self.root / "data" / "backlog_seeds.prev.json").exists())
        st = self.state()
        self.assertEqual(st["last_result"], "OK")
        self.assertTrue(st["ai"] and st["uses_ai"])
        self.assertIn("trend:valentine", st["research_sources"])

    def test_backlog_uses_seeds_skip_and_research(self):
        SW.run(self.root, now=NOW, job=FakeJob(GOOD_ANSWER))
        b = BL.run(self.root, now=NOW)
        by = {c["keyword"]: c for c in b["candidates"] if c.get("keyword")}
        v = by["valentine coloring book for adults"]
        self.assertEqual(v["research"]["sources"], GOOD_SEED["sources"])
        self.assertEqual(by["hearts coloring books f"]["status"], "rejected")
        self.assertIn("Seed Writer", by["hearts coloring books f"]["status_reasons"][0])
        self.assertNotEqual(by.get("cat coloring book", {}).get("status"), "rejected")   # not skipped

    def test_unchanged_research_skips_the_ai(self):
        SW.run(self.root, now=NOW, job=FakeJob(GOOD_ANSWER))
        job = FakeJob(GOOD_ANSWER)
        out = SW.run(self.root, now=NOW + dt.timedelta(days=1), job=job)
        self.assertEqual(out["result"], "SKIPPED")
        self.assertEqual(job.calls, [])
        out = SW.run(self.root, now=NOW + dt.timedelta(days=SW.REFRESH_DAYS + 1), job=job)
        self.assertEqual(out["result"], "OK")                            # weekly refresh even if quiet

    def test_new_research_triggers_refresh(self):
        SW.run(self.root, now=NOW, job=FakeJob(GOOD_ANSWER))
        self.w("data/scout/candidates.json", {"candidates": SCOUT + [{"keyword": "frog coloring book", "score": 0.7}]})
        job = FakeJob(GOOD_ANSWER)
        self.assertEqual(SW.run(self.root, now=NOW + dt.timedelta(hours=2), job=job)["result"], "OK")
        self.assertEqual(len(job.calls), 1)


class Broken(Base):
    def test_ungrounded_sources_are_dropped(self):
        bad = GOOD_SEED | {"sources": ["trend:made-up-thing"]}
        only_own = CAT_SEED | {"sources": ["sales:Cottagecore Kitchen"]}
        out = SW.run(self.root, now=NOW, job=FakeJob({"seeds": [bad, only_own], "skip": [], "note": ""}))
        self.assertEqual(out["result"], "FAILED")
        self.assertEqual([s["keyword"] for s in self.seeds()["seeds"]], [MUSHROOM["keyword"]])   # file untouched

    def test_banned_wording_brand_unprintable_and_duplicate(self):
        seeds = [GOOD_SEED | {"summary": GOOD_SEED["summary"] + " Reduces stress and anxiety."},
                 CAT_SEED | {"title": "Coco Wyo Style Cats"},
                 GOOD_SEED | {"keyword": "valentine coloring book spiral bound"},
                 GOOD_SEED | {"keyword": "cottagecore kitchen coloring book", "title": "Cottagecore Kitchen",
                              "subtitle": "A Year of Cozy Scenes"},
                 CAT_SEED]
        out = SW.run(self.root, now=NOW, job=FakeJob({"seeds": seeds, "skip": [], "note": ""}))
        self.assertEqual(out["result"], "OK")
        kept = [s["keyword"] for s in self.seeds()["seeds"]]
        self.assertEqual(kept, [MUSHROOM["keyword"], CAT_SEED["keyword"]])
        dropped = " ".join(out["info"]["dropped"])
        for word in ("banned wording", "spiral", "near-duplicate"):
            self.assertIn(word, dropped)

    def test_dropped_seed_gets_one_fix_call_and_its_niche_is_never_skipped(self):
        """Live run 15 Nov: the Valentine seed said 'Amazon', was dropped, and its scout keywords were skipped."""
        amazon = GOOD_SEED | {"differentiation": GOOD_SEED["differentiation"] + " Ranking on Amazon today."}
        ans = {"seeds": [amazon, CAT_SEED], "note": "",
               "skip": [{"keyword": "valentine coloring book", "why": "duplicate of the seed", "sources": []}]}
        job = FakeJob(ans, {"seeds": [GOOD_SEED], "skip": [], "note": "fixed"})
        out = SW.run(self.root, now=NOW, job=job)
        self.assertEqual(out["result"], "OK")
        self.assertEqual(len(job.calls), 2)
        self.assertIn("fix.json", job.calls[1]["files"])
        kws = [s["keyword"] for s in self.seeds()["seeds"]]
        self.assertIn(GOOD_SEED["keyword"], kws)
        self.assertEqual(self.seeds()["skip"], [])                     # the Valentine niche is not skipped
        self.assertEqual(out["info"]["fix"]["kept"], 1)

    def test_failed_fix_call_keeps_the_good_seeds(self):
        amazon = GOOD_SEED | {"title": "Amazon Valentines"}
        job = FakeJob({"seeds": [amazon, CAT_SEED], "skip": [], "note": ""}, {"seeds": [amazon], "skip": [], "note": ""})
        out = SW.run(self.root, now=NOW, job=job)
        self.assertEqual(out["result"], "OK")
        self.assertEqual([s["keyword"] for s in self.seeds()["seeds"]], [MUSHROOM["keyword"], CAT_SEED["keyword"]])

    def test_model_cannot_rewrite_a_locked_seed(self):
        hijack = GOOD_SEED | {"keyword": "mushroom coloring book for adults", "title": "Shroom Party"}
        out = SW.run(self.root, now=NOW, job=FakeJob({"seeds": [hijack, CAT_SEED], "skip": [], "note": ""}))
        self.assertEqual(out["result"], "OK")
        self.assertEqual(self.seeds()["seeds"][0], MUSHROOM)
        self.assertIn("locked", " ".join(out["info"]["dropped"]))

    def test_skip_must_be_a_scout_keyword_and_never_a_seed(self):
        ans = {"seeds": [GOOD_SEED], "note": "",
               "skip": [{"keyword": "valentine coloring book for adults", "why": "x", "sources": []},
                        {"keyword": "something never scouted coloring book", "why": "x", "sources": []},
                        {"keyword": "", "why": ""}]}
        SW.run(self.root, now=NOW, job=FakeJob(ans))
        self.assertEqual(self.seeds()["skip"], [])

    def test_garbage_answers(self):
        for ans in ([], {"seeds": "lots"}, {"seeds": [None, 3, "x"], "skip": "no", "note": 5}):
            with self.subTest(ans=ans):
                out = SW.run(self.root, now=NOW, force=True, job=FakeJob(ans))
                self.assertEqual(out["result"], "FAILED")
                self.assertEqual(self.seeds()["seeds"], [MUSHROOM])

    def test_ai_off_or_deferred_keeps_old_seeds(self):
        for status in ("off", "deferred", "capped", "usage_limit"):
            out = SW.run(self.root, now=NOW, force=True, job=FakeJob(status=status))
            self.assertEqual(out["result"], "SKIPPED", status)
        out = SW.run(self.root, now=NOW, force=True,
                     job=FakeJob(status="unavailable", why="low memory: 146 MB available, a job needs 750 MB"))
        self.assertEqual(out["result"], "SKIPPED")                       # waiting for memory is not a failure
        out = SW.run(self.root, now=NOW, force=True, job=FakeJob(status="unavailable"))
        self.assertEqual(out["result"], "FAILED")
        self.assertEqual(self.seeds()["seeds"], [MUSHROOM])
        self.assertEqual(self.state()["last_result"], "FAILED")

    def test_missing_and_corrupt_research(self):
        for p in ("data/trends/themes.json", "data/scout/candidates.json", "data/archive.db"):
            (self.root / p).unlink()
        (self.root / "data" / "performance" / "angle_scores.json").write_text("{nope", encoding="utf-8")
        (self.root / "data" / "backlog_seeds.json").write_text("not json", encoding="utf-8")
        job = FakeJob(GOOD_ANSWER)
        out = SW.run(self.root, now=NOW, job=job)
        self.assertEqual(out["result"], "FAILED")
        self.assertIn("No research", out["reason"])
        self.assertEqual(job.calls, [])                                  # no AI call without research
        st = self.state()
        self.assertTrue(any("angle_scores" in w for w in st["warnings"]))

    def test_corrupt_seeds_file_is_replaced_safely(self):
        (self.root / "data" / "backlog_seeds.json").write_text("{broken", encoding="utf-8")
        out = SW.run(self.root, now=NOW, job=FakeJob(GOOD_ANSWER))
        self.assertEqual(out["result"], "OK")
        self.assertIn(GOOD_SEED["keyword"], [s["keyword"] for s in self.seeds()["seeds"]])


class ThroughRuntime(Base):
    """The real ai_runtime.run_job with a fake claude CLI: schema, file copy and usage log all wired."""

    def test_real_runtime_path(self):
        import ai_runtime as AI
        from test_ai_runtime import Fake, envelope
        (self.root / "data" / "ai_config.json").write_text(json.dumps(
            {"enabled": True, "min_gap_s": 0, "min_free_mb": 0, "min_commit_mb": 0, "ram_wait_s": 0}), encoding="utf-8")
        fake = Fake(envelope(GOOD_ANSWER))
        job = functools.partial(AI.run_job, runner=fake, exe=sys.executable,
                                mem=lambda: {"avail_mb": 9999, "commit_mb": 9999}, now=NOW)
        out = SW.run(self.root, now=NOW, job=job)
        self.assertEqual(out["result"], "OK", out)
        self.assertEqual(fake.calls[0]["files"], ["digest.json"])
        rows = AI.read_usage(str(self.root))[0]
        self.assertEqual(rows[-1]["agent_id"], "g1_seed_writer")


if __name__ == "__main__":
    unittest.main()
