"""The address filter behind web_read / http_request / http_send: only the public internet and
the home LAN pass. Run from hermes/ssh-mcp:  python -m unittest discover -s tests"""
import ipaddress
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402


def blocked(addr: str) -> bool:
    return server._web_ip_blocked(ipaddress.ip_address(addr))


class WebFilterTests(unittest.TestCase):
    def test_public_and_home_lan_pass(self):
        for a in ("1.1.1.1", "140.82.121.4", "2606:4700:4700::1111", "192.168.1.3", "::ffff:192.168.1.3",
                  "::ffff:1.1.1.1"):
            self.assertFalse(blocked(a), a)

    def test_internal_addresses_blocked(self):
        for a in ("127.0.0.1", "::1", "0.0.0.0", "::", "169.254.169.254", "fe80::1",
                  "10.96.0.1", "10.244.0.5", "192.168.49.2", "172.17.0.1",       # cluster, minikube, docker
                  "192.168.1.1", "10.0.0.1", "100.64.0.1", "fd00::1", "224.0.0.1", "ff02::1"):
            self.assertTrue(blocked(a), a)

    def test_ipv4_inside_ipv6_is_unwrapped(self):
        for a in ("::ffff:127.0.0.1", "::ffff:10.96.0.1", "::ffff:10.244.0.5", "::ffff:192.168.49.2",
                  "::ffff:169.254.169.254", "2002:0a60:0001::1",                 # 6to4 of 10.96.0.1
                  "64:ff9b::a60:1", "64:ff9b::7f00:1"):                          # NAT64 of 10.96.0.1 / 127.0.0.1
            self.assertTrue(blocked(a), a)

    def test_web_ok_checks_every_resolved_address(self):
        def fake(host, port):
            return [(0, 0, 0, "", ("1.1.1.1", 0)), (0, 0, 0, "", ("::ffff:10.96.0.1", 0, 0, 0))]
        with patch.object(server._sock, "getaddrinfo", fake):
            self.assertIn("internal address", server._web_ok("evil.example"))
        with patch.object(server._sock, "getaddrinfo", lambda h, p: [(0, 0, 0, "", ("1.1.1.1", 0))]):
            self.assertIsNone(server._web_ok("ok.example"))


if __name__ == "__main__":
    unittest.main()
