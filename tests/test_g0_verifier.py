"""Tests for the G0 Verifier (AK-24). Run: python -m unittest tests/test_g0_verifier.py"""
import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "agents"))
import g0_verifier as v  # noqa: E402

NOW = dt.datetime(2026, 11, 7, 22, 0, tzinfo=dt.timezone.utc)


def good_state(aid="g2_concept_writer", **kw):
    s = {"agent_id": aid, "name": "Concept Writer", "group": "G" + aid[1], "kind": "AI", "status": "LIVE",
         "reason": "wrote one concept", "ticket": "AK-23", "last_run": "2026-11-07T21:00:00Z",
         "last_result": "OK", "inputs": [], "outputs": [{"label": "c", "path": "examples/c.json", "kind": "json"}],
         "metrics": {"concepts_written": 1}, "quality": {"checked_by": "g0_verifier", "score": None, "note": "x"},
         "honesty": "live"}
    s.update(kw)
    return s


GOOD_TEST = "import unittest\nclass T(unittest.TestCase):\n    def test_broken_input(self):\n        pass\n"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for d in ("data/state", "data/needs", "tests", "examples"):
            (self.root / d).mkdir(parents=True)
        (self.root / "examples/c.json").write_text("{}")

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, aid, state=None, needs=None, test=GOOD_TEST, raw_state=None, raw_needs=None):
        if raw_state is not None:
            (self.root / f"data/state/{aid}.json").write_text(raw_state, encoding="utf-8")
        elif state is not None:
            (self.root / f"data/state/{aid}.json").write_text(json.dumps(state))
        if raw_needs is not None:
            (self.root / f"data/needs/{aid}.json").write_text(raw_needs, encoding="utf-8")
        elif needs is not None:
            (self.root / f"data/needs/{aid}.json").write_text(json.dumps(needs))
        if test is not None:
            (self.root / f"tests/test_{aid}.py").write_text(test)

    def verify(self, aid):
        r, state, extra = v.verify_agent(self.root, aid, NOW)
        return r

    def state(self, aid):
        return json.loads((self.root / f"data/state/{aid}.json").read_text())


class GoodInput(Base):
    def test_good_agent_passes(self):
        self.put("g2_concept_writer", good_state(), [])
        r = self.verify("g2_concept_writer")
        self.assertEqual(r.verdict, "PASS", r.errors + r.warnings)
        self.assertEqual(r.score, 1.0)

    def test_run_writes_quality_block_and_own_state(self):
        self.put("g2_concept_writer", good_state(), [])
        rep = v.run(self.root, now=NOW)
        q = self.state("g2_concept_writer")["quality"]
        self.assertEqual((q["checked_by"], q["verdict"], q["score"]), ("g0_verifier", "PASS", 1.0))
        self.assertEqual(q["checked_at"], "2026-11-07T22:00:00Z")
        own = self.state("g0_verifier")
        self.assertEqual(own["status"], "LIVE")
        self.assertEqual(own["verdicts"]["g2_concept_writer"]["verdict"], "PASS")
        self.assertEqual(rep["counts"], {"PASS": 1, "WARN": 0, "FAIL": 0})
        # the verifier holds itself to the contract too (its own test file is absent in this temp root)
        self.assertIn("self", rep)
        self.assertEqual(json.loads((self.root / "data/needs/g0_verifier.json").read_text()), [])

    def test_quality_patch_keeps_other_fields(self):
        s = good_state(extra_field="keep me")
        self.put("g2_concept_writer", s, [])
        v.run(self.root, now=NOW)
        after = self.state("g2_concept_writer")
        self.assertEqual(after["extra_field"], "keep me")
        self.assertEqual(after["reason"], s["reason"])

    def test_dry_run_writes_nothing(self):
        self.put("g2_concept_writer", good_state(), [])
        before = (self.root / "data/state/g2_concept_writer.json").read_text()
        v.run(self.root, dry_run=True, now=NOW)
        self.assertEqual(before, (self.root / "data/state/g2_concept_writer.json").read_text())
        self.assertFalse((self.root / "data/state/g0_verifier.json").exists())

    def test_annotated_input_path_is_found(self):
        self.put("g2_concept_writer", good_state(inputs=["examples/c.json (the concept)", "examples/"]), [])
        self.assertEqual(self.verify("g2_concept_writer").verdict, "PASS")

    def test_valid_needs_pass(self):
        need = {"id": "g2_concept_writer-pick", "what": "Pick a concept", "where": "dashboard", "why": "slot",
                "when": "Friday", "effort": "2 min", "blocks": ["g5_slot_ledger"], "ticket": "AK-23",
                "kind": "decision"}
        self.put("g2_concept_writer", good_state(), [need])
        self.assertEqual(self.verify("g2_concept_writer").verdict, "PASS")


class BrokenState(Base):
    def test_corrupt_state_fails_and_is_never_rewritten(self):
        self.put("g2_concept_writer", raw_state="{not json", needs=[])
        rep = v.run(self.root, now=NOW)
        self.assertEqual(rep["agents"][0]["verdict"], "FAIL")
        self.assertFalse(rep["agents"][0]["quality_written"])
        self.assertEqual((self.root / "data/state/g2_concept_writer.json").read_text(), "{not json")

    def test_missing_state_fails(self):
        self.put("g2_concept_writer", needs=[])
        r = self.verify("g2_concept_writer")
        self.assertEqual(r.verdict, "FAIL")
        self.assertIn("state file missing", r.errors[0])

    def test_state_that_is_a_list_fails(self):
        self.put("g2_concept_writer", raw_state="[1,2]", needs=[])
        self.assertEqual(self.verify("g2_concept_writer").verdict, "FAIL")

    def test_empty_state_file_fails(self):
        self.put("g2_concept_writer", raw_state="", needs=[])
        self.assertEqual(self.verify("g2_concept_writer").verdict, "FAIL")

    def test_bad_enums_fail(self):
        self.put("g2_concept_writer", good_state(status="DONE", kind="robot", honesty="trust me", group="G9",
                                                 last_result="YES"), [])
        r = self.verify("g2_concept_writer")
        joined = " ".join(r.errors)
        for word in ("status", "kind", "honesty", "group", "last_result"):
            self.assertIn(word, joined)

    def test_missing_fields_listed(self):
        s = good_state()
        del s["honesty"], s["metrics"]
        self.put("g2_concept_writer", s, [])
        r = self.verify("g2_concept_writer")
        self.assertTrue(any("honesty" in e and "metrics" in e for e in r.errors), r.errors)

    def test_agent_id_mismatch_fails(self):
        self.put("g2_concept_writer", good_state(aid="g3_cover"), [])
        self.assertTrue(any("does not match" in e for e in self.verify("g2_concept_writer").errors))

    def test_live_never_run_fails(self):
        self.put("g2_concept_writer", good_state(last_run=None, last_result=None), [])
        self.assertTrue(any("never run" in e for e in self.verify("g2_concept_writer").errors))

    def test_bad_timestamps_fail(self):
        for bad in ("yesterday", "2026-11-07T21:00:00", "2027-01-01T00:00:00Z", 12345):
            self.put("g2_concept_writer", good_state(last_run=bad), [])
            self.assertEqual(self.verify("g2_concept_writer").verdict, "FAIL", bad)

    def test_output_path_missing_fails(self):
        self.put("g2_concept_writer", good_state(outputs=[{"label": "x", "path": "out/nope.json", "kind": "json"}]), [])
        self.assertTrue(any("outputs not found" in e for e in self.verify("g2_concept_writer").errors))

    def test_output_json_corrupt_fails(self):
        (self.root / "examples/c.json").write_text("{oops")
        self.put("g2_concept_writer", good_state(), [])
        self.assertTrue(any("not valid JSON" in e for e in self.verify("g2_concept_writer").errors))

    def test_malformed_outputs_fail(self):
        self.put("g2_concept_writer", good_state(outputs=["just a string"]), [])
        self.assertEqual(self.verify("g2_concept_writer").verdict, "FAIL")
        self.put("g2_concept_writer", good_state(outputs="nope", inputs="nope", metrics=[]), [])
        self.assertEqual(self.verify("g2_concept_writer").verdict, "FAIL")

    def test_self_assigned_score_warns(self):
        self.put("g2_concept_writer", good_state(quality={"checked_by": "me", "score": 1.0, "note": "great"}), [])
        r = self.verify("g2_concept_writer")
        self.assertEqual(r.verdict, "WARN")
        self.assertTrue(any("itself" in w for w in r.warnings))

    def test_non_numeric_metric_warns(self):
        self.put("g2_concept_writer", good_state(metrics={"n": "three", "ok": True}), [])
        self.assertEqual(self.verify("g2_concept_writer").verdict, "WARN")

    def test_live_simulated_warns(self):
        self.put("g2_concept_writer", good_state(honesty="simulated"), [])
        self.assertEqual(self.verify("g2_concept_writer").verdict, "WARN")

    def test_garbage_file_name_fails(self):
        self.put("random-file", good_state(aid="random-file"), [])
        self.assertEqual(self.verify("random-file").verdict, "FAIL")

    def test_non_utf8_state_fails_without_crash(self):
        (self.root / "data/state/g2_concept_writer.json").write_bytes(b"\xff\xfe\x00garbage")
        self.put("g2_concept_writer", needs=[])
        self.assertEqual(self.verify("g2_concept_writer").verdict, "FAIL")


class BrokenNeeds(Base):
    def test_missing_needs_fails(self):
        self.put("g2_concept_writer", good_state())
        self.assertTrue(any("needs file missing" in e for e in self.verify("g2_concept_writer").errors))

    def test_needs_not_a_list_fails(self):
        self.put("g2_concept_writer", good_state(), raw_needs='{"id": 1}')
        self.assertEqual(self.verify("g2_concept_writer").verdict, "FAIL")

    def test_bad_need_items_fail(self):
        needs = [{"id": "g2_concept_writer-a", "what": "", "kind": "favour", "blocks": "x", "ticket": "AK8"},
                 "a string", {"id": "g2_concept_writer-a"}]
        self.put("g2_concept_writer", good_state(), needs)
        r = self.verify("g2_concept_writer")
        joined = " ".join(r.errors)
        for word in ("missing", "empty text", "kind", "blocks", "ticket", "not an object", "duplicated"):
            self.assertIn(word, joined)

    def test_money_need_without_ak8_warns(self):
        need = {"id": "g2_concept_writer-pay", "what": "Pay for X", "where": "site", "why": "y", "when": "now",
                "effort": "1 min", "blocks": [], "ticket": "AK-23", "kind": "money"}
        self.put("g2_concept_writer", good_state(), [need])
        r = self.verify("g2_concept_writer")
        self.assertEqual(r.verdict, "WARN")
        need["ticket"] = "AK-8"
        self.put("g2_concept_writer", good_state(), [need])
        self.assertEqual(self.verify("g2_concept_writer").verdict, "PASS")


class BrokenTests(Base):
    def test_missing_tests_fail(self):
        self.put("g2_concept_writer", good_state(), [], test=None)
        self.assertTrue(any("no tests/" in e for e in self.verify("g2_concept_writer").errors))

    def test_tests_without_broken_case_fail(self):
        self.put("g2_concept_writer", good_state(), [], test="def test_happy():\n    pass\n")
        self.assertTrue(any("broken-input" in e for e in self.verify("g2_concept_writer").errors))

    def test_run_tests_catches_failing_suite(self):
        failing = ("import unittest\nclass T(unittest.TestCase):\n"
                   "    def test_broken(self):\n        self.assertEqual(1, 2)\n")
        self.put("g2_concept_writer", good_state(), [], test=failing)
        r, _, extra = v.verify_agent(self.root, "g2_concept_writer", NOW, run_tests=True)
        self.assertEqual(extra["tests"], "fail")
        self.assertEqual(r.verdict, "FAIL")


class Cli(Base):
    def test_exit_codes(self):
        self.put("g2_concept_writer", good_state(), [])
        self.assertEqual(v.main(["--root", str(self.root), "--dry-run"]), 0)
        self.put("g3_cover", raw_state="garbage", needs=[])
        self.assertEqual(v.main(["--root", str(self.root), "--dry-run"]), 1)
        self.assertEqual(v.main(["--root", str(self.root / "missing")]), 2)
        self.assertEqual(v.main(["--bogus-flag"]), 2)

    def test_empty_root_is_fine(self):
        self.assertEqual(v.main(["--root", str(self.root), "--dry-run"]), 0)


if __name__ == "__main__":
    unittest.main()
