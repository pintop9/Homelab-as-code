"""Tests for scripts/pi-weekly-maintenance.sh: the Sunday (no terminal) run uses safe-update.sh, the
old path hands every running service to one `compose pull` / `compose up -d`, and the clean-up keeps
compose containers.

Run: python3 -m unittest discover -s scripts/tests -v   (or: cd scripts/tests && python3 -m unittest test_weekly_maintenance)
The real script runs from a copy in a temp folder: /opt/logs and /etc/fstab are rewritten by sed to
paths inside it (they are hard-coded in the script), so its repo folder is the temp one too (no
sd_cleanup.py there: step 5b is skipped). docker, apt, sudo, curl and the rest are stand-ins first in PATH.
"""
from __future__ import annotations

import os
import pty
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "pi-weekly-maintenance.sh"

# docker: every call is logged one per line; compose lists 5 services, 4 of them running (no qbittorrent)
FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_LOG"
case "$1" in
  info) exit 0 ;;
  compose)
    case "$*" in
      *"config --services"*) printf '%s\n' sonarr jellyfin qbittorrent kometa pihole radarr ;;
      *"ps --services"*) printf '%s\n' sonarr jellyfin radarr pihole ;;
    esac ;;
  ps)
    case "$*" in
      *"label!="*) echo "Error response from daemon: invalid filter 'label!'" >&2; exit 1 ;;  # as the real one
      *"com.docker.compose.project"*) printf '%s\n' "" drive drive ;;   # one label per stopped container
    esac ;;
esac
exit 0
"""
FAKE_GENERIC = '#!/usr/bin/env bash\necho "$(basename "$0") $*" >> "$FAKE_LOG"\nexit 0\n'
FAKE_SUDO = '#!/usr/bin/env bash\necho "sudo $*" >> "$FAKE_LOG"\nexit 0\n'
FAKE_SAFE = '#!/usr/bin/env bash\necho "safe-update $*" >> "$FAKE_LOG"\nexit 0\n'
STUBS = ["apt-get", "apt", "curl", "vcgencmd", "systemctl", "findmnt", "mount", "mountpoint", "mail"]


def _exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class WeeklyTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        t = Path(self._tmp.name)
        self.t = t
        (t / "bin").mkdir()
        (t / "logs").mkdir()
        (t / "repo" / "scripts").mkdir(parents=True)
        self.log = t / "calls.log"
        self.log.touch()
        _exe(t / "bin" / "docker", FAKE_DOCKER)
        _exe(t / "bin" / "sudo", FAKE_SUDO)
        for name in STUBS:
            _exe(t / "bin" / name, FAKE_GENERIC)
        _exe(t / "safe-update.sh", FAKE_SAFE)
        (t / "fstab").write_text("")
        (t / "docker-compose.yml").write_text("services:\n  sonarr:\n    image: sonarr:1\n")
        text = SCRIPT.read_text()
        text = text.replace("/opt/logs", str(t / "logs")).replace("/etc/fstab", str(t / "fstab"))
        self.assertNotIn("/opt/logs", text)
        self.script = t / "repo" / "scripts" / "pi-weekly-maintenance.sh"
        _exe(self.script, text)

    def env(self, **extra):
        e = {k: v for k, v in os.environ.items() if k not in ("SAFE_UPDATE", "COMPOSE_FILE")}
        e.update(
            PATH=f"{self.t / 'bin'}:{e['PATH']}",
            FAKE_LOG=str(self.log),
            MAIN_COMPOSE_FILE=str(self.t / "docker-compose.yml"),
            SAFE_UPDATE_SCRIPT=str(self.t / "safe-update.sh"),
            PI_MAINTENANCE_SETTINGS=str(self.t / "no-settings"),
        )
        e.update(extra)
        return e

    def run_script(self, *args, **extra):
        p = subprocess.run(["bash", str(self.script), *args], env=self.env(**extra), cwd=self.t,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        return p, self.log.read_text().splitlines()

    def run_tty(self, answer: str):
        master, slave = pty.openpty()
        os.write(master, answer.encode())
        p = subprocess.Popen(["bash", str(self.script)], env=self.env(), cwd=self.t, stdin=slave,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(slave)
        try:
            p.wait(timeout=60)
        finally:
            os.close(master)
        return self.log.read_text().splitlines()

    def test_no_terminal_uses_safe_update(self):
        p, calls = self.run_script()
        self.assertTrue(any(c.startswith("safe-update ") for c in calls), calls)
        self.assertFalse([c for c in calls if " up " in c + " "], calls)

    def test_no_safe_one_pull_one_up_with_running_services(self):
        p, calls = self.run_script("--no-safe")
        self.assertFalse([c for c in calls if c.startswith("safe-update")], calls)
        pulls = [c for c in calls if re.search(r"compose .* pull ", c)]
        ups = [c for c in calls if re.search(r"compose .* up -d", c)]
        self.assertEqual(len(pulls), 1, calls)
        self.assertEqual(len(ups), 1, calls)
        for line in (pulls[0], ups[0]):
            self.assertTrue(line.endswith(" sonarr jellyfin radarr"), line)
            self.assertNotIn("qbittorrent", line)
            self.assertNotIn("kometa", line)
            self.assertNotIn("pihole", line)
        self.assertNotIn("command not found", p.stdout + p.stderr)

    def test_settings_no_keeps_old_way(self):
        p, calls = self.run_script(SAFE_UPDATE="no")
        self.assertFalse([c for c in calls if c.startswith("safe-update")], calls)
        self.assertTrue([c for c in calls if " up -d" in c], calls)

    def test_missing_safe_script_falls_back(self):
        p, calls = self.run_script(SAFE_UPDATE_SCRIPT=str(self.t / "nope.sh"))
        self.assertIn("is missing", p.stdout)
        self.assertTrue([c for c in calls if " up -d" in c], calls)

    def test_prune_keeps_compose_containers(self):
        p, calls = self.run_script("--no-safe")
        prune = [c for c in calls if c.startswith("docker container prune")]
        self.assertEqual(len(prune), 1, calls)
        self.assertIn("label!=com.docker.compose.project", prune[0])
        self.assertIn("removed 1 stopped container", p.stdout)
        self.assertTrue([c for c in calls if c.startswith("docker network prune")], "the run stopped early")

    def test_terminal_empty_answer_is_safe_mode(self):
        calls = self.run_tty("\n")
        self.assertTrue(any(c.startswith("safe-update ") for c in calls), calls)

    def test_terminal_no_answer_is_old_way(self):
        calls = self.run_tty("n\n")
        self.assertFalse([c for c in calls if c.startswith("safe-update")], calls)
        self.assertTrue([c for c in calls if " up -d" in c], calls)


if __name__ == "__main__":
    unittest.main()
