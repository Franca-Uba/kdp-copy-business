"""AK-245: the Listing Kit showed 'stopped: has not run for 226 h' on Anything broken? with nothing wrong.

It is built once per book when that book goes live (g6_golive.store_live). The Supervisor registry listed it as an
agent of the twice-daily coordinator task, so the freshness clock (14 h) applied. It is now on_demand.
Uses the real registry file."""
import datetime as dt
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))
import freshness as F  # noqa: E402

NOW = dt.datetime(2026, 12, 22, 1, 0, tzinfo=dt.timezone.utc)
BUILT = dt.datetime(2026, 12, 12, 14, 51, tzinfo=dt.timezone.utc)   # Love Letters' kit, 226 h before NOW


class ListingKitSchedule(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "data" / "supervisor").mkdir(parents=True)
        shutil.copy(REPO / "data" / "supervisor" / "registry.json", self.root / "data" / "supervisor" / "registry.json")
        self.sched = F.schedules(self.root)

    def test_kit_runs_when_needed_not_on_the_coordinator_clock(self):
        st = F.agent_state(BUILT, "OK", self.sched, "g5_listing_kit", NOW)
        self.assertEqual(st["state"], "ondemand", st)

    def test_a_failed_kit_still_shows_as_failed(self):
        """Deliberately broken: an on-demand agent whose last build failed must never look fine."""
        self.assertEqual(F.agent_state(BUILT, "FAILED", self.sched, "g5_listing_kit", NOW)["state"], "failed")

    def test_the_coordinator_itself_keeps_its_clock(self):
        st = F.agent_state(BUILT, "OK", self.sched, "g6_coordinator", NOW)
        self.assertEqual(st["state"], "stopped")      # 226 h is far past its 14 h gap: still caught


if __name__ == "__main__":
    unittest.main()
