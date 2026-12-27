"""Tests for scripts/pi-deploy.sh: a deploy that changes pi-deploy.sh runs the new copy's steps,
and the Pi-hole blocklist and allowlist steps run whenever an entry is missing, not only when
their file changed.

Run: python3 -m unittest discover -s scripts/tests -v
Each test builds a throwaway "GitHub" (a bare repo) and a "Pi" clone of it, then runs the real
pi-deploy.sh there. docker, systemctl, sudo and curl are stand-ins; the health check is off.
"""
from __future__ import annotations

import fcntl
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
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


class BotRestartTest(DeployTestBase):
    """Only bot code restarts the bot: a docs-only merge leaves it running."""

    def setUp(self) -> None:
        super().setUp()
        (self.work / "scripts" / "gsbot").mkdir()
        (self.work / "scripts" / "gsbot" / "bot.py").write_text("x = 1\n")
        (self.work / "scripts" / "gsbot" / "README.md").write_text("one\n")
        self.commit("the bot")
        self.run_deploy(BOT_PYTHON="python3")
        self.log.write_text("")

    def test_docs_only_change_does_not_restart_the_bot(self) -> None:
        (self.work / "scripts" / "gsbot" / "README.md").write_text("two\n")
        new = self.commit("Docs: update")
        r = self.run_deploy(BOT_PYTHON="python3")
        self.assertNotIn("restart the bot", r.stdout + r.stderr)
        self.assertNotIn("bot restarted", r.stdout + r.stderr)
        self.assertIn("nothing to restart", r.stdout + r.stderr)
        self.assertEqual(self.applied(), new)
        self.assertEqual((self.pi / "scripts" / "gsbot" / "README.md").read_text(), "two\n")

    def test_code_change_still_restarts_the_bot(self) -> None:
        (self.work / "scripts" / "gsbot" / "bot.py").write_text("x = 2\n")
        self.commit("bot code")
        r = self.run_deploy(BOT_PYTHON="python3")
        self.assertIn("restart the bot", r.stdout + r.stderr)     # sudo is a stand-in that fails

    def test_code_and_docs_together_restart_the_bot(self) -> None:
        (self.work / "scripts" / "gsbot" / "bot.py").write_text("x = 3\n")
        (self.work / "scripts" / "gsbot" / "README.md").write_text("three\n")
        self.commit("bot code and docs")
        r = self.run_deploy(BOT_PYTHON="python3")
        self.assertIn("restart the bot", r.stdout + r.stderr)

    def test_broken_bot_code_is_still_rolled_back(self) -> None:
        old = self.git("rev-parse", "HEAD")
        (self.work / "scripts" / "gsbot" / "bot.py").write_text("x = (\n")
        self.commit("broken bot code")
        r = subprocess.run(["bash", str(self.pi / "scripts" / "pi-deploy.sh")], cwd=self.pi,
                           env={**self.env, "BOT_PYTHON": "python3"}, capture_output=True, text=True, timeout=120)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.pi), old)


class BotRollbackHoldTest(DeployTestBase):
    """The bot's /fix → ⏪ Rollback resets the checkout one update back and writes the same two marks
    the health check writes (scripts/gsbot/fixer.py: _hold_deploys). The deploy must then leave the
    Pi where it is until main moves on, and deploy again once it does."""

    def test_a_rolled_back_pi_waits_for_the_next_merge(self) -> None:
        old = self.git("rev-parse", "HEAD")
        (self.work / "README").write_text("two\n")
        new = self.commit("second")
        self.run_deploy()
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.pi), new)
        # what the bot does
        self.git("reset", "-q", "--hard", old, cwd=self.pi)
        state = self.tmp / "state"
        (state / "pi-deploy-applied").write_text(old + "\n")
        (state / "pi-deploy-rejected").write_text(new + "\n")
        r = subprocess.run(["bash", str(self.pi / "scripts" / "pi-deploy.sh")], cwd=self.pi,
                           env={**self.env, "PI_DEPLOY_HEALTH": "on"}, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.pi), old)
        (self.work / "README").write_text("three\n")
        newer = self.commit("third")
        self.run_deploy()
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.pi), newer)


class FetchTimeLimitTest(DeployTestBase):
    """A download from GitHub that hangs is cut off, and the exit code says "couldn't reach GitHub"."""

    def test_a_hanging_fetch_gives_up_with_exit_4(self) -> None:
        (self.work / "README").write_text("two\n")
        self.commit("second")
        old = self.git("rev-parse", "HEAD", cwd=self.pi)
        # git stand-in: "fetch" hangs like a dead connection, everything else is the real git
        real = shutil.which("git")
        _exe(self.tmp / "bin" / "git", f'#!/usr/bin/env bash\n'
             f'for a in "$@"; do [[ $a == fetch ]] && exec sleep 300; done\nexec {real} "$@"\n')
        start = time.time()
        r = subprocess.run(["bash", str(self.pi / "scripts" / "pi-deploy.sh")], cwd=self.pi,
                           env={**self.env, "PI_DEPLOY_FETCH_SECONDS": "2"}, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertLess(time.time() - start, 60)
        self.assertIn("can't reach GitHub", r.stdout + r.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.pi), old)

    def test_the_error_text_is_kept_in_the_state_folder(self) -> None:
        # not in /tmp: there another user's file of that name would fail every fetch
        real = shutil.which("git")
        _exe(self.tmp / "bin" / "git", f'#!/usr/bin/env bash\n'
             f'for a in "$@"; do [[ $a == fetch ]] && {{ echo "no route" >&2; exit 128; }}; done\nexec {real} "$@"\n')
        r = subprocess.run(["bash", str(self.pi / "scripts" / "pi-deploy.sh")], cwd=self.pi, env=self.env,
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("can't reach GitHub: no route", r.stdout)
        err = self.tmp / "state" / "pi-deploy-fetch.err"
        self.assertEqual(err.read_text(), "no route\n")
        # one we can't write to (left by a run as root) doesn't stop the next deploy
        err.chmod(0o400)
        (self.tmp / "bin" / "git").unlink()
        self.run_deploy()

    def test_other_failures_still_exit_1(self) -> None:
        text = DEPLOY.read_text()
        self.assertIn('exit "${FAIL_EXIT:-1}"', text)
        self.assertEqual(text.count("FAIL_EXIT=4 fail"), 1)


@unittest.skipUnless(shutil.which("flock"), "needs flock")
class LockTest(DeployTestBase):
    """One deploy at a time: a second one waits, then runs from the top."""

    def start(self, **env: str) -> tuple[subprocess.Popen, Path]:
        out = self.tmp / f"out{len(list(self.tmp.glob('out*')))}"
        with open(out, "w") as fh:
            p = subprocess.Popen(["bash", str(self.pi / "scripts" / "pi-deploy.sh")], cwd=self.pi,
                                 env={**self.env, **env}, stdout=fh, stderr=subprocess.STDOUT)
        self.addCleanup(p.kill)
        return p, out

    def until(self, what) -> None:
        end = time.time() + 30
        while not what():
            self.assertLess(time.time(), end, "waited 30 s for nothing")
            time.sleep(0.05)

    def lines(self) -> list[str]:
        return self.log.read_text().splitlines()

    def test_two_at_once_run_one_after_the_other_and_both_finish(self) -> None:
        hold = self.tmp / "hold"
        hold.write_text("")
        _exe(self.work / "scripts" / "pihole-adlists.sh",
             f'#!/usr/bin/env bash\necho begin >> "$FAKE_LOG"\nwhile [[ -e "{hold}" ]]; do sleep 0.05; done\n'
             'echo end >> "$FAKE_LOG"\n')
        self.commit("second")
        a, _ = self.start()
        self.until(lambda: self.lines() == ["begin"])
        (self.work / "README").write_text("three\n")      # merged while the first one runs
        newest = self.commit("third")
        b, out = self.start()
        self.until(lambda: "another deploy is running" in out.read_text() or len(self.lines()) > 1)
        hold.unlink()
        self.assertEqual((a.wait(60), b.wait(60)), (0, 0), out.read_text())
        log = self.lines()
        self.assertEqual(log[:2], ["begin", "end"])
        self.assertGreater(len(log), 2)                    # the second one deployed too
        self.assertEqual(self.applied(), newest)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.pi), newest)

    def test_a_deploy_that_waited_too_long_exits_4_and_changes_nothing(self) -> None:
        old = self.git("rev-parse", "HEAD", cwd=self.pi)
        (self.work / "README").write_text("two\n")
        self.commit("second")
        fd = os.open(self.pi, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        p, out = self.start(PI_DEPLOY_LOCK_SECONDS="1")
        self.assertEqual(p.wait(60), 4, out.read_text())
        self.assertIn("another deploy", out.read_text())
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.pi), old)

    def test_the_lock_is_kept_while_the_script_restarts_into_its_new_copy(self) -> None:
        hold, held = self.tmp / "hold", self.tmp / "held"
        hold.write_text("")
        real = shutil.which("git")                         # stops the old copy right before its pull
        _exe(self.tmp / "bin" / "git", f'#!/usr/bin/env bash\n'
             f'if [[ $1 == merge && $2 == --ff-only ]]; then touch "{held}"; while [[ -e "{hold}" ]]; do sleep 0.05; done; fi\n'
             f'exec {real} "$@"\n')
        script = self.work / "scripts" / "pi-deploy.sh"
        script.write_text(script.read_text().replace("DONE=()\n", 'DONE=()\necho "new copy" >> "$FAKE_LOG"\n'))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "a new deploy step")
        self.git("push", "-q", "origin", "HEAD:main")
        a, out = self.start()
        self.until(held.exists)
        # next in line: gets the lock the moment anyone lets go of it
        rival = subprocess.Popen(["flock", str(self.pi), "bash", "-c", f'echo rival >> "{self.log}"'])
        self.addCleanup(rival.kill)
        self.until(lambda: rival.poll() is not None
                   or re.search(rf"-> FLOCK .* {rival.pid} ", Path("/proc/locks").read_text()))
        hold.unlink()
        self.assertEqual((a.wait(60), rival.wait(60)), (0, 0), out.read_text())
        self.assertIn("carrying on with the new copy", out.read_text())
        self.assertEqual(self.lines(), ["new copy", "rival"])

    def test_without_flock_it_deploys_with_a_note(self) -> None:
        tools = self.tmp / "tools"
        tools.mkdir()
        for d in ("/bin", "/usr/bin"):
            for f in Path(d).iterdir():
                if f.name != "flock" and not (tools / f.name).is_symlink():
                    (tools / f.name).symlink_to(f)
        (self.work / "README").write_text("two\n")
        new = self.commit("second")
        r = self.run_deploy(PATH=f"{self.tmp / 'bin'}:{tools}")
        self.assertEqual(r.stdout.count("flock isn't installed"), 1)
        self.assertEqual(self.applied(), new)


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


class CompileRollbackTest(DeployTestBase):
    def test_bot_code_that_doesnt_compile_is_rolled_back_once_and_not_pulled_again(self) -> None:
        first = self.git("rev-parse", "HEAD")
        (self.work / "scripts" / "gsbot").mkdir()
        (self.work / "scripts" / "gsbot" / "bot.py").write_text("def broken(:\n")
        bad = self.commit("bot code that doesn't compile")
        runs = [subprocess.run(["bash", str(self.pi / "scripts" / "pi-deploy.sh")], cwd=self.pi,
                               env={**self.env, "PI_DEPLOY_HEALTH": "on"}, capture_output=True, text=True,
                               timeout=120) for _ in range(2)]
        self.assertNotEqual(runs[0].returncode, 0)
        self.assertIn("doesn't compile", runs[0].stdout + runs[0].stderr)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.pi), first)
        self.assertEqual((self.tmp / "state" / "pi-deploy-rejected").read_text().strip(), bad)
        # the next run waits for a newer commit instead of pulling and rolling back again
        self.assertEqual(runs[1].returncode, 3, runs[1].stdout + runs[1].stderr)
        self.assertNotIn("updated ", runs[1].stdout)
        # a fix on main deploys as usual
        (self.work / "scripts" / "gsbot" / "bot.py").write_text("def fixed():\n    pass\n")
        good = self.commit("fix the bot code")
        self.run_deploy(PI_DEPLOY_HEALTH="on")
        self.assertEqual(self.applied(), good)


class MonitoringCodeTest(DeployTestBase):
    """A changed status page or exporter file restarts that container and no other."""
    DOCKER = """#!/usr/bin/env bash
[[ "$1" == info ]] && exit 0
if [[ "$1" == inspect ]]; then [[ "${*: -1}" == "${FAKE_OFF:-none}" ]] && echo exited || echo running; exit 0; fi
if [[ "$1" == restart ]]; then echo "restart $2" >> "$FAKE_LOG"; exit "${FAKE_RESTART_RC:-0}"; fi
exit 1
"""

    def setUp(self) -> None:
        super().setUp()
        _exe(self.tmp / "bin" / "docker", self.DOCKER)
        for d, f in (("status", "server.py"), ("uplink", "exporter.py")):
            (self.work / "monitoring" / d).mkdir(parents=True)
            (self.work / "monitoring" / d / f).write_text("x = 1\n")
        self.commit("monitoring")
        self.run_deploy()
        self.log.write_text("")

    def change(self, path: str = "monitoring/status/server.py", **env: str) -> tuple[str, str]:
        (self.work / path).write_text("x = 2\n")
        self.commit("change")
        out = self.run_deploy(**env).stdout
        return out, "".join(x for x in self.log.read_text().splitlines(True) if x.startswith("restart"))

    def test_only_the_changed_one_restarts(self) -> None:
        out, restarts = self.change()
        self.assertEqual(restarts, "restart status-page\n")
        self.assertIn("status-page restarted for its new code", out)

    def test_other_files_restart_nothing(self) -> None:
        self.assertEqual(self.change("monitoring/README.md")[1], "")

    def test_one_that_is_off_stays_off(self) -> None:
        self.assertEqual(self.change(FAKE_OFF="status-page")[1], "")

    def test_a_failed_restart_is_told_and_the_deploy_carries_on(self) -> None:
        self.assertIn("couldn't restart status-page", self.change(FAKE_RESTART_RC="1")[0])

    def test_the_list_matches_the_compose_file(self) -> None:
        mounts, name = set(), ""
        for line in (REPO / "docker-compose.yml").read_text().splitlines():
            if m := re.match(r"    container_name: (\S+)", line):
                name = m[1]
            elif m := re.match(r"\s+- \./(monitoring/[^:\s]+\.(?:py|cfg)):", line):
                mounts.add(f"{name} {m[1]}")
        listed = re.search(r"MONITORING_CODE=\((.*?)\n\)", DEPLOY.read_text(), re.S)[1]
        self.assertEqual(set(re.findall(r'"([^"]+)"', listed)), mounts)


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
