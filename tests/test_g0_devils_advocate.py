"""Tests for the G0 Devil's Advocate (AK-25). Run: python -m unittest tests/test_g0_devils_advocate.py"""
import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "agents"))
import g0_devils_advocate as da  # noqa: E402
import g0_verifier as ver  # noqa: E402

NOW = dt.datetime(2026, 11, 7, 22, 0, tzinfo=dt.timezone.utc)
PASS_NICHE = {"keyword": "cottagecore coloring book for adults", "verdict": "PASS", "reasons": [],
              "evidence": {"best_rank": 7906, "titles_at_hit_rank": 4, "entrenched_incumbents": 0}}


def concept(**kw):
    c = {"concept_id": "AK-C900-test", "title": "Moonlit Greenhouse",
         "subtitle": "Night Garden Scenes of Ferns, Moths and Glass", "description": "Ferns under glass at night.",
         "keywords": ["night garden coloring book", "greenhouse coloring book"],
         "angle": ["night_scenes", "single_sided"], "text_ai_note": "none"}
    c.update(kw)
    return c


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "examples").mkdir()
        (self.root / "data").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, obj, raw=None):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(raw if raw is not None else json.dumps(obj), encoding="utf-8")
        return p

    def review(self, c=None, niche=PASS_NICHE, **kw):
        cp = self.write("in/concept.json", c or concept())
        np = self.write("in/niche.json", niche) if niche is not None else None
        return da.review(self.root, cp, np, now=NOW, **kw)

    def angles(self, res):
        return [(o["angle"], o["severity"]) for o in res["objections_full"]]


class GoodInput(Base):
    def test_clean_concept_has_no_strong_case(self):
        res = self.review(dry_run=True)
        self.assertEqual(res["verdict"], "NO STRONG CASE", res["objections_full"])
        self.assertEqual(res["p_not_hit"], da.BASE_P_NOT_HIT)

    def test_review_records_forecast_brief_and_state(self):
        res = self.review()
        rec = (self.root / da.RECORD).read_text().splitlines()
        self.assertEqual(len(rec), 1)
        self.assertEqual(json.loads(rec[0])["concept_id"], "AK-C900-test")
        self.assertTrue((self.root / res["brief_path"]).exists())
        st = json.loads((self.root / "data/state/g0_devils_advocate.json").read_text())
        self.assertEqual((st["kind"], st["status"]), ("AI", "LIVE"))
        self.assertIn("written case not yet attached", st["reason"])
        self.assertEqual(json.loads((self.root / "data/needs/g0_devils_advocate.json").read_text()), [])

    def test_state_passes_the_verifier(self):
        self.review()
        (self.root / "tests").mkdir()
        (self.root / "tests/test_g0_devils_advocate.py").write_text("def test_broken():\n    pass\n")
        r, _, _ = ver.verify_agent(self.root, "g0_devils_advocate", NOW + dt.timedelta(minutes=1))
        self.assertEqual(r.errors, [])

    def test_record_is_append_only(self):
        self.review()
        self.review()
        self.assertEqual(len((self.root / da.RECORD).read_text().splitlines()), 2)

    def test_written_case_and_ai_probability_are_recorded(self):
        case = self.write("in/case.md", None, raw="It failed because the greenhouse theme had no buyers searching for it at all.")
        res = self.review(case_path=case, p_ai=0.93)
        self.assertTrue(res["written_case"])
        self.assertEqual(res["p_not_hit"], 0.93)
        self.assertIn("Written case", (self.root / res["brief_path"]).read_text())

    def test_real_cottagecore_example_reads_niche_evidence(self):
        src = Path(__file__).resolve().parents[1] / "examples" / "concept_cottagecore.json"
        res = da.review(self.root, src, None, dry_run=True, now=NOW)
        self.assertNotIn(("saturation", "high"), self.angles(res))  # the evidence text was parsed: PASS, 0 incumbents
        self.assertIn(("saturation", "medium"), self.angles(res))   # 6 competitors at hit rank


class Angles(Base):
    def test_no_niche_evidence_objects(self):
        res = self.review(niche=None, dry_run=True)
        self.assertEqual(res["verdict"], "OBJECT")
        self.assertIn(("saturation", "high"), self.angles(res))

    def test_failed_gate_and_incumbents_object(self):
        niche = {"verdict": "FAIL", "reasons": ["3 incumbents"],
                 "evidence": {"entrenched_incumbents": 3, "best_rank": 150000, "titles_at_hit_rank": 0}}
        res = self.review(niche=niche, dry_run=True)
        self.assertGreaterEqual(sum(1 for a in self.angles(res) if a == ("saturation", "high")), 3)
        self.assertGreater(res["p_not_hit"], da.BASE_P_NOT_HIT)
        self.assertLessEqual(res["p_not_hit"], da.P_MAX)

    def test_trademark_and_health_claims_object(self):
        res = self.review(concept(title="Bluey Garden Party", description="Reduces anxiety and is therapeutic."),
                          dry_run=True)
        cases = " ".join(o["evidence"] for o in res["objections_full"] if o["angle"] == "policy")
        self.assertIn("bluey", cases)
        self.assertIn("anxiety", cases)
        self.assertIn("therapeutic", cases)

    def test_trademark_needs_whole_word(self):
        res = self.review(concept(description="A marionette and a sonically quiet garden."), dry_run=True)
        self.assertNotIn(("policy", "high"), self.angles(res))

    def test_missing_angle_and_keyword_title(self):
        res = self.review(concept(angle=[], title="Greenhouse", keywords=["greenhouse coloring book"]), dry_run=True)
        self.assertIn(("differentiation", "medium"), self.angles(res))
        self.assertIn(("differentiation", "low"), self.angles(res))

    def test_differentiator_fail_objects(self):
        res = self.review(concept(differentiation={"verdict": "FAIL",
                                                   "nearest_competitor": {"title": "X", "overlap": 0.8}}), dry_run=True)
        self.assertEqual(sum(1 for a in self.angles(res) if a == ("differentiation", "high")), 2)

    def test_near_duplicate_of_own_concept(self):
        self.write("examples/concept_other.json", concept(concept_id="AK-C001-other"))
        res = self.review(dry_run=True)
        dup = [o for o in res["objections_full"] if o["angle"] == "near-duplicate"]
        self.assertEqual(dup[0]["severity"], "high")
        self.assertIn("AK-C001-other", dup[0]["evidence"])

    def test_near_duplicate_of_published_ledger_title(self):
        lines = [{"id": 1, "kind": "publish", "title": "Moonlit Greenhouse: Night Garden Scenes", "format": "paperback"},
                 {"id": 2, "kind": "publish", "title": "Unrelated Ocean Book", "format": "paperback"},
                 {"id": 3, "kind": "void", "ref": 2}]
        self.write("data/slot_ledger.jsonl", None, raw="\n".join(json.dumps(x) for x in lines) + "\nnot json\n")
        res = self.review(dry_run=True)
        ev = " ".join(o["evidence"] for o in res["objections_full"] if o["angle"] == "near-duplicate")
        self.assertIn("slot ledger", ev)
        self.assertNotIn("Ocean", ev)

    def test_same_concept_id_is_not_its_own_duplicate(self):
        self.write("examples/concept_same.json", concept())
        res = self.review(dry_run=True)
        self.assertNotIn("near-duplicate", [a for a, _ in self.angles(res)])


class BrokenInput(Base):
    def test_corrupt_concept_refused(self):
        p = self.write("in/c.json", None, raw="{oops")
        with self.assertRaises(ValueError):
            da.review(self.root, p, None, now=NOW)

    def test_missing_concept_refused(self):
        with self.assertRaises(ValueError):
            da.review(self.root, self.root / "nope.json", None, now=NOW)

    def test_concept_without_title_or_id_refused(self):
        for bad in ({"title": "x"}, {"concept_id": "x"}, {"concept_id": "x", "title": "  "}, [1, 2],
                    {"concept_id": "x", "title": "y", "keywords": "not a list"}):
            p = self.write("in/c.json", bad)
            with self.assertRaises(ValueError, msg=bad):
                da.review(self.root, p, None, now=NOW)

    def test_corrupt_niche_refused(self):
        cp = self.write("in/c.json", concept())
        np = self.write("in/n.json", None, raw="[]")
        with self.assertRaises(ValueError):
            da.review(self.root, cp, np, now=NOW)

    def test_bad_probability_and_empty_case_refused(self):
        with self.assertRaises(ValueError):
            self.review(p_ai=1.5, dry_run=True)
        short = self.write("in/case.md", None, raw="bad")
        with self.assertRaises(ValueError):
            self.review(case_path=short, dry_run=True)

    def test_refused_review_writes_nothing(self):
        p = self.write("in/c.json", None, raw="garbage")
        with self.assertRaises(ValueError):
            da.review(self.root, p, None, now=NOW)
        self.assertFalse((self.root / da.RECORD).exists())

    def test_broken_concepts_among_ours_are_skipped(self):
        self.write("examples/concept_broken.json", None, raw="{not json")
        self.write("examples/concept_list.json", [1])
        res = self.review(dry_run=True)
        self.assertEqual(res["verdict"], "NO STRONG CASE")

    def test_cli_exit_codes(self):
        cp = self.write("in/c.json", concept())
        self.assertEqual(da.main(["--root", str(self.root), "review", str(cp), "--dry-run"]), 3)  # no niche -> OBJECT
        np = self.write("in/n.json", PASS_NICHE)
        self.assertEqual(da.main(["--root", str(self.root), "review", str(cp), "--niche", str(np), "--dry-run"]), 0)
        bad = self.write("in/bad.json", None, raw="nope")
        self.assertEqual(da.main(["--root", str(self.root), "review", str(bad)]), 1)
        self.assertEqual(da.main(["--root", str(self.root)]), 2)
        self.assertEqual(da.main(["--root", str(self.root), "review"]), 2)


class Scoring(Base):
    def rec(self, cid, p, verdict="CAUTION"):
        with (self.root / da.RECORD).open("a") as f:
            f.write(json.dumps({"concept_id": cid, "p_not_hit": p, "verdict": verdict}) + "\n")

    def test_no_outcomes_means_no_score(self):
        (self.root / da.RECORD).parent.mkdir(parents=True)
        self.rec("a", 0.9)
        sc = da.score(self.root)
        self.assertEqual((sc["resolved"], sc["brier"]), (0, None))

    def test_brier_against_baseline(self):
        (self.root / da.RECORD).parent.mkdir(parents=True)
        self.rec("a", 0.50)   # later superseded
        self.rec("a", 0.95, "OBJECT")
        self.rec("b", 0.60)
        self.rec("c", 0.90)   # no outcome yet
        self.write("data/outcomes.jsonl", None,
                   raw='{"concept_id": "a", "hit": false}\n{"concept_id": "b", "hit": true}\n'
                       'garbage\n{"concept_id": "z", "hit": "yes"}\n')
        sc = da.score(self.root)
        self.assertEqual(sc["resolved"], 2)
        self.assertAlmostEqual(sc["brier"], ((0.95 - 1) ** 2 + (0.60 - 0) ** 2) / 2, places=4)
        self.assertAlmostEqual(sc["baseline_brier"], ((0.85 - 1) ** 2 + (0.85 - 0) ** 2) / 2, places=4)
        self.assertTrue(sc["beats_baseline"])
        self.assertEqual(sc["object_calls_right"], "1 of 1")
        self.assertEqual(sc["bad_outcome_lines"], 2)

    def test_damaged_record_lines_skipped_and_counted(self):
        (self.root / da.RECORD).parent.mkdir(parents=True)
        (self.root / da.RECORD).write_text('{"concept_id": "a", "p_not_hit": 0.9}\nbroken line\n{"p_not_hit": "x"}\n')
        sc = da.score(self.root)
        self.assertEqual((sc["reviews"], sc["bad_record_lines"]), (1, 2))


if __name__ == "__main__":
    unittest.main()
