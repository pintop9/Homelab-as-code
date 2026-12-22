"""Tests for the Pi's scheduled jobs and units: the weekly maintenance runs from the repo (never a
copy under /opt/scripts), and no unit the installers write is left behind as "failed".

Run: python3 -m unittest discover -s scripts/tests -v
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "scripts" / "install-weekly-maintenance.sh"
WEEKLY = ROOT / "scripts" / "pi-weekly-maintenance.sh"

# Only the migration that removes the old copies may still name /opt/scripts.
OPT_SCRIPTS_ALLOWED = {
    "scripts/install-weekly-maintenance.sh",
    "scripts/tests/test_pi_units.py",
    "README.md",          # "it also replaces an old /opt/scripts line"
    "pi/README.md",
}


class NoOptScriptsTest(unittest.TestCase):
    def test_nothing_runs_from_opt_scripts(self) -> None:
        files = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True,
                               check=True).stdout.split()
        bad = []
        for rel in files:
            path = ROOT / rel
            if rel in OPT_SCRIPTS_ALLOWED or not path.is_file():
                continue
            try:
                text = path.read_text(errors="ignore")
            except OSError:
                continue
            if "/opt/scripts" in text:
                bad.append(rel)
        self.assertEqual(bad, [], "these still point at /opt/scripts")

    def test_docs_only_mention_it_as_the_old_location(self) -> None:
        for rel in ("README.md", "pi/README.md"):
            for line in (ROOT / rel).read_text().splitlines():
                if "/opt/scripts" in line:
                    self.assertIn("old", line, f"{rel}: {line}")

    def test_weekly_script_finds_the_repo_itself(self) -> None:
        text = WEEKLY.read_text()
        self.assertNotIn("/home/pi/Drive", text)
        self.assertIn('REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"', text)
        self.assertIn('MAIN_COMPOSE_FILE="${MAIN_COMPOSE_FILE:-$REPO_DIR/docker-compose.yml}"', text)
        self.assertIn('SAFE_UPDATE_SCRIPT="${SAFE_UPDATE_SCRIPT:-$REPO_DIR/scripts/safe-update.sh}"', text)


class InstallWeeklyMaintenanceTest(unittest.TestCase):
    """Runs the real installer with a fake crontab and temp folders in place of /opt and /etc."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cron = self.tmp / "crontab.txt"
        fake = self.tmp / "crontab"
        fake.write_text(textwrap.dedent(f"""\
            #!/usr/bin/env bash
            if [[ "$1" == -l ]]; then [[ -f "{self.cron}" ]] && cat "{self.cron}" || exit 1
            else cat > "{self.cron}"; fi
            """))
        fake.chmod(0o755)
        self.old = self.tmp / "opt-scripts"
        self.settings = self.tmp / "pi-weekly-maintenance.env"
        self.env = {**os.environ, "CRONTAB": str(fake), "OLD_SCRIPTS_DIR": str(self.old),
                    "SETTINGS_FILE": str(self.settings), "LOG_DIR": str(self.tmp / "logs"),
                    "ALLOW_NON_ROOT": "1"}

    def install(self, *args: str) -> str:
        out = subprocess.run(["bash", str(INSTALL), *args], env=self.env, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        return out.stdout

    def job(self) -> str:
        return f"0 3 * * 0 /bin/bash {WEEKLY} >> {self.tmp / 'logs'}/weekly-maintenance.log 2>&1"

    def test_old_opt_line_is_replaced_and_others_kept(self) -> None:
        self.cron.write_text("15 4 * * * /usr/local/bin/backup.sh\n"
                             "0 3 * * 0   /opt/scripts/pi-weekly-maintenance.sh >> /opt/logs/weekly-maintenance.log 2>&1\n")
        self.install()
        self.assertEqual(self.cron.read_text().splitlines(),
                         ["15 4 * * * /usr/local/bin/backup.sh", self.job()])

    def test_second_run_changes_nothing(self) -> None:
        self.install()
        first = self.cron.read_text()
        self.assertIn("already runs", self.install())
        self.assertEqual(self.cron.read_text(), first)
        self.assertEqual(first.count("pi-weekly-maintenance.sh"), 1)

    def test_old_copies_deleted_and_real_settings_kept(self) -> None:
        self.old.mkdir()
        (self.old / "pi-weekly-maintenance.sh").write_text(textwrap.dedent("""\
            ENABLE_EMAIL=false
            EMAIL_TO="admin@example.com"
            ENABLE_TELEGRAM=true
            TELEGRAM_BOT_TOKEN="123:abc"
            TELEGRAM_CHAT_ID="42"
            """))
        (self.old / "safe-update.sh").write_text("old\n")
        self.install()
        self.assertFalse(self.old.exists(), "the emptied /opt/scripts folder should be gone")
        kept = self.settings.read_text()
        for line in ('ENABLE_TELEGRAM=true', 'TELEGRAM_BOT_TOKEN="123:abc"', 'TELEGRAM_CHAT_ID="42"'):
            self.assertIn(line, kept)
        for placeholder in ("EMAIL_TO", "ENABLE_EMAIL"):
            self.assertNotIn(placeholder, kept)
        self.assertEqual(stat.S_IMODE(self.settings.stat().st_mode), 0o600)

    def test_placeholders_only_make_no_settings_file(self) -> None:
        self.old.mkdir()
        (self.old / "pi-weekly-maintenance.sh").write_text(
            'ENABLE_TELEGRAM=false\nTELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"\nTELEGRAM_CHAT_ID="YOUR_CHAT_ID"\n')
        (self.old / "notes.txt").write_text("someone else's file\n")
        self.install()
        self.assertFalse(self.settings.exists())
        self.assertFalse((self.old / "pi-weekly-maintenance.sh").exists())
        self.assertTrue((self.old / "notes.txt").exists(), "other files under /opt/scripts are left alone")

    def test_dry_run_changes_nothing(self) -> None:
        self.cron.write_text("0 3 * * 0 /opt/scripts/pi-weekly-maintenance.sh\n")
        self.old.mkdir()
        (self.old / "pi-weekly-maintenance.sh").write_text("x\n")
        out = self.install("--dry-run")
        self.assertIn("would remove: 0 3 * * 0 /opt/scripts/pi-weekly-maintenance.sh", out)
        self.assertEqual(self.cron.read_text(), "0 3 * * 0 /opt/scripts/pi-weekly-maintenance.sh\n")
        self.assertTrue((self.old / "pi-weekly-maintenance.sh").exists())


class WeeklySettingsFileTest(unittest.TestCase):
    """The weekly script runs as root, so it reads only a settings file that only root can change."""

    def run_head(self, settings: Path) -> tuple[subprocess.CompletedProcess[str], Path]:
        # Everything up to the option parsing, then print what it decided (no apt, no Docker).
        text = WEEKLY.read_text()
        head = text[: text.index('for arg in "$@"; do')]
        script = Path(tempfile.mkdtemp()) / "scripts" / "head.sh"
        self.addCleanup(shutil.rmtree, script.parents[1], True)
        script.parent.mkdir()
        script.write_text(head + 'echo "TG=$ENABLE_TELEGRAM COMPOSE=$MAIN_COMPOSE_FILE"\n')
        out = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                             env={**os.environ, "PI_MAINTENANCE_SETTINGS": str(settings)})
        return out, script.parents[1]

    def test_compose_file_is_next_to_the_script(self) -> None:
        out, repo = self.run_head(Path("/nonexistent"))
        self.assertEqual(out.stdout.strip(), f"TG=false COMPOSE={repo}/docker-compose.yml", out.stderr)

    def test_file_others_can_write_is_ignored(self) -> None:
        settings = Path(tempfile.mkstemp()[1])
        self.addCleanup(settings.unlink)
        settings.write_text("ENABLE_TELEGRAM=true\n")
        settings.chmod(0o666)
        out, _ = self.run_head(settings)
        self.assertIn("TG=false", out.stdout)
        self.assertIn("ignoring", out.stderr)


class UnitsDontStayFailedTest(unittest.TestCase):
    def test_pihole_test_instances_are_collected(self) -> None:
        text = (ROOT / "scripts" / "ci" / "install-pi-runner.sh").read_text()
        unit = text[text.index("cat > /etc/systemd/system/$PH_UNIT"):]
        unit = unit[: unit.index("UNITEOF\n", unit.index("\n"))]
        self.assertIn("CollectMode=inactive-or-failed", unit[: unit.index("[Service]")])
        self.assertIn("systemctl reset-failed 'pihole-ci-test@*.service'", text)

    def test_old_updater_is_retired_with_its_failed_state(self) -> None:
        text = (ROOT / "scripts" / "install-auto-update.sh").read_text()
        self.assertIn("systemctl reset-failed pi-auto-update.service pi-auto-update.timer", text)
        self.assertIn("Environment=PI_DEPLOY_FALLBACK_SECONDS=$FALLBACK", text)
        unit = text[text.index('cat > "/etc/systemd/system/$UNIT.service"'):]
        unit = unit[: unit.index("\nEOF\n")]
        for line in unit.splitlines():
            if line.startswith("Environment="):
                self.assertNotIn("#", line, "systemd takes no comment after a value")
        self.assertIn("StartLimitIntervalSec=0", unit[: unit.index("[Service]")])


if __name__ == "__main__":
    unittest.main()
