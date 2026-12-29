"""Tests for tools/dashboard_keeper.py (AK-50). Run: python -m unittest tests/test_dashboard_keeper.py

The keeper must never kill a process that is not our dashboard, and never touch 8765.
"""
import os
import socket
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))
import dashboard_keeper as dk  # noqa: E402


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Other(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"some other app")

    def log_message(self, *a):
        pass


class TestKeeper(unittest.TestCase):
    def setUp(self):
        self.port = free_port()
        self.log = REPO / "out" / f"keeper_test_{self.port}.log"

    def tearDown(self):
        dk.pid_file(self.port).unlink(missing_ok=True)
        self.log.unlink(missing_ok=True)

    def test_refuses_private_port(self):
        self.assertEqual(dk.main(["ensure", "--port", "8765", "--log", str(self.log)]), 2)

    def test_pid_file_is_per_port(self):
        self.assertEqual(dk.pid_file(8770).name, "dashboard.pid")
        self.assertEqual(dk.pid_file(8771).name, "dashboard-8771.pid")

    def test_stale_code_dashboard_not_started_by_us_is_reported_never_killed(self):
        """AK-82: /health says code=stale. With a pid file that is not our dashboard, nothing is killed."""
        marker = dk.MARKER

        class Stale(BaseHTTPRequestHandler):
            def do_GET(self):
                body = (marker + " code=stale").encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        srv = ThreadingHTTPServer(("127.0.0.1", self.port), Stale)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            self.assertTrue(dk.code_stale(self.port))
            dk.pid_file(self.port).parent.mkdir(parents=True, exist_ok=True)
            dk.pid_file(self.port).write_text(str(os.getpid()))
            self.assertEqual(dk.ensure(REPO, self.port, sys.executable, False, self.log), 0)
            text = self.log.read_text(encoding="utf-8")
            self.assertIn("older code", text)
            self.assertIn("could not restart", text)
            self.assertTrue(dk.port_taken(self.port))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_nothing_listening_is_not_stale(self):
        self.assertFalse(dk.code_stale(self.port))

    def test_port_held_by_someone_else_is_left_alone(self):
        srv = ThreadingHTTPServer(("127.0.0.1", self.port), Other)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            dk.pid_file(self.port).parent.mkdir(parents=True, exist_ok=True)
            dk.pid_file(self.port).write_text(str(os.getpid()))   # names THIS test process: not a dashboard
            rc = dk.ensure(REPO, self.port, sys.executable, False, self.log)
            self.assertEqual(rc, 1)
            self.assertIn("not our dashboard", self.log.read_text(encoding="utf-8"))
            self.assertTrue(dk.port_taken(self.port))        # still running: we did not kill it
        finally:
            srv.shutdown()
            srv.server_close()

    def test_stop_with_no_pid_file_does_nothing(self):
        self.assertFalse(dk.kill_ours(self.port, self.log))

    def test_is_ours_needs_dashboard_and_port(self):
        self.assertFalse(dk.is_ours(os.getpid(), self.port))


if __name__ == "__main__":
    unittest.main()
