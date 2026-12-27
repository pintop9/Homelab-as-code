"""Healthchecks.io ping (scripts/healthchecks-ping.sh, timer from scripts/install-healthchecks-ping.sh).

The ping runs with a fake curl on PATH: nothing leaves the machine, and the tests can see the
address it was given and check that it is never printed.
"""
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PING = ROOT / "scripts" / "healthchecks-ping.sh"
INSTALL = ROOT / "scripts" / "install-healthchecks-ping.sh"
PING_URL = "https://hc-ping.com/test-check-0000"


class Ping(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env_file = self.tmp / ".env"
        self.calls = self.tmp / "calls"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.curl_exit = 0
        self.down = []            # check addresses that don't answer (curl exits 22 for them)
        self.root_env = self.tmp / "root.env"
        self.root_env.write_text("UPLINK_PUBLIC_URL=https://jellyfin.example.com/health\n")
        self.state = self.tmp / "state" / "failures"

    def run_ping(self):
        curl = self.bin / "curl"
        down = " ".join(self.down)
        curl.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" >> "{self.calls}"\n'
                        f'for a in "$@"; do for d in {down}; do [[ $a == "$d" ]] && exit 22; done; done\n'
                        f'echo "curl: (6) Could not resolve host for $*" >&2\nexit {self.curl_exit}\n')
        curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", HEALTHCHECKS_ENV_FILE=str(self.env_file),
                   HEALTHCHECKS_ROOT_ENV=str(self.root_env), HEALTHCHECKS_STATE_FILE=str(self.state),
                   HEALTHCHECKS_COMPOSE_FILE=str(self.tmp / "no-compose.yml"))
        return subprocess.run(["bash", str(PING)], env=env, capture_output=True, text=True, timeout=30)

    def sent_to(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_not_set_sends_nothing(self):
        for content in (None, "TELEGRAM_BOT_TOKEN=x\n", "HEALTHCHECKS_PING_URL=\n"):
            with self.subTest(content=content):
                if content is None:
                    self.env_file.unlink(missing_ok=True)
                else:
                    self.env_file.write_text(content)
                r = self.run_ping()
                self.assertEqual(r.returncode, 0)
                self.assertIn("nothing sent", r.stdout)
                self.assertEqual(self.sent_to(), [])

    def test_pings_the_url_and_never_prints_it(self):
        self.env_file.write_text(f'TELEGRAM_BOT_TOKEN=x\nHEALTHCHECKS_PING_URL="{PING_URL}"\n')
        r = self.run_ping()
        self.assertEqual(r.returncode, 0)
        self.assertIn(PING_URL, self.sent_to())
        self.assertIn("ping sent", r.stdout)
        self.assertNotIn("test-check-0000", r.stdout + r.stderr)

    def test_unreachable_is_not_a_failed_unit_and_stays_quiet(self):
        self.env_file.write_text(f"HEALTHCHECKS_PING_URL={PING_URL}\n")
        self.curl_exit = 6
        r = self.run_ping()
        self.assertEqual(r.returncode, 0)
        self.assertIn("couldn't reach", r.stdout)
        self.assertNotIn("test-check-0000", r.stdout + r.stderr)

    def pinged(self):
        """The Healthchecks.io addresses this run sent to (not the app checks)."""
        return [a for a in self.sent_to() if a.startswith(PING_URL)]

    def test_checks_jellyfin_on_the_pi_and_from_outside_before_pinging(self):
        self.env_file.write_text(f"HEALTHCHECKS_PING_URL={PING_URL}\n")
        r = self.run_ping()
        self.assertIn("http://127.0.0.1:8096/health", self.sent_to())
        self.assertIn("https://jellyfin.example.com/health", self.sent_to())
        self.assertEqual(self.pinged(), [PING_URL])
        self.assertIn("ping sent", r.stdout)

    def test_a_failing_check_reports_fail_only_after_three_runs_in_a_row(self):
        self.env_file.write_text(f"HEALTHCHECKS_PING_URL={PING_URL}\n")
        self.down = ["http://127.0.0.1:8096/health"]
        for n in (1, 2):                      # Jellyfin may still be starting: the usual ping
            self.calls.unlink(missing_ok=True)
            r = self.run_ping()
            self.assertEqual(self.pinged(), [PING_URL], n)
            self.assertIn(f"Jellyfin doesn't answer on the Pi ({n} of 3", r.stdout)
        self.calls.unlink(missing_ok=True)
        r = self.run_ping()
        self.assertEqual(self.pinged(), [PING_URL + "/fail"])
        self.assertIn("Jellyfin doesn't answer on the Pi", self.sent_to())    # the reason goes along
        self.assertIn("failure report sent", r.stdout)
        self.assertNotIn("test-check-0000", r.stdout + r.stderr)
        # it answers again: the usual ping ends the alert, and the count starts over
        self.down = []
        self.calls.unlink(missing_ok=True)
        self.run_ping()
        self.assertEqual(self.pinged(), [PING_URL])
        self.assertFalse(self.state.exists())

    def test_outside_check_names_the_tunnel_and_can_be_skipped(self):
        self.env_file.write_text(f"HEALTHCHECKS_PING_URL={PING_URL}\nHEALTHCHECKS_FAIL_AFTER=1\n")
        self.down = ["https://jellyfin.example.com/health"]
        r = self.run_ping()
        self.assertEqual(self.pinged(), [PING_URL + "/fail"])
        self.assertIn("tunnel", r.stdout)
        self.root_env.write_text("UPLINK_PUBLIC_URL=none\n")
        self.calls.unlink(missing_ok=True)
        self.run_ping()
        self.assertNotIn("https://jellyfin.example.com/health", self.sent_to())
        self.assertEqual(self.pinged(), [PING_URL])

    def test_outside_address_defaults_to_the_compose_files(self):
        self.env_file.write_text(f"HEALTHCHECKS_PING_URL={PING_URL}\n")
        self.root_env.write_text("")
        compose = self.tmp / "no-compose.yml"
        compose.write_text("      - UPLINK_PUBLIC_URL=${UPLINK_PUBLIC_URL:-https://jf.example.org/health}\n")
        self.run_ping()
        self.assertIn("https://jf.example.org/health", self.sent_to())
        real = (ROOT / "docker-compose.yml").read_text()
        self.assertIn("UPLINK_PUBLIC_URL=${UPLINK_PUBLIC_URL:-https://", real, "the ping reads this default")

    def test_app_checks_off_is_the_old_ping(self):
        self.env_file.write_text(f"HEALTHCHECKS_PING_URL={PING_URL}\nHEALTHCHECKS_APP_CHECKS=off\n")
        self.down = ["http://127.0.0.1:8096/health"]
        for _ in range(4):
            self.run_ping()
        self.assertNotIn("http://127.0.0.1:8096/health", self.sent_to())
        self.assertNotIn(PING_URL + "/fail", self.sent_to())

    def test_jellyfin_url_from_the_bots_env(self):
        self.env_file.write_text(f"HEALTHCHECKS_PING_URL={PING_URL}\nJELLYFIN_URL=http://192.168.1.20:8096/\n")
        self.run_ping()
        self.assertIn("http://192.168.1.20:8096/health", self.sent_to())

    def test_not_an_https_url_is_refused_without_printing_it(self):
        for bad in ("http://hc-ping.com/test-check-0000", "hc-ping.com/test-check-0000",
                    "https://hc-ping.com/"):
            with self.subTest(bad=bad):
                self.env_file.write_text(f"HEALTHCHECKS_PING_URL={bad}\n")
                r = self.run_ping()
                self.assertEqual(r.returncode, 2)
                self.assertEqual(self.sent_to(), [])
                self.assertNotIn("test-check-0000", r.stdout + r.stderr)


class Installer(unittest.TestCase):
    def setUp(self):
        self.text = INSTALL.read_text()

    def test_needs_root_and_can_be_removed(self):
        self.assertIn("[[ $EUID -eq 0 ]]", self.text)
        self.assertIn("--remove", self.text)

    def test_runs_as_the_repo_owner_every_5_minutes_outside_docker(self):
        self.assertIn("User=$USER_NAME", self.text)
        self.assertIn("OnUnitActiveSec=5min", self.text)
        self.assertIn("ExecStart=/bin/bash $REPO/scripts/healthchecks-ping.sh", self.text)
        self.assertNotIn("SupplementaryGroups=docker", self.text)
        self.assertNotIn("docker.service", self.text)

    def test_the_url_never_goes_into_the_unit_files(self):
        self.assertNotIn("HEALTHCHECKS_PING_URL=", self.text.split("cat >")[1])

    def test_root_step_and_env_card(self):
        rows = [ln.split("\t") for ln in (ROOT / "scripts" / "steps" / "steps.tsv").read_text().splitlines()
                if ln.strip() and not ln.startswith("#")]
        by_id = {r[0]: r for r in rows}
        step = by_id["pi-healthchecks-ping"]
        self.assertEqual((step[1], step[4]), ("pi", "scripts/install-healthchecks-ping.sh"))
        env = by_id["env-healthchecks-url"]
        self.assertEqual((env[1], env[4]), ("env", "HEALTHCHECKS_PING_URL"))
        ids = [r[0] for r in rows]
        self.assertLess(ids.index("env-healthchecks-url"), ids.index("pi-healthchecks-ping"),
                        "the .env card comes before the step, so its first ping already counts")

    def test_setting_is_in_the_template_empty(self):
        example = (ROOT / "scripts" / "gsbot" / ".env.example").read_text()
        self.assertIn("\nHEALTHCHECKS_PING_URL=\n", example)


if __name__ == "__main__":
    unittest.main()
