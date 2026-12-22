"""Tests for scripts/ci/refresh-runner.sh: the automatic runner refresh waits for a running test.

Run: python3 -m unittest discover -s scripts/tests -v
pgrep, systemctl, curl and install-pi-runner.sh are stand-ins that write what they were asked to
one log, so the tests check the order: wait while busy, stop the runner, refresh, report.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ci" / "refresh-runner.sh"

# busy while the counter file says so: each pgrep call uses one "busy" answer
FAKE_PGREP = """#!/usr/bin/env bash
echo "pgrep $*" >> "$FAKE_LOG"
n=$(cat "$FAKE_BUSY")
if (( n > 0 )); then echo $((n - 1)) > "$FAKE_BUSY"; echo 4242; exit 0; fi
[[ "$n" == forever ]] && { echo 4242; exit 0; }
exit 1
"""
FAKE_SYSTEMCTL = """#!/usr/bin/env bash
echo "systemctl $*" >> "$FAKE_LOG"
if [[ "$1" == list-units ]]; then
  # A running oneshot test unit is "activating", so it only shows when that state is asked for
  [[ -n "${FAKE_PH_ACTIVE:-}" && "$*" == *activating* ]] && echo "pihole-ci-test@run1.service loaded activating start Pi-hole test"
fi
exit 0
"""
FAKE_CURL = """#!/usr/bin/env bash
for a in "$@"; do case "$a" in text=*) echo "telegram ${a#text=}" >> "$FAKE_LOG" ;; esac; done
"""
FAKE_INSTALLER = """#!/usr/bin/env bash
echo "installer $*" >> "$FAKE_LOG"
echo "✔ refreshed"
exit "${FAKE_INSTALL_RC:-0}"
"""


def write_exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class RefreshRunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        b = self.tmp / "bin"
        b.mkdir()
        write_exe(b / "pgrep", FAKE_PGREP)
        write_exe(b / "systemctl", FAKE_SYSTEMCTL)
        write_exe(b / "curl", FAKE_CURL)
        write_exe(self.tmp / "installer.sh", FAKE_INSTALLER)
        self.log = self.tmp / "log"
        self.log.write_text("")
        self.busy = self.tmp / "busy"
        self.busy.write_text("0")
        env_file = self.tmp / "gsbot.env"
        env_file.write_text("TELEGRAM_BOT_TOKEN=test-token-not-real\nTELEGRAM_ALLOWED_USER_ID=42\n")
        self.env = {**os.environ, "PATH": f"{b}:{os.environ['PATH']}",
                    "FAKE_LOG": str(self.log), "FAKE_BUSY": str(self.busy),
                    "RUNNER_INSTALLER": str(self.tmp / "installer.sh"),
                    "RUNNER_NOTIFY_ENV": str(env_file),
                    "RUNNER_IDLE_STEP": "1", "RUNNER_IDLE_WAIT": "2"}

    def run_it(self, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(SCRIPT)], env={**self.env, **env},
                              capture_output=True, text=True, timeout=60)

    def steps(self) -> list[str]:
        """The log without the busy checks, in order."""
        return [ln for ln in self.log.read_text().splitlines()
                if not ln.startswith(("pgrep", "systemctl list-units"))]

    def test_idle_runner_is_refreshed_at_once(self) -> None:
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.steps(), [
            "systemctl stop gsbot-ci-runner.service",
            "installer --refresh",
            "telegram 🧪 Pi test runner refreshed after the merge.",
        ])
        self.assertNotIn("waiting", r.stdout)

    def test_waits_for_a_running_test_before_touching_anything(self) -> None:
        self.busy.write_text("3")
        r = self.run_it(RUNNER_IDLE_WAIT="60")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        log = self.log.read_text().splitlines()
        first_step = next(i for i, ln in enumerate(log) if ln.startswith("systemctl stop"))
        busy_checks = [i for i, ln in enumerate(log) if ln.startswith("pgrep")]
        self.assertGreaterEqual(len(busy_checks), 4)          # 3 busy answers, then idle
        self.assertTrue(all(i < first_step for i in busy_checks))
        self.assertIn("waiting for it to finish", r.stdout)
        self.assertIn("telegram 🧪 Pi test runner refreshed after the merge.", self.steps())

    def test_a_running_pihole_test_counts_as_busy(self) -> None:
        r = self.run_it(FAKE_PH_ACTIVE="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("waiting for it to finish", r.stdout)
        self.assertIn("was cancelled", self.steps()[-1])

    def test_gives_up_waiting_after_the_limit(self) -> None:
        self.busy.write_text("forever")
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.steps()[:2], ["systemctl stop gsbot-ci-runner.service", "installer --refresh"])
        self.assertIn("still running after 0 min, so it was cancelled; re-run it from the PR", self.steps()[-1])

    def test_failed_refresh_restarts_the_runner_and_says_so(self) -> None:
        r = self.run_it(FAKE_INSTALL_RC="3")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        steps = self.steps()
        self.assertEqual(steps[:3], ["systemctl stop gsbot-ci-runner.service", "installer --refresh",
                                     "systemctl start gsbot-ci-runner.service"])
        self.assertIn("refresh failed (exit 3)", steps[3])
        self.assertIn("back on its old setup", self.log.read_text())


class DeployHookTest(unittest.TestCase):
    """pi-deploy.sh starts the refresh (and only it) when scripts/ci/ changed."""

    def test_deploy_starts_only_the_refresh_unit(self) -> None:
        text = (SCRIPT.parents[1] / "pi-deploy.sh").read_text()
        self.assertIn("if changed '^scripts/ci/'", text)
        self.assertIn("$SUDO systemctl start --no-block gsbot-ci-refresh.service", text)

    def test_installer_allows_exactly_that_command(self) -> None:
        text = (SCRIPT.parent / "install-pi-runner.sh").read_text()
        self.assertIn("NOPASSWD: %s start --no-block %s", text)
        self.assertIn("RF_UNIT=gsbot-ci-refresh.service", text)
        self.assertIn("ExecStart=/bin/bash $ROOT/scripts/ci/refresh-runner.sh", text)


if __name__ == "__main__":
    unittest.main()
