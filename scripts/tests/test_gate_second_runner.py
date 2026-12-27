"""The Pi's second gate runner (scripts/ci/install-pi-gate-runner.sh --second): same account, hook and
sandbox in its own folder, registered without a keyboard so the bot's /steps can run it."""
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "scripts" / "ci" / "install-pi-gate-runner.sh"
TEXT = INSTALLER.read_text(encoding="utf-8")


def token_fn() -> str:
    return re.search(r"(?ms)^token\(\) \{.*?^\}$", TEXT).group(0)


class Token(unittest.TestCase):
    """token registration|remove: through the checkout owner's gh sign-in, typed only as a fallback."""

    def run_token(self, kind, gh_out, gh_rc=0):
        tmp = tempfile.mkdtemp()
        calls = os.path.join(tmp, "calls")
        for name, body in (
            ("sudo", '#!/bin/sh\nshift 3\nexec "$@"\n'),                       # sudo -u OWNER -H cmd...
            ("gh", f'#!/bin/sh\necho "$@" >> "{calls}"\nprintf %s "{gh_out}"\nexit {gh_rc}\n'),
        ):
            path = os.path.join(tmp, name)
            with open(path, "w") as fh:
                fh.write(body)
            os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        repo = os.path.join(tmp, "repo")
        os.mkdir(repo)
        script = (f'set -euo pipefail\nROOT="{repo}"\nREPO_URL="https://github.com/o/r"\n'
                  f'{token_fn()}\nT=$(token {kind})\nprintf "got=%s" "$T"\n')
        p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                           env={**os.environ, "PATH": tmp + os.pathsep + os.environ["PATH"]})
        said = open(calls).read() if os.path.exists(calls) else ""
        return p, said

    def test_registration_token_comes_from_gh_without_a_keyboard(self):
        p, said = self.run_token("registration", "TOK123\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "got=TOK123")
        self.assertIn("api -X POST repos/o/r/actions/runners/registration-token --jq .token", said)

    def test_removing_asks_for_a_remove_token(self):
        p, said = self.run_token("remove", "TOK9")
        self.assertEqual(p.stdout, "got=TOK9")
        self.assertIn("repos/o/r/actions/runners/remove-token", said)

    def test_no_gh_answer_and_no_keyboard_stops_with_the_fix(self):
        p, _ = self.run_token("registration", "", gh_rc=1)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("gh auth login", p.stderr)
        self.assertNotIn("got=", p.stdout)


class Installer(unittest.TestCase):
    def test_parses(self):
        self.assertEqual(subprocess.run(["bash", "-n", str(INSTALLER)]).returncode, 0)

    def test_second_runner_has_its_own_folder_name_and_unit(self):
        block = TEXT.split("if ((SECOND)); then", 1)[1].split("\nfi\n", 1)[0]
        self.assertIn("RDIR=$RDIR2", block)
        self.assertIn('NAME="$NAME-2"', block)
        self.assertIn("UNIT=$UNIT2", block)
        self.assertIn("RDIR2=$RHOME/actions-runner-2", TEXT)
        self.assertIn("UNIT2=gsbot-ci-gate-runner-2.service", TEXT)

    def test_removing_the_second_keeps_the_first_the_hook_and_the_account(self):
        block = TEXT.split("if [[ $MODE == remove ]] && ((SECOND)); then", 1)[1].split("\nfi\n", 1)[0]
        self.assertNotIn("$CFG", block)
        self.assertNotIn("SSHD_DROPIN", block)
        self.assertNotIn("userdel", block)
        self.assertIn("exit 0", block)
        # and the first can't be removed from under a registered second one
        self.assertIn("remove the second runner first", TEXT)

    def test_both_runners_share_one_memory_cap_and_the_sandbox(self):
        unit = TEXT.split("<<UNITEOF", 1)[1].split("UNITEOF", 1)[0]
        self.assertIn("Slice=$SLICE", unit)
        self.assertIn("MemoryMax=1G", unit)                # each one alone, as before
        self.assertIn("ProtectHome=tmpfs", unit)
        self.assertRegex(TEXT, r"SLICE_MEM=\d+M")
        self.assertIn('"MemoryMax=$SLICE_MEM"', TEXT)

    def test_only_one_copy_runs_at_a_time(self):
        # 2026-12-23: the deploy's automatic refresh and the owner's tap in /steps ran together
        head = TEXT[:TEXT.index("RUSER=ghgate")]
        self.assertIn("flock", head)
        self.assertIn("gsbot-ci-gate-install.lock", head)

    def _refresh(self, changed: bool, cgroup: str, busy: bool) -> str:
        """Run refresh_one with stand-ins; returns what it printed."""
        import subprocess
        start = TEXT.index("in_slice() {")
        fns = TEXT[start:TEXT.index("if [[ $MODE == refresh ]]; then", start)]
        script = f"""set -euo pipefail
RUSER=ghgate; RDIR=/home/ghgate/actions-runner; UNIT=gsbot-ci-gate-runner.service; SLICE=pigate.slice
write_unit() {{ {'return 0' if changed else 'return 1'}; }}
pgrep() {{ {'return 0' if busy else 'return 1'}; }}
systemctl() {{
  case "$1" in
    show) echo "{cgroup}" ;;
    is-active) return 0 ;;
    restart) echo "RESTART $2" ;;
    *) echo "systemctl $*" ;;
  esac
}}
{fns}
refresh_one
"""
        p = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_refresh_restarts_an_idle_runner_still_outside_the_slice(self):
        old = "/system.slice/gsbot-ci-gate-runner.service"
        new = "/pigate.slice/gsbot-ci-gate-runner.service"
        self.assertIn("RESTART", self._refresh(False, old, busy=False))      # unit written earlier, never applied
        self.assertNotIn("RESTART", self._refresh(False, old, busy=True))    # never under a running job
        self.assertIn("run this again later", self._refresh(False, old, busy=True))
        self.assertNotIn("RESTART", self._refresh(False, new, busy=False))   # nothing to do
        self.assertIn("RESTART", self._refresh(True, new, busy=False))
        self.assertNotIn("RESTART", self._refresh(True, new, busy=True))

    def test_busy_check_is_per_runner(self):
        self.assertIn('"^$RDIR/bin/Runner\\.Worker"', TEXT)

    def test_refresh_covers_both(self):
        block = TEXT.split("if [[ $MODE == refresh ]]; then", 1)[1].split("\nfi\n", 1)[0]
        self.assertEqual(block.count("refresh_one"), 2)
        self.assertIn("[[ -f $RDIR2/.runner ]]", block)

    def test_steps_row(self):
        rows = [ln.split("\t") for ln in (ROOT / "scripts" / "steps" / "steps.tsv").read_text().splitlines()
                if ln.startswith("pi-gate-second\t")]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "pi")
        self.assertEqual(rows[0][4], "scripts/ci/install-pi-gate-runner.sh --second")
        self.assertIn("--second --remove", rows[0][6])


class GateLock(unittest.TestCase):
    def test_only_one_review_cli_at_a_time(self):
        gate = (ROOT / ".github" / "scripts" / "ai-review-gate.sh").read_text()
        fn = gate.split("backup_review() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("flock -w", fn)
        self.assertIn("gate-backup-review.lock", fn)
        self.assertEqual(fn.count('bash "$(dirname "$0")/$1"'), 2)    # with the lock, and without flock


if __name__ == "__main__":
    unittest.main()
