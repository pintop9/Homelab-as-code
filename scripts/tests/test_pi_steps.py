"""scripts/steps/pi_step_run.py: the root runner behind the bot's /steps Run button.

It runs only a step from steps.tsv as committed at the Pi's HEAD, with no local edits, in one of the
allowed command shapes; output reaches the bot with secrets hidden; every run is logged."""
import io
import pwd
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "steps"))
import pi_step_run as r  # noqa: E402

CATALOG = """# test
ok-step\tpi\t^scripts/a\\.sh$\t5\tscripts/a.sh --flag\tSay hi\tnothing
fail-step\tpi\t-\t5\tscripts/fail.sh\tFails\tnothing
slow-step\tpi\t-\t1\tscripts/slow.sh\tHangs\tnothing
env-step\tenv\t-\t1\tSOME_TOKEN\tAdd a token\tremove it
svc-step\tpi\t-\t1\tsystemctl restart foo\tRestart foo\tnothing
bad row with spaces only
"""


def sh(*args, cwd):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


class Catalog(unittest.TestCase):
    def test_parse_and_match(self):
        steps = r.parse_catalog(CATALOG)
        self.assertEqual(list(steps), ["ok-step", "fail-step", "slow-step", "env-step", "svc-step"])
        self.assertEqual(steps["ok-step"]["when"], r"^scripts/a\.sh$")
        self.assertEqual(steps["fail-step"]["when"], "")
        self.assertEqual(r.steps_for_changes(steps, ["README.md", "scripts/a.sh"]), ["ok-step"])
        self.assertEqual(r.steps_for_changes(steps, ["scripts/a.shx"]), [])

    def test_bad_rows_skipped(self):
        text = "Bad_Id\tpi\t-\t5\tx.sh\tt\tu\nok-1\tmars\t-\t5\tx.sh\tt\tu\nok-2\tpi\t([\t5\tx.sh\tt\tu\nok-3\tpi\t-\tsoon\tx.sh\tt\tu\n"
        self.assertEqual(r.parse_catalog(text), {})

    def test_tree_diff_runs_as_the_owner_when_root(self):
        """The repo's own clean filters (its .git/config) must never run as root."""
        seen = []
        with mock.patch.object(r.subprocess, "run", lambda cmd, **kw: seen.append(cmd) or
                               subprocess.CompletedProcess(cmd, 0, "", "")), \
                mock.patch.object(r.os, "geteuid", lambda: 0):
            r.git(Path("/r"), "diff", "--quiet", "HEAD", check=False, as_user="admin")
            r.git(Path("/r"), "rev-parse", "HEAD")
        self.assertEqual(seen[0][:4], ["/usr/sbin/runuser", "-u", "admin", "--"])
        self.assertEqual(seen[1][0], "git")

    def test_a_diff_git_cant_run_is_refused_not_clean(self):
        for rc, want in [(0, False), (1, True)]:
            with mock.patch.object(r.subprocess, "run", lambda cmd, rc=rc, **kw: subprocess.CompletedProcess(
                    cmd, 0 if "ls-files" in cmd else rc, "", "")):
                self.assertIs(r.tree_dirty(Path("/r"), "admin"), want)
        with mock.patch.object(r.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, 0 if "ls-files" in cmd else 128, "", "denied")):
            with self.assertRaises(r.Refused):
                r.tree_dirty(Path("/r"), "admin")

    def test_a_file_git_is_told_to_skip_counts_as_edited(self):
        replies = {"ls-files": "H scripts/a.sh\nh scripts/b.sh\nS scripts/c.sh\n"}
        fake = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, replies.get(next(
            (a for a in cmd if a in replies), ""), ""), "")
        with mock.patch.object(r.subprocess, "run", fake):
            with self.assertRaisesRegex(r.Refused, "scripts/b.sh and 1 more"):
                r.tree_dirty(Path("/r"))
            replies["ls-files"] = "H scripts/a.sh\n"
            self.assertFalse(r.tree_dirty(Path("/r")))

    def test_a_row_can_name_one_pc(self):
        text = ("a-1\twsl@pad\t-\t5\thermes/a.sh\tt\tu\n"
                "a-2\tmanual@gaming\t-\t5\tpc/x.ps1\tt\tu\n"
                "a-3\tlinux\t-\t5\tpc/x.sh\tt\tu\n"
                "b-1\tpi@pad\t-\t5\tx.sh\tt\tu\n"          # the Pi is one machine
                "b-2\tenv@pad\t-\t1\tTOKEN\tt\tu\n"
                "b-3\twsl@Pad\t-\t5\thermes/a.sh\tt\tu\n"
                "b-4\twsl@\t-\t5\thermes/a.sh\tt\tu\n"
                "b-5\twsl@pad@x\t-\t5\thermes/a.sh\tt\tu\n")
        steps = r.parse_catalog(text)
        self.assertEqual(list(steps), ["a-1", "a-2", "a-3"])
        self.assertEqual((steps["a-1"]["host"], steps["a-1"]["pc"]), ("wsl", "pad"))
        self.assertEqual((steps["a-2"]["host"], steps["a-2"]["pc"]), ("manual", "gaming"))
        self.assertEqual((steps["a-3"]["host"], steps["a-3"]["pc"]), ("linux", ""))

    def test_repo_catalog_is_valid(self):
        text = (ROOT / r.CATALOG).read_text()
        rows = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
        steps = r.parse_catalog(text)
        self.assertEqual(len(steps), len(rows), "every row in steps.tsv must parse")
        for st in steps.values():
            if st["host"] == "pi":
                argv = r.pi_argv(st["command"], ROOT)
                if argv[0] != "/usr/bin/systemctl":
                    self.assertTrue(Path(argv[1]).is_file(), argv[1])
            elif st["host"] in ("wsl", "windows", "linux"):
                self.assertTrue((ROOT / st["command"].split()[0]).is_file(), st["command"])
        # installers that print a token for you to copy, or restart the bot itself, aren't steps
        cmds = " ".join(st["command"] for st in steps.values())
        self.assertNotIn("install-pc-remote", cmds)
        # the bot's installer only as --unit-only, which never restarts it (test_install_service.py)
        self.assertEqual({st["command"] for st in steps.values() if "gsbot/install-service" in st["command"]},
                         {"scripts/gsbot/install-service.sh --unit-only"})


class Commands(unittest.TestCase):
    def test_shapes(self):
        repo = Path("/repo")
        self.assertEqual(r.pi_argv("scripts/x.sh --refresh", repo), ["/bin/bash", "/repo/scripts/x.sh", "--refresh"])
        self.assertEqual(r.pi_argv("scripts/x.py", repo), ["/usr/bin/python3", "/repo/scripts/x.py"])
        self.assertEqual(r.pi_argv("systemctl restart pi-github-webhook", repo),
                         ["/usr/bin/systemctl", "restart", "pi-github-webhook"])
        self.assertEqual(r.pi_argv("systemctl daemon-reload", repo), ["/usr/bin/systemctl", "daemon-reload"])

    def test_refused(self):
        for cmd in ["/bin/rm -rf /", "../x.sh", "scripts/../../x.sh", "rm x", "scripts/x.sh; reboot",
                    "scripts/x.sh $(id)", "systemctl stop ssh", "systemctl restart a b", "bash -c id",
                    "scripts/x", ""]:
            with self.subTest(cmd=cmd), self.assertRaises(r.Refused):
                r.pi_argv(cmd, Path("/repo"))

    def test_redact(self):
        out = r.redact("PI_WEBHOOK_SECRET=" + "a1" * 32 + "\nTELEGRAM_BOT_TOKEN: 123:abc\n"
                       "key " + "Zz9_" * 10 + " stays /home/pi/Drive/scripts/ci/install-pi-runner.sh\n"
                       "commit " + "0123456789abcdef" * 2 + "01234567")
        self.assertNotIn("a1a1a1", out)
        self.assertNotIn("123:abc", out)
        self.assertNotIn("Zz9_Zz9_", out)
        self.assertIn("/home/pi/Drive/scripts/ci/install-pi-runner.sh", out)
        self.assertIn("0123456789abcdef0123456789abcdef01234567", out)


class Runner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.repo = base / "repo"
        (self.repo / "scripts" / "steps").mkdir(parents=True)
        (self.repo / "scripts" / "steps" / "steps.tsv").write_text(CATALOG)
        (self.repo / "scripts" / "a.sh").write_text('echo "hi $1 from $PWD as $SUDO_USER"\necho "TOKEN=supersecretvalue"\n')
        (self.repo / "scripts" / "fail.sh").write_text("echo nope; exit 3\n")
        (self.repo / "scripts" / "slow.sh").write_text("sleep 30\n")
        sh("git", "init", "-q", "-b", "main", cwd=self.repo)
        sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A", cwd=self.repo)
        sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init", cwd=self.repo)
        self.sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True,
                                  text=True, check=True).stdout.strip()
        self.logs = base / "logs"
        self.conf = {"REPO": str(self.repo), "OWNER": pwd.getpwuid(self.repo.stat().st_uid).pw_name, "LOG_DIR": str(self.logs), "NO_DEPLOY_WAIT": "1"}

    def go(self, line):
        out = io.StringIO()
        rc = r.run(line, out, dict(self.conf))
        return rc, out.getvalue().splitlines()

    def test_runs_a_step_and_logs_it(self):
        rc, lines = self.go(f"run ok-step {self.sha}")
        self.assertEqual(rc, 0)
        self.assertTrue(lines[-1].startswith("RESULT 0 "), lines)
        self.assertIn(f"hi --flag from {self.repo} as {self.conf['OWNER']}", lines)
        self.assertIn("TOKEN=«hidden»", lines)                          # hidden on the way to Telegram
        log = next(p for p in self.logs.iterdir() if p.name.endswith("-ok-step.log"))
        self.assertIn("supersecretvalue", log.read_text())              # the full log keeps it (root only)
        self.assertEqual(oct(log.stat().st_mode & 0o777), "0o600")
        audit = (self.logs / "audit.log").read_text()
        self.assertIn(f"ok-step\t{self.sha}\trc=0", audit)

    def test_runs_an_installer_from_the_commit_and_only_that(self):
        (self.repo / "scripts" / "install-new.sh").write_text('echo "installed as $SUDO_USER"\n')
        sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A", cwd=self.repo)
        sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "new", cwd=self.repo)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True,
                             text=True, check=True).stdout.strip()
        rc, lines = self.go(f"run file-install-new {sha}")
        self.assertEqual(rc, 0, lines)
        self.assertIn(f"installed as {self.conf['OWNER']}", lines)
        rc, lines = self.go(f"run file-install-missing {sha}")    # not in the repo at that commit
        self.assertEqual(rc, 2)
        self.assertIn("not in the repo", lines[-1])
        rc, lines = self.go(f"run file-install-pc-remote {sha}")  # never from a tap
        self.assertEqual(rc, 2)

    def test_failure_is_reported(self):
        rc, lines = self.go(f"run fail-step {self.sha}")
        self.assertEqual(rc, 3)
        self.assertTrue(lines[-1].startswith("RESULT 3 "))

    def test_check(self):
        self.assertEqual(self.go("check"), (0, ["OK ready"]))

    def test_refusals(self):
        other = "f" * 40
        cases = {
            f"run ok-step {other}": "main moved on",
            f"run nope {self.sha}": "not in scripts/steps/steps.tsv",
            f"run env-step {self.sha}": "not a Pi step",
            f"run ok-step {self.sha[:7]}": "bad commit",
            f"run Bad;id {self.sha}": "bad step id",
            "rm -rf /": "expected: run",
            f"run ok-step {self.sha} extra": "expected: run",
        }
        for line, why in cases.items():
            with self.subTest(line=line):
                rc, lines = self.go(line)
                self.assertEqual(rc, 2)
                self.assertTrue(lines[-1].startswith("ERR ") and why in lines[-1], lines)
        self.assertFalse((self.logs / "audit.log").exists())

    def test_uses_the_committed_catalog_not_the_working_copy(self):
        # a step added to the working copy only (not merged) can't run…
        with open(self.repo / "scripts" / "steps" / "steps.tsv", "a") as f:
            f.write("sneaky\tpi\t-\t1\tscripts/a.sh\tx\ty\n")
        rc, lines = self.go(f"run sneaky {self.sha}")
        self.assertEqual(rc, 2)
        # …and a local edit to tracked files stops every step
        self.assertIn("local edits", lines[-1])

    def test_edited_script_is_refused(self):
        (self.repo / "scripts" / "a.sh").write_text("echo changed\n")
        rc, lines = self.go(f"run ok-step {self.sha}")
        self.assertEqual(rc, 2)
        self.assertIn("local edits", lines[-1])

    def test_untracked_files_are_fine(self):
        (self.repo / ".env").write_text("X=1\n")
        rc, _ = self.go(f"run ok-step {self.sha}")
        self.assertEqual(rc, 0)

    def test_repo_config_runs_nothing_as_root(self):
        marker = Path(self.tmp.name) / "pwned"
        sh("git", "config", "core.fsmonitor", f"touch {marker}; false", cwd=self.repo)
        sh("git", "config", "diff.external", f"touch {marker}", cwd=self.repo)
        rc, _ = self.go(f"run ok-step {self.sha}")
        self.assertEqual(rc, 0)
        self.assertFalse(marker.exists())

    def test_time_limit_kills_a_silent_step(self):
        real = threading.Timer
        with mock.patch.object(r.threading, "Timer", lambda secs, fn: real(0.5, fn)):
            rc, lines = self.go(f"run slow-step {self.sha}")
        self.assertEqual(rc, 124)
        self.assertIn("killed after 1 min", lines)

    def test_one_step_at_a_time(self):
        import fcntl
        self.logs.mkdir()
        with open(self.logs / ".lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            rc, lines = self.go(f"run ok-step {self.sha}")
        self.assertEqual(rc, 2)
        self.assertIn("another step is running", lines[-1])


class ChangedInstallers(unittest.TestCase):
    STEPS = r.parse_catalog("hook\tpi\t-\t5\tscripts/install-hook.sh --refresh\tHook\tnone\n"
                            "file-install-x\tpi\t-\t5\tscripts/install-x.sh\tSneaky\tnone\n")

    def test_ids_and_paths(self):
        self.assertEqual(r.file_id("scripts/install-foo.sh"), "file-install-foo")
        self.assertEqual(r.file_id("scripts/ci/install-foo.sh"), "file-ci-install-foo")
        for bad in ("scripts/foo.sh", "scripts/install-foo.py", "scripts/x/install-foo.sh", "install-foo.sh",
                    "scripts/install-../x.sh", "scripts/install-pc-remote.sh", "scripts/ci/install-gate-claude.sh"):
            self.assertIsNone(r.file_id(bad), bad)
        self.assertEqual(r.file_path("file-ci-install-foo"), "scripts/ci/install-foo.sh")
        self.assertEqual(r.file_path("file-install-foo"), "scripts/install-foo.sh")
        for bad in ("file-foo", "file-install-pc-remote", "install-foo", "file-ci-foo"):
            self.assertIsNone(r.file_path(bad), bad)

    def test_a_catalog_row_cannot_take_a_file_id(self):
        self.assertNotIn("file-install-x", self.STEPS)

    def test_asks_for_changed_installers_without_a_row(self):
        files = ["scripts/install-new.sh", "scripts/install-hook.sh", "scripts/install-pc-remote.sh",
                 "scripts/ci/install-uv.sh", "README.md"]
        self.assertEqual(r.asks_for_changes(self.STEPS, files), ["file-install-new", "file-ci-install-uv"])
        st = r.step_for(self.STEPS, "file-install-new")
        self.assertEqual((st["host"], st["command"], st["minutes"]), ("pi", "scripts/install-new.sh", 50))
        self.assertIsNone(r.step_for(self.STEPS, "file-install-hook"))   # has a row: only the row runs it
        self.assertEqual(r.pi_argv(st["command"], Path("/repo")), ["/bin/bash", "/repo/scripts/install-new.sh"])


class DeployWait(unittest.TestCase):
    def test_only_the_running_script_counts(self):
        yes = [b"/bin/bash\0/home/pi/Drive/scripts/pi-deploy.sh\0", b"bash\0-e\0scripts/pi-deploy.sh\0abc\0",
               b"/home/pi/Drive/scripts/pi-deploy.sh\0"]
        no = [b"tail\0-f\0/var/log/pi-deploy.sh.log\0", b"grep\0pi-deploy.sh\0x\0",
              b"vim\0scripts/pi-deploy.sh\0", b"git\0log\0--\0scripts/pi-deploy.sh\0", b""]
        for c in yes:
            self.assertTrue(r._is_deploy(c), c)
        for c in no:
            self.assertFalse(r._is_deploy(c), c)


class Installer(unittest.TestCase):
    def test_socket_is_owner_only(self):
        text = (ROOT / "scripts" / "install-pi-steps.sh").read_text()
        self.assertIn("SocketMode=0600", text)
        self.assertIn("SocketUser=$OWNER", text)
        # root runs its own copy, never the checkout's file directly
        self.assertIn("ExecStart=/usr/bin/python3 -I $LIB/pi_step_run.py", text)
        # a step cut off midway doesn't stay "failed", and the update clears marks left from before
        self.assertIn("CollectMode=inactive-or-failed", text)
        self.assertIn("systemctl reset-failed 'pi-steps@*.service'", text)
        self.assertEqual(subprocess.run(["bash", "-n", str(ROOT / "scripts" / "install-pi-steps.sh")]).returncode, 0)

    def test_every_step_script_is_owner_merge_only(self):
        """A step runs its script as root, so a PR must not be able to change that script and auto-merge."""
        gate = (ROOT / ".github" / "scripts" / "ai-review-gate.sh").read_text()
        line = next(ln for ln in gate.splitlines() if ln.startswith("PROTECTED="))
        protected = re.compile(line.split("=", 1)[1].strip("'"))
        steps = r.parse_catalog((ROOT / "scripts" / "steps" / "steps.tsv").read_text())
        scripts = [st["command"].split()[0] for st in steps.values()
                   if st["host"] in ("pi", "wsl", "windows", "linux") and not st["command"].startswith("systemctl")]
        self.assertTrue(scripts)
        # and what runs them on the PC (as root in WSL / as Administrator on Windows)
        scripts += ["pc/pc-step.ps1", "pc/install-pc-steps.ps1", "pc/install-pc-steps.sh", "scripts/steps/pc_step_run.py"]
        # and the files a step script brings with it (# pc-steps-needs:), which run or install as root too
        needs = re.compile(r"^#\s*pc-steps-needs:[ \t]*(.*)$", re.M)
        for script in list(scripts):
            m = needs.search((ROOT / script).read_bytes()[:16384].decode("utf-8", "replace"))
            scripts += m.group(1).split() if m else []
        self.assertIn("hermes/ci/hermes-heal.sh", scripts)
        for script in scripts:
            self.assertRegex(script, protected, f"{script} runs as root: add it to PROTECTED in ai-review-gate.sh")

    def test_gate_keeps_these_for_the_owner(self):
        gate = (ROOT / ".github" / "scripts" / "ai-review-gate.sh").read_text()
        line = next(ln for ln in gate.splitlines() if ln.startswith("PROTECTED="))
        for path in ("^scripts/steps/", "^scripts/(ci/)?install-[^/]*\\.sh$", "^scripts/gsbot/rootsteps\\.py$",
                     "^scripts/gsbot/install-service\\.sh$"):
            self.assertIn(path, line)

    def test_every_installer_is_owner_merge_only(self):
        """Any installer a merge changes can be run from a tap, so each must need the owner's merge."""
        gate = (ROOT / ".github" / "scripts" / "ai-review-gate.sh").read_text()
        line = next(ln for ln in gate.splitlines() if ln.startswith("PROTECTED="))
        protected = re.compile(line.split("=", 1)[1].strip("'"))
        found = [str(f.relative_to(ROOT)) for f in [*ROOT.glob("scripts/install-*.sh"), *ROOT.glob("scripts/ci/install-*.sh")]]
        self.assertGreater(len(found), 5)
        for path in found:
            self.assertRegex(path, protected)


if __name__ == "__main__":
    unittest.main()
