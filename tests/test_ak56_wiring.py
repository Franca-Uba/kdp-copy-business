"""AK-56: every agent is wired into the real flow.

1. The book factory's concept stage runs the G2 metadata chain (differentiator -> title -> keywords),
   skips steps already done, and stops on a refusal or a step that writes nothing.
2. tools/g7_daily.py runs the three G7 agents as honest no-ops before any book is live.
3. The Truth Auditor's `wiring` check: an agent showing LIVE or WAITING with no real trigger is HIGH.
   Broken input: a deleted task, a missing script, an agent removed from the factory, a dashboard-only mention.
All tools mocked; no network, no images, no Canopy. Small fixtures to keep memory low.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = Path(HERE).parent
sys.path.insert(0, HERE)
sys.path.insert(0, str(REPO / "tools"))
sys.path.insert(0, str(REPO / "tools" / "agents"))
import book_factory as bf                     # noqa: E402
import g0_truth_auditor as ta                 # noqa: E402
import g7_daily                               # noqa: E402
from test_g0_book_factory import Base, FakeTools, concept   # noqa: E402

PY = r"C:\Python\pythonw.exe"


class G2Tools(FakeTools):
    """FakeTools plus the G2 agents, each writing the marker the real one writes into the concept."""

    def __init__(self, diff_rc=0, silent=None):
        super().__init__()
        self.diff_rc, self.silent = diff_rc, silent

    def __call__(self, args, log):
        name = os.path.basename(args[0])
        if not name.startswith("g2_"):
            return super().__call__(args, log)
        self.calls.append(name)
        if name == "g2_differentiator.py" and self.diff_rc:
            return self.diff_rc, "SHARPEN"
        if name[:-3] == self.silent:
            return 0, "ok"
        if name == "g2_keyword_research.py":       # AK-134 optional step: no Canopy key in tests, so it declines
            return 1, "no CANOPY key: left the AK-32 picks"
        cp = args[args.index("--out") + 1]
        c = json.load(open(cp))
        c.update({"g2_differentiator.py": {"differentiation": {"verdict": "PASS"}},
                  "g2_title_subtitle.py": {"title_checks": {"ok": True}},
                  "g2_keyword_category.py": {"keyword_report": {"picked": []}}}[name])
        json.dump(c, open(cp, "w"))
        return 0, "ok"


class FactoryG2(Base):
    def setUp(self):
        super().setUp()
        self.tools = G2Tools()
        bf.run_tool = self.tools
        self.make()
        for f in ("gate1.json", "brief.json"):
            json.dump({"verdict": "PASS"}, open(os.path.join(self.book, f), "w"))

    def g2_calls(self):
        return [c for c in self.tools.calls if c.startswith("g2_")]

    def test_chain_runs_in_dependency_order(self):
        self.run_book()
        self.assertEqual(self.g2_calls(), ["g2_differentiator.py", "g2_title_subtitle.py", "g2_keyword_category.py",
                                           "g2_keyword_research.py"])
        st = self.f()["stages"]["concept"]
        self.assertEqual(st["status"], "done")
        self.assertIn("G2 metadata: differentiator, title_subtitle, keyword_category", st["reason"])

    def test_steps_already_done_are_not_redone(self):
        c = concept()
        c.update({"differentiation": {"verdict": "PASS"}, "title_checks": {"ok": 1}})
        json.dump(c, open(os.path.join(self.book, "concept.json"), "w"))
        self.run_book()
        self.assertEqual(self.g2_calls(), ["g2_keyword_category.py", "g2_keyword_research.py"])

    def test_differentiator_sharpen_stops_before_titles(self):
        self.tools.diff_rc = 3
        st, why = self.run_book()
        self.assertEqual(st, "failed")
        self.assertIn("SHARPEN", why)
        self.assertEqual(self.g2_calls(), ["g2_differentiator.py"])

    def test_step_that_writes_nothing_is_caught(self):
        self.tools.silent = "g2_title_subtitle"
        st, why = self.run_book()
        self.assertEqual(st, "failed")
        self.assertIn("wrote no title checks", why)

    def test_hand_written_concept_without_inputs_is_labelled(self):
        for f in ("gate1.json", "brief.json"):
            os.remove(os.path.join(self.book, f))
        self.run_book()
        self.assertEqual(self.g2_calls(), [])
        self.assertIn("hand-written concept", self.f()["stages"]["concept"]["reason"])


class G7Daily(unittest.TestCase):
    def test_honest_no_ops_before_any_book_is_live(self):
        root = Path(tempfile.mkdtemp(prefix="g7-"))
        try:
            lines = []
            self.assertEqual(g7_daily.run(root, lines.append), 0)
            for aid in ("g7_outcome_sampler", "g7_scorekeeper", "g7_threshold_tuner"):
                st = json.load(open(root / "data" / "state" / f"{aid}.json"))
                self.assertIn(st["status"], ("WAITING", "LIVE"), aid)
            self.assertIn("Nothing to import", "\n".join(lines))
        finally:
            shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------------------------- auditor
AGENTS = ["g0_desk_lead", "g2_concept_writer", "g2_differentiator", "g7_scorekeeper", "g6_creative_director",
          "g6_lonely", "g6_built_only", "g6_dash_only"]


class Wiring(unittest.TestCase):
    """A tiny fake repo: tasks -> scripts -> the agents they call."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="wire-"))
        ag = self.root / "tools" / "agents"
        ag.mkdir(parents=True)
        (self.root / "data" / "state").mkdir(parents=True)
        src = {
            "g0_desk_lead": "import g0_verifier\n",
            "book_factory": ('# g2_differentiator is mentioned only in this comment\n'
                             'def stage():\n    """g2_differentiator in a docstring is not a call."""\n'
                             '    run_tool([os.path.join(AGENTS, "g2_concept_writer.py")])\n'),
            "g7_daily": "import g7_scorekeeper\n",
            "dashboard": 'RUN = "g6_dash_only.py"\nimport g6_dash_only\n',
        }
        for stem, code in src.items():
            (self.root / "tools" / (f"{stem}.py" if stem in ("book_factory", "dashboard", "g7_daily") else
                                    f"agents/{stem}.py")).write_text(code)
        for aid in AGENTS:
            p = ag / f"{aid}.py"
            if not p.exists():
                p.write_text("x = 1\n")
            status = "BEING BUILT" if aid == "g6_built_only" else ("WAITING" if aid == "g7_scorekeeper" else "LIVE")
            json.dump({"agent_id": aid, "status": status, "reason": "r", "last_run": None},
                      open(self.root / "data" / "state" / f"{aid}.json", "w"))
        self.tasks = [self.task("KDP Desk Lead daily", "tools\\agents\\g0_desk_lead.py"),
                      self.task("KDP Book factory daily", "tools\\book_factory.py daily"),
                      self.task("KDP G7 sales daily", "tools\\g7_daily.py")]

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def task(self, name, rel):
        script, _, rest = rel.partition(" ")
        return {"name": name, "state": "Ready", "actions": [
            {"execute": PY, "arguments": f'"{self.root}\\{script}" {rest}'.strip(), "workdir": str(self.root)}]}

    def audit(self, tasks="default"):
        a = ta.Audit(self.root, ta.utcnow(), 8770, self.tasks if tasks == "default" else tasks, None, None, "off")
        a.load_states()
        note = a.check_wiring()
        return a, note, {f["subject"]: f for f in a.findings if f["check"] == "wiring"}

    def test_real_triggers_pass_and_orphans_are_high(self):
        a, note, by = self.audit()
        for ok in ("g0_desk_lead", "g2_concept_writer", "g7_scorekeeper"):
            self.assertNotIn(ok, by, ok)
        for bad in ("g2_differentiator", "g6_lonely", "g6_creative_director"):
            self.assertEqual(by[bad]["severity"], "high", bad)
        self.assertNotIn("g6_built_only", by)                  # not claiming LIVE/WAITING: not flagged
        self.assertNotIn(ta.AGENT_ID, by)

    def test_on_demand_one_off_is_info_not_high(self):
        json.dump({"agent_id": "g6_brand_kit", "status": "LIVE", "reason": "r", "last_run": None},
                  open(self.root / "data" / "state" / "g6_brand_kit.json", "w"))
        _, _, by = self.audit()
        self.assertEqual(by["g6_brand_kit"]["severity"], "info")

    def test_comment_and_docstring_mentions_are_not_triggers(self):
        _, _, by = self.audit()
        self.assertIn("g2_differentiator", by)

    def test_dashboard_mention_is_not_a_trigger(self):
        _, _, by = self.audit()
        self.assertIn("g6_dash_only", by)

    def test_deleted_task_orphans_what_it_ran(self):
        self.tasks = [t for t in self.tasks if t["name"] != "KDP G7 sales daily"]
        _, _, by = self.audit()
        self.assertEqual(by["g7_scorekeeper"]["severity"], "high")

    def test_missing_script_is_not_a_trigger(self):
        (self.root / "tools" / "g7_daily.py").unlink()
        _, _, by = self.audit()
        self.assertIn("g7_scorekeeper", by)

    def test_disabled_task_is_not_a_trigger(self):
        self.tasks[2]["state"] = "Disabled"
        _, _, by = self.audit()
        self.assertIn("g7_scorekeeper", by)

    def test_agent_removed_from_the_factory(self):
        p = self.root / "tools" / "book_factory.py"
        p.write_text(p.read_text().replace("g2_concept_writer", "g2_something_else"))
        _, _, by = self.audit()
        self.assertIn("g2_concept_writer", by)

    def test_unreadable_task_list_is_unknown_not_a_pass(self):
        a, note, by = self.audit(tasks=None)
        self.assertTrue(note.startswith("UNKNOWN:"))
        self.assertEqual(by, {})

    def test_real_repo_wiring_finds_the_factory_g2_chain(self):
        """Against this checkout's real code: the factory now calls every G2 agent."""
        reach = ta.reachable_agents(REPO, [self.real_task("KDP Book factory daily", "tools\\book_factory.py daily"),
                                           self.real_task("KDP G7 sales daily", "tools\\g7_daily.py")])
        for aid in ("g2_concept_writer", "g2_differentiator", "g2_title_subtitle", "g2_keyword_category",
                    "g7_outcome_sampler", "g7_scorekeeper", "g7_threshold_tuner"):
            self.assertIn(aid, reach, aid)

    def real_task(self, name, rel):
        script, _, rest = rel.partition(" ")
        return {"name": name, "state": "Ready", "actions": [
            {"execute": PY, "arguments": f'"{REPO}\\{script}" {rest}'.strip(), "workdir": str(REPO)}]}


if __name__ == "__main__":
    unittest.main()
