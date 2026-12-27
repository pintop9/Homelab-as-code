"""Tests for .github/scripts/resume-gate.sh (ci-alert.yml, job resume-gate): when a check finishes on a commit
whose merge gate is waiting (commit status `ai-review-gate` pending), the gate job of that commit's finished
ai-review run is re-run; nothing is re-run otherwise. `gh` is a stand-in that answers from a fixture."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "resume-gate.sh"

FAKE_GH = r"""#!/usr/bin/env python3
import json, os, subprocess, sys
a = sys.argv[1:]
fx = json.load(open(os.environ["FAKE_FIXTURE"]))
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(" ".join(a) + "\n")
# FAKE_FAIL_FIRST=n: the first n calls fail the way gh does, error body on stdout
if len(open(os.environ["FAKE_LOG"]).read().splitlines()) <= int(os.environ.get("FAKE_FAIL_FIRST", "0")):
    print('{"message": "TLS handshake timeout"}')
    sys.exit(1)
jq = a[a.index("--jq") + 1] if "--jq" in a else None
path = next(x for x in a[1:] if x.startswith("repos/"))
ep = path.split("?")[0].split("/", 3)[3]
if "-X" in a:
    out = {}
elif ep.endswith("/statuses"):
    out = fx.get("statuses", [])
elif ep.endswith("/pulls"):
    out = fx.get("pulls", [])
elif ep == "actions/workflows/ai-review.yml/runs":
    out = {"workflow_runs": fx.get("runs", [])}
elif ep.endswith("/jobs"):
    out = {"jobs": fx.get("jobs", [])}
else:
    out = {}
text = json.dumps(out)
if jq:
    text = subprocess.run(["jq", "-r", jq], input=text, capture_output=True, text=True, check=True).stdout
sys.stdout.write(text)
"""

SHA = "abc123"
WAITING = [{"context": "ai-review-gate", "state": "pending"}, {"context": "other", "state": "success"}]
OPEN = [{"state": "open", "head": {"sha": SHA}}]
DONE_RUN = [{"id": 55, "status": "completed"}]
JOBS = [{"id": 1, "name": "ai-review"}, {"id": 2, "name": "ai-review-gate"}]


class ResumeGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / "bin").mkdir()
        gh = self.tmp / "bin" / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
        self.log = self.tmp / "log"

    def resume(self, statuses=WAITING, pulls=OPEN, runs=DONE_RUN, jobs=JOBS, fail_first=0, code=0) -> str:
        fx = self.tmp / "fx.json"
        fx.write_text(json.dumps({"statuses": statuses, "pulls": pulls, "runs": runs, "jobs": jobs}))
        env = {**os.environ, "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "FAKE_FIXTURE": str(fx),
               "FAKE_LOG": str(self.log), "GH_TOKEN": "x", "REPO": "o/r", "SHA": SHA,
               "FAKE_FAIL_FIRST": str(fail_first), "RESUME_GATE_RETRY_SECONDS": "0"}
        p = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p.stdout + (self.log.read_text() if self.log.exists() else "")

    def reran(self, out: str) -> bool:
        return "-X POST repos/o/r/actions/jobs/2/rerun" in out

    def test_waiting_gate_of_a_finished_run_is_rerun(self):
        self.assertTrue(self.reran(self.resume()))

    def test_newest_status_decides(self):
        done_after = [{"context": "ai-review-gate", "state": "success"}, *WAITING]
        self.assertFalse(self.reran(self.resume(statuses=done_after)))

    def test_no_waiting_gate_nothing_rerun(self):
        for statuses in ([], [{"context": "other", "state": "pending"}]):
            with self.subTest(statuses=statuses):
                self.assertFalse(self.reran(self.resume(statuses=statuses)))

    def test_run_still_going_sees_the_results_itself(self):
        self.assertFalse(self.reran(self.resume(runs=[{"id": 55, "status": "in_progress"}])))

    def test_old_commit_or_closed_pr_is_left_alone(self):
        for pulls in ([], [{"state": "open", "head": {"sha": "newer"}}], [{"state": "closed", "head": {"sha": SHA}}]):
            with self.subTest(pulls=pulls):
                self.assertFalse(self.reran(self.resume(pulls=pulls)))

    def test_no_run_or_no_gate_job(self):
        self.assertFalse(self.reran(self.resume(runs=[])))
        self.assertFalse(self.reran(self.resume(jobs=[{"id": 1, "name": "ai-review"}])))

    def test_a_call_github_does_not_answer_is_tried_again(self):
        """2026-12-23: one TLS timeout on the first call and the waiting gate was never woken."""
        out = self.resume(fail_first=2)
        self.assertTrue(self.reran(out))
        self.assertNotIn("TLS handshake timeout", out)       # a failed try's error body is never passed on

    def test_three_failed_tries_fail_the_step(self):
        out = self.resume(fail_first=3, code=1)
        self.assertFalse(self.reran(out))
        self.assertEqual(out.count("/statuses"), 3)


class WorkflowTest(unittest.TestCase):
    """Without PyYAML (CI has none): a plain read of the workflow files."""

    def test_ci_alert_wakes_the_gate_for_every_pi_check_workflow(self):
        import re
        root = SCRIPT.parents[2]
        alert = (root / ".github/workflows/ci-alert.yml").read_text()
        if "by hand only, in the public copy" in alert:
            self.skipTest("the public copy's ci-alert starts by hand only")
        listed = re.search(r"workflows: \[(.*?)\]", alert, re.S).group(1)
        names = {n.strip() for n in listed.replace("\n", " ").split(",")}
        self.assertIn("  resume-gate:", alert)
        crucial = set()
        for ln in (root / ".github/scripts/required-checks.tsv").read_text().splitlines():
            parts = ln.split("\t")
            if ln and not ln.startswith("#") and len(parts) > 1 and (len(parts) < 3 or parts[2].strip() != "optional"):
                crucial.add(parts[1])
        self.assertIn("scripts", crucial)
        # every workflow that has a crucial check as a job wakes the gate
        for f in sorted((root / ".github/workflows").glob("*.yml")):
            text = f.read_text()
            jobs = set(re.findall(r"^  ([A-Za-z0-9_-]+):\s*$", text.split("\njobs:", 1)[-1], re.M))
            if f.name != "ai-review.yml" and crucial & jobs:
                name = re.search(r"^name:\s*(.+?)\s*$", text, re.M).group(1)
                self.assertIn(name, names, f.name)


    @staticmethod
    def job_permissions(workflow: str, job: str) -> dict:
        """The scopes a job's own `permissions:` block grants, read line by line (no YAML package on the
        runners): the job from its header to the next job, then the lines indented under `permissions:`.
        Comments and anything outside that block are not looked at."""
        import re
        lines = workflow.split("\n")
        start = lines.index(f"  {job}:")
        end = next((i for i in range(start + 1, len(lines)) if re.match(r"^  [A-Za-z0-9_-]+:\s*$", lines[i])), len(lines))
        body = lines[start + 1:end]
        at = body.index("    permissions:")
        granted = {}
        for ln in body[at + 1:]:
            if not ln.strip() or ln.lstrip().startswith("#"):
                continue
            if len(ln) - len(ln.lstrip()) <= 4:
                break                                              # the next key of the job
            m = re.fullmatch(r"\s{6}([a-z-]+):\s*(read|write|none)\s*(?:#.*)?", ln)
            assert m, f"a line in {job}'s permissions that isn't `scope: level`: {ln!r}"
            granted[m.group(1)] = m.group(2)
        return granted

    def test_reading_a_permissions_block(self):
        wf = ("jobs:\n  alert:\n    permissions:\n      contents: write\n    steps: []\n"
              "  resume-gate:\n    # permissions: are below\n    runs-on: x\n    permissions:\n"
              "      actions: write    # re-run\n      # pull-requests: read is not granted here\n"
              "      statuses: read\n    steps:\n      - run: echo 'issues: write'\n"
              "  later:\n    permissions:\n      pull-requests: read\n")
        self.assertEqual(self.job_permissions(wf, "resume-gate"), {"actions": "write", "statuses": "read"})

    def test_the_job_may_make_every_call_the_script_makes(self):
        """A job with a `permissions:` block gets nothing it doesn't list. The script asks GitHub for the
        commit's statuses, the PRs the commit is in, the workflow's runs and a job re-run; without
        pull-requests: read the second call answered 403 and no waiting gate was ever woken."""
        import re
        root = SCRIPT.parents[2]
        granted = self.job_permissions((root / ".github/workflows/ci-alert.yml").read_text(), "resume-gate")
        self.assertGreaterEqual(len(granted), 3, granted)
        calls = re.findall(r'\bapi (?:-X (\w+) )?"\$API/([^"?]+)', SCRIPT.read_text())
        needs = {("", "commits/$SHA/statuses"): ("statuses", "read"),
                 ("", "commits/$SHA/pulls"): ("pull-requests", "read"),
                 ("", "actions/workflows/ai-review.yml/runs"): ("actions", "read"),
                 ("", "actions/runs/$run_id/jobs"): ("actions", "read"),
                 ("POST", "actions/jobs/$job/rerun"): ("actions", "write")}
        # every call the script makes is one this test knows the permission for, and the other way round
        self.assertEqual(sorted(calls), sorted(needs))
        for call, (scope, level) in needs.items():
            have = granted.get(scope)
            self.assertTrue(have == level or have == "write", f"{call[1]} needs {scope}: {level}, the job has {have}")
        self.assertEqual(granted.get("contents"), "read")         # the checkout of main's .github/scripts


if __name__ == "__main__":
    unittest.main()
