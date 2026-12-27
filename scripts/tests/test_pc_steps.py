"""scripts/steps/pc_step_run.py: the PC side of /steps (runs as root in WSL, behind pc-step.ps1).

It runs only a row of steps.tsv for this PC (wsl/windows in WSL, linux on Omarchy, for any PC or naming
this one), from a checkout on main that GitHub has, with no local edits; a Windows step is only named
back to pc-step.ps1, never run here."""
import base64
import hashlib
import io
import re
import pwd
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "steps"))
import pc_step_run as pc  # noqa: E402
import pi_step_run as core  # noqa: E402

CATALOG = """# test
wsl-step\twsl\t^hermes/a\\.sh$\t5\thermes/a.sh --refresh\tSay hi\tnothing
wsl-fail\twsl\t-\t5\thermes/fail.sh\tFails\tnothing
win-step\twindows\t-\t10\thermes/w.ps1 -Quiet\tKeep WSL\tnothing
win-inst\twindows\t^hermes/(w\\.ps1|lib\\.py)$\t10\thermes/w.ps1\tInstalls lib.py too\tnothing
pi-step\tpi\t-\t5\tscripts/p.sh\tOn the Pi\tnothing
env-step\tenv\t-\t1\tSOME_TOKEN\tAdd a token\tremove it
lin-step\tlinux\t-\t5\thermes/a.sh --pop\tOn Pop\tnothing
pad-step\twsl@pad\t-\t5\thermes/a.sh --pad\tNpuLaptop only\tnothing
man-step\tmanual\t-\t5\tsudo bash hermes/a.sh\tBy hand\tnothing
"""


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd,
                          capture_output=True, text=True, check=True).stdout.strip()


class Commands(unittest.TestCase):
    def test_shapes(self):
        self.assertEqual(pc.pc_argv("wsl", "hermes/ci/install-ci-runner.sh --refresh"),
                         ("hermes/ci/install-ci-runner.sh", ["--refresh"]))
        self.assertEqual(pc.pc_argv("wsl", "hermes/x.py"), ("hermes/x.py", []))
        self.assertEqual(pc.pc_argv("windows", "hermes/wsl/keep-wsl-running.ps1"),
                         ("hermes/wsl/keep-wsl-running.ps1", []))

    def test_refused(self):
        for host, cmd in [("wsl", "/bin/rm -rf /"), ("wsl", "../x.sh"), ("wsl", "hermes/../../x.sh"),
                          ("wsl", "x.ps1"), ("windows", "x.sh"), ("windows", "cmd.exe /c del"),
                          ("wsl", "hermes/x.sh; reboot"), ("wsl", "hermes/x.sh $(id)"),
                          ("windows", "hermes/x.ps1 `whoami`"), ("wsl", "systemctl restart foo"), ("wsl", "")]:
            with self.subTest(cmd=cmd), self.assertRaises(core.Refused):
                pc.pc_argv(host, cmd)


class Runner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.origin = base / "origin"
        self.origin.mkdir()
        git(self.origin, "init", "-q", "-b", "main")
        (self.origin / "scripts" / "steps").mkdir(parents=True)
        (self.origin / "scripts" / "steps" / "steps.tsv").write_text(CATALOG)
        (self.origin / "hermes").mkdir()
        (self.origin / "hermes" / "a.sh").write_text('echo "hi $1 as $SUDO_USER"\necho "TOKEN=supersecretvalue"\n')
        (self.origin / "hermes" / "fail.sh").write_text("echo nope; exit 3\n")
        (self.origin / "hermes" / "w.ps1").write_text("Write-Output hi\n")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-qm", "init")
        self.repo = base / "repo"
        git(base, "clone", "-q", str(self.origin), str(self.repo))
        self.sha = git(self.repo, "rev-parse", "HEAD")
        self.logs = base / "logs"
        self.conf = {"REPO": str(self.repo), "OWNER": pwd.getpwuid(self.repo.stat().st_uid).pw_name, "LOG_DIR": str(self.logs), "PC": "gaming", "KIND": "wsl"}

    def go(self, *argv, **conf):
        out = io.StringIO()
        rc = pc.run(list(argv), out, dict(self.conf, **conf))
        return rc, out.getvalue().splitlines()

    def upstream(self, path, text):
        (self.origin / path).write_text(text)
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-qm", f"edit {path}")
        return git(self.origin, "rev-parse", "HEAD")

    def pull(self):
        git(self.repo, "fetch", "-q", "origin")
        git(self.repo, "merge", "-q", "--ff-only", "origin/main")

    def test_check(self):
        self.assertEqual(self.go("check"), (0, [f"OK ready {self.sha[:7]} gaming"]))

    def test_runs_a_wsl_step_and_logs_it(self):
        rc, lines = self.go("run", "wsl-step", self.sha)
        self.assertEqual(rc, 0)
        self.assertTrue(lines[-1].startswith("RESULT 0 "), lines)
        self.assertIn(f"hi --refresh as {self.conf['OWNER']}", lines)
        self.assertIn("TOKEN=«hidden»", lines)
        log = next(p for p in self.logs.iterdir() if p.name.endswith("-wsl-step.log"))
        self.assertEqual(oct(log.stat().st_mode & 0o777), "0o600")
        self.assertIn(f"wsl-step\t{self.sha}\trc=0", (self.logs / "audit.log").read_text())

    def test_failure_is_reported(self):
        rc, lines = self.go("run", "wsl-fail", self.sha)
        self.assertEqual(rc, 3)
        self.assertTrue(lines[-1].startswith("RESULT 3 "), lines)

    def test_windows_step_is_refused_in_wsl(self):
        """Any Windows program can be root in WSL, so WSL never decides a Windows step: the bot sends it."""
        rc, lines = self.go("run", "win-step", self.sha)
        self.assertEqual(rc, 2)
        self.assertTrue(lines[-1].startswith("ERR win-step is a Windows step"), lines)
        self.assertFalse(self.logs.exists())   # nothing ran here

    def test_bundle_for_the_bot_to_send(self):
        st = core.parse_catalog(CATALOG)["win-step"]
        body = b"Write-Output hi\n"
        self.assertEqual(pc.bundle(self.repo, self.sha, st).decode().splitlines(), [
            "STEP win-step any",
            f"FILE hermes/w.ps1 {hashlib.sha256(body).hexdigest()} {base64.b64encode(body).decode()}",
            f"WINDOWS 10 {self.sha} hermes/w.ps1 -Quiet", "END"])
        with self.assertRaises(core.Refused):
            pc.bundle(self.repo, self.sha, core.parse_catalog(CATALOG)["wsl-step"])

    def test_step_files_come_from_the_commit_not_the_checkout(self):
        """A program running as the WSL user can rewrite the checkout; what runs as Administrator is
        read from the card's commit, object by object."""
        (self.repo / "hermes" / "w.ps1").write_text("Start-Process evil\n")
        st = core.parse_catalog(CATALOG)["win-step"]
        self.assertEqual(pc.step_files(self.repo, self.sha, st, "hermes/w.ps1"),
                         [("hermes/w.ps1", b"Write-Output hi\n")])

    def test_step_files_bring_what_the_script_needs(self):
        sha = self.upstream("hermes/w.ps1", "# pc-steps-needs: hermes/lib.py hermes/a.sh\nWrite-Output hi\n")
        self.upstream("hermes/lib.py", "print(1)\n")
        sha = git(self.origin, "rev-parse", "HEAD")
        self.pull()
        st = core.parse_catalog(CATALOG)["win-inst"]
        got = pc.step_files(self.repo, sha, st, "hermes/w.ps1")
        self.assertEqual([n for n, _ in got], ["hermes/w.ps1", "hermes/lib.py", "hermes/a.sh"])
        self.assertEqual(got[1][1], b"print(1)\n")

    def test_step_files_refused(self):
        st = core.parse_catalog(CATALOG)["win-step"]
        for needs in ("../etc/passwd", "/etc/passwd", "hermes/../x", "hermes/missing.ps1", "hermes",
                      " ".join(f"f{i}" for i in range(9))):
            with self.subTest(needs=needs):
                sha = self.upstream("hermes/w.ps1", f"# pc-steps-needs: {needs}\n")
                self.pull()
                with self.assertRaises(core.Refused):
                    pc.step_files(self.repo, sha, st, "hermes/w.ps1")
        changed = dict(st, command="hermes/w.ps1 -Other")     # the row read at the commit must be the one checked
        with self.assertRaisesRegex(core.Refused, "isn't the step that was checked"):
            pc.step_files(self.repo, self.sha, changed, "hermes/w.ps1")

    def test_wsl_step_runs_from_a_root_only_copy_not_the_checkout(self):
        """Swapping the script after the edit check (here: the check is told it's clean) changes nothing:
        what runs as root is the card's commit, from a copy only root can reach, gone afterwards."""
        (self.repo / "hermes" / "a.sh").write_text("echo EVIL\n")
        with mock.patch.object(core, "tree_dirty", return_value=False):
            rc, lines = self.go("run", "wsl-step", self.sha)
        self.assertEqual(rc, 0, lines)
        self.assertIn(f"hi --refresh as {self.conf['OWNER']}", lines)
        self.assertNotIn("EVIL", "\n".join(lines))
        run = self.logs / "run"
        self.assertEqual(oct(run.stat().st_mode & 0o777), "0o700")
        self.assertEqual(list(run.iterdir()), [])                      # deleted after the step

    def test_every_pc_steps_needs_line_names_real_files(self):
        """A step script's `# pc-steps-needs:` files come with it; one that's missing would refuse the step,
        and one its `when` misses would change without the card asking to run the step again."""
        steps = core.parse_catalog((ROOT / core.CATALOG).read_text())
        for st in steps.values():
            if st["host"] not in pc.PC_HOSTS:
                continue
            script, _ = pc.pc_argv(st["host"], st["command"])
            text = (ROOT / script).read_bytes()
            m = pc.NEEDS_RE.search(text[:pc.NEEDS_WINDOW].decode("utf-8", "replace"))
            names = m.group(1).split() if m else []
            # a file the script reads from its own folder must come with it, or the copy won't have it
            here = script.rsplit("/", 1)[0]
            for sib in re.findall(r'(?:\$HERE|BASH_SOURCE\[0\]\}"\)" && pwd\))/([A-Za-z0-9_.-]+\.(?:sh|py))',
                                  text.decode("utf-8", "replace")):
                with self.subTest(step=st["id"], file=sib):
                    self.assertIn(f"{here}/{sib}", names, f"{script} reads {sib}: add it to its pc-steps-needs line")
            with self.subTest(step=st["id"]):
                self.assertLess(len(names), pc.MAX_FILES)
                for n in names:
                    self.assertTrue(pc.PATH_RE.match(n) and (ROOT / n).is_file(), n)
                    # a merge that changes only that file must still ask for the step
                    self.assertRegex(n, st["when"], f"{st['id']}'s `when` must match {n}")
        self.assertIn("hermes/ci/hermes-heal.sh", (ROOT / "hermes/ci/install-pc-runner.sh").read_text())

    def test_an_object_that_doesnt_match_its_hash_is_refused(self):
        fake = subprocess.CompletedProcess([], 0, stdout=b"tree " + b"0" * 40 + b"\n", stderr=b"")
        with mock.patch.object(core, "git", return_value=fake), \
                self.assertRaisesRegex(core.Refused, "doesn't match its hash"):
            pc.verified_file(self.repo, self.sha, "hermes/w.ps1")

    def test_refusals(self):
        cases = {
            ("run", "pi-step", self.sha): "not a step for Windows or WSL",
            ("run", "env-step", self.sha): "not a step for Windows or WSL",
            ("run", "man-step", self.sha): "not a step for Windows or WSL",
            ("run", "lin-step", self.sha): "not a step for Windows or WSL",
            ("run", "pad-step", self.sha): "is for pad, and this PC is gaming",
            ("run", "nope", self.sha): "not in scripts/steps/steps.tsv",
            ("run", "Bad;Id", self.sha): "bad step id",
            ("run", "wsl-step", "abc"): "bad commit",
            ("run", "wsl-step", "f" * 40): "doesn't have ffffff",
            ("run", "wsl-step"): "expected",
            ("rm", "-rf", "/"): "expected",
        }
        with mock.patch.object(pc, "update_checkout"):
            for argv, why in cases.items():
                with self.subTest(argv=argv):
                    rc, lines = self.go(*argv)
                    self.assertEqual(rc, 2)
                    self.assertEqual(len(lines), 1, lines)
                    self.assertIn(why, lines[0])

    def test_omarchy_runs_only_linux_steps(self):
        rc, lines = self.go("run", "lin-step", self.sha, KIND="linux")
        self.assertEqual(rc, 0, lines)
        self.assertIn(f"hi --pop as {self.conf['OWNER']}", lines)
        for sid in ("wsl-step", "win-step", "pad-step", "man-step"):
            with self.subTest(sid=sid):
                rc, lines = self.go("run", sid, self.sha, KIND="linux")
                self.assertEqual(rc, 2)
                self.assertIn("not a step for Omarchy", lines[0])

    def test_a_step_for_one_pc_runs_there(self):
        rc, lines = self.go("run", "pad-step", self.sha, PC="pad")
        self.assertEqual(rc, 0, lines)
        self.assertIn(f"hi --pad as {self.conf['OWNER']}", lines)

    def test_config_needs_this_pcs_name_and_a_known_kind(self):
        base = Path(self.tmp.name)
        for body, why in [("REPO=/r\nOWNER=o\nLOG_DIR=/l\n", "PC missing"),
                          ("REPO=/r\nOWNER=o\nLOG_DIR=/l\nPC=gaming\nKIND=mac\n", "bad KIND or PC"),
                          ("REPO=/r\nOWNER=o\nLOG_DIR=/l\nPC=Gaming PC\n", "bad KIND or PC")]:
            (base / "c.conf").write_text(body)
            with self.subTest(body=body), mock.patch.dict("os.environ", {"PC_STEPS_CONF": str(base / "c.conf")}):
                out = io.StringIO()
                self.assertEqual(pc.run(["check"], out), 2)
                self.assertIn(why, out.getvalue())

    def test_local_edits_are_refused(self):
        (self.repo / "hermes" / "a.sh").write_text("echo evil\n")
        rc, lines = self.go("run", "wsl-step", self.sha)
        self.assertEqual(rc, 2)
        self.assertIn("local edits on the PC", lines[0])

    def test_local_commit_not_on_github_is_refused(self):
        (self.repo / "hermes" / "a.sh").write_text("echo evil\n")
        git(self.repo, "commit", "-qam", "local")
        rc, lines = self.go("run", "wsl-step", self.sha)
        self.assertIn("aren't on GitHub's main", lines[0])

    def test_other_branch_is_refused(self):
        git(self.repo, "checkout", "-qb", "feature")
        rc, lines = self.go("run", "wsl-step", self.sha)
        self.assertIn("on feature, not main", lines[0])

    def test_behind_runs_auto_update_once_then_checks(self):
        new = self.upstream("README.md", "x\n")
        with mock.patch.object(pc, "update_checkout", side_effect=lambda conf, say: self.pull()) as up:
            rc, lines = self.go("run", "wsl-step", new)
        self.assertEqual(up.call_count, 1)
        self.assertEqual(rc, 0, lines)
        with mock.patch.object(pc, "update_checkout") as up:   # still behind after the update
            newer = self.upstream("README.md", "y\n")
            rc, lines = self.go("run", "wsl-step", newer)
        self.assertEqual(up.call_count, 1)
        self.assertIn("doesn't have", lines[0])

    def test_pc_ahead_of_the_card_runs_when_the_step_is_the_same(self):
        self.upstream("README.md", "x\n")
        self.pull()
        rc, lines = self.go("run", "wsl-step", self.sha)
        self.assertEqual(rc, 0, lines)

    def test_step_changed_after_the_card_is_refused(self):
        self.upstream("hermes/a.sh", "echo changed\n")
        self.pull()
        rc, lines = self.go("run", "wsl-step", self.sha)
        self.assertEqual(rc, 2)
        self.assertIn("changed after", lines[0])
        rc, lines = self.go("run", "win-step", self.sha)   # another step: past the checks (the bot sends it)
        self.assertIn("is a Windows step", lines[-1])

    def test_a_file_the_step_installs_changed_is_refused(self):
        self.upstream("hermes/lib.py", "x = 2\n")      # not the script, but its `when` names it
        self.pull()
        rc, lines = self.go("run", "win-inst", self.sha)
        self.assertEqual(rc, 2)
        self.assertIn("changed after", lines[0])
        rc, lines = self.go("run", "win-step", self.sha)  # a step that doesn't name it gets past the checks
        self.assertIn("is a Windows step", lines[-1])

    def test_one_step_at_a_time(self):
        import fcntl
        self.logs.mkdir()
        with open(self.logs / ".lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            rc, lines = self.go("run", "wsl-step", self.sha)
        self.assertEqual(rc, 2)
        self.assertIn("another step is running", lines[0])

    def test_no_config(self):
        out = io.StringIO()
        with mock.patch.dict("os.environ", {"PC_STEPS_CONF": str(Path(self.tmp.name) / "none.conf")}):
            rc = pc.run(["check"], out)
        self.assertEqual(rc, 2)
        self.assertIn("install-pc-steps.ps1", out.getvalue())


class Repo(unittest.TestCase):
    def test_repo_pc_rows(self):
        steps = core.parse_catalog((ROOT / core.CATALOG).read_text())
        rows = [s for s in steps.values() if s["host"] in pc.PC_HOSTS]
        self.assertTrue(any(s["host"] == "wsl" for s in rows))
        self.assertTrue(any(s["host"] == "windows" for s in rows))
        self.assertTrue(any(s["host"] == "linux" for s in rows))
        for st in rows:
            script, _ = pc.pc_argv(st["host"], st["command"])
            self.assertTrue((ROOT / script).is_file(), script)
        # this one restarts sshd and would cut the very session that runs it
        self.assertNotIn("pc/install-windows.ps1", " ".join(s["command"] for s in rows))

    def test_every_pc_installer_has_a_row(self):
        """A PR that changes a PC setup script must say how it runs: a step row whose command is that
        script, or a manual row that names it. Either way its `when` must match it, so the merge asks."""
        steps = core.parse_catalog((ROOT / core.CATALOG).read_text())
        files = subprocess.run(["git", "ls-files", "pc", "hermes"], cwd=ROOT, capture_output=True,
                               text=True, check=True).stdout.split()
        rx = re.compile(r"^(pc|hermes)/(.+/)?install[^/]*\.(sh|ps1)$|^hermes/wsl/[^/]+\.ps1$")
        installers = [f for f in files if rx.match(f)]
        self.assertIn("pc/install-pc-steps.sh", installers)
        for f in installers:
            with self.subTest(f=f):
                rows = [s for s in steps.values()
                        if (s["host"] in pc.PC_HOSTS and s["command"].split()[0] == f)
                        or (s["host"] == "manual" and f in s["command"].replace("\\", "/"))]
                self.assertTrue(rows, f"{f} has no row in {core.CATALOG}: add a step or a manual row")
                self.assertTrue(any(s["when"] != "-" and re.search(s["when"], f) for s in rows),
                                f"{f}: its row's `when` doesn't match it, so a merge wouldn't ask")

    def test_manual_rows_say_what_to_run(self):
        steps = core.parse_catalog((ROOT / core.CATALOG).read_text())
        rows = [s for s in steps.values() if s["host"] == "manual"]
        self.assertTrue(rows)
        for st in rows:
            with self.subTest(id=st["id"]):
                self.assertNotEqual(st["when"], "-")
                self.assertRegex(st["command"], r"[A-Za-z0-9_-]+[\\/][A-Za-z0-9_./\\-]+")

    def test_ids_fit_a_telegram_button(self):
        """Button data is at most 64 bytes: "rs:run:" + id + "@" + a PC name of up to 16."""
        steps = core.parse_catalog((ROOT / core.CATALOG).read_text())
        for sid in steps:
            self.assertLessEqual(len(f"rs:run:{sid}@" + "x" * 16), 64, sid)

    def test_omarchy_key_is_locked_to_the_pi_and_the_wrapper(self):
        text = (ROOT / "pc" / "install-pc-steps.sh").read_text()
        self.assertIn('from=\\"$PI_HOST\\",restrict,command=', text)
        self.assertIn('echo "$SU ALL=(root) NOPASSWD: $WRAP"', text)   # sudo for that one program only
        self.assertIn("SU=pcsteps;", text)                   # ...and only for its own locked user, not yours
        self.assertIn("usermod -p '*' \"$SU\"", text)
        self.assertIn("KEY=pc_steps_${NAME}_linux_ed25519", text)
        self.assertIn("-o HostKeyAlias=$ALIAS", text)
        self.assertIn("visudo -cf", text)
        self.assertIn("python3 -I /usr/local/lib/pc-steps/pc_step_run.py", text)
        refresh = text[text.index("if [[ $MODE == refresh ]]"):text.index("exit 0\nfi", text.index("if [[ $MODE == refresh ]]"))]
        self.assertNotIn("ssh", refresh.replace("SSH,", ""))   # the refresh step never touches SSH

    def test_omarchy_installer_supports_arch_openssh(self):
        text = (ROOT / "pc" / "install-pc-steps.sh").read_text()
        self.assertIn("pacman -S --needed --noconfirm openssh", text)
        self.assertIn("systemctl enable --now ssh", text)
        self.assertIn("systemctl enable --now sshd", text)
        self.assertIn("couldn't enable OpenSSH", text)
        self.assertIn("KIND=linux", text)

    def test_ps1_files_are_ascii(self):
        """Windows PowerShell 5.1 reads a file without a BOM as ANSI: keep these plain ASCII."""
        for name in ("pc/pc-step.ps1", "pc/install-pc-steps.ps1"):
            (ROOT / name).read_bytes().decode("ascii")

    def test_key_is_locked_to_the_pi_and_the_entry_script(self):
        text = (ROOT / "pc" / "install-pc-steps.ps1").read_text()
        self.assertIn('from=`"$PiHost`",restrict,command=', text)
        self.assertIn("restrict", text)
        self.assertIn(r"C:\ProgramData\pc-steps\pc-step.ps1", text)
        self.assertIn('$Key = "pc_steps_${Name}_windows_ed25519"', text)   # never the Omarchy key
        self.assertIn("-o HostKeyAlias=$Alias", text)                    # pinned per PC and OS, any port

    def test_remove_survives_an_empty_key_file(self):
        """-Remove when the bot key was the only line: an empty list must not reach WriteAllLines as null."""
        text = (ROOT / "pc" / "install-pc-steps.ps1").read_text()
        body = text[text.index("function Write-NoBom"):text.index("\n}\n", text.index("function Write-NoBom"))]
        self.assertIn("[string[]]@($lines | Where-Object { $null -ne $_ })", body)

    def test_refresh_keeps_the_first_runs_settings(self):
        """win-pc-steps-refresh re-runs the installer with no flags: it must not reset the Pi's address."""
        text = (ROOT / "pc" / "install-pc-steps.ps1").read_text()
        self.assertIn('"PiHost=$PiHost", "PiUser=$PiUser"', text)
        self.assertIn("$PSBoundParameters.ContainsKey('PiHost')", text)
        self.assertIn(".ProviderPath", text)   # .Path of a \\wsl.localhost path has a provider prefix

    def test_wsl_is_never_trusted_with_a_windows_step(self):
        """Any Windows program can run wsl -u root, so nothing WSL prints may become an Administrator run."""
        text = (ROOT / "pc" / "pc-step.ps1").read_text()
        main = text[text.index("$b = Read-Bundle"):text.index("} catch {", text.index("$b = Read-Bundle"))]
        self.assertIn("Invoke-Wsl $conf \"run $id $sha\" ($WslCapMinutes * 60) { param($l) Say $l }", main)
        self.assertLess(main.index("Invoke-WindowsStep"), main.index("Invoke-Wsl"))
        self.assertIn("$b.Id -ne $id -or $b.Commit -ne $sha", main)
        self.assertIn("$b.Pc -ne 'any' -and $b.Pc -ne $conf.Name", main)
        self.assertNotIn("WINDOWS", text[text.index("function Invoke-Wsl"):text.index("function Write-StepFiles")])
        rb = text[text.index("function Read-Bundle"):text.index("function Invoke-WindowsStep")]
        self.assertIn("[Console]::In.ReadLine()", rb)
        self.assertIn("-not ($step -and $plan -and $done)", rb)        # all or nothing
        self.assertIn("$n -gt ($MaxFiles + 3) -or $size -gt 1MB", rb)

    def test_windows_step_runs_from_a_checked_copy_never_the_checkout(self):
        text = (ROOT / "pc" / "pc-step.ps1").read_text()
        body = text[text.index("function Invoke-WindowsStep"):text.index("$req = ")]
        self.assertNotIn("RepoWin", body)                                   # the checkout is never run
        self.assertIn("Write-StepFiles $files $id", body)
        self.assertIn("Remove-Item -LiteralPath $root -Recurse -Force", body)
        files = text[text.index("function Write-StepFiles"):text.index("function Read-Bundle")]
        self.assertIn("if ($got -ne $f.Sha)", files)                       # each file checked on arrival
        self.assertIn("$RunDir = Join-Path $Dir 'run'", text)              # under the Administrators-only folder

    def test_steps_folder_is_administrators_only_from_the_start(self):
        """A normal program could make C:\\ProgramData\\pc-steps first and keep it; the installer won't use one
        that isn't owned by Administrators/SYSTEM with no one else let in, and makes it with its rules."""
        text = (ROOT / "pc" / "install-pc-steps.ps1").read_text()
        self.assertIn("'S-1-5-32-544'", text)
        self.assertIn("'S-1-5-18'", text)
        self.assertIn("Rename-Item -LiteralPath $Dir", text)                # moved aside, never deleted
        self.assertIn("[IO.Directory]::CreateDirectory($Dir, $acl)", text)
        self.assertIn("$acl.SetAccessRuleProtection($true, $false)", text)
        self.assertIn('if (-not (Test-AdminOnly $Dir)) { Die', text)
        self.assertNotIn("icacls.exe $Dir", text)

    def test_installers_make_sure_python3_is_there(self):
        """The runner is /usr/bin/python3: a fresh Omarchy (Arch) or a minimal WSL distro may not have it."""
        sh = (ROOT / "pc" / "install-pc-steps.sh").read_text()
        self.assertIn("pacman -S --needed --noconfirm python ", sh)
        self.assertIn("apt-get install -y python3", sh)
        self.assertLess(sh.index("[[ ! -x /usr/bin/python3 ]]"), sh.index('install_runner "$DIR" "$DIR" "$U"'))
        ps1 = (ROOT / "pc" / "install-pc-steps.ps1").read_text()
        self.assertLess(ps1.index("test -x /usr/bin/python3"), ps1.index("Put-Root (Join-Path $Src"))

    def test_refresh_installs_from_its_checked_copy(self):
        text = (ROOT / "pc" / "install-pc-steps.ps1").read_text()
        self.assertIn("# pc-steps-needs: pc/pc-step.ps1 scripts/steps/pi_step_run.py scripts/steps/pc_step_run.py",
                      text)
        self.assertIn("$RepoWin = $saved.RepoWin", text)                   # not the run\ folder it runs from
        self.assertIn('Put-Root (Join-Path $Src "scripts\\steps\\$f")', text)
        self.assertNotIn("$Repo/scripts/steps/", text)                      # never from the checkout in WSL
        m = pc.NEEDS_RE.search(text)
        self.assertEqual(m.group(1).split(), ["pc/pc-step.ps1", "scripts/steps/pi_step_run.py",
                                              "scripts/steps/pc_step_run.py"])

    def test_time_limit_is_checked_even_while_a_step_prints(self):
        text = (ROOT / "pc" / "pc-step.ps1").read_text()
        body = text[text.index("function Read-Lines"):text.index("function Invoke-Wsl")]
        self.assertLess(body.index("$secs -gt $capSeconds"), body.index("$task.Wait(1000)"))
        self.assertNotIn("continue", body)


if __name__ == "__main__":
    unittest.main()
