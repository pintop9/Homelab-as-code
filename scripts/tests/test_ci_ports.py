"""Every test server goes through ci_ports.local_server. The Pi's CI runner may reach 127.0.0.1 only on a few
ports, so a test that binds any free port passes on the PC and fails on the Pi: on 2026-12-25 the PC was off
and 19 tests of an unrelated change failed there."""
from __future__ import annotations

import os
import re
import sys
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from ci_ports import local_server  # noqa: E402


class CiPorts(unittest.TestCase):
    def test_no_test_binds_a_port_by_itself(self) -> None:
        any_port = re.compile(r"Server\(\s*\(\s*[\"'][^\"']*[\"']\s*,\s*0\s*\)")
        found = [f.name for f in sorted(HERE.glob("test_*.py")) if any_port.search(f.read_text(encoding="utf-8"))]
        self.assertEqual(found, [], "use ci_ports.local_server(ServerClass, Handler)")

    def test_the_runner_s_ports_are_used_when_it_sets_them(self) -> None:
        with mock.patch.dict(os.environ, {"CI_LOOPBACK_PORTS": "47800-47899"}):
            server = local_server(HTTPServer, BaseHTTPRequestHandler)
        self.addCleanup(server.server_close)
        self.assertIn(server.server_port, range(47800, 47900))


if __name__ == "__main__":
    unittest.main()
