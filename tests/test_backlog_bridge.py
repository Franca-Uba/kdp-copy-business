"""AK-53: backlog -> book factory bridge. Good input, and deliberately broken input.

Run: python -m unittest tests.test_backlog_bridge
Everything is built in a temp folder: a small backlog.json, an archive.db with one Gate 1 run, a plan.
No network, no Canopy, no image calls.
"""
import copy
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tools", "agents"))
import backlog_bridge as BB  # noqa: E402
import book_factory as bf  # noqa: E402

AT = "2026-11-08T04:00:59Z"
EV = {"autocomplete": ["mushroom coloring book"], "best_rank": 2181, "median_rank": 36224,
      "titles_at_viable_rank": 7, "titles_at_hit_rank": 5, "entrenched_incumbents": 1, "median_price": 7.99}
PLAN = json.load(open(os.path.join(ROOT, "data", "plans", "toadstool-hollow.json"), encoding="utf-8"))


def candidate(**kw):
    c = {"id": "mushroom-coloring-book", "keyword": "mushroom coloring book for adults", "title": "Toadstool Hollow",
         "status": "ready", "score": 73.7, "gate1_verdict": "PASS",
         "niche_evidence": {"gate1": {"at": AT, "keyword": "mushroom coloring book", "verdict": "PASS",
                                      "reasons": ["7 titles selling at viable rank â€” demand exists"],
                                      "evidence": EV}}}
    c.update(kw)
    return c


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.root, "data"))
        self.backlog = {"hold": {"recommended": False}, "candidates": [candidate(),
                        candidate(id="valentine", status="needs-gate1", title="Love Notes")]}
        self.write_backlog()
        json.dump({"seeds": [{"keyword": "mushroom coloring book for adults", "title": "Toadstool Hollow",
                              "subtitle": "Seed Subtitle", "summary": "s", "differentiation": "d"}]},
                  open(os.path.join(self.root, "data", "backlog_seeds.json"), "w"))
        self.db = os.path.join(self.root, "data", "archive.db")
        self.make_db(3)
        self.plan = os.path.join(self.root, "plan.json")
        self.write_plan(PLAN)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write_backlog(self):
        json.dump(self.backlog, open(os.path.join(self.root, "data", "backlog.json"), "w"))

    def write_plan(self, plan):
        json.dump(plan, open(self.plan, "w", encoding="utf-8"))

    def make_db(self, n_snaps, verdict="PASS", source="canopy-gate1"):
        if os.path.exists(self.db):
            os.remove(self.db)
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE gate1_results (at, keyword, verdict, requests_used, reasons, evidence)")
        con.execute("CREATE TABLE snapshots (observed_at, asin, title, books_rank, sub_category, sub_rank, "
                    "ratings_total, rating, price, source, is_ours)")
        con.execute("INSERT INTO gate1_results VALUES (?,?,?,?,?,?)",
                    (AT, "mushroom coloring book", verdict, 9, json.dumps(["7 titles — demand exists"]),
                     json.dumps(EV)))
        rows = [(f"2026-11-08T04:00:{10 + i:02d}Z", f"A{i}", f"Mushroom Book {i}", 1000 * (i + 1), "Coloring Books",
                 1, 10, 4.5, "$7.99", source, 0) for i in range(n_snaps)]
        rows.append(("2026-11-08T04:00:30Z", "A0", "Mushroom Book 0", 1000, "x", 1, 1, 4, "$1", source, 0))  # dup ASIN
        rows.append(("2026-11-07T01:00:00Z", "OLD", "Another run", 5, "x", 1, 1, 4, "$1", source, 0))      # other run
        con.executemany("INSERT INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
        con.commit()
        con.close()

    def bridge(self, cid="mushroom-coloring-book", book="toadstool-hollow"):
        return BB.from_backlog(self.root, cid, book, self.plan, log=lambda m: None)

    def out(self, *p):
        return os.path.join(self.root, "out", "toadstool-hollow", *p)

    def status(self, cid="mushroom-coloring-book"):
        b = json.load(open(os.path.join(self.root, "data", "backlog.json"), encoding="utf-8"))
        return [c for c in b["candidates"] if c["id"] == cid][0]


class Good(Base):
    def test_writes_gate1_and_brief_g2_accepts(self):
        r = self.bridge()
        g = json.load(open(self.out("gate1.json"), encoding="utf-8"))
        self.assertEqual(g["verdict"], "PASS")
        self.assertEqual(g["keyword"], "mushroom coloring book")
        self.assertEqual(len(g["snapshots"]), 3)                   # dup ASIN and other run dropped
        self.assertIn("No new Canopy lookups", g["reconstructed"])
        self.assertEqual(g["reasons"], ["7 titles — demand exists"])   # from the archive, clean
        b = json.load(open(self.out("brief.json"), encoding="utf-8"))
        self.assertEqual(b["title"], "Toadstool Hollow")
        self.assertEqual(b["subtitle"], PLAN["subtitle"])              # plan wins over the seed
        self.assertEqual(b["backlog_id"], "mushroom-coloring-book")
        self.assertEqual(r["brief"]["concept_id"], "AK-C002-toadstool-hollow")
        self.assertTrue(os.path.exists(self.out("scenes.txt")))
        st = self.status()
        self.assertEqual(st["status"], "in-production")
        self.assertEqual(st["production"]["book_id"], "toadstool-hollow")
        # the real G2 Concept Writer accepts the pair
        import g2_concept_writer as W
        W.check_gate1(g)
        self.assertEqual(len(W.check_brief(b)), 54)

    def test_rerun_same_book_is_idempotent(self):
        self.bridge()
        at = self.status()["production"]["at"]
        self.bridge()
        self.assertEqual(self.status()["production"]["at"], at)

    def test_mojibake_falls_back_clean_without_archive_row(self):
        con = sqlite3.connect(self.db)
        con.execute("DELETE FROM gate1_results")
        con.commit()
        con.close()
        self.bridge()
        g = json.load(open(self.out("gate1.json"), encoding="utf-8"))
        self.assertEqual(g["reasons"], ["7 titles selling at viable rank — demand exists"])
        self.assertIn("backlog.json niche_evidence", g["reconstructed"])

    def test_cli_starts_factory_json(self):
        rc = bf.main(["--root", self.root, "from-backlog", "mushroom-coloring-book", "--book-id", "toadstool-hollow",
                      "--plan", self.plan, "--route", "cloudflare"])
        self.assertEqual(rc, 0)
        f = json.load(open(self.out("factory.json")))
        self.assertEqual(f["settings"]["route"], "cloudflare")
        self.assertEqual(f["source"]["backlog_id"], "mushroom-coloring-book")


class Broken(Base):
    def refused(self, msg, **kw):
        with self.assertRaises(BB.Refusal) as e:
            self.bridge(**kw)
        self.assertIn(msg, str(e.exception))
        self.assertFalse(os.path.exists(self.out("brief.json")), "nothing may be written on a refusal")

    def test_unknown_candidate(self):
        self.refused("no backlog candidate", cid="nope")

    def test_not_ready(self):
        self.refused("'needs-gate1', not 'ready'", cid="valentine")

    def test_in_production_for_another_book(self):
        self.bridge()
        shutil.rmtree(os.path.join(self.root, "out"))
        with self.assertRaises(BB.Refusal):
            self.bridge(book="second-copy")

    def test_hold(self):
        self.backlog["hold"] = {"recommended": True, "why": "slots full"}
        self.write_backlog()
        self.refused("HOLD")

    def test_gate1_not_pass(self):
        self.backlog["candidates"][0] = candidate(gate1_verdict="FAIL")
        self.backlog["candidates"][0]["niche_evidence"]["gate1"]["verdict"] = "FAIL"
        self.write_backlog()
        self.refused("no recorded Gate 1 PASS")

    def test_archive_disagrees(self):
        self.make_db(3, verdict="FAIL")
        self.refused("not PASS")

    def test_too_few_snapshots(self):
        self.make_db(2)
        self.refused("only 2 competitor snapshots")

    def test_no_archive(self):
        os.remove(self.db)
        self.refused("only 0 competitor snapshots")

    def test_bad_timestamp(self):
        self.backlog["candidates"][0]["niche_evidence"]["gate1"]["at"] = "yesterday"
        self.write_backlog()
        self.refused("not an ISO UTC time")

    def test_corrupt_backlog(self):
        open(os.path.join(self.root, "data", "backlog.json"), "w").write("{nope")
        self.refused("not valid JSON")

    def test_backlog_without_candidates(self):
        json.dump({"x": 1}, open(os.path.join(self.root, "data", "backlog.json"), "w"))
        self.refused("no candidates list")

    def test_plan_missing_or_corrupt(self):
        os.remove(self.plan)
        self.refused("page plan not found")
        open(self.plan, "w").write("[")
        self.refused("not valid JSON")
        json.dump(["a list"], open(self.plan, "w"))
        self.refused("must be a JSON object")

    def test_plan_g2_would_refuse(self):
        for mutate, msg in ((lambda p: p.pop("world"), "missing 'world'"),
                            (lambda p: p["sections"][0]["pages"].__setitem__(1, p["sections"][0]["pages"][0]),
                             "repeats page"),
                            (lambda p: p["sections"][0]["pages"].append("cat"), "too thin"),
                            (lambda p: p.__setitem__("sections", p["sections"][:2]), "designs; the product spec"),
                            (lambda p: p.__setitem__("thread", "this book reduces anxiety"), "banned wording")):
            with self.subTest(msg=msg):
                p = copy.deepcopy(PLAN)
                mutate(p)
                self.write_plan(p)
                self.refused(msg)
        self.assertEqual(self.status()["status"], "ready")          # backlog untouched by refusals

    def test_bad_book_id(self):
        self.refused("must be lower-case", book="Toadstool Hollow")

    def test_folder_holds_another_concept(self):
        os.makedirs(self.out())
        json.dump({"concept_id": "AK-C001-cottagecore-kitchen"}, open(self.out("concept.json"), "w"))
        self.refused("is a different concept")

    def test_cli_refusal_exit_code(self):
        rc = bf.main(["--root", self.root, "from-backlog", "valentine", "--book-id", "x-book", "--plan", self.plan])
        self.assertEqual(rc, 2)


class FactoryG2Chain(Base):
    """The concept stage runs Differentiator -> Title & Subtitle -> Keyword & Category after the Concept Writer."""

    def setUp(self):
        super().setUp()
        self.bridge()
        self.calls = []
        self._orig = bf.run_tool

    def tearDown(self):
        bf.run_tool = self._orig
        super().tearDown()

    def fake(self, fail_at=None, rc=2):
        def run(args, log):
            tool = os.path.basename(args[0])
            self.calls.append(tool)
            cp = args[args.index("--out") + 1] if "--out" in args else None
            if tool == fail_at:
                return rc, "REFUSED: because"
            if tool == "g2_keyword_research.py":   # AK-134 optional step: no Canopy key in tests, so it declines
                return 1, "no CANOPY key: left the AK-32 picks"
            if tool == "g2_concept_writer.py":
                json.dump({"concept_id": "AK-C002-toadstool-hollow", "author": "LEAVE AS YOUR KDP ACCOUNT NAME",
                           "design_count": 54}, open(cp, "w"))
            elif tool.startswith("g2_"):
                c = json.load(open(cp))
                c.update({"g2_differentiator.py": {"differentiation": {"verdict": "PASS"}},
                          "g2_title_subtitle.py": {"title": "Toadstool Hollow", "subtitle": "s", "description": "d",
                                                  "title_checks": {"ok": 1}},
                          "g2_keyword_category.py": {"keywords": ["k"] * 7, "categories": ["a", "b"],
                                                     "keyword_report": {"ok": 1}}}[tool])
                json.dump(c, open(cp, "w"))
            return 0, "ok"
        bf.run_tool = run

    def test_chain_fills_concept(self):
        self.fake()
        b = bf.Book(self.root, "toadstool-hollow", log=lambda m: None)
        with self.assertRaises(bf.Stop):        # stops later (no Devil's Advocate verdict in the fake); chain ran
            bf.stage_concept(b)
        self.assertEqual(self.calls[:4], ["g2_concept_writer.py", "g2_differentiator.py", "g2_title_subtitle.py",
                                          "g2_keyword_category.py"])
        c = b.concept()
        self.assertEqual(c["author"], "Kettle & Crayon")
        self.assertEqual(c["provenance"]["text"], "ai")
        self.assertEqual(c["keywords"], ["k"] * 7)

    def test_refusal_stops_and_next_run_restarts_from_brief(self):
        self.fake(fail_at="g2_keyword_category.py")
        b = bf.Book(self.root, "toadstool-hollow", log=lambda m: None)
        with self.assertRaises(bf.Stop) as e:
            bf.stage_concept(b)
        self.assertEqual(e.exception.kind, "failed")
        self.assertIn("g2_keyword_category refused", e.exception.reason)
        self.calls.clear()
        self.fake()
        with self.assertRaises(bf.Stop):
            bf.stage_concept(b)
        self.assertEqual(self.calls[0], "g2_keyword_category.py")  # resumes at the step that refused (AK-56)

    def test_differentiator_sharpen_is_named(self):
        self.fake(fail_at="g2_differentiator.py", rc=3)
        b = bf.Book(self.root, "toadstool-hollow", log=lambda m: None)
        with self.assertRaises(bf.Stop) as e:
            bf.stage_concept(b)
        self.assertIn("SHARPEN", e.exception.reason)



class SeriesCovers(Base):
    """AK-53: covers in Book #1's cover-C look, made right after the concept, picked from Needs-you."""

    def test_g3_series_look_uses_this_books_scenes(self):
        import g3_cover_generator as G3
        out = os.path.join(self.root, "cover")
        concept = {"title": "Toadstool Hollow", "subtitle": "x with 54 Single-Sided Designs", "design_count": 54,
                   "cover_scenes": PLAN["cover_scenes"]}
        cp = os.path.join(self.root, "c.json")
        json.dump(concept, open(cp, "w"))
        rc = G3.main(["run", "--concept", cp, "--book-id", "t", "--out", out, "--options", "2", "--route",
                      "placeholder", "--look", "series", "--state-dir", os.path.join(self.root, "state")])
        self.assertEqual(rc, 0)
        cj = json.load(open(os.path.join(out, "covers.json"), encoding="utf-8"))
        self.assertEqual([o["style"] for o in cj["options"]], ["coloured-lineart", "coloured-lineart"])
        json.dump({"title": "T"}, open(cp, "w"))              # no scenes and no page plan: refused
        with self.assertRaises(ValueError):
            G3.run(G3_args(cp, out))

    def test_cover_pick_need_shows_early_with_due(self):
        self.bridge()
        b = bf.Book(self.root, "toadstool-hollow", log=lambda m: None)
        b.s["publish_due"] = "2026-11-14"
        json.dump({"title": "Toadstool Hollow"}, open(self.out("concept.json"), "w"))
        os.makedirs(self.out("cover"))
        for x in "AB":
            open(self.out("cover", f"cover-option-{x}.png"), "wb").write(b"png")
        json.dump({"options": [{"file": "cover-option-A.png"}, {"file": "cover-option-B.png"}]},
                  open(self.out("cover", "covers.json"), "w"))
        b.f["current"] = "art"                                  # pages still being drawn
        items = bf.book_needs(b)
        pick = [i for i in items if i["id"].endswith("cover")]
        self.assertEqual(len(pick), 1)
        self.assertEqual(pick[0]["due"], "2026-11-14")
        b.f["checkpoints"]["cover"] = "cover-option-B.png"     # picked: the ask goes away
        self.assertFalse([i for i in bf.book_needs(b) if i["id"].endswith("cover")])

    def test_early_covers_never_block_the_pages(self):
        self.bridge()
        b = bf.Book(self.root, "toadstool-hollow", log=lambda m: None)
        b.f["stages"]["concept"] = {"status": "done"}
        orig = bf.run_tool
        bf.run_tool = lambda args, log: (1, "HTTP 429 daily free allocation used")
        try:
            bf.early_covers(b)                                  # logs, does not raise
        finally:
            bf.run_tool = orig
        self.assertEqual(bf.cover_options(b), [])


def G3_args(cp, out):
    import argparse
    return argparse.Namespace(concept=cp, scenes=None, options=1, look="series", out=out, from_raw=False,
                              route="placeholder", book_id="t", gen_width=512, cf_model="schnell",
                              state_dir=os.path.dirname(out))


if __name__ == "__main__":
    unittest.main()
