"""/fix → 🔁 Retry the deploy: there only when main's newest commit isn't fully applied, and it runs
scripts/pi-deploy.sh outside the bot. A throwaway git repo and state folder; nothing is started."""
import fcntl
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import fixer


class RetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.join(tmp.name, "repo")
        self.state = os.path.join(tmp.name, "state")
        os.makedirs(self.root)
        os.makedirs(self.state)
        self.env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        self.git("init", "-q", "-b", "main")
        self.old, self.new = self.commit("old"), self.commit("new <b>")
        self.git("update-ref", "refs/remotes/origin/main", self.new)
        self.started, self.start_rc = [], 0
        real = fixer._run

        def run(cmd, cwd, timeout=60):
            if "systemd-run" in cmd:
                self.started.append(cmd)
                return self.start_rc, "Failed to start"
            return real(cmd, cwd, timeout)
        for p in (mock.patch.object(fixer, "_repo", return_value=(self.root, fixer.BOT_DIR)),
                  mock.patch.object(fixer, "_run", run),
                  mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.state})):
            p.start()
            self.addCleanup(p.stop)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, name):
        self.git("commit", "-q", "--allow-empty", "-m", name)
        return self.git("rev-parse", "HEAD")

    def note(self, **files):
        for name, value in files.items():
            with open(os.path.join(self.state, "pi-deploy-" + name.replace("_", "-")), "w") as fh:
                fh.write(value + "\n")

    def has(self, name):
        return os.path.exists(os.path.join(self.state, "pi-deploy-" + name))

    def menu(self):
        text, kb = fixer._menu()
        return text, [b.callback_data for row in kb.inline_keyboard for b in row]

    def test_no_button_when_everything_is_applied_or_nothing_was_ever_deployed(self):
        self.assertNotIn("fx:D", self.menu()[1])
        self.note(applied=self.new, rejected=self.old)
        self.assertNotIn("fx:D", self.menu()[1])
        self.assertFalse(fixer.retry_deploy()[0])
        self.assertEqual(self.started, [])

    def test_a_rolled_back_commit_is_deployed_again(self):
        self.git("reset", "-q", "--hard", self.old)
        self.note(applied=self.old, rejected=self.new, last_error="abc 1")
        text, buttons = self.menu()
        self.assertIn("fx:D", buttons)
        self.assertIn("Rolled back", text)
        self.assertIn("new &lt;b&gt;", text)
        ok, text = fixer.retry_deploy()
        self.assertTrue(ok, text)
        cmd = self.started[0]
        self.assertEqual(cmd[-1], os.path.join(self.root, "scripts", "pi-deploy.sh"))
        self.assertIn("--user", cmd)                              # not a child of the bot
        self.assertFalse(any("PI_DEPLOY_HEALTH" in c for c in cmd))   # the health check stays on
        self.assertFalse(self.has("rejected"))                    # or pi-deploy.sh skips the commit
        self.assertFalse(self.has("last-error"))                  # or the same failure stays silent
        self.assertTrue(self.has("applied"))

    def test_code_updated_by_hand_after_a_rollback_still_needs_the_full_deploy(self):
        self.note(applied=self.old, rejected=self.new)            # HEAD is already at the new commit
        self.assertIn("fx:D", self.menu()[1])
        self.assertTrue(fixer.retry_deploy()[0])

    def test_a_cut_off_deploy_can_be_retried(self):
        self.note(applied=self.old)
        self.assertIn("Not fully applied", self.menu()[0])
        self.assertTrue(fixer.retry_deploy()[0])

    def test_not_while_another_deploy_runs(self):
        self.note(applied=self.old, rejected=self.new)
        fd = os.open(self.root, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        ok, text = fixer.retry_deploy()
        self.assertFalse(ok)
        self.assertIn("running", text)
        self.assertEqual(self.started, [])
        self.assertTrue(self.has("rejected"))

    def test_a_failed_start_keeps_the_rollback_mark(self):
        self.note(applied=self.old, rejected=self.new)
        self.start_rc = 1
        ok, text = fixer.retry_deploy()
        self.assertFalse(ok)
        self.assertIn("Failed to start", text)
        self.assertEqual(fixer._read_state("pi-deploy-rejected"), self.new)


if __name__ == "__main__":
    unittest.main()
