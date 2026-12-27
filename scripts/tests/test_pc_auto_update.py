"""Tests for pc/auto-update.sh: the PC's repos (Omarchy and WSL) follow GitHub's main by fast-forward
only, never lose a local edit or commit, leave other branches alone, and list the steps that need sudo.

Run: python3 -m unittest discover -s scripts/tests -v
Each test builds a throwaway "GitHub" (a bare repo) and a "PC" clone of it holding the real
auto-update.sh. systemctl and curl are stand-ins that log their calls.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "pc" / "auto-update.sh"

# systemctl: logs every call; "is-active" says yes for the units in $FAKE_ACTIVE
FAKE_SYSTEMCTL = """#!/usr/bin/env bash
echo "systemctl $*" >> "$FAKE_LOG"
if [[ "$*" == *is-active* ]]; then
  for u in ${FAKE_ACTIVE:-}; do [[ "$*" == *" $u"* ]] && exit 0; done
  exit 3
fi
[[ "$*" == *" cat "* ]] && exit 1
exit 0
"""
FAKE_CURL = """#!/usr/bin/env bash
echo "curl $*" >> "$FAKE_LOG"
"""


def _exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class AutoUpdateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log = self.tmp / "log"
        self.log.write_text("")
        bin_ = self.tmp / "bin"
        bin_.mkdir()
        _exe(bin_ / "systemctl", FAKE_SYSTEMCTL)
        _exe(bin_ / "curl", FAKE_CURL)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.conf = self.tmp / "conf"
        self.state = self.tmp / "state"
        self.env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "HOME": str(self.home),
                    "PC_AUTO_UPDATE_CONF": str(self.conf), "PC_AUTO_UPDATE_STATE": str(self.state),
                    "FAKE_LOG": str(self.log), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_CONFIG_NOSYSTEM": "1"}
        self.origin, self.pc = self.make_repo("homelab-as-code", {
            "pc/auto-update.sh": SCRIPT.read_text(),
            "pc/install-auto-update.sh": "#!/usr/bin/env bash\necho \"installer $*\" >> \"$FAKE_LOG\"\n",
            "hermes/status/hermes-status.py": "v1\n",
            "hermes/systemd/hermes-ui.service": "[Unit]\n",
        })
        # a second working copy, standing in for a merge on GitHub
        self.dev = self.tmp / "dev-homelab-as-code"
        self.git(self.tmp, "clone", "-q", str(self.origin), str(self.dev))

    # ---------------------------------------------------------------- helpers
    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def make_repo(self, name: str, files: dict[str, str]) -> tuple[Path, Path]:
        origin = self.tmp / f"{name}.git"
        seed = self.tmp / f"seed-{name}"
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(origin))
        self.git(self.tmp, "init", "-q", "-b", "main", str(seed))
        for rel, text in files.items():
            p = seed / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        self.git(seed, "add", "-A")
        self.git(seed, "commit", "-qm", "first")
        self.git(seed, "push", "-q", str(origin), "main")
        clone = self.tmp / f"pc-{name}"
        self.git(self.tmp, "clone", "-q", str(origin), str(clone))
        return origin, clone

    def merge_on_github(self, rel: str, text: str, dev: Path | None = None) -> str:
        dev = dev or self.dev
        self.git(dev, "pull", "-q")
        p = dev / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        self.git(dev, "add", "-A")
        self.git(dev, "commit", "-qm", f"change {rel}")
        self.git(dev, "push", "-q")
        return self.git(dev, "rev-parse", "HEAD")

    def run_update(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(self.pc / "pc" / "auto-update.sh"), *args], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def head(self, repo: Path | None = None) -> str:
        return self.git(repo or self.pc, "rev-parse", "HEAD")

    # ---------------------------------------------------------------- tests
    def test_up_to_date_does_nothing(self) -> None:
        before = self.head()
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("up to date", r.stdout)
        self.assertEqual(self.head(), before)

    def test_merge_on_main_is_fast_forwarded(self) -> None:
        new = self.merge_on_github("README.md", "hello\n")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("updated", r.stdout)
        self.assertEqual(self.head(), new)
        self.assertEqual((self.pc / "README.md").read_text(), "hello\n")

    def test_local_edit_blocks_and_is_kept(self) -> None:
        self.merge_on_github("README.md", "hello\n")
        before = self.head()
        (self.pc / "hermes/status/hermes-status.py").write_text("my edit\n")
        r = self.run_update()
        self.assertEqual(r.returncode, 1)
        self.assertIn("local edits block the update", r.stdout)
        self.assertEqual(self.head(), before)
        self.assertEqual((self.pc / "hermes/status/hermes-status.py").read_text(), "my edit\n")

    def test_untracked_files_dont_block(self) -> None:
        new = self.merge_on_github("README.md", "hello\n")
        (self.pc / "notes.txt").write_text("mine\n")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertTrue((self.pc / "notes.txt").exists())

    def test_other_branch_is_left_alone(self) -> None:
        self.git(self.pc, "checkout", "-q", "-b", "my-work")
        self.git(self.pc, "push", "-q", "-u", "origin", "my-work")
        before = self.head()
        self.merge_on_github("README.md", "hello\n")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("left alone", r.stdout)
        self.assertEqual(self.git(self.pc, "branch", "--show-current"), "my-work")
        self.assertEqual(self.head(), before)

    def test_local_commits_are_left_alone(self) -> None:
        (self.pc / "local.txt").write_text("x\n")
        self.git(self.pc, "add", "-A")
        self.git(self.pc, "commit", "-qm", "local")
        before = self.head()
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("local commits", r.stdout)
        self.assertEqual(self.head(), before)

    def test_diverged_is_reported_not_merged(self) -> None:
        (self.pc / "local.txt").write_text("x\n")
        self.git(self.pc, "add", "-A")
        self.git(self.pc, "commit", "-qm", "local")
        before = self.head()
        self.merge_on_github("README.md", "hello\n")
        r = self.run_update()
        self.assertEqual(r.returncode, 1)
        self.assertIn("different ways", r.stdout)
        self.assertEqual(self.head(), before)
        self.assertEqual(len(self.git(self.pc, "rev-list", "--parents", "-n1", "HEAD").split()), 2)  # no merge commit

    def test_status_script_is_copied_and_restarted(self) -> None:
        installed = self.home / ".local/bin/hermes-status.py"
        installed.parent.mkdir(parents=True)
        installed.write_text("v1\n")
        self.merge_on_github("hermes/status/hermes-status.py", "v2\n")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(installed.read_text(), "v2\n")
        self.assertNotIn("restart hermes-status", self.log.read_text())  # not running: not started
        self.merge_on_github("hermes/status/hermes-status.py", "v3\n")
        r = subprocess.run(["bash", str(self.pc / "pc/auto-update.sh")], env={**self.env, "FAKE_ACTIVE": "hermes-status"},
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(installed.read_text(), "v3\n")
        self.assertIn("systemctl --user restart hermes-status", self.log.read_text())

    def test_status_script_not_installed_is_not_created(self) -> None:
        self.merge_on_github("hermes/status/hermes-status.py", "v2\n")
        self.assertEqual(self.run_update().returncode, 0)
        self.assertFalse((self.home / ".local/bin/hermes-status.py").exists())

    def test_unit_change_is_listed_for_you_and_done_clears_it(self) -> None:
        self.merge_on_github("hermes/systemd/hermes-ui.service", "[Unit]\nDescription=new\n")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("TODO Hermes's start-up units changed", r.stdout)
        status = self.run_update("--status").stdout
        self.assertIn("Steps for you", status)
        self.assertIn("hermes/", status)
        self.assertEqual(self.run_update("--done").returncode, 0)
        self.assertNotIn("Steps for you", self.run_update("--status").stdout)

    def test_installer_change_refreshes_the_timer(self) -> None:
        self.merge_on_github("pc/install-auto-update.sh",
                             "#!/usr/bin/env bash\necho \"new installer $*\" >> \"$FAKE_LOG\"\n")
        self.assertEqual(self.run_update().returncode, 0)
        self.assertIn("new installer --refresh", self.log.read_text())

    def test_installer_refresh_that_fails_is_listed_for_you(self) -> None:
        self.merge_on_github("pc/install-auto-update.sh", "#!/usr/bin/env bash\nexit 1\n")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("TODO The auto-update timer's setup changed", r.stdout)
        self.assertIn("bash pc/install-auto-update.sh", self.run_update("--status").stdout)

    @unittest.skipIf(os.geteuid() == 0, "the installer refuses to run as root")
    def test_refresh_never_installs_a_timer_that_isnt_there(self) -> None:
        installer = REPO / "pc" / "install-auto-update.sh"
        env = {**self.env, "XDG_CONFIG_HOME": str(self.home / ".config")}
        r = subprocess.run(["bash", str(installer), "--refresh"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((self.home / ".config/systemd/user/pc-auto-update.timer").exists())
        self.assertNotIn("enable", self.log.read_text())

    @unittest.skipIf(os.geteuid() == 0, "the installer refuses to run as root")
    def test_drop_finds_what_add_saved_and_says_when_nothing_matched(self) -> None:
        installer = REPO / "pc" / "install-auto-update.sh"
        _, other = self.make_repo("other", {"a.txt": "1\n"})
        (other / "sub").mkdir()

        def inst(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(["bash", str(installer), *args], env=self.env, capture_output=True, text=True,
                                  timeout=60)
        self.assertEqual(inst("--add", str(other / "sub")).returncode, 0)
        self.assertIn(str(other), (self.conf / "repos").read_text())
        r = inst("--drop", f"{other}/")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn(str(other), (self.conf / "repos").read_text())
        r = inst("--drop", str(other))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("isn't in the list", r.stderr)

    def test_update_that_changes_this_script_finishes(self) -> None:
        new_text = SCRIPT.read_text().replace("# Everything runs from main()", "# changed\n# Everything runs from main()")
        new = self.merge_on_github("pc/auto-update.sh", new_text)
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertIn("updated", r.stdout)

    def test_extra_repo_from_the_list_is_updated(self) -> None:
        origin2, pc2 = self.make_repo("other", {"a.txt": "1\n"})
        dev2 = self.tmp / "dev-other"
        self.git(self.tmp, "clone", "-q", str(origin2), str(dev2))
        self.conf.mkdir()
        (self.conf / "repos").write_text(f"# mine\n{pc2}\n\n{self.tmp}/missing  # gone\n")
        new = self.merge_on_github("a.txt", "2\n", dev=dev2)
        r = self.run_update()
        self.assertEqual(r.returncode, 1)  # the missing folder is reported
        self.assertEqual(self.head(pc2), new)
        self.assertIn("not a git repo", r.stdout)

    def test_failure_goes_to_telegram_once(self) -> None:
        self.conf.mkdir()
        (self.conf / "env").write_text("TELEGRAM_BOT_TOKEN=abc\nTELEGRAM_CHAT_ID=1\n")
        (self.pc / "hermes/status/hermes-status.py").write_text("my edit\n")
        self.merge_on_github("README.md", "hello\n")
        self.run_update()
        self.run_update()
        self.assertEqual(self.log.read_text().count("curl "), 1)
        (self.pc / "hermes/status/hermes-status.py").write_text("v1\n")  # fixed: says it works again
        self.assertEqual(self.run_update().returncode, 0)
        self.assertEqual(self.log.read_text().count("curl "), 2)

    def test_no_telegram_without_settings(self) -> None:
        (self.pc / "hermes/status/hermes-status.py").write_text("my edit\n")
        self.run_update()
        self.assertNotIn("curl", self.log.read_text())


if __name__ == "__main__":
    unittest.main()
