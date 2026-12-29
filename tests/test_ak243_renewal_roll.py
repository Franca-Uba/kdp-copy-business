"""AK-243: the Chief of Staff said "Canopy API pay-as-you-go renews in 0 days" every day from 1 Dec, because it read
the ledger's raw next_renewal (1 Dec) instead of rolling it forward the way the Spend Tracker does."""
import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "agents"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import g0_ceo as ceo  # noqa: E402

NOW = dt.datetime(2026, 12, 21, 23, 0, tzinfo=dt.timezone.utc)
CANOPY = {"id": "canopy", "name": "Canopy API pay-as-you-go", "amount": 0.0, "currency": "USD", "period": "monthly",
          "next_renewal": "2026-12-01", "status": "active", "reason": "x"}


class Roll(unittest.TestCase):
    def test_passed_monthly_date_rolls_to_next_month(self):
        self.assertEqual(ceo._rolled_renewal(CANOPY, NOW), "2027-01-01")

    def test_yearly_rolls_and_future_dates_stay(self):
        self.assertEqual(ceo._rolled_renewal({**CANOPY, "period": "yearly", "next_renewal": "2025-12-25"}, NOW), "2026-12-25")
        self.assertEqual(ceo._rolled_renewal({**CANOPY, "next_renewal": "2027-03-04"}, NOW), "2027-03-04")

    def test_a_real_renewal_soon_is_still_flagged(self):
        """Deliberately close: a monthly renewal 3 days away must still be a 'renews soon' card."""
        self.assertEqual(ceo._rolled_renewal({**CANOPY, "next_renewal": "2026-11-24"}, NOW), "2026-12-24")

    def test_broken_dates_are_shown_as_they_are(self):
        for bad in ("not a date", "2026-13-40"):
            self.assertEqual(ceo._rolled_renewal({**CANOPY, "next_renewal": bad}, NOW), bad)
        self.assertIsNone(ceo._rolled_renewal({**CANOPY, "next_renewal": None}, NOW))
        self.assertEqual(ceo._rolled_renewal({**CANOPY, "period": "one-time", "next_renewal": "2026-12-01"}, NOW), "2026-12-01")


if __name__ == "__main__":
    unittest.main()
