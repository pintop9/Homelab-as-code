"""Tests for the local-domain and DNSSEC checks in scripts/ci/pihole-test.sh.

Run: python3 -m unittest discover -s scripts/tests -v
The parsing tests need nothing. The real runs need Docker (plain, or `sudo -n docker`), the image
pihole/pihole:2026.11.0 and the default bridge (172.17.0.1); they start a stand-in router (a tiny
DNS server on the bridge) and run the real test against it. Without Docker they are skipped.
"""
from __future__ import annotations

import os
import socket
import struct
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ci" / "pihole-test.sh"
IMAGE = "pihole/pihole:2026.11.0"   # same pin as docker-compose.yml


def rev(value: str) -> tuple[list[str], str]:
    p = subprocess.run(["bash", str(SCRIPT), "--rev-servers", value], capture_output=True, text=True, timeout=30)
    return p.stdout.split("\n")[:-1], p.stderr


class RevServersParsing(unittest.TestCase):
    def test_ftl_list_format(self):
        self.assertEqual(rev("[ true,192.168.1.0/24,192.168.1.1,home ]")[0], ["192.168.1.1 53 home"])

    def test_raw_entry_with_port(self):
        self.assertEqual(rev("true,192.168.1.0/24,192.168.1.1#5353,home")[0], ["192.168.1.1 5353 home"])

    def test_disabled_and_several(self):
        out, _ = rev("[ true,192.168.1.0/24,192.168.1.1,lan, false,10.0.0.0/8,10.0.0.1,corp ]")
        self.assertEqual(out, ["192.168.1.1 53 lan"])

    def test_never_asks_a_public_or_local_address(self):
        for server in ("8.8.8.8", "1.1.1.1#53", "127.0.0.1", "0.0.0.0", "2606:4700::1111"):
            out, err = rev(f"true,10.0.0.0/8,{server},home")
            self.assertEqual(out, [], server)
            self.assertIn("never asked", err)

    def test_refuses_junk(self):
        for value in ("true,x,not-an-ip,home", "true,x,10.0.0.1,", "true,x,10.0.0.1,ho$me",
                      "true,x,10.0.0.1#99999,home", "true,10.0.0.1,home", "", "[]"):
            self.assertEqual(rev(value)[0], [], value)


def docker_cmd() -> list[str] | None:
    for cmd in (["docker"], ["sudo", "-n", "docker"]):
        try:
            p = subprocess.run([*cmd, "image", "inspect", IMAGE], capture_output=True, timeout=30)
            if p.returncode == 0:
                return cmd
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


DOCKER = docker_cmd()
GATEWAY = "172.17.0.1"


class Router(threading.Thread):
    """A stand-in router: answers every name with RCODE, or only the host (not containers)."""

    def __init__(self, port: int, rcode: int, host_only: bool = False):
        super().__init__(daemon=True)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((GATEWAY, port))
        self.sock.settimeout(0.5)
        self.rcode, self.host_only, self.stop = rcode, host_only, False

    def run(self):
        while not self.stop:
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            if len(data) < 12 or (self.host_only and addr[0].startswith("172.17.") and addr[0] != GATEWAY):
                continue
            qid = struct.unpack(">H", data[:2])[0]
            self.sock.sendto(struct.pack(">HHHHHH", qid, 0x8180 | self.rcode, 1, 0, 0, 0) + data[12:], addr)
        self.sock.close()


@unittest.skipIf(DOCKER is None, "no docker or no " + IMAGE)
class LocalDomainRealRun(unittest.TestCase):
    PORT = 5300

    def run_test(self) -> tuple[int, str]:
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as f:
            f.write(f"IMAGE={IMAGE}\nFTLCONF_dns_dnssec=true\nFTLCONF_dns_upstreams=127.0.0.1\n"
                    f"FTLCONF_dns_revServers=true,172.17.0.0/16,{GATEWAY}#{self.PORT},home\n")
        self.addCleanup(os.unlink, f.name)
        env = ["env", "PIHOLE_TEST_UPSTREAM=0", "PIHOLE_TEST_DNS_PORT=25355", "PIHOLE_TEST_SETTLE=1"]
        sudo = ["sudo", "-n"] if DOCKER[0] == "sudo" else []
        p = subprocess.run([*sudo, *env, "bash", str(SCRIPT), "--request", f.name],
                           capture_output=True, text=True, timeout=600)
        line = next((ln for ln in p.stdout.splitlines() if "local-domain" in ln), "")
        return p.returncode, line

    def with_router(self, rcode: int, host_only: bool = False) -> tuple[int, str]:
        r = Router(self.PORT, rcode, host_only)
        r.start()
        try:
            return self.run_test()
        finally:
            r.stop = True
            r.join()

    def test_router_answers_through_pihole(self):
        rc, line = self.with_router(3)                   # NXDOMAIN, like a router for an unknown name
        self.assertEqual(rc, 0, line)
        self.assertTrue(line.startswith("✔"), line)

    def test_pihole_doesnt_pass_it_on(self):
        rc, line = self.with_router(3, host_only=True)   # the router answers the host, never Pi-hole
        self.assertEqual(rc, 1, line)
        self.assertTrue(line.startswith("✘"), line)

    def test_router_silent_or_failing_skips(self):
        rc, line = self.run_test()                       # nothing listening
        self.assertEqual(rc, 0, line)
        self.assertIn("skipped", line)
        rc, line = self.with_router(2)                   # the router itself says SERVFAIL
        self.assertEqual(rc, 0, line)
        self.assertIn("skipped", line)


DEPLOY_TEST = SCRIPT.parent / "tests" / "test-pi-deploy-pihole.sh"
COMPOSE = SCRIPT.parents[2] / "docker-compose.yml"


class DeployTestFixture(unittest.TestCase):
    """scripts/ci/tests/test-pi-deploy-pihole.sh (the deploy's Pi-hole gate, end to end, by hand) adds a
    stand-in service to a copy of docker-compose.yml. Appended at the end it landed under `networks:`
    once the file grew one, and the whole test stopped at its first `docker compose up`."""

    def fixture_copy(self) -> str:
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "docker-compose.yml"
            f.write_text(COMPOSE.read_text(encoding="utf-8"), encoding="utf-8")
            p = subprocess.run(["bash", str(DEPLOY_TEST), "--add-fixture", str(f)],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            return f.read_text(encoding="utf-8")

    def test_the_stand_in_is_a_service(self):
        lines = self.fixture_copy().splitlines()
        at = lines.index("  ci-other:")
        top = [ln for ln in lines[:at] if ln[:1].isalpha()]
        self.assertEqual(top[-1], "services:", "ci-other must sit under services:, not under " + top[-1])
        self.assertIn("      - ci.rev=0", lines[at:at + 10])

    def test_the_rest_of_the_file_is_unchanged(self):
        added = self.fixture_copy().splitlines()
        original = COMPOSE.read_text(encoding="utf-8").splitlines()
        at = added.index("  ci-other:")            # its comment is the line above, a blank line ends it
        self.assertTrue(added[at - 1].startswith("  # test fixture"))
        self.assertEqual(added[:at - 1] + added[added.index("", at) + 1:], original)

    def test_a_file_without_services_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "docker-compose.yml"
            f.write_text("networks:\n  x: {}\n", encoding="utf-8")
            p = subprocess.run(["bash", str(DEPLOY_TEST), "--add-fixture", str(f)],
                               capture_output=True, text=True, timeout=30)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("no top-level services:", p.stdout)


if __name__ == "__main__":
    unittest.main()
