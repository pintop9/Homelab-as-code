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
TriageTest: unanswered Codex comments go to codex-triage.py (a stand-in here) first; ones it
resolves no longer hold the merge.

Run: python3 -m unittest discover -s scripts/tests -v
`gh` is a stand-in that answers from a fixture (and records what it was asked), `sleep` returns at
once, and (outside CodexTest) the Codex wait is off. Needs bash and jq.
"""
from __future__ import annotations

import json
import os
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
    sys.stdout.write(fx.get("diff", "")); sys.exit(0)
jq = a[a.index("--jq") + 1] if "--jq" in a else None
path = "graphql" if a[1] == "graphql" else next(x for x in a[1:] if x.startswith("repos/"))
method = a[a.index("-X") + 1] if "-X" in a else ("POST" if "-f" in a else "GET")
ep = path.split("?")[0].split("/", 3)[3] if path.count("/") >= 3 else ""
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
    out = []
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
            "files": [{"filename": f, "patch": "@@ -1 +1 @@\n-a\n+b", "changes": 2} for f in files],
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
        env.update(env_extra or {})
        p = subprocess.run(["bash", str(self.script)], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout + (self.log.read_text() if self.log.exists() else "")

    def merged(self, out: str) -> bool:
        return "pulls/7/merge" in out


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class GateTest(GateHarness):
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


CODEX = "chatgpt-codex-connector[bot]"
GREEN = [run("scripts", "completed", "success"), run("helm", "completed", "success")]
RISKY = ("scripts/ci/affected.py",)   # Codex-risky but not protected, so it can still auto-merge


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

    def backup(self, **env_extra):
        env = {"FAKE_CODEX_RESULT": CLEAN_RESULT, "FAKE_CLAUDE_LOGIN": "1", "FAKE_CLAUDE_RESULT": CLEAN_RESULT,
               "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c", "PR_URL": "https://example.invalid/pr/7",
               **env_extra}
        if self.log.exists():
            self.log.unlink()
        return self.gate(GREEN, files=RISKY, codex="risky", backup="on", diff=DIFF,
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

    def test_waits_until_codex_had_its_quiet_minutes(self):
        import datetime as dt
        asked = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=15) + dt.timedelta(seconds=4))
        out = self.silent(comments=[ask(asked.strftime("%Y-%m-%dT%H:%M:%SZ"))])
        self.assertTrue(self.merged(out), out)
        self.assertGreater(out.count("/check-runs"), 1, out)   # it went round again before the Pi stepped in

    def test_green_at_the_deadline_merges(self):
        out = self.gate(GREEN, wait="0")
        self.assertTrue(self.merged(out), out)


if __name__ == "__main__":
    unittest.main()
