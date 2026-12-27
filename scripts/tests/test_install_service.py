"""scripts/gsbot/install-service.sh --unit-only and --restore-unit, run for real on a temp unit file
with stand-ins for systemctl, systemd-analyze and sudo: nothing touches the live bot."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

GSBOT = Path(__file__).resolve().parents[1] / "gsbot"


class UnitOnly(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bot = self.tmp / "gsbot"
        self.bot.mkdir()
        shutil.copy(GSBOT / "install-service.sh", self.bot)
        self.unit = self.tmp / "etc" / "gsbot.service"
        self.unit.parent.mkdir()
        self.old = (f"[Service]\nExecStart={self.bot}/venv/bin/python3 {self.bot}/gsbot2.py\nRestart=on-failure\n")
        self.unit.write_text(self.old)
        self.calls = self.tmp / "calls"
        self.calls.write_text("")
        bin_ = self.tmp / "bin"
        bin_.mkdir()
        for name, body in (("systemctl", 'echo "systemctl $*" >> "$CALLS"'),
                           ("systemd-analyze", 'echo "verify" >> "$CALLS"; for f; do :; done; cp "$f" "$CALLS.unit"; '
                                               '[[ -z "${BAD_UNIT:-}" ]] || { echo "bad setting"; exit 1; }'),
                           ("sudo", "exit 0"), ("stat", "echo someone")):
            (bin_ / name).write_text(f"#!/bin/bash\n{body}\n")
            (bin_ / name).chmod(0o755)
        self.env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "CALLS": str(self.calls),
                    "GSBOT_UNIT_FILE": str(self.unit)}

    def run_it(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(self.bot / "install-service.sh"), *args], env={**self.env, **env},
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)

    def backups(self) -> list[Path]:
        return sorted(self.unit.parent.glob("gsbot.service.bak.*"))

    def test_writes_the_unit_and_never_restarts_the_bot(self) -> None:
        r = self.run_it("--unit-only")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        text = self.unit.read_text().splitlines()
        for line in ("Restart=always", "RestartSec=10", "StartLimitIntervalSec=0", "Environment=PYTHONUNBUFFERED=1"):
            self.assertIn(line, text)
        # verified before it was put in place, then only a reload: no restart, start, stop or enable
        self.assertEqual(self.calls.read_text().splitlines(), ["verify", "systemctl daemon-reload"])
        self.assertEqual([b.read_text() for b in self.backups()], [self.old])
        self.assertEqual(self.unit.stat().st_mode & 0o777, 0o644)
        self.assertNotIn("fstab", r.stdout)
        self.assertNotIn("Docker", r.stdout)

    def test_a_unit_that_fails_the_check_leaves_the_old_one(self) -> None:
        r = self.run_it("--unit-only", BAD_UNIT="1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("bad setting", r.stdout + r.stderr)
        self.assertEqual(self.unit.read_text(), self.old)
        self.assertEqual(self.calls.read_text().splitlines(), ["verify"])
        self.assertEqual([p.name for p in self.unit.parent.iterdir()], ["gsbot.service"])

    def test_restore_brings_the_old_unit_back_even_after_a_second_run(self) -> None:
        self.assertEqual(self.run_it("--unit-only").returncode, 0)
        self.assertEqual(self.run_it("--unit-only").returncode, 0)     # nothing to change: no new backup
        self.assertEqual(len(self.backups()), 1)
        self.calls.write_text("")
        r = self.run_it("--restore-unit")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.unit.read_text(), self.old)
        self.assertEqual(self.calls.read_text().splitlines(), ["systemctl daemon-reload"])

    def test_restore_without_a_backup_is_an_error(self) -> None:
        r = self.run_it("--restore-unit")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no backup", r.stdout + r.stderr)
        self.assertEqual(self.unit.read_text(), self.old)

    def test_it_never_asks_a_bot_run_from_elsewhere_is_an_error(self) -> None:
        self.unit.write_text("[Service]\nExecStart=/opt/other/bot.py\n")
        r = self.run_it("--unit-only")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("somewhere else", r.stdout + r.stderr)
        self.assertIn("/opt/other/bot.py", self.unit.read_text())
        self.assertEqual(self.calls.read_text(), "")

    def test_the_full_install_still_needs_root(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("runs as root")
        self.assertIn("Run with sudo", self.run_it().stdout)

    @unittest.skipUnless(shutil.which("systemd-analyze"), "needs systemd-analyze")
    def test_the_real_check_accepts_the_unit(self) -> None:
        self.assertEqual(self.run_it("--unit-only").returncode, 0)
        r = subprocess.run([shutil.which("systemd-analyze"), "verify", "--man=no", "--recursive-errors=no",
                            str(self.unit)], capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout + r.stderr), (0, ""))


if __name__ == "__main__":
    unittest.main()
