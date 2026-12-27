"""/fix → ⏪ Rollback goes back one update: to the commit the checkout was on before its latest
update, however that update arrived. Each test builds a small throwaway git repo."""
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import fixer


class RollbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.join(tmp.name, "repo")
        self.state = os.path.join(tmp.name, "state")
        os.makedirs(self.root)
        self.env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        self.git("init", "-q", "-b", "main")
        self.shas = [self.commit(f"c{i}") for i in range(5)]          # c0..c4, HEAD at c4
        for p in (mock.patch.object(fixer, "_repo", return_value=(self.root, fixer.BOT_DIR)),
                  mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.state})):
            p.start()
            self.addCleanup(p.stop)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, name):
        with open(os.path.join(self.root, "f.txt"), "w") as fh:
            fh.write(name)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", name)
        return self.git("rev-parse", "HEAD")

    def deploys(self, *indexes):
        """The checkout as a Pi that was updated to each of these commits in turn."""
        self.git("reset", "-q", "--hard", self.shas[indexes[0]])
        self.git("reflog", "expire", "--expire=now", "--all")
        for i in indexes[1:]:
            self.git("merge", "-q", "--ff-only", self.shas[i])
        self.git("update-ref", "refs/remotes/origin/main", self.shas[-1])

    def state_file(self, name):
        with open(os.path.join(self.state, name)) as fh:
            return fh.read().strip()

    def test_goes_back_one_update_not_to_an_old_backup(self):
        self.deploys(0, 1, 3, 4)                    # the last update brought one commit
        t = fixer.rollback_target(self.root)
        self.assertEqual((t["sha"], t["commits"]), (self.shas[3], 1))
        ok, text = fixer.rollback()
        self.assertTrue(ok, text)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.shas[3])
        self.assertIn("1 commit(s)", text)

    def test_an_update_of_several_commits_is_undone_as_one(self):
        self.deploys(0, 1, 4)                       # one update, three commits
        self.assertEqual(fixer.rollback_target(self.root)["commits"], 3)
        self.assertTrue(fixer.rollback()[0])
        self.assertEqual(self.git("rev-parse", "HEAD"), self.shas[1])

    def test_a_second_rollback_goes_further_back_never_forward(self):
        self.deploys(0, 1, 3, 4)
        fixer.rollback()                            # to c3; the reflog's newest other entry is now c4
        self.assertEqual(fixer.rollback_target(self.root)["sha"], self.shas[1])
        fixer.rollback()
        self.assertEqual(self.git("rev-parse", "HEAD"), self.shas[1])

    def test_nothing_earlier_on_record(self):
        self.deploys(4)
        self.assertIsNone(fixer.rollback_target(self.root))
        ok, text = fixer.rollback()
        self.assertFalse(ok)
        self.assertIn("Nothing to go back to", text)
        self.assertFalse(fixer.rollback_ask()[0])

    def test_the_automatic_deploy_is_told_to_wait_for_the_next_merge(self):
        self.deploys(0, 3, 4)
        fixer.rollback()
        self.assertEqual(self.state_file("pi-deploy-applied"), self.shas[3])
        self.assertEqual(self.state_file("pi-deploy-rejected"), self.shas[4])     # main's newest commit

    def test_local_changes_block_it(self):
        self.deploys(0, 3, 4)
        with open(os.path.join(self.root, "f.txt"), "w") as fh:
            fh.write("edited on the Pi")
        ok, text = fixer.rollback()
        self.assertFalse(ok)
        self.assertIn("Local code changes", text)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.shas[4])

    def test_the_question_names_both_commits(self):
        self.deploys(0, 2, 4)
        can, text = fixer.rollback_ask()
        self.assertTrue(can)
        self.assertIn("2 commit(s)", text)
        self.assertIn(self.shas[4][:7], text)
        self.assertIn(self.shas[2][:7], text)
        self.assertIn("c2", text)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.shas[4])             # asking changes nothing

    def test_without_a_git_checkout_the_backup_is_still_used(self):
        with mock.patch.object(fixer, "_repo", return_value=(None, fixer.BOT_DIR)), \
                mock.patch.object(fixer, "BACKUP_DIR", os.path.join(self.state, "none")):
            self.assertEqual(fixer.rollback(), (False, "No backup yet — backups are made before every ⬆️ update."))
            self.assertFalse(fixer.rollback_ask()[0])


if __name__ == "__main__":
    unittest.main()
