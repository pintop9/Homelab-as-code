"""Tests for scripts/pi-deploy.sh: a deploy that changes pi-deploy.sh runs the new copy's steps,
and the Pi-hole blocklist and allowlist steps run whenever an entry is missing, not only when
their file changed.

Run: python3 -m unittest discover -s scripts/tests -v
Each test builds a throwaway "GitHub" (a bare repo) and a "Pi" clone of it, then runs the real
pi-deploy.sh there. docker, systemctl, sudo and curl are stand-ins; the health check is off.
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
DEPLOY = REPO / "scripts" / "pi-deploy.sh"

# docker: only the Pi-hole container exists, and it's running
FAKE_DOCKER = """#!/usr/bin/env bash
if [[ "$1" == inspect && "$*" == *pihole* ]]; then echo true; exit 0; fi
[[ "$1" == info ]] && exit 0
exit 1
"""
FAKE_FAIL = "#!/usr/bin/env bash\nexit 1\n"
# pihole-adlists.sh stand-in: --check says what's missing ($FAKE_MISSING), a plain run is logged
FAKE_ADLISTS = """#!/usr/bin/env bash
if [[ "${1:-}" == --check ]]; then
  [[ -n "${FAKE_CHECK_FAILS:-}" ]] && { echo "Pi-hole blocklists: can't read gravity.db"; exit 2; }
  [[ -n "${FAKE_MISSING:-}" ]] && echo "missing: $FAKE_MISSING"
  # a long tail after the missing line: a reader that stops at the first match must not lose it
  [[ -n "${FAKE_LONG:-}" ]] && for i in $(seq 1 20000); do echo "missing: https://example.org/$i"; done
  echo "Pi-hole blocklists: check done"; exit 0
fi
echo "adlists add" >> "$FAKE_LOG"
echo "Pi-hole blocklists: added 1"
"""
# pihole-allowlist.sh stand-in, the same way: --check says what's missing ($FAKE_ALLOW_MISSING)
FAKE_ALLOWLIST = """#!/usr/bin/env bash
if [[ "${1:-}" == --check ]]; then
  [[ -n "${FAKE_ALLOW_CHECK_FAILS:-}" ]] && { echo "Pi-hole allowlist: can't read gravity.db"; exit 2; }
  [[ -n "${FAKE_ALLOW_MISSING:-}" ]] && echo "missing: $FAKE_ALLOW_MISSING"
  echo "Pi-hole allowlist: check done"; exit 0
fi
echo "allowlist add" >> "$FAKE_LOG"
[[ -n "${FAKE_ALLOW_ADD_FAILS:-}" ]] && { echo "Pi-hole allowlist: added x, but Pi-hole couldn't reload its lists"; exit 1; }
echo "Pi-hole allowlist: added 1"
"""


def _exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class DeployTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log = self.tmp / "log"
        self.log.write_text("")
        bin_ = self.tmp / "bin"
        bin_.mkdir()
        _exe(bin_ / "docker", FAKE_DOCKER)
        for name in ("systemctl", "sudo", "curl"):
            _exe(bin_ / name, FAKE_FAIL)
        self.env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "HOME": str(self.tmp / "home"),
                    "XDG_STATE_HOME": str(self.tmp / "state"), "PI_DEPLOY_HEALTH": "off",
                    "FAKE_LOG": str(self.log), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        for k in ("PI_DEPLOY_REEXEC", "PI_DEPLOY_OLD", "PI_REPO_DIR"):
            self.env.pop(k, None)
        # "GitHub" and a working copy to push from, starting with this branch's deploy script
        self.origin = self.tmp / "origin.git"
        self.git("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=self.tmp)
        self.work = self.tmp / "work"
        self.git("clone", "-q", str(self.origin), str(self.work), cwd=self.tmp)
        (self.work / "scripts").mkdir()
        shutil.copy(DEPLOY, self.work / "scripts" / "pi-deploy.sh")
        _exe(self.work / "scripts" / "pihole-adlists.sh", FAKE_ADLISTS)
        _exe(self.work / "scripts" / "pihole-allowlist.sh", FAKE_ALLOWLIST)
        (self.work / "README").write_text("one\n")
        self.commit("first")
        self.pi = self.tmp / "pi"
        self.git("clone", "-q", str(self.origin), str(self.pi), cwd=self.tmp)
        self.run_deploy()            # the Pi is up to date and has applied "first"
        self.log.write_text("")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(["git", *args], cwd=cwd or self.work, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, msg: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)
        self.git("push", "-q", "origin", "HEAD:main")
        return self.git("rev-parse", "HEAD")

    def run_deploy(self, **env: str) -> subprocess.CompletedProcess:
        r = subprocess.run(["bash", str(self.pi / "scripts" / "pi-deploy.sh")], cwd=self.pi,
                           env={**self.env, **env}, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def applied(self) -> str:
        return (self.tmp / "state" / "pi-deploy-applied").read_text().strip()


class NewDeployScriptTest(DeployTestBase):
    def test_a_step_added_to_the_deploy_script_runs_on_that_same_deploy(self) -> None:
        old = self.git("rev-parse", "HEAD")
        script = self.work / "scripts" / "pi-deploy.sh"
        text = script.read_text()
        self.assertEqual(text.count("DONE=()\n"), 1)
        script.write_text(text.replace("DONE=()\n", 'DONE=()\nlog "NEW STEP RAN from ${OLD:0:7}"\n'))
        new = self.commit("a new deploy step")
        r = self.run_deploy()
        self.assertIn("carrying on with the new copy", r.stdout)
        self.assertIn(f"NEW STEP RAN from {old[:7]}", r.stdout)
        self.assertEqual(r.stdout.count("NEW STEP RAN"), 1)
        self.assertEqual(self.applied(), new)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.pi), new)

    def test_main_moving_again_before_the_new_copy_fetched_restarts_into_the_newest(self) -> None:
        # stands in for a copy started by step 2 at A that then finds main already at B
        a = self.git("rev-parse", "HEAD")
        script = self.work / "scripts" / "pi-deploy.sh"
        script.write_text(script.read_text().replace("DONE=()\n", 'DONE=()\nlog "B STEP RAN"\n'))
        b = self.commit("B changes the deploy script again")
        r = self.run_deploy(PI_DEPLOY_REEXEC=a, PI_DEPLOY_OLD=a)
        self.assertIn("carrying on with the new copy", r.stdout)
        self.assertEqual(r.stdout.count("B STEP RAN"), 1)
        self.assertEqual(self.applied(), b)

    def test_an_update_that_keeps_the_deploy_script_runs_once(self) -> None:
        (self.work / "README").write_text("two\n")
        new = self.commit("docs only")
        r = self.run_deploy()
        self.assertNotIn("new copy", r.stdout)
        self.assertEqual(r.stdout.count("updated "), 1)
        self.assertEqual(self.applied(), new)


class BlocklistStepTest(DeployTestBase):
    def test_a_missing_list_is_added_even_when_the_list_file_did_not_change(self) -> None:
        (self.work / "README").write_text("two\n")
        self.commit("unrelated change")
        r = self.run_deploy(FAKE_MISSING="https://example.org/list.txt")
        self.assertEqual(self.log.read_text().splitlines(), ["adlists add"])
        self.assertIn("Pi-hole blocklists: added 1", r.stdout)

    def test_a_long_check_output_still_counts_as_missing(self) -> None:
        (self.work / "README").write_text("two\n")
        self.commit("unrelated change")
        self.run_deploy(FAKE_MISSING="https://example.org/list.txt", FAKE_LONG="1")
        self.assertEqual(self.log.read_text().splitlines(), ["adlists add"])

    def test_a_failed_check_runs_the_step_so_the_deploy_says_why(self) -> None:
        (self.work / "README").write_text("two\n")
        self.commit("unrelated change")
        self.run_deploy(FAKE_CHECK_FAILS="1")
        self.assertEqual(self.log.read_text().splitlines(), ["adlists add"])

    def test_nothing_missing_means_no_add_and_no_message(self) -> None:
        (self.work / "README").write_text("two\n")
        self.commit("unrelated change")
        r = self.run_deploy()
        self.assertEqual(self.log.read_text(), "")
        self.assertNotIn("Pi-hole blocklists", r.stdout)



class AllowlistStepTest(DeployTestBase):
    def unrelated_change(self) -> None:
        (self.work / "README").write_text("two\n")
        self.commit("unrelated change")

    def test_a_missing_domain_is_added_even_when_the_file_did_not_change(self) -> None:
        self.unrelated_change()
        r = self.run_deploy(FAKE_ALLOW_MISSING="github.com")
        self.assertEqual(self.log.read_text().splitlines(), ["allowlist add"])
        self.assertIn("Pi-hole allowlist: added 1", r.stdout)

    def test_a_changed_allowlist_file_runs_the_step(self) -> None:
        (self.work / "config" / "pihole").mkdir(parents=True)
        (self.work / "config" / "pihole" / "allowlist.txt").write_text("github.com\n")
        self.commit("allow github.com")
        self.run_deploy()
        self.assertEqual(self.log.read_text().splitlines(), ["allowlist add"])

    def test_a_failed_check_runs_the_step_so_the_deploy_says_why(self) -> None:
        self.unrelated_change()
        self.run_deploy(FAKE_ALLOW_CHECK_FAILS="1")
        self.assertEqual(self.log.read_text().splitlines(), ["allowlist add"])

    def test_a_failed_add_is_reported_and_the_deploy_carries_on(self) -> None:
        self.unrelated_change()
        r = self.run_deploy(FAKE_ALLOW_MISSING="github.com", FAKE_ALLOW_ADD_FAILS="1")
        self.assertIn("⚠️ Pi-hole allowlist: added x, but Pi-hole couldn't reload its lists", r.stdout)
        self.assertEqual(self.applied(), self.git("rev-parse", "HEAD"))

    def test_nothing_missing_means_no_add_and_no_message(self) -> None:
        self.unrelated_change()
        r = self.run_deploy()
        self.assertEqual(self.log.read_text(), "")
        self.assertNotIn("Pi-hole allowlist", r.stdout)

    def test_a_checkout_without_the_script_skips_the_step(self) -> None:
        (self.work / "scripts" / "pihole-allowlist.sh").unlink()
        self.commit("no allowlist script")
        r = self.run_deploy(FAKE_ALLOW_MISSING="github.com")
        self.assertEqual(self.log.read_text(), "")
        self.assertNotIn("Pi-hole allowlist", r.stdout)
        self.assertNotIn("pihole allowlist", r.stdout)

    def test_blocklists_and_allowlist_both_run_blocklists_first(self) -> None:
        self.unrelated_change()
        self.run_deploy(FAKE_MISSING="https://example.org/list.txt", FAKE_ALLOW_MISSING="github.com")
        self.assertEqual(self.log.read_text().splitlines(), ["adlists add", "allowlist add"])


if __name__ == "__main__":
    unittest.main()
