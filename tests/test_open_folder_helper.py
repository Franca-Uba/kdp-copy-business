"""AK-88b: the folder buttons hand the request to an Interactive helper (the dashboard has no desktop)."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
import dashboard as D  # noqa: E402
import open_folder_helper as H  # noqa: E402


class OpenFolder(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "out" / "book1").mkdir(parents=True)
        (self.root / "examples" / "w").mkdir(parents=True)
        (self.root / "tools").mkdir()
        (self.root / "secret").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_allowed_only_book_and_example_folders(self):
        self.assertIsNotNone(H.allowed(self.root, "out/book1"))
        self.assertIsNotNone(H.allowed(self.root, "examples/w"))
        for bad in ("..", "tools", "secret", "out/missing", "out/../secret", "../x", "C:/Windows", "", None, 5, "out\x00"):
            self.assertIsNone(H.allowed(self.root, bad), bad)

    def test_dashboard_hands_over_when_session_0(self):
        with mock.patch.object(H, "session_id", return_value=0), mock.patch.object(H, "desktop_session_signed_in", return_value=True), \
                mock.patch.object(H, "run_task", return_value=(True, "")) as rt:
            self.assertIsNone(D.open_folder(self.root, "out/book1"))
            rt.assert_called_once()
        req = json.loads((self.root / H.REQUEST).read_text())
        self.assertEqual(req["rel"], "out/book1")

    def test_outside_repo_and_missing_never_start_helper(self):
        with mock.patch.object(H, "session_id", return_value=0), mock.patch.object(H, "desktop_session_signed_in", return_value=True), \
                mock.patch.object(H, "run_task") as rt:
            for bad in ("..", "tools", "out/missing", "C:/Windows"):
                self.assertIn("not a book folder", D.open_folder(self.root, bad))
            rt.assert_not_called()
        self.assertFalse((self.root / H.REQUEST).exists())

    def test_nobody_signed_in_says_so(self):
        with mock.patch.object(H, "session_id", return_value=0), mock.patch.object(H, "desktop_session_signed_in", return_value=False):
            self.assertIn("Nobody is signed in", D.open_folder(self.root, "out/book1"))
        self.assertFalse((self.root / H.REQUEST).exists())

    def test_task_missing_clears_request(self):
        with mock.patch.object(H, "session_id", return_value=0), mock.patch.object(H, "desktop_session_signed_in", return_value=True), \
                mock.patch.object(H, "run_task", return_value=(False, "the helper task is not installed")):
            self.assertIn("not installed", D.open_folder(self.root, "out/book1"))
        self.assertFalse((self.root / H.REQUEST).exists())

    def test_helper_serve_rechecks(self):
        with mock.patch.object(H.subprocess, "Popen") as po:
            H.write_request(self.root, "out/book1")
            self.assertEqual(H.serve(self.root), 0)
            self.assertIn("explorer.exe", po.call_args[0][0][0])
            self.assertFalse((self.root / H.REQUEST).exists())
            H.write_request(self.root, "tools")                      # a forged request outside the allowed folders
            self.assertEqual(H.serve(self.root), 4)
            (self.root / H.REQUEST).write_text(json.dumps({"rel": "out/book1", "at": time.time() - 999}))
            self.assertEqual(H.serve(self.root), 3)                  # stale
            (self.root / H.REQUEST).write_text("{broken")
            self.assertEqual(H.serve(self.root), 2)                  # corrupt
            self.assertEqual(H.serve(self.root), 2)                  # missing
            self.assertEqual(po.call_count, 1)


if __name__ == "__main__":
    unittest.main()
