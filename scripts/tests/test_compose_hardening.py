"""Hardening rules for docker-compose.yml, checked on every PR (Pi check `scripts`).

Every service either follows a rule or is listed below with the reason it can't. So a new
service has to make a choice: add the health check and no-new-privileges, or say why not.

  - a health check, so Docker, scripts/deploy_health.py and scripts/safe-update.sh know when an
    app stopped answering (not just when its process died);
  - security_opt no-new-privileges, so no process inside can gain root through a setuid file.

Only the standard library: the file is read line by line, which its layout allows
(services at 2 spaces, their keys at 4). A sanity test makes sure every service was found.
"""

import re
import unittest
from pathlib import Path

COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.yml"

# service -> why it has no health check of its own in docker-compose.yml
NO_COMPOSE_HEALTHCHECK = {
    "gluetun": "the image has one (/gluetun-entrypoint healthcheck)",
    "pihole": "the image has one (a DNS lookup of pi.hole)",
    "watchtower": "the image has one (/watchtower --health-check)",
    "cloudflared": "distroless image: no shell or curl to run a check; safe-update.sh checks the tunnel",
    "kometa": "no server to ask: it runs on a schedule",
    "watchsync": "no server to ask: it syncs on a timer",
}

# service -> why it can't run with no-new-privileges
NO_NEW_PRIVILEGES_EXCEPTIONS = {
    "pihole": "pihole-FTL gets its network capabilities from file capabilities, which it blocks",
    "flaresolverr": "Chromium may start its setuid sandbox helper, which it blocks",
}


def services(text: str) -> dict[str, list[str]]:
    """{service name: its lines} from the top-level services: block."""
    out: dict[str, list[str]] = {}
    current = None
    in_services = False
    for line in text.splitlines():
        if re.match(r"^\S", line):
            in_services = line.startswith("services:")
            current = None
            continue
        if not in_services:
            continue
        m = re.match(r"^  ([A-Za-z0-9][A-Za-z0-9_.-]*):\s*(#.*)?$", line)
        if m:
            current = m.group(1)
            out[current] = []
        elif current:
            out[current].append(line)
    return out


def has_key(lines: list[str], key: str) -> bool:
    return any(re.match(rf"^    {key}:", ln) for ln in lines)


def has_no_new_privileges(lines: list[str]) -> bool:
    return any(re.match(r"^\s*- [\"']?no-new-privileges(:true)?[\"']?\s*(#.*)?$", ln) for ln in lines)


class ComposeHardeningTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = COMPOSE.read_text()
        cls.svcs = services(cls.text)

    def test_parser_found_every_service(self):
        names = re.findall(r"^    container_name:\s*(\S+)", self.text, re.M)
        self.assertGreater(len(self.svcs), 10)
        self.assertEqual(sorted(names), sorted(self.svcs), "a service has no container_name, or the parser missed one")

    def test_every_server_has_a_health_check(self):
        missing = [s for s, lines in self.svcs.items()
                   if not has_key(lines, "healthcheck") and s not in NO_COMPOSE_HEALTHCHECK]
        self.assertEqual(missing, [], "add a healthcheck:, or list the service in NO_COMPOSE_HEALTHCHECK with the reason")

    def test_every_service_has_no_new_privileges(self):
        missing = [s for s, lines in self.svcs.items()
                   if not has_no_new_privileges(lines) and s not in NO_NEW_PRIVILEGES_EXCEPTIONS]
        self.assertEqual(missing, [], "add security_opt: [no-new-privileges:true], or list it in NO_NEW_PRIVILEGES_EXCEPTIONS")

    def test_health_checks_have_a_start_period(self):
        # without one, a slow first start counts as failures and the deploy rolls back
        for s, lines in self.svcs.items():
            if has_key(lines, "healthcheck"):
                with self.subTest(service=s):
                    self.assertTrue(any(re.match(r"^\s+start_period:", ln) for ln in lines))

    def test_exception_lists_name_real_services(self):
        stale = [s for s in [*NO_COMPOSE_HEALTHCHECK, *NO_NEW_PRIVILEGES_EXCEPTIONS] if s not in self.svcs]
        self.assertEqual(stale, [], "an exception names a service that no longer exists")

    def test_exceptions_are_still_needed(self):
        self.assertEqual([s for s in NO_COMPOSE_HEALTHCHECK if has_key(self.svcs.get(s, []), "healthcheck")], [])
        self.assertEqual([s for s in NO_NEW_PRIVILEGES_EXCEPTIONS if has_no_new_privileges(self.svcs.get(s, []))], [])

    def test_no_privileged_containers(self):
        self.assertEqual([s for s, lines in self.svcs.items() if any(re.match(r"^    privileged:\s*true", ln) for ln in lines)], [])

    def test_parser_on_a_small_file(self):
        text = ("x-a: &a\n  b: 1\nservices:\n  one:\n    container_name: one\n    healthcheck:\n"
                "      test: [CMD, 'true']\n    security_opt:\n      - no-new-privileges:true\n"
                "  two:  # comment\n    container_name: two\nvolumes:\n  data:\n")
        s = services(text)
        self.assertEqual(sorted(s), ["one", "two"])
        self.assertTrue(has_key(s["one"], "healthcheck") and has_no_new_privileges(s["one"]))
        self.assertFalse(has_key(s["two"], "healthcheck") or has_no_new_privileges(s["two"]))


if __name__ == "__main__":
    unittest.main()
