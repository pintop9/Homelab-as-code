"""Every Hermes test folder is run by a workflow, so a new one can't sit outside CI.

hermes/status/tests was in that state until 2026-12-25: hermes-status.py (what hermes-health.py and
the bot's /hermes status read) had tests that no check ran.
"""
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[3]


class HermesTestsRunInCI(unittest.TestCase):
    def test_every_hermes_tests_folder_is_in_a_workflow(self):
        workflows = "\n".join(p.read_text() for p in (ROOT / ".github" / "workflows").glob("*.yml"))
        folders = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "hermes").glob("*/tests")
                         if any(p.glob("test_*.py")))
        self.assertTrue(folders)
        for f in folders:
            parent = f.rsplit("/", 1)[0]
            # pi-checks.yml names the folder; hermes-image.yml runs "discover -s tests" inside hermes/ssh-mcp
            ran = f in workflows or (f"working-directory: {parent}" in workflows and "discover -s tests" in workflows)
            with self.subTest(folder=f):
                self.assertTrue(ran, f"{f} has tests but no workflow runs them (.github/workflows/pi-checks.yml)")


if __name__ == "__main__":
    unittest.main()
