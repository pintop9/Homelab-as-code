"""Tests for scripts/ci/scripts_check_scope.py: which PRs skip the slow part of the scripts check."""
import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / "ci" / "scripts_check_scope.py"
SPEC = importlib.util.spec_from_file_location("scripts_check_scope", PATH)
scs = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scs)


class ScopeTest(unittest.TestCase):
    def test_bot_docs_whatsapp_and_picc_only_are_light(self):
        self.assertEqual(scs.scope(["scripts/gsbot/gsbot2.py", "scripts/gsbot/tests/test_x.py",
                                    "docs/HOW_IT_WORKS.md", "whatsapp-bot/bot.py", "picc/app.py",
                                    "hermes/README.md"]), "light")

    def test_bot_env_example_is_light(self):
        self.assertEqual(scs.scope(["scripts/gsbot/.env.example"]), "light")

    def test_anything_the_check_reads_is_full(self):
        for f in ("scripts/pi-deploy.sh", "scripts/ci/pi-bot-test.sh", "scripts/seedbox/seedbox_sync.py",
                  ".github/workflows/pi-checks.yml", ".github/scripts/ai-review-gate.sh",
                  "config/pihole/adlists.txt", "docker-compose.yml", "hermes/ci/hermes-health.py",
                  "pc/auto-update.sh", "handheld/save-backup.sh", "install.sh", "scripts/tests/test_x.py"):
            with self.subTest(f=f):
                self.assertEqual(scs.scope(["docs/x.md", f]), "full")

    def test_shell_scripts_bash_syntax_checks_are_full(self):
        self.assertEqual(scs.scope(["scripts/gsbot/run.sh"]), "full")
        self.assertEqual(scs.scope(["whatsapp-bot/install.sh"]), "full")

    def test_readmes_the_old_path_test_reads_are_full(self):
        self.assertEqual(scs.scope(["README.md"]), "full")
        self.assertEqual(scs.scope(["pi/README.md"]), "full")

    def test_nothing_changed_is_full(self):
        self.assertEqual(scs.scope([]), "full")
        self.assertEqual(scs.scope(["", "  "]), "full")

    def test_command_line(self):
        out = subprocess.run([sys.executable, str(PATH)], input="picc/app.py\nscripts/gsbot/a.py\n",
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.strip(), "light")


if __name__ == "__main__":
    unittest.main()
