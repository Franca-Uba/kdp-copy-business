"""AK-99 Concept Writer AI stage: the page plan drafted by AI from the top backlog seed, checked by G2,
the Devil's Advocate and the Differentiator, against broken input. The AI is always a fake (no usage)."""
import copy
import datetime as dt
import json
import sqlite3
import sys
import unittest

from test_g1_seed_writer import (CAT_SEED, GOOD_ANSWER, GOOD_SEED, NOW, PASS_EV, Base, FakeJob)  # noqa: F401

import g1_backlog as BL  # noqa: E402
import g1_seed_writer as SW  # noqa: E402
import g2_concept_ai as CA  # noqa: E402

ANIMALS = "rabbit hedgehog fox badger squirrel otter robin wren mouse deer owl duck lamb".split()
ACTIONS = "pouring stacking hanging folding carrying painting sweeping baking arranging wrapping tying".split()
PLACES = "porch window kitchen garden bakery parlour bookshop".split()
THINGS = ("teapot ribbon lantern basket quilt cupcake envelope candle wreath jam bunting "
          "kettle doily pinecone teacup bouquet scarf").split()


def page(i):
    return f"A {ANIMALS[i % 13]} {ACTIONS[i % 11]} a {THINGS[i % 17]} in the {PLACES[i % 7]}"


def plan(n=52, **kw):
    names = ["Morning Tea", "Letter Writing", "Baking Day", "Evening Party"]
    per = [n // 4 + (1 if k < n % 4 else 0) for k in range(4)]
    secs, i = [], 0
    for name, cnt in zip(names, per):
        secs.append({"name": name, "pages": [page(i + k) for k in range(cnt)]})
        i += cnt
    p = {"theme": "Love Notes and Teacups", "world": "One little tea room on Valentine's week, with friends at small tables.",
         "thread": "A ginger cat naps somewhere in every scene.", "audience": ["adults", "seniors"],
         "style": {"line_weight": "thick uniform outlines", "detail": "low to medium", "layout": "one scene per page"},
         "angle": ["narrative_thread", "bold_easy"], "sections": secs,
         "description": "Step into a cozy tea room on Valentine's week. 52 single-sided scenes in bold, easy lines.",
         "keyword_seeds": ["valentine coloring book for adults", "tea party coloring book"],
         "cover_scenes": ["a tea table with heart biscuits and a sleeping ginger cat"],
         "text_ai_note": "Interior has no text beyond the title page.",
         "why_this_plan": "The seed's Valentine window and the tea-room world."}
    p.update(kw)
    return p


class CBase(Base):
    def setUp(self):
        super().setUp()
        with open(self.root / "data" / "g2" / "catalogue.jsonl", "a", encoding="utf-8") as f:   # Book #2 in production
            f.write(json.dumps({"concept_id": "AK-C002", "title": "Toadstool Hollow", "subtitle": "Tiny Mushroom Houses"}) + "\n")
        SW.run(self.root, now=NOW, job=FakeJob(GOOD_ANSWER))
        BL.run(self.root, now=NOW)

    def plan_file(self, cid="valentine-coloring-book"):
        return self.root / "data" / "plans" / f"{cid}.json"

    def cstate(self):
        return json.loads((self.root / "data" / "state" / "g2_concept_ai.json").read_text(encoding="utf-8"))


class Happy(CBase):
    def test_draft_for_top_seeded_candidate_waits_for_gate1(self):
        job = FakeJob(plan())
        out = CA.run(self.root, now=NOW, job=job)
        self.assertEqual(out["result"], "OK", out)
        self.assertEqual(out["mode"], "draft")
        self.assertEqual(job.calls[0]["priority"], 2)
        pack = json.loads((self.root / "data" / "concept_ai" / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(pack["seed"]["keyword"], GOOD_SEED["keyword"])
        self.assertIn("Cottagecore Kitchen", pack["own_titles"])
        p = json.loads(self.plan_file().read_text(encoding="utf-8"))
        self.assertEqual(p["status"], "draft-waits-for-gate1")
        self.assertEqual(p["research_sources"], sorted(GOOD_SEED["sources"]))
        self.assertEqual(p["checks"]["g2_concept_writer"], "PASS")
        self.assertIn("verdict", p["checks"]["devils_advocate"])
        self.assertFalse(p["checks"]["differentiator"]["ran"])
        st = self.cstate()
        self.assertEqual(st["concept"]["research_sources"], sorted(GOOD_SEED["sources"]))
        self.assertTrue(st["ai"])
        self.assertIn(out["verifier"], ("PASS", "WARN", "FAIL"))   # ran (a temp root has no tests/ folder)
        # the plan is exactly what backlog_bridge accepts as --plan
        import backlog_bridge as BB
        b = json.loads((self.root / "data" / "backlog.json").read_text(encoding="utf-8"))
        cand = [c for c in b["candidates"] if c["id"] == "valentine-coloring-book"][0]
        BB.build_brief(cand, GOOD_SEED, p, "love-notes")

    def test_ready_candidate_first_and_differentiator_runs(self):
        con = sqlite3.connect(self.root / "data" / "archive.db")
        con.execute("insert into gate1_results values (?,?,?,?,?,?)",
                    ("2026-11-14T10:00:00Z", "cat cafe coloring book for adults", "PASS", 9, json.dumps(["ok"]),
                     json.dumps(PASS_EV)))
        con.execute("create table snapshots (sampled_at text, asin text, title text, subtitle text, bsr int, "
                    "rating real, ratings_count int, price real, source text)")
        con.commit()
        con.close()
        BL.run(self.root, now=NOW)
        cat = plan(theme="Whisker Lane Cafe")
        out = CA.run(self.root, now=NOW, job=FakeJob(cat))
        self.assertEqual(out["result"], "OK", out)
        self.assertEqual(out["mode"], "ready")
        p = json.loads(self.plan_file("cat-cafe-coloring-book").read_text(encoding="utf-8"))
        self.assertEqual(p["status"], "ready-for-factory")
        self.assertIn("gate1:cat cafe coloring book", p["research_sources"])
        # no competitor snapshots in this archive: the Differentiator says why instead of crashing
        self.assertFalse(p["checks"]["differentiator"]["ran"])
        self.assertIn("snapshots", p["checks"]["differentiator"]["why"])

    def test_invented_angle_is_cleaned_before_the_plan_is_kept(self):
        out = CA.run(self.root, now=NOW, job=FakeJob(plan(angle=["narrative_thread", "adult_valentine", "bold"])))
        self.assertEqual(out["result"], "OK", out)
        p = json.loads(self.plan_file().read_text(encoding="utf-8"))
        self.assertEqual(p["angle"], ["narrative_thread", "bold_easy"])
        self.assertEqual(p["theme_notes"], ["adult_valentine"])

    def test_current_plan_is_not_redrafted(self):
        CA.run(self.root, now=NOW, job=FakeJob(plan()))
        job = FakeJob(plan())
        out = CA.run(self.root, now=NOW + dt.timedelta(days=1), job=job)
        self.assertEqual(out["result"], "SKIPPED")
        self.assertEqual(job.calls, [])

    def test_daily_runs_the_whole_chain(self):
        logs = []
        rc = CA.daily(self.root, now=NOW + dt.timedelta(days=SW.REFRESH_DAYS + 1),
                      job=FakeJob(GOOD_ANSWER, plan()), log=logs.append)
        self.assertEqual(rc, 0, logs)
        self.assertEqual([l.split(" ")[1] for l in logs], ["Seed", "Backlog:", "Concept"])
        self.assertTrue(self.plan_file().exists())

    def pass_valentine(self, kw="valentines day coloring book for adults"):
        con = sqlite3.connect(self.root / "data" / "archive.db")
        con.execute("insert into gate1_results values (?,?,?,?,?,?)",
                    ("2026-11-16T20:00:00Z", kw, "PASS", 9, json.dumps(["ok"]), json.dumps(PASS_EV)))
        con.commit()
        con.close()
        BL.run(self.root, now=NOW)

    def test_ak97_draft_promoted_after_gate1_pass_without_ai(self):
        CA.run(self.root, now=NOW, job=FakeJob(plan()))                       # draft while waiting for Gate 1
        self.pass_valentine()                                                  # rephrased keyword, same niche
        job = FakeJob(plan())
        out = CA.run(self.root, now=NOW + dt.timedelta(hours=1), job=job)
        self.assertEqual(out["result"], "OK", out)
        self.assertEqual(job.calls, [])                                        # no AI usage spent
        p = json.loads(self.plan_file().read_text(encoding="utf-8"))
        self.assertEqual(p["status"], "ready-for-factory")
        self.assertIn("AK-97", p["_promoted"])
        self.assertIn("gate1:valentine coloring book", p["research_sources"])
        self.assertIn("verdict", p["checks"]["devils_advocate"])
        # and it is now current: a second run does nothing
        out2 = CA.run(self.root, now=NOW + dt.timedelta(hours=2), job=job)
        self.assertEqual((out2["result"], job.calls), ("SKIPPED", []))

    def test_ak97_changed_seed_is_redrafted_not_promoted(self):
        CA.run(self.root, now=NOW, job=FakeJob(plan()))
        old = json.loads(self.plan_file().read_text(encoding="utf-8"))
        old["_inputs_hash"] = "something-else"                                 # the seed moved on since the draft
        self.plan_file().write_text(json.dumps(old), encoding="utf-8")
        self.pass_valentine()
        job = FakeJob(plan())
        out = CA.run(self.root, now=NOW + dt.timedelta(hours=1), job=job)
        self.assertEqual(len(job.calls), 1)                                    # a real redraft
        self.assertEqual(out["mode"], "ready")
        self.assertNotIn("_promoted", json.loads(self.plan_file().read_text(encoding="utf-8")))

    def test_ak97_broken_draft_is_not_promoted(self):
        CA.run(self.root, now=NOW, job=FakeJob(plan()))
        old = json.loads(self.plan_file().read_text(encoding="utf-8"))
        old["sections"] = old["sections"][:1]                                  # now fails the G2 page checks
        self.plan_file().write_text(json.dumps(old), encoding="utf-8")
        self.pass_valentine()
        job = FakeJob(plan())
        CA.run(self.root, now=NOW + dt.timedelta(hours=1), job=job)
        self.assertEqual(len(job.calls), 1)                                    # falls back to the AI redraft


class Broken(CBase):
    def test_too_few_pages_and_duplicates_refused(self):
        thin = plan(n=30)
        dup = plan()
        dup["sections"][1]["pages"][0] = dup["sections"][0]["pages"][0]
        out = CA.run(self.root, now=NOW, job=FakeJob(thin, dup))
        self.assertEqual(out["result"], "FAILED")
        self.assertFalse(self.plan_file().exists())
        self.assertEqual(self.cstate()["last_result"], "FAILED")

    def test_health_claim_or_brand_refused(self):
        bad = plan(description="Coloring that reduces anxiety and stress, in the Coco Wyo style.")
        out = CA.run(self.root, now=NOW, job=FakeJob(bad, copy.deepcopy(bad)))
        self.assertEqual(out["result"], "FAILED")
        self.assertIn("anxiety", out["reason"])

    def test_retry_with_problems_then_good(self):
        out = CA.run(self.root, now=NOW, job=FakeJob(plan(n=30), plan()))
        self.assertEqual(out["result"], "OK")

    def test_lopsided_sections_and_missing_style(self):
        lop = plan()
        lop["sections"][0]["pages"] += lop["sections"][3]["pages"][:-2]
        lop["sections"][3]["pages"] = lop["sections"][3]["pages"][-2:]
        nostyle = plan(style={"line_weight": "thick"})
        out = CA.run(self.root, now=NOW, job=FakeJob(lop, nostyle))
        self.assertEqual(out["result"], "FAILED")

    def test_garbage_answer(self):
        for ans in ([], "plan", {"sections": "x"}, plan(sections=[{"name": "A", "pages": [None] * 52}])):
            with self.subTest(ans=str(ans)[:30]):
                out = CA.run(self.root, now=NOW, force=True, job=FakeJob(ans))
                self.assertEqual(out["result"], "FAILED")

    def test_missing_or_corrupt_backlog_and_seeds(self):
        (self.root / "data" / "backlog_seeds.json").write_text("{bad", encoding="utf-8")
        out = CA.run(self.root, now=NOW, job=FakeJob(plan()))
        self.assertEqual(out["result"], "SKIPPED")                       # no seed -> nothing to draft
        (self.root / "data" / "backlog.json").unlink()
        job = FakeJob(plan())
        out = CA.run(self.root, now=NOW, job=job)
        self.assertEqual(out["result"], "FAILED")
        self.assertEqual(job.calls, [])

    def test_ai_deferred_writes_nothing(self):
        out = CA.run(self.root, now=NOW, job=FakeJob(status="deferred"))
        self.assertEqual(out["result"], "SKIPPED")
        self.assertFalse(self.plan_file().exists())

    def test_hand_written_plan_is_never_overwritten(self):
        self.plan_file().parent.mkdir(parents=True, exist_ok=True)
        self.plan_file().write_text(json.dumps({"sections": [], "_written_by": "Claude session"}), encoding="utf-8")
        job = FakeJob(plan())
        out = CA.run(self.root, now=NOW, job=job)
        self.assertEqual(out["result"], "SKIPPED")
        self.assertEqual(job.calls, [])
        self.assertIn("Claude session", self.plan_file().read_text(encoding="utf-8"))

    def test_daily_survives_a_crashing_step(self):
        (self.root / "data" / "backlog.json").write_text("[]", encoding="utf-8")
        logs = []
        rc = CA.daily(self.root, now=NOW, job=FakeJob(status="off"), log=logs.append)
        self.assertEqual(len(logs), 3)
        self.assertIn(rc, (0, 1))


if __name__ == "__main__":
    unittest.main()
