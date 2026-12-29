"""Threshold Tuner tests (AK-40) live with the Scorekeeper's, because they share fixtures.

    python -m unittest tests/test_g7_threshold_tuner.py -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_g7_scorekeeper import Tuner  # noqa: E402,F401

if __name__ == "__main__":
    unittest.main()
