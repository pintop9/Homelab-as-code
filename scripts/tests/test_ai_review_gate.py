"""Tests for .github/scripts/ai-review-gate.sh: crucial checks are waited for, optional checks the PC
never started are skipped, and anything that ran must pass. CodexTest: Codex is waited for only on
risky PRs, and a spent Codex limit or request budget goes to the owner at once.
BackupTest: then Codex on the Pi (.github/scripts/codex-backup-review.sh, a fake `codex`) reviews it
instead: clean counts as Codex's review, findings or no review go to the owner.
ClaudeBackupTest: when Codex on the Pi can't either, Claude Code on the Pi (claude-backup-review.sh,
a fake `claude`) does the same review.
SigninAlertTest: a backup reviewer that is installed but signed out (or fails on an expired sign-in)
gets one Telegram alert with its sign-in command (a fake `curl`), at most once a day.
SilentCodexTest: Codex stays quiet past the checks wait without a limit notice: the review on the Pi stands in.
ReaskTest: the gate asks Codex itself to review a new commit after an older one was reviewed.
ReuseTest: main merged into a PR (same own changes, pr-diff-id.sh): Codex's or the Pi's review of the older
commit counts for the new one, so nothing is asked or reviewed again.
ParkTest: a crucial check still queued on the Pi ends the job with the `ai-review-gate` status pending,
instead of holding the Pi's only gate runner; the run that finds everything green clears it and merges.
OwnerFilesTest: a PR that touches a file with power over the Pi, the PC or the safeguards waits for the owner.
TriageTest: unanswered Codex comments go to codex-triage.py (a stand-in here) first; ones it
resolves no longer hold the merge.

Run: python3 -m unittest discover -s scripts/tests -v
`gh` is a stand-in that answers from a fixture (and records what it was asked), `sleep` returns at
once, and (outside CodexTest) the Codex wait is off. Needs bash and jq.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

GATE = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "ai-review-gate.sh"
BACKUP = GATE.with_name("codex-backup-review.sh")
CLAUDE_BACKUP = GATE.with_name("claude-backup-review.sh")
SIGNIN_CHECK = GATE.with_name("backup-signin-check.sh")
DIFF_ID = GATE.with_name("pr-diff-id.sh")

# a stand-in Claude Code CLI: "auth status" per FAKE_CLAUDE_LOGIN (default: not signed in, so the other
# tests never reach it); "-p" answers FAKE_CLAUDE_OUT (the whole JSON) or FAKE_CLAUDE_RESULT
FAKE_CLAUDE = r"""#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("claude " + " ".join(a) + "\n")
if a[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": os.environ.get("FAKE_CLAUDE_LOGIN", "0") == "1"}))
    sys.exit(0 if os.environ.get("FAKE_CLAUDE_LOGIN", "0") == "1" else 1)
assert a[0] == "-p"
prompt = sys.stdin.read()
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("claude-prompt-has-diff " + str("+new line" in prompt) + "\n")
    log.write("claude-saw-api-key " + str(bool(os.environ.get("ANTHROPIC_API_KEY"))) + "\n")
if "FAKE_CLAUDE_OUT" in os.environ:
    print(os.environ["FAKE_CLAUDE_OUT"]); sys.exit(int(os.environ.get("FAKE_CLAUDE_RC", "0")))
r = os.environ["FAKE_CLAUDE_RESULT"]
print(json.dumps({"type": "result", "is_error": False, "result": r, "structured_output": json.loads(r)}))
"""

# a stand-in Codex CLI: "login status" per FAKE_CODEX_LOGIN, "exec" writes FAKE_CODEX_RESULT to -o
FAKE_CODEX = r"""#!/usr/bin/env python3
import os, sys
a = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("codex " + " ".join(a) + "\n")
if a[:2] == ["login", "status"]:
    sys.exit(0 if os.environ.get("FAKE_CODEX_LOGIN", "1") == "1" else 1)
assert a[0] == "exec" and a[-1] == "-"
prompt = sys.stdin.read()
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("codex-prompt-has-diff " + str("+new line" in prompt) + "\n")
if os.environ.get("FAKE_CODEX_FAIL"):
    if os.environ.get("FAKE_CODEX_ECHO") == "1":   # the real CLI echoes the prompt into its log
        sys.stdout.write("user\n" + prompt + "\n"); sys.stdout.flush()
    sys.stderr.write(os.environ["FAKE_CODEX_FAIL"]); sys.exit(1)
open(a[a.index("-o") + 1], "w").write(os.environ["FAKE_CODEX_RESULT"])
"""

# answers by endpoint; --jq runs through the real jq, like gh does
FAKE_GH = r"""#!/usr/bin/env python3
import json, os, subprocess, sys
a = sys.argv[1:]
fx = json.load(open(os.environ["FAKE_FIXTURE"]))
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(" ".join(a) + "\n")
assert a[0] == "api"
if "Accept: application/vnd.github.diff" in a:
    cmp = next((x for x in a if "/compare/" in x), None)
    if cmp:   # pr-diff-id.sh: the PR's own changes as of one commit ("compare" fixture, by commit)
        sys.stdout.write(fx.get("compare", {}).get(cmp.rsplit("...", 1)[-1], "")); sys.exit(0)
    sys.stdout.write(fx.get("diff", "")); sys.exit(0)
jq = a[a.index("--jq") + 1] if "--jq" in a else None
path = "graphql" if a[1] == "graphql" else next(x for x in a[1:] if x.startswith("repos/"))
method = a[a.index("-X") + 1] if "-X" in a else ("POST" if "-f" in a else "GET")
ep = path.split("?")[0].split("/", 3)[3] if path.count("/") >= 3 else ""
if method != "GET" and any(ep == f for f in fx.get("fail_posts", [])):
    sys.stderr.write("HTTP 403\n"); sys.exit(1)   # a write GitHub refuses (fixture "fail_posts")
if path == "graphql":
    out = {"data": {"repository": {"pullRequest": {"reviewThreads": {
        "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": fx.get("threads", [])}}}}}
elif method != "GET":
    out = {}
elif ep == "issues/7/comments":
    out = fx.get("comments", [])
elif ep == "pulls/7/reviews":
    out = fx.get("reviews", [])
elif ep == "commits/abc123":
    out = {"commit": {"committer": {"date": fx.get("head_date", "2026-12-14T10:00:00Z")}}}
elif ep == "pulls/7":
    out = fx["pr"]
elif ep == "pulls/7/files":
    out = fx["files"]
elif ep.startswith("commits/") and ep.endswith("/check-runs"):
    out = {"check_runs": fx["runs"]}
elif ep.startswith("commits/") and ep.endswith("/statuses"):
    out = fx.get("statuses", [])
elif ep == "":
    out = {"default_branch": "main"}
else:
    out = {}
text = json.dumps(out)
if jq:
    text = subprocess.run(["jq", "-r", jq], input=text, capture_output=True, text=True, check=True).stdout
sys.stdout.write(text if text.endswith("\n") or not text else text + "\n")
"""

PR = {"head": {"sha": "abc123"}, "labels": [], "additions": 3, "deletions": 1,
      "state": "open", "draft": False, "mergeable": True, "mergeable_state": "clean"}
CLEAN_REVIEW = json.dumps({"key_issues_to_review": [], "security_concerns": "No"})


def run(name, status, conclusion=""):
    return {"name": name, "status": status, "conclusion": conclusion or None,
            "started_at": "2026-12-14T10:00:00Z"}


def write_exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class GateHarness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        b = self.tmp / "bin"
        b.mkdir()
        write_exe(b / "gh", FAKE_GH)
        write_exe(b / "sleep", "#!/bin/sh\nexit 0\n")
        # the gate reads its rules next to itself: a copy of the script with a test rules file
        sd = self.tmp / "scripts"
        sd.mkdir()
        shutil.copy(GATE, sd / "ai-review-gate.sh")
        shutil.copy(BACKUP, sd / "codex-backup-review.sh")
        shutil.copy(CLAUDE_BACKUP, sd / "claude-backup-review.sh")
        shutil.copy(SIGNIN_CHECK, sd / "backup-signin-check.sh")
        shutil.copy(DIFF_ID, sd / "pr-diff-id.sh")
        write_exe(b / "codex", FAKE_CODEX)
        write_exe(b / "claude", FAKE_CLAUDE)
        (sd / "required-checks.tsv").write_text(
            "# test rules\n"
            ".\tscripts\tcrucial\n"
            ".\thelm\toptional\n"
            "^picc/\ttest\n"   # no tier: crucial
        )
        self.log = self.tmp / "log"
        self.fixture = self.tmp / "fixture.json"
        self.bin = b
        self.script = sd / "ai-review-gate.sh"

    def gate(self, runs, files=("README.md",), optional_start="0", wait="30", codex="off", author="o",
             backup="off", env_extra=None, **extra):
        self.fixture.write_text(json.dumps({
            "pr": PR, "runs": runs,
            "files": [f if isinstance(f, dict) else {"filename": f, "patch": "@@ -1 +1 @@\n-a\n+b", "changes": 2}
                      for f in files],
            **extra,
        }))
        env = {**os.environ,
               "PATH": f"{self.bin}:{os.environ['PATH']}",
               "FAKE_FIXTURE": str(self.fixture), "FAKE_LOG": str(self.log),
               "GITHUB_STEP_SUMMARY": str(self.tmp / "summary"),
               "GH_TOKEN": "x", "REPO": "o/r", "OWNER": "o", "PR": "7", "HEAD_SHA": "abc123",
               "PR_AUTHOR": author, "PR_TITLE": "t", "PR_URL": "u", "RUN_URL": "r",
               "REVIEW_RESULT": "success", "REVIEW_JSON": CLEAN_REVIEW, "CODEX_REVIEW": codex,
               "OPTIONAL_START_MINUTES": optional_start, "CHECK_WAIT_MINUTES": wait,
               "CODEX_BACKUP": backup, "CODEX_BIN": str(self.bin / "codex"),
               "CLAUDE_BIN": str(self.bin / "claude"),
               "HOME": str(self.tmp), "RUNNER_TEMP": str(self.tmp),
               }
        env.pop("TELEGRAM_BOT_TOKEN", None)
        env.pop("GEMINI_API_KEY", None)
        env.pop("CODEX_TRIAGE", None)
        env.pop("CODEX_REASK", None)
        env.pop("CODEX_GITHUB", None)
        env.pop("CLAUDE_BACKUP", None)
        env.pop("GATE_NEEDS_YOU", None)
        env.pop("REVIEW_REUSE", None)
        env.pop("RUN_ID", None)
        env["GATE_PARK"] = "off"   # ParkTest turns it on
        env["BASE_REF"] = "main"
        env["DOCS_FAST_MERGE"] = "off"   # the default file is README.md; DocsFastMergeTest turns it on
        env.update(env_extra or {})
        p = subprocess.run(["bash", str(self.script)], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout + (self.log.read_text() if self.log.exists() else "")

    def merged(self, out: str) -> bool:
        return "pulls/7/merge" in out


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class GateTest(GateHarness):
    def test_review_cancelled_by_a_newer_commit_stays_quiet(self):
        # pr-update merged main into the PR: this run's review was cancelled, the newer run decides
        out = self.gate([run("scripts", "completed", "success")], pr={**PR, "head": {"sha": "def456"}},
                        env_extra={"REVIEW_RESULT": "cancelled", "REVIEW_JSON": ""})
        self.assertFalse(self.merged(out), out)
        self.assertIn("the newer run decides", out)
        self.assertNotIn("issues/7/comments -f body", out)
        self.assertNotIn("didn't finish", out)

    def test_review_cancelled_on_the_current_commit_still_tells_the_owner(self):
        out = self.gate([run("scripts", "completed", "success")],
                        env_extra={"REVIEW_RESULT": "cancelled", "REVIEW_JSON": ""})
        self.assertFalse(self.merged(out), out)
        self.assertIn("the AI review didn't finish", out)

    def test_optional_check_the_pc_never_started_is_skipped(self):
        out = self.gate([run("scripts", "completed", "success"), run("helm", "queued")])
        self.assertTrue(self.merged(out), out)
        self.assertIn("Skipped", out)
        self.assertIn("helm", (self.tmp / "summary").read_text())

    def test_optional_check_missing_entirely_is_skipped(self):
        out = self.gate([run("scripts", "completed", "success")])
        self.assertTrue(self.merged(out), out)
        self.assertIn("`helm`", (self.tmp / "summary").read_text())

    def test_optional_check_is_waited_for_before_its_time(self):
        out = self.gate([run("scripts", "completed", "success"), run("helm", "queued")],
                        optional_start="60", wait="0")
        self.assertFalse(self.merged(out), out)
        self.assertIn("still running", out)

    def test_optional_check_that_is_running_is_waited_for(self):
        out = self.gate([run("scripts", "completed", "success"), run("helm", "in_progress")], wait="0")
        self.assertFalse(self.merged(out), out)
        self.assertIn("still running", out)

    def test_optional_check_that_failed_holds_the_merge(self):
        out = self.gate([run("scripts", "completed", "success"), run("helm", "completed", "failure")])
        self.assertFalse(self.merged(out), out)
        self.assertIn("other checks failed", out)

    def test_crucial_check_still_queued_is_never_skipped(self):
        out = self.gate([run("scripts", "queued"), run("helm", "completed", "success")], wait="0")
        self.assertFalse(self.merged(out), out)
        self.assertIn("still running", out)

    def test_crucial_check_missing_is_never_skipped(self):
        out = self.gate([run("helm", "completed", "success")], wait="0")
        self.assertFalse(self.merged(out), out)
        self.assertIn("never ran", out)

    def test_rule_without_a_tier_is_crucial(self):
        out = self.gate([run("scripts", "completed", "success"), run("helm", "completed", "success"),
                         run("test", "queued")], files=("picc/app.py",), wait="0")
        self.assertFalse(self.merged(out), out)

    def test_all_green_merges_without_a_skip_note(self):
        out = self.gate([run("scripts", "completed", "success"), run("helm", "completed", "success")])
        self.assertTrue(self.merged(out), out)
        self.assertNotIn("Skipped", (self.tmp / "summary").read_text())


# Real files only the owner may merge (OWNER_FILES and OWNER_DIRS in the gate), by hand, not read from the gate.
OWNER_PATHS = """
docker-compose.yml media/docker-compose.quicksync.yml helm/pi-stack/values.yaml helm/pi-stack/templates/apps.yaml
helm/pi-stack/files/10-pool-links.sh qbittorrent/custom-cont-init.d/10-pool-links.sh
scripts/github_webhook.py scripts/deploy_health.py scripts/ci_switch.py scripts/pihole_check.py scripts/dora.py
scripts/roles.sh scripts/safe-update.sh scripts/pi-weekly-maintenance.sh scripts/sd_cleanup.py
scripts/pi-recovery-setup.sh scripts/drive-onboard.sh scripts/pihole-allowlist.sh scripts/pihole-adlists.sh
scripts/pihole-backup.sh scripts/pihole_list_health.py scripts/healthchecks-ping.sh scripts/post-merge/pi.sh
scripts/post-merge/windows.ps1 config/kometa/apply-config.sh kagentdb/backup.sh scripts/offsite/offsite_sync.py
scripts/ci/refresh-runner.sh scripts/ci/pihole-test.sh scripts/ci/pi-bot-test.sh scripts/ci/smoke.sh
scripts/ci/sandbox-test.sh scripts/ci/compose.ci.yml scripts/ci/affected.py scripts/ci/scripts_check_scope.py
install.sh hermes/install.sh hermes/wsl/install.ps1 pc/install-linux.sh pc/install-auto-update.ps1
kagentdb/install-backup.sh scripts/gsbot/install-codex.sh
hermes/wsl/setup.sh hermes/wsl/ollama-relay.sh watchsync/setup.sh kagentdb/setup-kagent.sh kagentdb/setup.sql
pc/auto-update.sh pc/auto-update.ps1 pc/firmware.ps1 pc/ansible/updates.yml hermes/host-dns.sh
handheld/save-backup.sh scripts/pihole_list_vet.py
.gitleaks.toml .gitleaksignore
config/pihole/allowlist.txt config/pihole/never-block.txt
CLAUDE.md AGENTS.md .claude/skills/pi-doctor/SKILL.md .claude/skills/run-picc/driver.py
hermes/ssh-mcp/playbooks/ssh.md hermes/ssh-mcp/server.py hermes/manifests/05-agent.yaml hermes/npu-agent/05-agent.yaml hermes/kagent/kagent-config.yaml
hermes/argocd/hermes-app.yaml hermes/terraform/main.tf hermes/systemd/minikube.service hermes/ci/check-templates.py
scripts/gsbot/owner_gate.py scripts/gsbot/claude_chat.py scripts/gsbot/codex_chat.py scripts/gsbot/fixer.py
scripts/gsbot/docker_api.py
picc/requirements.txt hermes/ssh-mcp/requirements.txt
hermes/ssh-mcp/Dockerfile
""".split()
# Real files a clean PR may still merge by itself.
FREE_PATHS = """
scripts/gsbot/gsbot2.py scripts/gsbot/tonight.py scripts/gsbot/menu.py scripts/gsbot/features.py
scripts/gsbot/README.md README.md docs/HOW_IT_WORKS.md docs/HOMELAB.md scripts/tests/test_ai_review_gate.py
scripts/tests/test_docs_targets.py scripts/ci/tests/test-pi-deploy-pihole.sh hermes/ssh-mcp/tests/test_http.py
hermes/ci/tests/test_hermes_health.py hermes/README.md hermes/npu-agent/README.md helm/pi-stack/README.md
picc/storage.py picc/actions.py monitoring/grafana/dashboards/pi.json monitoring/docker-stats/exporter.py
monitoring/uplink/exporter.py config/pihole/adlists.txt scripts/health_sweep.py
""".split()


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class OwnerFilesTest(GateHarness):
    """The real gate over real paths: which ones wait for the owner's merge."""
    ALL_GREEN = [run(n, "completed", "success") for n in ("scripts", "helm", "test")]

    def held(self, files, **kw) -> set:
        """The files a "needs your merge" comment names as the reason."""
        self.log.unlink(missing_ok=True)
        out = self.gate(self.ALL_GREEN, files=files, **kw)
        lines = [ln for ln in out.splitlines() if ln.startswith("- touches ")]
        if lines:
            self.assertIn("needs your merge", out)
            self.assertFalse(self.merged(out), out)
        return {f for ln in lines for f in re.findall(r"`([^`]+)`", ln)}

    def test_listed_paths_exist(self):
        root = GATE.parents[2]
        gone = [p for p in OWNER_PATHS + FREE_PATHS if not (root / p).is_file()]
        self.assertEqual(gone, [], "renamed or removed: fix the gate's patterns and this list")

    def test_files_with_power_wait_for_the_owner(self):
        self.assertEqual(sorted(set(OWNER_PATHS) - self.held(OWNER_PATHS)), [])

    def test_new_or_nested_names_wait_too(self):
        # not in the repo today; Compose reads the first two by itself
        paths = ["compose.yaml", "docker-compose.override.yml", "sub/CLAUDE.md", "hermes/AGENTS.md",
                 "hermes/ssh-mcp/tests/CLAUDE.md", "picc/.claude/skills/x/SKILL.md", "x/requirements-dev.txt",
                 ".mcp.json", "CLAUDE.local.md", "AGENTS.override.md", "helm/pi-stack/templates/x.md"]
        self.assertEqual(sorted(set(paths) - self.held(paths)), [])

    def test_everyday_files_still_merge(self):
        self.assertEqual(self.held(FREE_PATHS), set())
        self.assertTrue(self.merged(self.log.read_text()))

    def test_one_owner_file_holds_a_clean_pr(self):
        for path in ("docker-compose.yml", "CLAUDE.md"):
            for docs_fast in ("on", "off"):
                with self.subTest(path=path, docs_fast=docs_fast):
                    self.assertEqual(self.held([path], env_extra={"DOCS_FAST_MERGE": docs_fast}), {path})

    def test_bot_feature_merges(self):
        self.assertEqual(self.held(["scripts/gsbot/tonight.py"]), set())
        self.assertTrue(self.merged(self.log.read_text()))

    def test_old_name_of_a_rename_counts(self):
        files = [{"filename": "docs/old.md", "previous_filename": "CLAUDE.md", "patch": "", "changes": 0}]
        self.assertEqual(self.held(files, env_extra={"DOCS_FAST_MERGE": "on"}), {"CLAUDE.md"})

    def test_owner_files_alone_dont_ask_codex(self):
        # Codex reviews are scarce: these were not Codex-risky before the owner list, and still aren't
        already = re.compile(r"^hermes/(ssh-mcp|ci)/|^scripts/ci/|(^|/)install[^/]*\.(sh|ps1)$|^scripts/github_webhook\.py$")
        paths = [p for p in OWNER_PATHS if not already.search(p)]
        self.assertGreater(len(paths), 40)
        self.assertEqual(sorted(set(paths) - self.held(paths, codex="risky")), [])
        log = self.log.read_text()
        self.assertIn("Codex: not needed here", log)
        self.assertNotIn("Codex: needed here", log)
        self.held(["scripts/github_webhook.py"], codex="risky")
        self.assertIn("Codex: needed here", self.log.read_text())


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class ParkTest(GateHarness):
    """GATE_PARK: the gate doesn't sit on the Pi's one gate runner while crucial checks wait in the Pi's queue."""
    PARKED = [{"context": "ai-review-gate", "state": "pending"}]

    def park(self, runs, **kw):
        env = {"GATE_PARK": "on", **kw.pop("env_extra", {})}
        return self.gate(runs, env_extra=env, **kw)

    def status_posts(self, out: str) -> list[str]:
        return [ln for ln in out.splitlines() if "statuses/abc123" in ln and "-X POST" in ln]

    def test_crucial_check_queued_parks_with_a_pending_status(self):
        out = self.park([run("scripts", "queued"), run("helm", "completed", "success")], wait="30")
        self.assertFalse(self.merged(out), out)
        posts = self.status_posts(out)
        self.assertEqual(len(posts), 1, out)
        self.assertIn("state=pending", posts[0])
        self.assertIn("context=ai-review-gate", posts[0])
        self.assertIn("Waiting for: scripts", posts[0])
        self.assertNotIn("issues/7/comments -f", out)   # no "not merged" comment: it isn't a verdict

    def cancels(self, out: str) -> list[str]:
        return [ln for ln in out.splitlines() if "actions/runs/" in ln and ln.rstrip().endswith("cancel")]

    def test_parked_run_cancels_itself_so_the_pr_shows_no_green_tick(self):
        # 2026-12-25: a parked job ended green, and PR 624 was merged by hand 20 s later with Pi checks queued.
        # force-cancel, not cancel: the gate job's `if:` holds always(), which a plain cancel lets run to the
        # end (PR 633's parked job still ended green after its cancel)
        out = self.park([run("scripts", "queued")], env_extra={"RUN_ID": "99", "GATE_CANCEL_WAIT": "0"})
        self.assertFalse(self.merged(out), out)
        self.assertEqual(self.cancels(out), ["api -X POST repos/o/r/actions/runs/99/force-cancel"], out)
        self.assertIn("state=pending", "".join(self.status_posts(out)))
        self.assertIn("shows as cancelled", (self.tmp / "summary").read_text())

    def test_refused_force_cancel_falls_back_to_a_plain_cancel(self):
        out = self.park([run("scripts", "queued")], env_extra={"RUN_ID": "99", "GATE_CANCEL_WAIT": "0"},
                        fail_posts=["actions/runs/99/force-cancel"])
        self.assertFalse(self.merged(out), out)
        self.assertEqual(self.cancels(out), ["api -X POST repos/o/r/actions/runs/99/force-cancel",
                                             "api -X POST repos/o/r/actions/runs/99/cancel"], out)
        self.assertNotIn("couldn't cancel this run", out)

    def test_woken_run_that_merges_cancels_nothing(self):
        out = self.park([run("scripts", "completed", "success")], statuses=self.PARKED,
                        env_extra={"RUN_ID": "99"})
        self.assertTrue(self.merged(out), out)
        self.assertEqual(self.cancels(out), [], out)

    def test_run_that_waits_on_the_runner_cancels_nothing(self):
        out = self.gate([run("scripts", "queued")], wait="0", env_extra={"RUN_ID": "99"})
        self.assertEqual(self.cancels(out), [], out)

    def test_crucial_check_running_parks_too(self):
        out = self.park([run("scripts", "in_progress")])
        self.assertIn("state=pending", "".join(self.status_posts(out)))
        self.assertFalse(self.merged(out), out)

    def test_optional_check_alone_is_waited_for_on_the_runner(self):
        # the PC's checks don't wake the gate, so the gate never parks for them alone
        out = self.park([run("scripts", "completed", "success"), run("helm", "in_progress")], wait="0")
        self.assertEqual(self.status_posts(out), [], out)
        self.assertIn("still running", out)

    def test_crucial_check_not_started_yet_is_not_parked_for(self):
        # a check that hasn't registered can't wake the gate when it finishes
        out = self.park([run("helm", "completed", "success")], wait="0")
        self.assertEqual(self.status_posts(out), [], out)
        self.assertIn("never ran", out)

    def test_woken_gate_merges_and_clears_the_status(self):
        out = self.park([run("scripts", "completed", "success")], statuses=self.PARKED)
        self.assertTrue(self.merged(out), out)
        posts = self.status_posts(out)
        self.assertEqual(len(posts), 1, out)
        self.assertIn("state=success", posts[0])

    def test_woken_gate_that_goes_to_the_owner_clears_the_status_too(self):
        out = self.park([run("scripts", "completed", "failure")], statuses=self.PARKED)
        self.assertFalse(self.merged(out), out)
        self.assertIn("state=success", "".join(self.status_posts(out)))

    def test_own_pending_status_isnt_waited_for(self):
        out = self.park([run("scripts", "completed", "success")], statuses=self.PARKED, wait="0")
        self.assertTrue(self.merged(out), out)

    def test_park_off_waits_on_the_runner(self):
        out = self.gate([run("scripts", "queued")], wait="0")
        self.assertEqual(self.status_posts(out), [], out)
        self.assertIn("still running", out)

    def test_docs_pr_parks_while_the_secret_scan_is_queued(self):
        out = self.park([run("secrets", "queued")], files=("docs/PLAN.md",),
                        env_extra={"DOCS_FAST_MERGE": "on"}, optional_start="60")
        self.assertIn("Waiting for: secrets", "".join(self.status_posts(out)))
        self.assertFalse(self.merged(out), out)


class DocsFastMergeTest(GateHarness):
    """DOCS_FAST_MERGE: the owner's docs-only PRs merge once the secret scan passed, nothing else waited for."""
    SCAN_OK = [run("secrets", "completed", "success"), run("scripts", "queued"), run("helm", "queued")]

    def docs(self, runs=None, files=("docs/mini-pc/PLAN.md",), **kw):
        kw.setdefault("env_extra", {"DOCS_FAST_MERGE": "on"})
        return self.gate(self.SCAN_OK if runs is None else runs, files=files, optional_start="60", **kw)

    def squashed(self, out: str) -> bool:
        return "pulls/7/merge" in out and "merge_method=squash" in out

    def test_docs_pr_merges_after_the_secret_scan_only(self):
        out = self.docs(files=("docs/mini-pc/PLAN.md", "docs/images/bot-menu.png", "pc/MODELS.md"))
        self.assertTrue(self.squashed(out), out)
        self.assertIn("event=APPROVE", out)
        self.assertIn("docs-sync.yml/dispatches", out)

    def test_ai_review_findings_and_secret_words_dont_hold_docs(self):
        files = [{"filename": "docs/PLAN.md", "patch": "@@ -1 +1 @@\n+put the API token in .env", "changes": 1}]
        out = self.docs(files=files, env_extra={"DOCS_FAST_MERGE": "on", "REVIEW_JSON": json.dumps(
            {"key_issues_to_review": [{"issue_header": "x"}], "security_concerns": "No"})})
        self.assertTrue(self.squashed(out), out)

    def test_secret_scan_still_running_is_waited_for(self):
        out = self.docs([run("secrets", "in_progress")], wait="0")
        self.assertFalse(self.merged(out), out)
        self.assertIn("didn't finish", out)

    def test_secret_scan_missing_is_waited_for(self):
        out = self.docs([run("scripts", "completed", "success")], wait="0")
        self.assertFalse(self.merged(out), out)
        self.assertIn("`secrets`", out)

    def test_failed_secret_scan_holds(self):
        out = self.docs([run("secrets", "completed", "failure")])
        self.assertFalse(self.merged(out), out)
        self.assertIn("checks didn't pass", out)

    def test_readme_also_waits_for_scripts(self):
        out = self.docs(files=("README.md",), wait="0")
        self.assertFalse(self.merged(out), out)
        self.assertIn("`scripts`", out)
        out = self.docs([run("secrets", "completed", "success"), run("scripts", "completed", "success")],
                        files=("README.md",))
        self.assertTrue(self.squashed(out), out)

    def test_not_docs_take_the_normal_gate(self):
        for files in (("docs/PLAN.md", "scripts/x.py"), ("CLAUDE.md",), ("AGENTS.md",), ("sub/CLAUDE.md",),
                      (".claude/skills/pi-doctor/SKILL.md",), ("hermes/ssh-mcp/playbooks/ssh.md",),
                      (".github/PULL_REQUEST_TEMPLATE.md",), ("docs/homelab.html",), ("site/index.html",),
                      ("docs/images/x.svg",), ("config/pihole/adlists.txt",), ("requirements.txt",),
                      ("whatsapp-bot/prompts/translate.md",), ("scripts/post-merge/README.md",),
                      ("scripts/steps/README.md",)):
            with self.subTest(files=files):
                out = self.docs(files=files, wait="0")
                self.assertFalse(self.squashed(out), out)
                self.assertNotIn("Docs-only PR", (self.tmp / "summary").read_text() if (self.tmp / "summary").exists() else "")
                (self.tmp / "summary").unlink(missing_ok=True)
                self.log.unlink(missing_ok=True)

    def test_code_renamed_to_markdown_isnt_docs(self):
        files = [{"filename": "docs/old.md", "previous_filename": "scripts/old.py", "status": "renamed",
                  "patch": "", "changes": 0}]
        out = self.docs(files=files, wait="0")
        self.assertFalse(self.squashed(out), out)

    def test_deleted_doc_is_docs(self):
        files = [{"filename": "docs/old.md", "status": "removed", "patch": "@@ -1 +0,0 @@\n-a", "changes": 1}]
        self.assertTrue(self.squashed(self.docs(files=files)))

    def test_someone_elses_or_labelled_pr_isnt_fast_merged(self):
        out = self.docs(author="someone", wait="0")
        self.assertFalse(self.merged(out), out)
        out = self.docs(wait="0", pr={**PR, "labels": [{"name": "no-automerge"}]})
        self.assertFalse(self.merged(out), out)

    def test_switch_off_takes_the_normal_gate(self):
        out = self.docs(env_extra={"DOCS_FAST_MERGE": "off"}, wait="0")
        self.assertFalse(self.squashed(out), out)
        self.assertIn("still running", out)


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class NeedsYouTest(GateHarness):
    """GATE_NEEDS_YOU=off: no "PR needs you" Telegram; the PR comment that mentions the owner stays."""

    def setUp(self) -> None:
        super().setUp()
        write_exe(self.bin / "curl", "#!/bin/sh\necho \"curl $*\" >> \"$FAKE_LOG\"\n")

    def held(self, **env):
        return self.gate([run("helm", "completed", "failure"), run("scripts", "completed", "success")],
                         env_extra={"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1", **env})

    def test_on_by_default(self):
        out = self.held()
        self.assertIn("issues/7/comments", out)
        self.assertIn("needs you", out)
        self.assertIn("curl ", out)

    def test_off_keeps_the_comment_drops_telegram(self):
        out = self.held(GATE_NEEDS_YOU="off")
        self.assertIn("issues/7/comments", out)
        self.assertNotIn("curl ", out)
        self.assertIn("GATE_NEEDS_YOU is off", out)


CODEX = "chatgpt-codex-connector[bot]"
GREEN = [run("scripts", "completed", "success"), run("helm", "completed", "success")]
RISKY = ("scripts/ci/tests/test-pi-deploy-pihole.sh",)   # Codex-risky but not protected, so it can still auto-merge


def codex_state(sha, status="completed", at="2026-12-14T10:05:00Z"):
    return {"user": {"login": CODEX}, "created_at": at,
            "body": "<!-- codex-review-state:v1 " + json.dumps(
                {"code_review": {"commit_sha": sha, "status": status}}) + " -->\nCodex review"}


def ask(at, who="o"):
    return {"user": {"login": who}, "created_at": at, "body": "@codex review"}


LIMIT = {"user": {"login": CODEX}, "created_at": "2026-12-14T10:06:00Z",
         "body": "You have reached your Codex usage limits for code reviews."}


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class CodexTest(GateHarness):
    def summary(self) -> str:
        return (self.tmp / "summary").read_text()

    def test_plain_pr_merges_without_waiting_for_codex(self):
        out = self.gate(GREEN, codex="risky")
        self.assertTrue(self.merged(out), out)
        self.assertIn("Codex: not needed here", self.summary())

    def test_empty_setting_means_risky(self):
        out = self.gate(GREEN, codex="")
        self.assertTrue(self.merged(out), out)

    def test_required_still_waits_on_a_plain_pr(self):
        out = self.gate(GREEN, codex="required", wait="0")
        self.assertFalse(self.merged(out), out)
        self.assertIn("Codex review of this commit isn't in", out)

    def test_plain_pr_with_an_open_codex_comment_is_held(self):
        thread = {"isResolved": False, "path": "README.md",
                  "comments": {"nodes": [{"author": {"login": CODEX}, "url": "x", "body": "P1 bug"}]}}
        out = self.gate(GREEN, codex="risky", threads=[thread])
        self.assertFalse(self.merged(out), out)
        self.assertIn("aren't resolved", out)

    def test_risky_pr_waits_for_codex(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", wait="0")
        self.assertFalse(self.merged(out), out)
        self.assertIn("Codex review of this commit isn't in", out)

    def test_risky_pr_merges_after_codex_reviewed_its_commit(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", comments=[codex_state("abc123")])
        self.assertTrue(self.merged(out), out)

    def test_risky_pr_goes_to_the_owner_when_codex_is_at_its_limit(self):
        out = self.gate(GREEN, files=RISKY, codex="risky",
                        comments=[codex_state("abc123", "failed"), LIMIT])
        self.assertFalse(self.merged(out), out)
        self.assertIn("usage limit", out)

    def test_limit_notice_followed_by_a_new_ask_waits(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", wait="0",
                        comments=[codex_state("old999"), LIMIT, ask("2026-12-14T11:00:00Z")])
        self.assertFalse(self.merged(out), out)
        self.assertIn("isn't in", out)

    def test_spent_request_budget_goes_to_the_owner(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", head_date="2026-12-14T12:00:00Z",
                        comments=[codex_state("old999"), ask("2026-12-14T10:10:00Z"),
                                  ask("2026-12-14T11:10:00Z")])
        self.assertFalse(self.merged(out), out)
        self.assertIn("had its 2 re-reviews", out)

    def test_ask_after_the_newest_commit_is_waited_for(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", wait="0", head_date="2026-12-14T11:00:00Z",
                        comments=[codex_state("old999"), ask("2026-12-14T10:10:00Z"),
                                  ask("2026-12-14T11:10:00Z")])
        self.assertFalse(self.merged(out), out)
        self.assertNotIn("re-reviews", out)
        self.assertIn("isn't in", out)

    def test_protected_pr_tells_the_owner_codex_is_needed(self):
        out = self.gate(GREEN, files=(".github/workflows/x.yml",), codex="risky")
        self.assertFalse(self.merged(out), out)
        self.assertIn("Codex: needed here", out)

    def test_dependabot_pr_never_needs_codex(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", author="dependabot[bot]")
        self.assertFalse(self.merged(out), out)
        self.assertIn("Codex: not needed here", out)


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class ReaskTest(GateHarness):
    """The gate asks Codex to review a new commit itself (CODEX_REASK)."""
    OLD = [codex_state("old999")]

    def asks(self, out: str) -> int:
        return sum(1 for l in out.splitlines() if l.startswith("api repos/o/r/issues/7/comments -f body=@codex review"))

    def test_new_commit_after_a_review_is_asked_once_checks_are_green(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", wait="0", comments=self.OLD)
        self.assertEqual(self.asks(out), 1, out)
        self.assertIn("Ask 1 of 2", out)
        self.assertIn("Asked Codex to review `abc123` (ask 1 of 2)", (self.tmp / "summary").read_text())
        self.assertFalse(self.merged(out), out)

    def test_not_asked_while_other_checks_run(self):
        out = self.gate([run("scripts", "queued"), run("helm", "completed", "success")],
                        files=RISKY, codex="risky", wait="0", comments=self.OLD)
        self.assertEqual(self.asks(out), 0, out)

    def test_not_asked_while_codex_still_reviews_the_older_commit(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", wait="0",
                        comments=[codex_state("old999", "in_progress")])
        self.assertEqual(self.asks(out), 0, out)

    def test_not_asked_without_any_codex_review(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", wait="0")
        self.assertEqual(self.asks(out), 0, out)

    def test_not_asked_at_the_limit(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", wait="0", comments=[codex_state("old999", "failed"), LIMIT])
        self.assertEqual(self.asks(out), 0, out)

    def test_not_asked_twice_for_one_commit(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", wait="0", head_date="2026-12-14T11:00:00Z",
                        comments=[codex_state("old999"), ask("2026-12-14T11:10:00Z", "github-actions[bot]")])
        self.assertEqual(self.asks(out), 0, out)

    def test_not_asked_past_the_budget(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", head_date="2026-12-14T12:00:00Z",
                        comments=[codex_state("old999"), ask("2026-12-14T10:10:00Z"), ask("2026-12-14T11:10:00Z")])
        self.assertEqual(self.asks(out), 0, out)
        self.assertIn("had its 2 re-reviews", out)

    def test_pr_for_the_owner_is_asked_at_once(self):
        out = self.gate([run("scripts", "queued")], files=(".github/workflows/x.yml",), codex="risky",
                        comments=self.OLD)
        self.assertEqual(self.asks(out), 1, out)
        self.assertIn("Asked Codex to review `abc123`", out)
        self.assertFalse(self.merged(out), out)

    def test_switched_off(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", wait="0", comments=self.OLD,
                        env_extra={"CODEX_REASK": "off"})
        self.assertEqual(self.asks(out), 0, out)

    def test_never_for_dependabot(self):
        out = self.gate(GREEN, files=RISKY, codex="required", wait="0", comments=self.OLD,
                        author="dependabot[bot]")
        self.assertEqual(self.asks(out), 0, out)


# codex-triage.py stand-in: logs the threads it was given, prints the fixture's answers and swaps in
# the fixture's threads_after (as if it had resolved them)
FAKE_TRIAGE = r"""#!/usr/bin/env python3
import json, os, sys
fx_path = os.environ["FAKE_FIXTURE"]
fx = json.load(open(fx_path))
with open(os.environ["FAKE_TRIAGE_LOG"], "a") as log:
    log.write(json.dumps(json.load(open(sys.argv[1]))) + "\n")
for line in fx.get("triage_out", []):
    print(json.dumps(line))
if "threads_after" in fx:
    fx["threads"] = fx["threads_after"]
    json.dump(fx, open(fx_path, "w"))
"""


def thread(resolved=False, replies=(), tid="T1"):
    first = {"author": {"login": CODEX}, "url": "https://x/1", "body": "**P2** Off by one", "databaseId": 11}
    return {"id": tid, "isResolved": resolved, "path": "README.md", "comments": {"nodes": [first]},
            "replies": {"nodes": [first, *replies]}}


def triage_reply(verdict):
    return {"author": {"login": "github-actions[bot]"},
            "body": '<!-- codex-triage:v1 {"verdict": "%s", "confidence": 0.9} -->\nanswer' % verdict}


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class TriageTest(GateHarness):
    def setUp(self) -> None:
        super().setUp()
        write_exe(self.bin / "fake-triage", FAKE_TRIAGE)
        self.tlog = self.tmp / "triage-log"
        self.env = {"GEMINI_API_KEY": "k", "CODEX_TRIAGE_CMD": str(self.bin / "fake-triage"),
                    "FAKE_TRIAGE_LOG": str(self.tlog)}

    def triaged(self) -> list:
        return [json.loads(l) for l in self.tlog.read_text().splitlines()] if self.tlog.exists() else []

    def test_false_finding_is_resolved_and_the_pr_merges(self):
        out = self.gate(GREEN, codex="risky", env_extra=self.env, threads=[thread()],
                        threads_after=[thread(resolved=True, replies=[triage_reply("wrong")])],
                        triage_out=[{"verdict": "wrong", "resolved": True, "url": "https://x/1",
                                     "path": "README.md", "title": "Off by one", "reason": "It isn't."}])
        self.assertTrue(self.merged(out), out)
        self.assertEqual(self.triaged(), [[{"thread_id": "T1", "comment_id": 11, "url": "https://x/1",
                                            "path": "README.md", "body": "**P2** Off by one"}]])
        self.assertIn("resolved automatically", out)
        self.assertIn("It isn't.", out)

    def test_real_finding_stays_open_and_holds(self):
        out = self.gate(GREEN, codex="risky", env_extra=self.env, threads=[thread()],
                        threads_after=[thread(replies=[triage_reply("valid")])],
                        triage_out=[{"verdict": "valid", "resolved": False, "url": "https://x/1",
                                     "path": "README.md", "title": "Off by one", "reason": "Real."}])
        self.assertFalse(self.merged(out), out)
        self.assertIn("aren't resolved", out)
        self.assertIn("auto-check: looks real", out)

    def test_answered_thread_is_not_sent_again(self):
        out = self.gate(GREEN, codex="risky", env_extra=self.env,
                        threads=[thread(replies=[triage_reply("unsure")])])
        self.assertFalse(self.merged(out), out)
        self.assertEqual(self.triaged(), [])
        self.assertIn("auto-check: not sure", out)

    def test_thread_a_person_answered_is_left_to_them(self):
        person = {"author": {"login": "o"}, "body": "Looking at it"}
        out = self.gate(GREEN, codex="risky", env_extra=self.env, threads=[thread(replies=[person])])
        self.assertFalse(self.merged(out), out)
        self.assertEqual(self.triaged(), [])

    def test_someone_elses_pr_is_not_answered(self):
        self.gate(GREEN, codex="risky", author="dependabot[bot]", env_extra=self.env, threads=[thread()])
        self.assertEqual(self.triaged(), [])

    def test_no_key_or_switched_off_means_no_answers(self):
        for extra in ({**self.env, "GEMINI_API_KEY": ""}, {**self.env, "CODEX_TRIAGE": "off"}):
            out = self.gate(GREEN, codex="risky", env_extra=extra, threads=[thread()])
            self.assertFalse(self.merged(out), out)
            self.assertIn("aren't resolved", out)
        self.assertEqual(self.triaged(), [])

    def test_a_failed_triage_still_holds(self):
        env = {**self.env, "CODEX_TRIAGE_CMD": "false"}
        out = self.gate(GREEN, codex="risky", env_extra=env, threads=[thread()])
        self.assertFalse(self.merged(out), out)
        self.assertIn("aren't resolved", out)


DIFF = "diff --git a/scripts/ci/affected.py b/scripts/ci/affected.py\n@@ -1 +1 @@\n-old line\n+new line\n"
CLEAN_RESULT = json.dumps({"verdict": "clean", "summary": "Tweaks affected.py.", "findings": []})
ISSUE_RESULT = json.dumps({"verdict": "issues", "summary": "Tweaks affected.py.", "findings": [
    {"priority": "P1", "file": "scripts/ci/affected.py", "line": 1,
     "title": "Wrong path", "body": "It reads the old path.\nSecond line ghp_abcdefghijklmnopqrstuvwxyz12."}]})
BUDGET = dict(head_date="2026-12-14T12:00:00Z",
              comments=[codex_state("old999"), ask("2026-12-14T10:10:00Z"), ask("2026-12-14T11:10:00Z")])


def backup_comment(sha, verdict, who="github-actions[bot]"):
    return {"user": {"login": who}, "created_at": "2026-12-14T10:30:00Z",
            "body": f"<!-- codex-backup-review:v1 sha={sha} verdict={verdict} -->\n**Codex review on the Pi**"
                    + ("\n\n- **P1 Old bug** in `x`: y" if verdict == "issues" else "")}


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class BackupTest(GateHarness):
    def backup(self, result=CLEAN_RESULT, **kw):
        kw.setdefault("comments", [codex_state("abc123", "failed"), LIMIT])
        env = {"FAKE_CODEX_RESULT": result, **kw.pop("env_extra", {})}
        return self.gate(GREEN, files=RISKY, codex="risky", backup="on", diff=DIFF, env_extra=env, **kw)

    def posted(self, out: str) -> bool:
        return "issues/7/comments -f body=<!-- codex-backup-review:v1 sha=abc123" in out

    def test_limit_clean_backup_review_merges(self):
        out = self.backup()
        self.assertTrue(self.merged(out), out)
        self.assertTrue(self.posted(out), out)
        self.assertIn("codex-prompt-has-diff True", out)
        self.assertIn("--sandbox read-only", out)

    def test_limit_backup_findings_go_to_the_owner(self):
        out = self.backup(ISSUE_RESULT)
        self.assertFalse(self.merged(out), out)
        self.assertIn("found possible issues", out)
        self.assertIn("Wrong path", out)
        self.assertIn("[redacted]", out)
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz12", out)

    def test_spent_budget_clean_backup_review_merges(self):
        out = self.backup(**BUDGET)
        self.assertTrue(self.merged(out), out)
        self.assertNotIn("re-reviews", out)

    def test_codex_not_installed_goes_to_the_owner_with_the_reason(self):
        out = self.backup(env_extra={"CODEX_BIN": str(self.tmp / "nope")})
        self.assertFalse(self.merged(out), out)
        self.assertIn("usage limit", out)
        self.assertIn("isn't installed", out)

    def test_codex_not_signed_in_goes_to_the_owner(self):
        out = self.backup(env_extra={"FAKE_CODEX_LOGIN": "0"})
        self.assertFalse(self.merged(out), out)
        self.assertIn("isn't signed in", out)

    def test_plan_limit_on_the_pi_too_goes_to_the_owner(self):
        out = self.backup(env_extra={"FAKE_CODEX_FAIL": "error: You've hit your usage limit."})
        self.assertFalse(self.merged(out), out)
        self.assertIn("allowance is used up too", out)

    def test_earlier_clean_result_is_reused_without_running_codex(self):
        out = self.backup(comments=[codex_state("abc123", "failed"), LIMIT, backup_comment("abc123", "clean")])
        self.assertTrue(self.merged(out), out)
        self.assertNotIn("codex exec", out)

    def test_earlier_findings_are_reused_and_hold(self):
        out = self.backup(comments=[codex_state("abc123", "failed"), LIMIT, backup_comment("abc123", "issues")])
        self.assertFalse(self.merged(out), out)
        self.assertIn("Old bug", out)
        self.assertNotIn("codex exec", out)

    def test_result_from_someone_else_or_an_older_commit_is_ignored(self):
        out = self.backup(comments=[codex_state("abc123", "failed"), LIMIT,
                                    backup_comment("abc123", "clean", who="mallory"),
                                    backup_comment("old999", "clean")])
        self.assertTrue(self.merged(out), out)
        self.assertIn("codex exec", out)

    def test_backup_off_keeps_the_old_handover(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", backup="off", diff=DIFF,
                        comments=[codex_state("abc123", "failed"), LIMIT])
        self.assertFalse(self.merged(out), out)
        self.assertNotIn("codex exec", out)
        self.assertIn("usage limit", out)
        self.assertNotIn("couldn't review it either", out)

    FLAGGED = json.dumps({"key_issues_to_review": [{"issue_header": "Race", "relevant_file": "a.py",
                                                    "issue_content": "maybe"}], "security_concerns": "No"})

    def test_flagged_risky_pr_still_gets_the_pi_review(self):
        # the AI review's findings hand it to the owner, but the review on the Pi still runs, to read
        out = self.backup(env_extra={"REVIEW_JSON": self.FLAGGED})
        self.assertFalse(self.merged(out), out)
        self.assertTrue(self.posted(out), out)
        owner_comment = out[out.index("AI review gate: not merged"):].split("[Gate run]")[0]
        self.assertIn("the AI review found possible issues", owner_comment)
        self.assertIn("**Race**", owner_comment)
        self.assertIn("Codex on the Pi reviewed `abc123`", owner_comment)

    def test_flagged_plain_pr_gets_no_pi_review(self):
        out = self.gate(GREEN, files=("README.md",), codex="risky", backup="on", diff=DIFF,
                        comments=[codex_state("abc123", "failed"), LIMIT],
                        env_extra={"FAKE_CODEX_RESULT": CLEAN_RESULT, "REVIEW_JSON": self.FLAGGED})
        self.assertFalse(self.merged(out), out)
        self.assertIn("found possible issues", out)
        self.assertNotIn("codex exec", out)

    def test_codex_github_off_goes_straight_to_the_pi(self):
        # no limit notice on this PR yet: the switch saw it on another one
        out = self.backup(comments=[], env_extra={"CODEX_GITHUB": "off"})
        self.assertTrue(self.merged(out), out)
        self.assertTrue(self.posted(out), out)

    def test_codex_github_off_still_counts_codex_review_of_the_commit(self):
        out = self.backup(comments=[codex_state("abc123")], env_extra={"CODEX_GITHUB": "off"})
        self.assertTrue(self.merged(out), out)
        self.assertNotIn("codex exec", out)

    def test_codex_github_on_waits_for_codex(self):
        # Codex's review is running on this commit: the Pi doesn't step in, even at the deadline
        out = self.gate(GREEN, files=RISKY, codex="risky", backup="on", wait="0", diff=DIFF,
                        comments=[codex_state("abc123", "in_progress")],
                        env_extra={"FAKE_CODEX_RESULT": CLEAN_RESULT, "CODEX_GITHUB": "on"})
        self.assertFalse(self.merged(out), out)
        self.assertNotIn("codex exec", out)
        self.assertIn("isn't in", out)

    def test_backup_does_not_run_when_codex_reviewed_the_commit(self):
        out = self.backup(comments=[codex_state("abc123")])
        self.assertTrue(self.merged(out), out)
        self.assertNotIn("codex exec", out)


    # A PR that goes to the owner anyway (protected files) still gets the review on the Pi, to read.
    def owner_pr(self, result=CLEAN_RESULT, comments=None, backup="on", **env_extra):
        env = {"FAKE_CODEX_RESULT": result, **env_extra}
        return self.gate(GREEN, files=(".github/workflows/x.yml",), codex="risky", backup=backup, diff=DIFF,
                         comments=comments if comments is not None else [codex_state("abc123", "failed"), LIMIT],
                         env_extra=env)

    def test_owner_pr_at_limit_gets_a_clean_review_on_the_pi(self):
        out = self.owner_pr()
        self.assertFalse(self.merged(out), out)
        self.assertTrue(self.posted(out), out)
        self.assertIn("Codex on the Pi reviewed `abc123` (its GitHub review is out): no issues found.", out)
        owner_comment = out[out.index("AI review gate: not merged"):].split("[Gate run]")[0]
        self.assertIn("no issues found", owner_comment)
        self.assertNotIn("Codex on the Pi: reviewing", owner_comment)   # its progress lines stay in the log

    def test_owner_pr_at_limit_shows_the_findings(self):
        out = self.owner_pr(ISSUE_RESULT)
        self.assertFalse(self.merged(out), out)
        self.assertIn("found possible issues", out)
        self.assertIn("Wrong path", out)

    def test_owner_pr_tells_why_the_pi_couldnt_review(self):
        out = self.owner_pr(FAKE_CODEX_LOGIN="0")
        self.assertFalse(self.merged(out), out)
        self.assertIn("couldn't review it either", out)
        self.assertIn("isn't signed in", out)

    def test_owner_pr_says_so_when_the_pi_review_dies_silently(self):
        script = self.tmp / "scripts" / "codex-backup-review.sh"
        script.write_text("#!/usr/bin/env bash\nexit 3\n")
        out = self.owner_pr()
        self.assertIn("couldn't review it either: the review stopped without saying why (exit 3", out)

    def test_owner_pr_with_spent_budget_gets_the_review(self):
        out = self.gate(GREEN, files=(".github/workflows/x.yml",), codex="risky", backup="on", diff=DIFF,
                        env_extra={"FAKE_CODEX_RESULT": CLEAN_RESULT}, **BUDGET)
        self.assertFalse(self.merged(out), out)
        self.assertIn("no issues found", out)

    def test_owner_pr_reviewed_by_codex_skips_the_pi(self):
        out = self.owner_pr(comments=[codex_state("abc123")])
        self.assertFalse(self.merged(out), out)
        self.assertNotIn("codex exec", out)

    def test_owner_pr_before_codex_answers_skips_the_pi(self):
        out = self.owner_pr(comments=[])
        self.assertFalse(self.merged(out), out)
        self.assertNotIn("codex exec", out)

    def test_owner_pr_backup_off_skips_the_pi(self):
        out = self.owner_pr(backup="off")
        self.assertFalse(self.merged(out), out)
        self.assertNotIn("codex exec", out)


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class ClaudeBackupTest(GateHarness):
    # Codex's GitHub review is at its limit, and so is Codex on the Pi: Claude Code on the Pi reviews it
    PI_LIMIT = "error: You've hit your usage limit."

    def backup(self, result=CLEAN_RESULT, files=RISKY, **kw):
        kw.setdefault("comments", [codex_state("abc123", "failed"), LIMIT])
        env = {"FAKE_CODEX_RESULT": CLEAN_RESULT, "FAKE_CODEX_FAIL": self.PI_LIMIT, "FAKE_CLAUDE_LOGIN": "1",
               "FAKE_CLAUDE_RESULT": result, "ANTHROPIC_API_KEY": "sk-ant-should-never-be-used",
               **kw.pop("env_extra", {})}
        return self.gate(GREEN, files=files, codex="risky", backup="on", diff=DIFF, env_extra=env, **kw)

    def posted(self, out: str) -> bool:
        return "issues/7/comments -f body=<!-- claude-backup-review:v1 sha=abc123" in out

    def test_clean_claude_review_merges(self):
        out = self.backup()
        self.assertTrue(self.merged(out), out)
        self.assertTrue(self.posted(out), out)
        self.assertIn("claude-prompt-has-diff True", out)
        self.assertIn("claude-saw-api-key False", out)   # the plan's sign-in only, never a key
        self.assertIn("--tools  --strict-mcp-config", out)   # no tools at all
        self.assertIn("--model sonnet", out)

    def test_claude_findings_go_to_the_owner(self):
        out = self.backup(ISSUE_RESULT)
        self.assertFalse(self.merged(out), out)
        self.assertIn("Claude on the Pi found possible issues", out)
        self.assertIn("Wrong path", out)
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz12", out)

    def test_answer_in_the_reply_text_is_read_too(self):
        out = self.backup(env_extra={"FAKE_CLAUDE_OUT": json.dumps(
            {"type": "result", "is_error": False, "result": "```json\n" + ISSUE_RESULT + "\n```"})})
        self.assertFalse(self.merged(out), out)
        self.assertIn("Wrong path", out)

    def test_claude_at_its_limit_too_goes_to_the_owner_with_both_reasons(self):
        out = self.backup(env_extra={"FAKE_CLAUDE_OUT": json.dumps(
            {"type": "result", "is_error": True, "result": "Claude AI usage limit reached|1765900000"})})
        self.assertFalse(self.merged(out), out)
        self.assertFalse(self.posted(out), out)
        self.assertIn("Codex's plan allowance is used up too", out)
        self.assertIn("Claude on the Pi couldn't either: Claude's plan allowance is used up too", out)

    def test_claude_weekly_limit_in_the_newer_cli_wording_is_a_limit(self):
        out = self.backup(env_extra={"FAKE_CLAUDE_OUT": json.dumps(
            {"type": "result", "subtype": "success", "is_error": True, "api_error": "usage_limit_reached",
             "result": "You've hit your weekly limit · resets Dec 22, 8pm (Etc/UTC) · out of usage credits"})})
        self.assertFalse(self.merged(out), out)
        self.assertFalse(self.posted(out), out)
        self.assertIn("Claude on the Pi couldn't either: Claude's plan allowance is used up too", out)
        self.assertIn("it resets Dec 22, 8pm (Etc/UTC)", out)
        self.assertNotIn("failed or took over", out)

    def test_claude_not_signed_in_says_how_to_sign_in(self):
        out = self.backup(env_extra={"FAKE_CLAUDE_LOGIN": "0"})
        self.assertFalse(self.merged(out), out)
        self.assertIn("install-gate-claude.sh", out)
        self.assertNotIn("claude -p", out)

    def test_claude_off_skips_it(self):
        out = self.backup(env_extra={"CLAUDE_BACKUP": "off"})
        self.assertFalse(self.merged(out), out)
        self.assertNotIn("claude -p", out)
        self.assertNotIn("Claude on the Pi", out)

    def test_claude_does_not_run_when_codex_on_the_pi_reviewed_it(self):
        out = self.backup(env_extra={"FAKE_CODEX_FAIL": ""})
        self.assertTrue(self.merged(out), out)
        self.assertIn("codex exec", out)
        self.assertNotIn("claude -p", out)

    def test_earlier_claude_result_is_reused(self):
        prior = {"user": {"login": "github-actions[bot]"}, "created_at": "2026-12-14T10:30:00Z",
                 "body": "<!-- claude-backup-review:v1 sha=abc123 verdict=clean -->\n**Claude review on the Pi**"}
        out = self.backup(comments=[codex_state("abc123", "failed"), LIMIT, prior])
        self.assertTrue(self.merged(out), out)
        self.assertNotIn("claude -p", out)

    def test_owner_pr_gets_claudes_review_to_read(self):
        out = self.backup(files=(".github/workflows/x.yml",))
        self.assertFalse(self.merged(out), out)
        self.assertIn("Claude on the Pi reviewed `abc123` (its GitHub review is out): no issues found.", out)


FAKE_CURL = r"""#!/usr/bin/env python3
import os, sys
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("curl " + " ".join(sys.argv[1:]).replace("\n", " | ") + "\n")
"""


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class SigninAlertTest(GateHarness):
    # Codex's GitHub review is at its limit, so the gate falls back to the reviewers on the Pi
    def setUp(self) -> None:
        super().setUp()
        write_exe(self.bin / "curl", FAKE_CURL)

    def backup(self, diff=DIFF, **env_extra):
        env = {"FAKE_CODEX_RESULT": CLEAN_RESULT, "FAKE_CLAUDE_LOGIN": "1", "FAKE_CLAUDE_RESULT": CLEAN_RESULT,
               "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c", "PR_URL": "https://example.invalid/pr/7",
               **env_extra}
        if self.log.exists():
            self.log.unlink()
        return self.gate(GREEN, files=RISKY, codex="risky", backup="on", diff=diff,
                         comments=[codex_state("abc123", "failed"), LIMIT], env_extra=env)

    @staticmethod
    def alerts(out: str) -> list[str]:
        return [line for line in out.splitlines() if line.startswith("curl ") and "text=🔑" in line]

    def test_signed_in_reviewers_send_no_alert(self):
        out = self.backup()
        self.assertTrue(self.merged(out), out)
        self.assertEqual(self.alerts(out), [], out)

    def test_claude_signed_out_alerts_once_with_its_command(self):
        out = self.backup(FAKE_CLAUDE_LOGIN="0")
        self.assertTrue(self.merged(out), out)   # Codex on the Pi still reviewed it
        a = self.alerts(out)
        self.assertEqual(len(a), 1, out)
        self.assertIn("Claude Code on the Pi is signed out", a[0])
        self.assertIn("sudo bash ~/homelab-as-code/scripts/ci/install-gate-claude.sh", a[0])
        self.assertIn("PR #7", a[0])
        # the next gate run the same day stays quiet about it
        self.assertEqual(self.alerts(self.backup(FAKE_CLAUDE_LOGIN="0")), [])

    def test_alert_again_after_a_day(self):
        self.backup(FAKE_CLAUDE_LOGIN="0")
        state = self.tmp / ".cache" / "gate-signin-alerts" / "claude"
        old = state.stat().st_mtime - 25 * 3600
        os.utime(state, (old, old))
        self.assertEqual(len(self.alerts(self.backup(FAKE_CLAUDE_LOGIN="0"))), 1)

    def test_signed_in_again_resets_so_the_next_lapse_alerts_at_once(self):
        self.backup(FAKE_CLAUDE_LOGIN="0")
        self.backup()
        self.assertFalse((self.tmp / ".cache" / "gate-signin-alerts" / "claude").exists())
        self.assertEqual(len(self.alerts(self.backup(FAKE_CLAUDE_LOGIN="0"))), 1)

    def test_codex_signed_out_alerts_and_claude_reviews(self):
        out = self.backup(FAKE_CODEX_LOGIN="0")
        self.assertTrue(self.merged(out), out)
        self.assertIn("claude -p", out)
        a = self.alerts(out)
        self.assertEqual(len(a), 1, out)
        self.assertIn("Codex on the Pi is signed out", a[0])
        self.assertIn("install-gate-codex.sh", a[0])

    def test_expired_sign_in_during_the_codex_run_alerts(self):
        out = self.backup(FAKE_CODEX_FAIL="ERROR: 401 Unauthorized: Your refresh token has expired. Please log in again.")
        self.assertTrue(self.merged(out), out)   # Claude on the Pi reviewed it instead
        a = self.alerts(out)
        self.assertEqual(len(a), 1, out)
        self.assertIn("Codex on the Pi", a[0])
        self.assertIn("failed with a sign-in error", a[0])

    def test_expired_sign_in_during_the_claude_run_alerts(self):
        out = self.backup(FAKE_CODEX_FAIL="error: You've hit your usage limit.", FAKE_CLAUDE_OUT=json.dumps(
            {"type": "result", "is_error": True, "result": "OAuth token has expired. Please run /login"}))
        self.assertFalse(self.merged(out), out)
        self.assertIn("Claude Code's sign-in on the Pi has expired", out)
        a = self.alerts(out)
        self.assertEqual(len(a), 1, out)
        self.assertIn("install-gate-claude.sh", a[0])

    EXPIRED_CLAUDE = json.dumps({"type": "result", "is_error": True, "result": "OAuth token has expired. Please run /login"})
    PI_LIMIT = "error: You've hit your usage limit."

    def test_a_run_lapse_stays_quiet_until_a_run_works_again(self):
        self.assertEqual(len(self.alerts(self.backup(FAKE_CODEX_FAIL=self.PI_LIMIT, FAKE_CLAUDE_OUT=self.EXPIRED_CLAUDE))), 1)
        state = self.tmp / ".cache" / "gate-signin-alerts" / "claude"
        # Codex on the Pi reviews the next one, so Claude never runs: its status alone doesn't clear the lapse
        out = self.backup()
        self.assertNotIn("claude -p", out)
        self.assertTrue(state.exists())
        self.assertEqual(self.alerts(self.backup(FAKE_CODEX_FAIL=self.PI_LIMIT, FAKE_CLAUDE_OUT=self.EXPIRED_CLAUDE)), [])
        # a Claude run that gets an answer clears it
        out = self.backup(FAKE_CODEX_FAIL=self.PI_LIMIT)
        self.assertIn("claude -p", out)
        self.assertFalse(state.exists())

    def test_numbers_in_claudes_result_json_are_not_a_sign_in_error(self):
        out = self.backup(FAKE_CODEX_FAIL=self.PI_LIMIT, FAKE_CLAUDE_OUT=json.dumps(
            {"type": "result", "is_error": True, "result": "Internal server error",
             "usage": {"output_tokens": 401}, "total_cost_usd": 0.401, "session_id": "1234-401a-5678"}))
        self.assertEqual(self.alerts(out), [], out)
        self.assertNotIn("sign-in on the Pi has expired", out)

    def test_diff_text_in_the_codex_log_is_not_a_sign_in_error(self):
        out = self.backup(FAKE_CODEX_FAIL="user\n+    raise Unauthorized()  # 401 invalid_grant, log in again\n"
                                          "ERROR: stream disconnected before completion")
        self.assertEqual(self.alerts(out), [], out)
        self.assertNotIn("sign-in on the Pi has expired", out)

    def test_limit_words_in_the_echoed_diff_do_not_hide_an_expired_sign_in(self):
        diff = DIFF + "@@ -5 +5 @@\n+# back off on a rate limit or quota error\n"
        out = self.backup(diff=diff, FAKE_CODEX_ECHO="1",
                          FAKE_CODEX_FAIL="ERROR: 401 Unauthorized: Your refresh token has expired. Please log in again.")
        self.assertNotIn("Codex's plan allowance is used up too", out)
        a = self.alerts(out)
        self.assertEqual(len(a), 1, out)
        self.assertIn("Codex on the Pi", a[0])

    def test_usage_limit_is_still_a_limit_when_the_prompt_is_echoed(self):
        out = self.backup(FAKE_CODEX_ECHO="1", FAKE_CODEX_FAIL="ERROR: You've hit your usage limit.",
                          FAKE_CLAUDE_OUT=json.dumps({"type": "result", "is_error": True,
                                                      "result": "Claude AI usage limit reached|1765900000"}))
        self.assertIn("Codex's plan allowance is used up too", out)
        self.assertEqual(self.alerts(out), [], out)

    def test_usage_limit_is_not_a_sign_in_alert(self):
        out = self.backup(FAKE_CODEX_FAIL="error: You've hit your usage limit.")
        self.assertEqual(self.alerts(out), [], out)

    def test_not_installed_or_turned_off_sends_no_alert(self):
        out = self.backup(FAKE_CLAUDE_LOGIN="0", CLAUDE_BIN=str(self.tmp / "nope"))
        self.assertEqual(self.alerts(out), [], out)
        out = self.backup(FAKE_CLAUDE_LOGIN="0", CLAUDE_BACKUP="off")
        self.assertEqual(self.alerts(out), [], out)

    def test_no_backup_needed_no_check(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", backup="on", diff=DIFF, comments=[codex_state("abc123")],
                        env_extra={"FAKE_CLAUDE_LOGIN": "0", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c"})
        self.assertEqual(self.alerts(out), [], out)
        self.assertNotIn("claude auth status", out)


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class SilentCodexTest(GateHarness):
    """Codex stays quiet (no review started, no limit notice) until the checks wait ends: the review on
    the Pi stands in once Codex has had CODEX_SILENT_MINUTES since the commit or the newest ask."""

    def silent(self, result=CLEAN_RESULT, runs=GREEN, files=RISKY, **kw):
        env = {"FAKE_CODEX_RESULT": result, **kw.pop("env_extra", {})}
        kw.setdefault("comments", [])
        return self.gate(runs, files=files, codex="risky", backup="on", wait="0", diff=DIFF, env_extra=env, **kw)

    def test_quiet_codex_clean_pi_review_merges(self):
        out = self.silent()
        self.assertTrue(self.merged(out), out)
        self.assertIn("codex exec", out)
        self.assertIn("Codex didn't start a review in time", (self.tmp / "summary").read_text())
        self.assertIn("Codex on the Pi reviewed `abc123` with no issues", out)

    def test_quiet_codex_after_an_old_review_and_an_ask_merges(self):
        out = self.silent(head_date="2026-12-14T11:00:00Z",
                          comments=[codex_state("old999"), ask("2026-12-14T11:10:00Z")])
        self.assertTrue(self.merged(out), out)
        self.assertIn("codex exec", out)

    def test_quiet_codex_pi_findings_go_to_the_owner(self):
        out = self.silent(ISSUE_RESULT)
        self.assertFalse(self.merged(out), out)
        self.assertIn("found possible issues", out)

    def test_quiet_codex_and_no_pi_review_goes_to_the_owner_with_the_reason(self):
        out = self.silent(env_extra={"CODEX_BIN": str(self.tmp / "nope")})
        self.assertFalse(self.merged(out), out)
        self.assertIn("isn't in after", out)
        self.assertIn("couldn't stand in either", out)

    def test_backup_off_keeps_the_old_handover(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", backup="off", wait="0", diff=DIFF, comments=[],
                        env_extra={"FAKE_CODEX_RESULT": CLEAN_RESULT})
        self.assertFalse(self.merged(out), out)
        self.assertNotIn("codex exec", out)
        self.assertIn("isn't in after", out)

    def test_other_checks_still_running_still_go_to_the_owner(self):
        out = self.silent(runs=[run("scripts", "completed", "success"), run("helm", "in_progress")])
        self.assertFalse(self.merged(out), out)
        self.assertNotIn("codex exec", out)
        self.assertIn("isn't in after", out)

    def fake_clock(self) -> int:
        """The gate's own clock for one test: `date +%s` reads a file and `sleep N` adds N to it, so
        "wait 30 s, look again" takes no real time and doesn't depend on how fast the runner is. The old
        version of the test below gave Codex 4 real seconds; on a busy Pi the gate took longer than that
        to get there and the test failed (2026-12-22). Any other `date` call goes to the real one."""
        import time
        now = int(time.time())
        clock = self.tmp / "clock"
        clock.write_text(str(now))
        real_date = shutil.which("date") or "/bin/date"
        write_exe(self.bin / "date", f'#!/bin/sh\nif [ "$#" = 1 ] && [ "$1" = "+%s" ]; then cat "{clock}"; '
                                     f'else exec {real_date} "$@"; fi\n')
        write_exe(self.bin / "sleep", f'#!/bin/sh\nn=${{1%.*}}; echo $(( $(cat "{clock}") + ${{n:-0}} )) > "{clock}"\n')
        return now

    def test_waits_until_codex_had_its_quiet_minutes(self):
        import datetime as dt
        now = self.fake_clock()
        # asked 14 min 15 s ago: 45 s of the 15 quiet minutes are left. The gate's first sleep (20 s) leaves
        # 25 s, so it must sleep once more (30 s) and look again before the Pi may step in.
        asked = dt.datetime.fromtimestamp(now, dt.timezone.utc) - dt.timedelta(minutes=15) + dt.timedelta(seconds=45)
        out = self.silent(comments=[ask(asked.strftime("%Y-%m-%dT%H:%M:%SZ"))])
        self.assertTrue(self.merged(out), out)
        self.assertGreater(out.count("/check-runs"), 1, out)   # it went round again before the Pi stepped in
        self.assertGreaterEqual(int((self.tmp / "clock").read_text()) - now, 45)   # and only after the quiet time

    def test_does_not_wait_once_the_quiet_minutes_are_over(self):
        import datetime as dt
        now = self.fake_clock()
        asked = dt.datetime.fromtimestamp(now, dt.timezone.utc) - dt.timedelta(minutes=15, seconds=5)
        out = self.silent(comments=[ask(asked.strftime("%Y-%m-%dT%H:%M:%SZ"))])
        self.assertTrue(self.merged(out), out)
        self.assertEqual(out.count("/check-runs"), 1, out)     # straight to the review on the Pi

    def test_green_at_the_deadline_merges(self):
        out = self.gate(GREEN, wait="0")
        self.assertTrue(self.merged(out), out)


if __name__ == "__main__":
    unittest.main()


def diff_id(diff: str) -> str:
    return subprocess.run(["git", "patch-id", "--stable"], input=diff, capture_output=True, text=True,
                          check=True).stdout.split()[0]


# the PR's own changes before and after main was merged in: other line numbers and blob ids, same lines
OWN = ("diff --git a/scripts/ci/affected.py b/scripts/ci/affected.py\nindex 111..222 100644\n"
       "--- a/scripts/ci/affected.py\n+++ b/scripts/ci/affected.py\n@@ -1,3 +1,3 @@\n a\n-old line\n+new line\n b\n")
OWN_AFTER_MAIN = OWN.replace("index 111..222", "index 333..444").replace("@@ -1,3 +1,3 @@", "@@ -9,3 +9,3 @@")
OTHER = OWN.replace("+new line", "+another line")


def backup_comment_with_id(sha, verdict, did, mark="codex-backup-review:v1"):
    c = backup_comment(sha, verdict)
    c["body"] = c["body"].replace(f"<!-- codex-backup-review:v1 sha={sha} verdict={verdict} -->",
                                  f"<!-- {mark} sha={sha} verdict={verdict} diff={did} -->")
    return c


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash") and shutil.which("git"), "needs jq, bash and git")
class ReuseTest(GateHarness):
    """A review of an older commit with the same own changes counts for HEAD (REVIEW_REUSE, default on)."""

    def asks(self, out: str) -> int:
        return sum(1 for l in out.splitlines() if l.startswith("api repos/o/r/issues/7/comments -f body=@codex review"))

    def pi(self, older=OWN, comments=None, env_extra=None, result=CLEAN_RESULT):
        did = diff_id(OWN)
        comments = comments or [codex_state("abc123", "failed"), LIMIT,
                                backup_comment_with_id("old999", "clean", did)]
        return self.gate(GREEN, files=RISKY, codex="risky", backup="on", diff=DIFF,
                         compare={"old999": older, "abc123": OWN_AFTER_MAIN}, comments=comments,
                         env_extra={"FAKE_CODEX_RESULT": result, **(env_extra or {})})

    def test_ids_match_across_line_numbers_and_blob_ids(self):
        self.assertEqual(diff_id(OWN), diff_id(OWN_AFTER_MAIN))
        self.assertNotEqual(diff_id(OWN), diff_id(OTHER))

    def test_pi_review_of_the_same_changes_is_reused(self):
        out = self.pi()
        self.assertTrue(self.merged(out), out)
        self.assertNotIn("codex exec", out)

    def test_pi_findings_on_the_same_changes_still_hold(self):
        did = diff_id(OWN)
        out = self.pi(comments=[codex_state("abc123", "failed"), LIMIT,
                                backup_comment_with_id("old999", "issues", did)])
        self.assertFalse(self.merged(out), out)
        self.assertIn("Old bug", out)
        self.assertNotIn("codex exec", out)

    def test_claude_review_of_the_same_changes_is_reused(self):
        did = diff_id(OWN)
        out = self.pi(comments=[codex_state("abc123", "failed"), LIMIT,
                                backup_comment_with_id("old999", "clean", did, mark="claude-backup-review:v1")],
                      env_extra={"FAKE_CODEX_FAIL": "error: You've hit your usage limit.", "FAKE_CLAUDE_LOGIN": "1",
                                 "CLAUDE_BACKUP": "on"})
        self.assertTrue(self.merged(out), out)
        self.assertNotIn("claude -p", out)

    def test_changed_own_lines_get_a_new_pi_review(self):
        out = self.pi(older=OTHER, comments=[codex_state("abc123", "failed"), LIMIT,
                                             backup_comment_with_id("old999", "clean", diff_id(OTHER))])
        self.assertIn("codex exec", out)
        self.assertIn(f"sha=abc123 verdict=clean diff={diff_id(OWN)}", out)   # the new review carries its id

    def test_reuse_off_reviews_again(self):
        out = self.pi(env_extra={"REVIEW_REUSE": "off"})
        self.assertIn("codex exec", out)

    def test_no_id_without_a_diff_reviews_again(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", backup="on", diff=DIFF,
                        comments=[codex_state("abc123", "failed"), LIMIT,
                                  backup_comment_with_id("old999", "clean", diff_id(OWN))],
                        env_extra={"FAKE_CODEX_RESULT": CLEAN_RESULT})
        self.assertIn("codex exec", out)

    def test_codex_review_of_the_same_changes_counts(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", wait="0", comments=[codex_state("old999")],
                        compare={"old999": OWN, "abc123": OWN_AFTER_MAIN})
        self.assertTrue(self.merged(out), out)
        self.assertEqual(self.asks(out), 0, out)
        self.assertIn("has the same changes", (self.tmp / "summary").read_text())

    def test_codex_review_of_other_changes_is_asked_again(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", wait="0", comments=[codex_state("old999")],
                        compare={"old999": OTHER, "abc123": OWN_AFTER_MAIN})
        self.assertFalse(self.merged(out), out)
        self.assertEqual(self.asks(out), 1, out)

    def test_unfinished_codex_review_of_the_same_changes_doesnt_count(self):
        out = self.gate(GREEN, files=RISKY, codex="risky", wait="0",
                        comments=[codex_state("old999", "in_progress")],
                        compare={"old999": OWN, "abc123": OWN_AFTER_MAIN})
        self.assertFalse(self.merged(out), out)

    def test_open_codex_comment_from_the_older_commit_still_holds(self):
        thread = {"isResolved": False, "path": "scripts/ci/affected.py",
                  "comments": {"nodes": [{"author": {"login": CODEX}, "url": "x", "body": "P1 bug"}]}}
        out = self.gate(GREEN, files=RISKY, codex="risky", wait="0", comments=[codex_state("old999")],
                        compare={"old999": OWN, "abc123": OWN_AFTER_MAIN}, threads=[thread])
        self.assertFalse(self.merged(out), out)
        self.assertIn("aren't resolved", out)


class ReviewRetryTest(unittest.TestCase):
    """ai-review.yml: a PR-Agent review that fails, hangs past its time limit or gives no result is tried
    once more, the same way, and the gate reads whichever try produced a result."""

    def setUp(self):
        text = (GATE.parents[1] / "workflows" / "ai-review.yml").read_text()
        review = text.split("\n  review:\n", 1)[1].split("\n  gate:\n", 1)[0]
        self.review = review
        self.steps = review.split("\n      - name: ")[1:]

    def test_two_tries_with_a_time_limit_each(self):
        self.assertEqual(len(self.steps), 2, self.review)
        first, second = self.steps
        for step in (first, second):
            self.assertRegex(step, r"\n        timeout-minutes: \d+\n")
            self.assertIn("continue-on-error: true", step)
        self.assertIn("id: pragent\n", first)
        self.assertIn("id: pragent_retry\n", second)
        self.assertIn("if: steps.pragent.outcome == 'failure' || steps.pragent.outputs.review == ''", second)
        # the time limits fit in the job's own
        job_limit = int(re.search(r"^    timeout-minutes: (\d+)$", self.review, re.M).group(1))
        tries = [int(re.search(r"timeout-minutes: (\d+)", s).group(1)) for s in self.steps]
        self.assertLess(sum(tries), job_limit)

    def test_second_try_runs_the_same_review(self):
        first, second = (s.split("        run: ", 1)[1].rstrip() for s in self.steps)
        self.assertEqual(first, second)

    def test_gate_reads_either_try(self):
        self.assertIn("review: ${{ steps.pragent.outputs.review || steps.pragent_retry.outputs.review }}", self.review)
