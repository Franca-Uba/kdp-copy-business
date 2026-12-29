import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "tools" / "agents"), str(Path(__file__).resolve().parents[1] / "tools")]
import g0_truth_auditor as t  # noqa: E402


class ManualCheckCard(unittest.TestCase):
    """A card with "check": "manual" (a string) crashed the needs check from 24 Nov to 10 Dec."""

    def test_string_check_does_not_crash_the_needs_check(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "data" / "needs").mkdir(parents=True)
            (root / "data" / "state").mkdir(parents=True)
            (root / "data" / "needs" / "g0_lead_session.json").write_text(json.dumps([
                {"id": "a", "what": "x", "check": "manual"},
                {"id": "b", "what": "y", "check": {"env": ["NOPE_KEY"]}},
                {"id": "c", "what": "z", "check": None}]), encoding="utf-8")
            a = t.Audit(root, t.utcnow(), 8770, None, "mock", None, "mock")
            a.load_states()
            a.check_needs()   # must not raise
            self.assertFalse([f for f in a.findings if "crashed" in str(f.get("real"))])


if __name__ == "__main__":
    unittest.main()
