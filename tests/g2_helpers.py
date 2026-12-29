"""Shared fixtures for the G2 agent tests: temp data root, example inputs."""
import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "agents"))
sys.path.insert(0, str(ROOT / "tools"))
EX = ROOT / "examples" / "g2_cottagecore"


def load(name):
    return json.loads((EX / name).read_text(encoding="utf-8"))


class G2Case(unittest.TestCase):
    """Each test gets its own data root, so state/needs never touch the repo."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self._old = os.environ.get("KDP_DATA_ROOT")
        os.environ["KDP_DATA_ROOT"] = str(self.d / "data")
        self.gate1 = load("gate1.json")
        self.brief = load("brief.json")

    def tearDown(self):
        if self._old is None:
            os.environ.pop("KDP_DATA_ROOT", None)
        else:
            os.environ["KDP_DATA_ROOT"] = self._old
        self.tmp.cleanup()

    def put(self, name, obj):
        p = self.d / name
        p.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")
        return str(p)

    def state(self, agent_id):
        return json.loads((self.d / "data" / "state" / f"{agent_id}.json").read_text())

    def needs(self, agent_id):
        return json.loads((self.d / "data" / "needs" / f"{agent_id}.json").read_text())

    def b(self):
        return copy.deepcopy(self.brief)

    def run_concept(self, brief=None, gate1=None):
        import g2_common as C
        import g2_concept_writer as W
        out = self.d / "concept.json"
        rc = C.run_cli(W.META, W.main, ["--gate1", self.put("g.json", gate1 or self.gate1),
                                        "--brief", self.put("b.json", brief or self.brief),
                                        "--out", str(out), "--today", "2026-11-07"])
        return rc, (json.loads(out.read_text()) if out.exists() else None)
