"""scripts/ci/sandbox-test.sh: starts containers as arm64 on a throwaway machine.

These tests never start Docker: `docker`, `sudo` and `dockerd` are fakes that record each call
and fail, so a test that reaches them would show up in the call log."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci" / "sandbox-test.sh"


class SandboxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        # a copy of the script in a repo-shaped folder, so it cd's there and not into this checkout
        (self.tmp / "repo" / "scripts" / "ci").mkdir(parents=True)
        (self.tmp / "repo" / "scripts" / "gsbot").mkdir(parents=True)
        shutil.copy(SCRIPT, self.tmp / "repo" / "scripts" / "ci" / "sandbox-test.sh")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.calls = self.tmp / "calls"
        for tool in ("docker", "sudo", "dockerd"):
            f = self.bin / tool
            f.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{self.calls}"\nexit 1\n')
            f.chmod(0o755)

    def run_it(self, *args):
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}")
        return subprocess.run(["bash", str(self.tmp / "repo" / "scripts" / "ci" / "sandbox-test.sh"), *args],
                              capture_output=True, text=True, timeout=30, env=env)

    def called(self):
        return self.calls.read_text() if self.calls.exists() else ""

    def test_help(self):
        p = self.run_it("--help")
        self.assertEqual(p.returncode, 0)
        self.assertIn("--all", p.stdout)
        self.assertEqual(self.called(), "")

    def test_unknown_option_is_refused(self):
        p = self.run_it("--fast")
        self.assertEqual(p.returncode, 2)
        self.assertIn("unknown option", p.stderr)
        self.assertEqual(self.called(), "")

    def test_refuses_a_checkout_with_the_bots_settings(self):
        # the Pi's checkout has scripts/gsbot/.env: smoke.sh would chown /mnt/HDD there
        (self.tmp / "repo" / "scripts" / "gsbot" / ".env").write_text("X=1\n")
        p = self.run_it("sonarr")
        self.assertEqual(p.returncode, 1)
        self.assertIn("looks like the Pi", p.stderr)
        self.assertEqual(self.called(), "", "it must stop before touching Docker or sudo")

    def test_without_docker_or_sudo_it_stops(self):
        if any(Path(d).exists() for d in ("/etc/gsbot-ci",)):
            self.skipTest("this is the Pi's runner: the refusal comes first")
        p = self.run_it("sonarr")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("::error::", p.stderr)
        self.assertNotIn("sudo env", self.called(), "no daemon may be started without sudo")

    def test_a_daemon_that_dies_stops_the_run_at_once(self):
        if Path("/etc/gsbot-ci").exists():
            self.skipTest("this is the Pi's runner: the refusal comes first")
        # sudo that allows itself and runs the command; dockerd that exits straight away
        (self.bin / "sudo").write_text(
            '#!/bin/sh\n[ "$1" = -n ] && exit 0\n'
            '[ "$1" = env ] && { shift; while [ "${1#*=}" != "$1" ]; do shift; done; }\nexec "$@"\n')
        p = self.run_it("sonarr")
        self.assertEqual(p.returncode, 1)
        self.assertIn("didn't start", p.stderr)


class CleanupTest(unittest.TestCase):
    """Every compose service has a profile, and `docker compose down` without --profile leaves the
    containers that `up <names>` started: on a reused machine the next round then clashed with them."""

    def test_downs_cover_every_profile(self):
        for path in (SCRIPT, ROOT / "scripts" / "ci" / "smoke.sh"):
            downs = [ln for ln in path.read_text(encoding="utf-8").splitlines()
                     if " down " in ln and not ln.lstrip().startswith("#")]
            self.assertTrue(downs, path.name)
            for ln in downs:
                self.assertIn("--profile '*'", ln, f"{path.name}: {ln.strip()}")


if __name__ == "__main__":
    unittest.main()
