"""AK-239: the description phone-number check stopped 'The Bunnies of Buttercup Burrow' for 5 days.

The old pattern let whitespace cross lines, so "ages 4-8.\\n\\n- 52 designs" was read as a phone number.
Both checkers (Title & Subtitle, G5 Disclosure) share the pattern, so both are tested here.
"""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "agents"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import g2_title_subtitle as G2  # noqa: E402
import g5_disclosure_checker as G5  # noqa: E402


def pattern(rules):
    return next(rx for rx, what in rules if what == "phone number")


REAL_PHONES = ["Call (555) 123-4567 today", "+1 555 123 4567", "555.123.4567", "phone 5551234567",
               "+44 20 7946 0958", "1-800-555-0199"]
NOT_PHONES = ["For ages 4-8.\n\n- 52 designs", "52 designs, 106 pages, 8.5 x 11 in", "pages 1-52",
              "Ages 4-8. 52 designs", "Printed 2025-2026", "12.21.2026", "52\n106\n8\n11\n2026"]


class PhonePattern(unittest.TestCase):
    def test_both_checkers(self):
        for name, rules in (("g2", G2.DESC_FORBIDDEN), ("g5", G5.DESCRIPTION_BANNED)):
            rx = pattern(rules)
            for t in REAL_PHONES:
                self.assertTrue(re.search(rx, t, re.I), f"{name} missed a real phone number: {t!r}")
            for t in NOT_PHONES:
                self.assertIsNone(re.search(rx, t, re.I), f"{name} called this a phone number: {t!r}")


if __name__ == "__main__":
    unittest.main()
