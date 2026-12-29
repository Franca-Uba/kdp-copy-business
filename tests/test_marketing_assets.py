"""AK-48: marketing_assets manifest and console output survive non-cp1252 text.

Run: python -m unittest tests/test_marketing_assets.py
"""
import io
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import marketing_assets as ma  # noqa: E402

# Characters cp1252 cannot encode: the arrow and emoji that crashed Book #1's run.
NASTY = "Cosy Kitchen → colour me \U0001F3A8☕ é"


class Manifest(unittest.TestCase):
    def test_manifest_is_utf8_with_non_cp1252_text(self):
        with self.assertRaises(UnicodeEncodeError):      # the broken input really is broken
            NASTY.encode("cp1252")
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "manifest.json")
            ma.write_manifest(p, {"title": NASTY, "assets": [{"caption": NASTY}]})
            with open(p, encoding="utf-8") as fh:        # what the G6 agents do
                self.assertEqual(json.load(fh)["title"], NASTY)
            self.assertEqual(os.listdir(d), ["manifest.json"])   # no .tmp left behind

    def test_unwritable_manifest_raises_not_half_writes(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "missing-dir", "manifest.json")
            with self.assertRaises(OSError):
                ma.write_manifest(p, {"title": NASTY})


class Console(unittest.TestCase):
    def test_cp1252_console_does_not_crash(self):
        raw = io.BytesIO()
        con = io.TextIOWrapper(raw, encoding="cp1252")
        with self.assertRaises(UnicodeEncodeError):      # before the fix
            print(NASTY, file=con)
        con = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        ma.safe_console(con)
        print(NASTY, file=con)
        con.flush()
        self.assertIn(b"Cosy Kitchen ? colour me", con.buffer.getvalue())

    def test_stream_without_reconfigure_is_ignored(self):
        ma.safe_console(io.StringIO())                   # must not raise


if __name__ == "__main__":
    unittest.main()
