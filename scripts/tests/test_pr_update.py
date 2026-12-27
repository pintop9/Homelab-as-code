"""Tests for .github/scripts/pr-update.py: open PRs are brought up to date with main, and conflicts are
fixed by Claude (a fake `claude` here) only in the conflicted spots, then pushed.

UpdateTest: real git (a local bare repo stands in for GitHub), a fake `gh` that answers from a fixture and
records what it was asked, and a fake `claude` that answers from FAKE_CLAUDE_HUNKS.
HookTest: the gate runner's hook (install-pi-gate-runner.sh) lets main's pr-update.yml run on push and by
hand only. GateDispatchTest: the merge gate starts pr-update for a PR in conflict instead of handing it over.

Run: python3 -m unittest discover -s scripts/tests -v   (needs git; the gate test also needs bash and jq)
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github" / "scripts" / "pr-update.py"
GATE_INSTALLER = ROOT / "scripts" / "ci" / "install-pi-gate-runner.sh"
sys.path.insert(0, str(Path(__file__).resolve().parent))

FAKE_GH = r"""#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
fx = json.load(open(os.environ["FAKE_FIXTURE"]))
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("gh " + json.dumps(a) + "\n")
path = next(x for x in a if x.startswith("repos/"))
method = a[a.index("-X") + 1] if "-X" in a else "GET"
ep = path.split("?")[0]
if method != "GET":
    if os.environ.get("FAKE_GH_FAIL_POST"):
        sys.exit("gh: HTTP 403 (fake)")
    out = {}
elif ep == "repos/o/r":
    out = {"default_branch": "main"}
elif ep == "repos/o/r/pulls":
    out = fx["pulls"]
elif ep.startswith("repos/o/r/pulls/"):
    out = next(p for p in fx["pulls"] if str(p["number"]) == ep.rsplit("/", 1)[1])
elif ep.endswith("/comments"):
    out = fx.get("comments", {}).get(ep.split("/")[4], [])
else:
    out = {}
print(json.dumps(out))
"""

FAKE_CLAUDE = r"""#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
log = open(os.environ["FAKE_LOG"], "a")
if a[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True})); sys.exit(0)
prompt = sys.stdin.read()
log.write("claude " + " ".join(x for x in a if not x.startswith("{")) + "\n")
log.write("claude-saw-token " + str(any(os.environ.get(k) for k in ("GH_TOKEN", "PUSH_TOKEN", "ANTHROPIC_API_KEY"))) + "\n")
log.write("claude-cwd-empty " + str(os.listdir(".") == []) + "\n")
log.write("claude-prompt " + json.dumps(prompt) + "\n")
if os.environ.get("FAKE_CLAUDE_SIDE_EFFECT"):  # e.g. someone pushes to the PR branch meanwhile
    os.system(os.environ["FAKE_CLAUDE_SIDE_EFFECT"])
ans = json.loads(os.environ["FAKE_CLAUDE_ANSWER"])
print(json.dumps({"type": "result", "is_error": False, "result": json.dumps(ans), "structured_output": ans}))
"""

ENV_BASE = "A=1\n"
LIST_BASE = "ITEMS = [\n    'a',\n]\n"


def write_exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class Harness(unittest.TestCase):
    def setUp(self) -> None:
        if not shutil.which("git"):
            self.skipTest("needs git")
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        write_exe(self.bin / "gh", FAKE_GH)
        write_exe(self.bin / "claude", FAKE_CLAUDE)
        self.log = self.tmp / "log"
        self.fixture = self.tmp / "fixture.json"
        self.remote = self.tmp / "origin.git"
        self.git_env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_NOSYSTEM": "1",
                        "HOME": str(self.tmp)}
        self.work = self.tmp / "work"
        self.g("init", "--quiet", "--bare", "-b", "main", str(self.remote), cwd=self.tmp)
        self.g("clone", "--quiet", str(self.remote), str(self.work), cwd=self.tmp)
        self.g("checkout", "--quiet", "-B", "main")
        self.commit({"items.py": LIST_BASE, "x/.env.example": ENV_BASE, "README.md": "hi\n"}, "base")
        self.g("push", "--quiet", "origin", "main")

    def g(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(["git", *args], cwd=cwd or self.work, env=self.git_env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, files: dict, msg: str) -> str:
        for name, text in files.items():
            p = self.work / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        self.g("add", "-A")
        self.g("commit", "--quiet", "-m", msg)
        return self.g("rev-parse", "HEAD")

    def branch(self, name: str, files: dict) -> str:
        self.g("checkout", "--quiet", "-B", name, "main")
        sha = self.commit(files, f"work on {name}")
        self.g("push", "--quiet", "origin", name)
        self.g("checkout", "--quiet", "main")
        return sha

    def main_moves(self, files: dict) -> str:
        self.g("checkout", "--quiet", "main")
        sha = self.commit(files, "main moves")
        self.g("push", "--quiet", "origin", "main")
        return sha

    def pr(self, n: int, ref: str, sha: str, **kw) -> dict:
        return {"number": n, "state": "open", "draft": False, "title": f"PR {n}", "html_url": f"u/{n}",
                "head": {"ref": ref, "sha": sha, "repo": {"full_name": "o/r"}}, "base": {"ref": "main"},
                "user": {"login": "o"}, "labels": [], **kw}

    def run_update(self, pulls, comments=None, answer=None, push_token="t", env_extra=None, rc=0, args=()):
        self.fixture.write_text(json.dumps({"pulls": pulls, "comments": comments or {}}))
        env = {**self.git_env, "PATH": f"{self.bin}:{os.environ['PATH']}",
               "FAKE_FIXTURE": str(self.fixture), "FAKE_LOG": str(self.log),
               "FAKE_CLAUDE_ANSWER": json.dumps(answer or {"ok": False, "why": "unused", "hunks": []}),
               "GH_TOKEN": "x", "PUSH_TOKEN": push_token, "REPO": "o/r", "OWNER": "O",
               "REMOTE_URL": str(self.remote), "CLAUDE_BIN": str(self.bin / "claude"),
               "RUNNER_TEMP": str(self.tmp), "GITHUB_STEP_SUMMARY": str(self.tmp / "summary"),
               "ANTHROPIC_API_KEY": "sk-should-not-reach-claude", "PR_UPDATE_MERGEABLE_WAIT": "0"}
        for k in ("PR", "GATE_HEAD", "PR_UPDATE", "PR_UPDATE_MODEL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
            env.pop(k, None)
        env.update(env_extra or {})
        p = subprocess.run([sys.executable, "-I", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        return p.stdout + (self.log.read_text() if self.log.exists() else "")

    def remote_file(self, ref: str, path: str) -> str:
        return subprocess.run(["git", "--git-dir", str(self.remote), "show", f"{ref}:{path}"],
                              capture_output=True, text=True, check=True).stdout

    def remote_sha(self, ref: str) -> str:
        return subprocess.run(["git", "--git-dir", str(self.remote), "rev-parse", ref],
                              capture_output=True, text=True, check=True).stdout.strip()

    def comments_posted(self, out: str) -> list[str]:
        bodies = []
        for line in out.splitlines():
            if line.startswith("gh ") and '"POST"' in line:
                a = json.loads(line[3:])
                bodies += [x[5:] for x in a if x.startswith("body=")]
        return bodies


class UpdateTest(Harness):
    def test_behind_without_conflict_is_brought_up_to_date(self):
        sha = self.branch("feat", {"other.txt": "new\n"})
        main_sha = self.main_moves({"README.md": "hi there\n"})
        out = self.run_update([self.pr(7, "feat", sha)], env_extra={"PR_UPDATE": "all"})
        self.assertIn("#7: brought up to date with main", out)
        head = self.remote_sha("feat")
        self.assertNotEqual(head, sha)
        self.assertEqual(subprocess.run(["git", "--git-dir", str(self.remote), "merge-base", "--is-ancestor",
                                         main_sha, head]).returncode, 0)
        self.assertNotIn("claude -p", out)
        self.assertEqual(self.comments_posted(out), [])

    def test_default_leaves_a_clean_pr_alone(self):
        # pushing every PR on every merge restarts all their checks on the Pi's single runners
        sha = self.branch("feat", {"other.txt": "new\n"})
        self.main_moves({"README.md": "hi there\n"})
        for value in (None, "", "bogus"):
            with self.subTest(value=value):
                out = self.run_update([self.pr(7, "feat", sha)],
                                      env_extra={} if value is None else {"PR_UPDATE": value})
                self.assertIn("PR_UPDATE=conflicts: left as is", out)
                self.assertEqual(self.remote_sha("feat"), sha)

    def test_conflicts_mode_skips_what_github_says_merges_cleanly(self):
        # no clone and no merge on the Pi's gate runner for a PR GitHub already knows is clean
        sha = self.branch("feat", {"other.txt": "new\n"})
        self.main_moves({"README.md": "hi there\n"})
        out = self.run_update([self.pr(7, "feat", sha, mergeable=True, mergeable_state="behind")])
        self.assertIn("GitHub says it merges cleanly", out)
        self.assertIn("No open PR conflicts with main", out)
        self.assertNotIn("clone", out.lower().replace("cloned", ""))
        self.assertEqual(self.remote_sha("feat"), sha)

    def test_conflicts_mode_still_fixes_what_github_calls_dirty(self):
        sha = self.branch("feat", {"items.py": "ITEMS = [\n    'a',\n    'pr',\n]\n"})
        self.main_moves({"items.py": "ITEMS = [\n    'a',\n    'main',\n]\n"})
        out = self.run_update([self.pr(7, "feat", sha, mergeable=False, mergeable_state="dirty")],
                              answer={"ok": False, "why": "unsure", "hunks": []})
        self.assertNotIn("GitHub says it merges cleanly", out)
        self.assertIn("#7", out)

    def test_unknown_merge_state_is_merged_here(self):
        sha = self.branch("feat", {"other.txt": "new\n"})
        self.main_moves({"README.md": "hi there\n"})
        out = self.run_update([self.pr(7, "feat", sha, mergeable=None)])
        self.assertIn("PR_UPDATE=conflicts: left as is", out)

    def test_conflicts_mode_leaves_a_clean_pr_alone(self):
        sha = self.branch("feat", {"other.txt": "new\n"})
        self.main_moves({"README.md": "hi there\n"})
        out = self.run_update([self.pr(7, "feat", sha)], env_extra={"PR_UPDATE": "conflicts"})
        self.assertIn("left as is", out)
        self.assertEqual(self.remote_sha("feat"), sha)

    def test_off_does_nothing(self):
        sha = self.branch("feat", {"other.txt": "new\n"})
        self.main_moves({"README.md": "hi there\n"})
        out = self.run_update([self.pr(7, "feat", sha)], env_extra={"PR_UPDATE": "off"})
        self.assertIn("PR_UPDATE=off", out)
        self.assertEqual(self.remote_sha("feat"), sha)

    def test_up_to_date_pr_is_not_touched(self):
        self.main_moves({"README.md": "hi there\n"})
        sha = self.branch("feat", {"other.txt": "new\n"})
        out = self.run_update([self.pr(7, "feat", sha)])
        self.assertIn("#7: up to date", out)
        self.assertEqual(self.remote_sha("feat"), sha)

    def test_conflict_fixed_only_in_the_conflicted_spot(self):
        sha = self.branch("feat", {"items.py": "ITEMS = [\n    'a',\n    'pr',\n]\n"})
        self.main_moves({"items.py": "ITEMS = [\n    'a',\n    'main',\n]\n", "README.md": "hi there\n"})
        answer = {"ok": True, "why": "", "hunks": [{"id": 1, "text": "    'pr',\n    'main',\n"}]}
        out = self.run_update([self.pr(7, "feat", sha)], answer=answer)
        self.assertIn("#7: conflict fixed: items.py", out)
        self.assertEqual(self.remote_file("feat", "items.py"), "ITEMS = [\n    'a',\n    'pr',\n    'main',\n]\n")
        self.assertEqual(self.remote_file("feat", "README.md"), "hi there\n")
        self.assertIn("claude-saw-token False", out)
        self.assertIn("claude-cwd-empty True", out)
        self.assertIn("--tools  --strict-mcp-config", out)
        self.assertIn("--model haiku", out)
        prompt = json.loads(out.split("claude-prompt ", 1)[1].splitlines()[0])
        self.assertIn("[OURS, the pull request]\n    'pr',", prompt)
        self.assertIn("[THEIRS, main]\n    'main',", prompt)
        bodies = self.comments_posted(out)
        self.assertEqual(len(bodies), 1)
        self.assertIn("`items.py`", bodies[0])
        self.assertIn("Brought up to date", bodies[0])

    def test_env_example_lines_from_both_sides_merge_without_claude(self):
        sha = self.branch("feat", {"x/.env.example": ENV_BASE + "PR_SETTING=\n"})
        self.main_moves({"x/.env.example": ENV_BASE + "MAIN_SETTING=\n"})
        out = self.run_update([self.pr(7, "feat", sha)])
        self.assertIn("#7: brought up to date", out)
        self.assertNotIn("claude -p", out)
        merged = self.remote_file("feat", "x/.env.example")
        self.assertIn("PR_SETTING=", merged)
        self.assertIn("MAIN_SETTING=", merged)

    def test_same_env_example_setting_changed_on_both_sides_goes_to_the_owner(self):
        # merge=union would keep A=2 and A=3 with no conflict; that must not be pushed
        sha = self.branch("feat", {"x/.env.example": "A=3\n"})
        self.main_moves({"x/.env.example": "A=2\n"})
        out = self.run_update([self.pr(7, "feat", sha)])
        self.assertEqual(self.remote_sha("feat"), sha)
        bodies = self.comments_posted(out)
        self.assertEqual(len(bodies), 1)
        self.assertIn("`A`", bodies[0])

    def test_claude_unsure_goes_to_the_owner_once(self):
        sha = self.branch("feat", {"items.py": "ITEMS = [\n    'pr',\n]\n"})
        main_sha = self.main_moves({"items.py": "ITEMS = [\n    'main',\n]\n"})
        answer = {"ok": False, "why": "both sides replace the only entry", "hunks": []}
        out = self.run_update([self.pr(7, "feat", sha)], answer=answer)
        self.assertEqual(self.remote_sha("feat"), sha)
        bodies = self.comments_posted(out)
        self.assertEqual(len(bodies), 1)
        self.assertIn("@O", bodies[0])
        self.assertIn("both sides replace the only entry", bodies[0])
        mark = f"<!-- pr-update:v1 failed head={sha} main={main_sha} -->"
        self.assertTrue(bodies[0].startswith(mark))
        self.log.unlink()
        out = self.run_update([self.pr(7, "feat", sha)], answer=answer,
                              comments={"7": [{"user": {"login": "github-actions[bot]"}, "body": bodies[0]}]})
        self.assertEqual(self.comments_posted(out), [])
        self.assertIn("already told you", out)

    def test_fix_that_breaks_the_python_is_not_pushed(self):
        sha = self.branch("feat", {"items.py": "ITEMS = [\n    'a',\n    'pr',\n]\n"})
        self.main_moves({"items.py": "ITEMS = [\n    'a',\n    'main',\n]\n"})
        answer = {"ok": True, "why": "", "hunks": [{"id": 1, "text": "    'pr',\n    'main',\n]]]\n"}]}
        out = self.run_update([self.pr(7, "feat", sha)], answer=answer)
        self.assertEqual(self.remote_sha("feat"), sha)
        self.assertIn("doesn't parse after the fix", self.comments_posted(out)[0])

    def test_missing_hunk_or_marker_left_is_refused(self):
        sha = self.branch("feat", {"items.py": "ITEMS = [\n    'a',\n    'pr',\n]\n"})
        self.main_moves({"items.py": "ITEMS = [\n    'a',\n    'main',\n]\n"})
        out = self.run_update([self.pr(7, "feat", sha)], answer={"ok": True, "why": "", "hunks": [
            {"id": 1, "text": "<<<<<<< HEAD\n    'pr',\n"}]})
        self.assertEqual(self.remote_sha("feat"), sha)
        self.assertIn("left a conflict marker", self.comments_posted(out)[0])

    def test_a_stray_base_marker_or_separator_is_refused(self):
        # a file with no parse check (plain text) must not get diff3's "|||||||" or "=======" lines pushed
        for k, stray in enumerate(("||||||| base\n", "=======\n")):
            with self.subTest(stray=stray.strip()):
                self.log.unlink(missing_ok=True)
                sha = self.branch(f"feat{k}", {f"notes{k}.txt": "a\npr\n"})
                self.main_moves({f"notes{k}.txt": "a\nmain\n"})
                out = self.run_update([self.pr(7, f"feat{k}", sha)], answer={"ok": True, "why": "", "hunks": [
                    {"id": 1, "text": f"pr\n{stray}main\n"}]})
                self.assertEqual(self.remote_sha(f"feat{k}"), sha)
                self.assertIn("left a conflict marker", self.comments_posted(out)[0])

    def test_a_failed_gate_asked_run_tells_the_owner_once(self):
        sha = self.branch("feat", {"other.txt": "new\n"})
        told = self.tmp / "pr-update.told-owner"
        told.unlink(missing_ok=True)
        env = {"PR": "7", "GATE_HEAD": sha, "RUN_URL": "https://example.invalid/run/1"}
        out = self.run_update([self.pr(7, "feat", sha)], env_extra=env, args=["--run-failed"])
        bodies = self.comments_posted(out)
        self.assertEqual(len(bodies), 1, out)
        self.assertIn("didn't finish", bodies[0])
        self.assertIn("can't merge as is", bodies[0])
        # already told in this run (the marker file), or the PR moved on, or not the gate: nothing more
        for extra, keep in (({}, True), ({"GATE_HEAD": "1" * 40}, False), ({"GATE_HEAD": ""}, False)):
            with self.subTest(extra=extra):
                self.log.unlink(missing_ok=True)
                if not keep:
                    told.unlink(missing_ok=True)
                out = self.run_update([self.pr(7, "feat", sha)], env_extra={**env, **extra},
                                      args=["--run-failed"])
                self.assertEqual(self.comments_posted(out), [], out)

    def test_without_token_a_conflict_is_reported_and_nothing_pushed(self):
        sha = self.branch("feat", {"items.py": "ITEMS = [\n    'a',\n    'pr',\n]\n"})
        clean = self.branch("clean", {"other.txt": "x\n"})
        self.main_moves({"items.py": "ITEMS = [\n    'a',\n    'main',\n]\n"})
        out = self.run_update([self.pr(7, "feat", sha), self.pr(8, "clean", clean)], push_token="",
                              env_extra={"PR_UPDATE": "all"})
        self.assertEqual(self.remote_sha("feat"), sha)
        self.assertEqual(self.remote_sha("clean"), clean)
        bodies = self.comments_posted(out)
        self.assertEqual(len(bodies), 1)
        self.assertIn("PR_UPDATE_TOKEN", bodies[0])
        self.assertIn("#8: behind main, no conflict (no PR_UPDATE_TOKEN", out)

    def test_other_peoples_drafts_forks_and_opted_out_prs_are_left_alone(self):
        sha = self.branch("feat", {"other.txt": "new\n"})
        self.main_moves({"README.md": "hi there\n"})
        pulls = [self.pr(1, "feat", sha, draft=True),
                 self.pr(2, "feat", sha, user={"login": "dependabot[bot]"}),
                 self.pr(3, "feat", sha, head={"ref": "feat", "sha": sha, "repo": {"full_name": "x/r"}}),
                 self.pr(4, "feat", sha, labels=[{"name": "no-autoupdate"}]),
                 self.pr(5, "feat", sha, base={"ref": "dev"})]
        out = self.run_update(pulls)
        self.assertEqual(self.remote_sha("feat"), sha)
        for n, why in ((1, "a draft"), (2, "opened by dependabot"), (3, "from a fork"),
                       (4, "no-autoupdate"), (5, "aimed at dev")):
            self.assertRegex(out, f"#{n}: left alone \\(.*{why}")

    def test_one_pr_by_number(self):
        a = self.branch("a", {"a.txt": "a\n"})
        b = self.branch("b", {"b.txt": "b\n"})
        self.main_moves({"README.md": "hi there\n"})
        self.run_update([self.pr(7, "a", a), self.pr(8, "b", b)], env_extra={"PR": "8", "PR_UPDATE": "all"})
        self.assertEqual(self.remote_sha("a"), a)
        self.assertNotEqual(self.remote_sha("b"), b)

    def test_deleted_on_one_side_is_handed_over(self):
        sha = self.branch("feat", {"items.py": "ITEMS = [\n    'a',\n    'pr',\n]\n"})
        self.g("checkout", "--quiet", "main")
        self.g("rm", "--quiet", "items.py")
        self.g("commit", "--quiet", "-m", "drop items")
        self.g("push", "--quiet", "origin", "main")
        out = self.run_update([self.pr(7, "feat", sha)])
        self.assertEqual(self.remote_sha("feat"), sha)
        self.assertIn("deleted on one side", self.comments_posted(out)[0])


    def test_gate_asked_but_pr_left_alone_tells_the_owner(self):
        # the review gate dispatches pr-update for one PR it can't merge; if that PR isn't updated, say so
        sha = self.branch("feat", {"other.txt": "new\n"})
        self.main_moves({"README.md": "hi there\n"})
        out = self.run_update([self.pr(7, "feat", sha, labels=[{"name": "no-autoupdate"}])],
                              env_extra={"PR": "7", "GATE_HEAD": sha})
        bodies = self.comments_posted(out)
        self.assertEqual(len(bodies), 1)
        self.assertIn("@O", bodies[0])
        self.assertIn("no-autoupdate", bodies[0])
        self.assertIn("can't merge as is", bodies[0])

    def test_gate_asked_behind_pr_not_pushed_tells_the_owner(self):
        sha = self.branch("feat", {"other.txt": "new\n"})
        self.main_moves({"README.md": "hi there\n"})
        for extra, token, why in (({"PR_UPDATE": "conflicts"}, "t", "left as is"), ({"PR_UPDATE": "all"}, "", "not pushed")):
            with self.subTest(why=why):
                self.log.unlink(missing_ok=True)
                out = self.run_update([self.pr(7, "feat", sha)], push_token=token,
                                      env_extra={"PR": "7", "GATE_HEAD": sha, **extra})
                self.assertEqual(self.remote_sha("feat"), sha)
                bodies = self.comments_posted(out)
                self.assertEqual(len(bodies), 1, out)
                self.assertIn(why, bodies[0])

    def test_a_manual_run_for_one_pr_never_claims_the_review_is_clean(self):
        # only the gate's dispatch means "the review is clean and it can't merge"; a run by hand for one PR
        # that leaves it alone, finds it up to date or hits an error just writes the summary
        sha = self.branch("feat", {"other.txt": "new\n"})
        self.main_moves({"README.md": "hi there\n"})
        for pulls, extra in (([self.pr(7, "feat", sha, labels=[{"name": "no-autoupdate"}])], {}),
                             ([self.pr(7, "feat", sha)], {"PR_UPDATE": "conflicts"}),
                             ([self.pr(7, "gone", "0" * 40)], {})):
            with self.subTest(extra=extra):
                self.log.unlink(missing_ok=True)
                out = self.run_update(pulls, env_extra={"PR": "7", **extra})
                for body in self.comments_posted(out):
                    self.assertNotIn("AI review is clean", body)

    def test_gate_asked_but_the_pr_has_a_new_commit_since_stays_quiet(self):
        # an earlier run (or a push) already moved the PR: the gate runs again on the new commit
        sha = self.branch("feat", {"other.txt": "new\n"})
        self.main_moves({"README.md": "hi there\n"})
        out = self.run_update([self.pr(7, "feat", sha, labels=[{"name": "no-autoupdate"}])],
                              env_extra={"PR": "7", "GATE_HEAD": "1" * 40})
        self.assertEqual(self.comments_posted(out), [])
        self.assertIn("has a new commit since the review gate asked", out)

    def test_without_the_gate_a_behind_pr_left_as_is_stays_quiet(self):
        sha = self.branch("feat", {"other.txt": "new\n"})
        self.main_moves({"README.md": "hi there\n"})
        out = self.run_update([self.pr(7, "feat", sha, labels=[{"name": "no-autoupdate"}])],
                              env_extra={"PR_UPDATE": "conflicts"})
        self.assertEqual(self.comments_posted(out), [])


    def test_conflicts_mode_pushes_env_example_lines_both_sides_added(self):
        # GitHub may call this PR in conflict even though merge=union merges it here
        sha = self.branch("feat", {"x/.env.example": ENV_BASE + "PR_SETTING=\n"})
        self.main_moves({"x/.env.example": ENV_BASE + "MAIN_SETTING=\n"})
        out = self.run_update([self.pr(7, "feat", sha)], env_extra={"PR_UPDATE": "conflicts"})
        self.assertIn("#7: brought up to date", out)
        self.assertIn("MAIN_SETTING=", self.remote_file("feat", "x/.env.example"))

    def test_gate_asked_and_an_error_tells_the_owner(self):
        self.main_moves({"README.md": "hi there\n"})
        out = self.run_update([self.pr(7, "gone", "0" * 40)], env_extra={"PR": "7", "GATE_HEAD": "0" * 40})
        bodies = self.comments_posted(out)
        self.assertEqual(len(bodies), 1, out)
        self.assertIn("error", bodies[0])


    def test_a_refused_push_on_a_branch_that_did_not_move_tells_the_owner(self):
        sha = self.branch("feat", {"other.txt": "new\n"})
        self.main_moves({"README.md": "hi there\n"})
        hook = self.remote / "hooks" / "pre-receive"
        write_exe(hook, "#!/bin/sh\necho refused by rule >&2\nexit 1\n")
        out = self.run_update([self.pr(7, "feat", sha)], env_extra={"PR_UPDATE": "all"})
        self.assertEqual(self.remote_sha("feat"), sha)
        bodies = self.comments_posted(out)
        self.assertEqual(len(bodies), 1, out)
        self.assertIn("PR_UPDATE_TOKEN", bodies[0])
        self.assertNotIn("conflicts with", bodies[0])  # a clean merge: no conflict to claim
        self.assertIn("couldn't bring this PR up to date", bodies[0])

    def test_gate_asked_and_the_clone_fails_tells_the_owner(self):
        sha = self.branch("feat", {"other.txt": "new\n"})
        out = self.run_update([self.pr(7, "feat", sha)], rc=1,
                              env_extra={"PR": "7", "GATE_HEAD": sha, "REMOTE_URL": str(self.tmp / "no-such-repo.git")})
        bodies = self.comments_posted(out)
        self.assertEqual(len(bodies), 1, out)
        self.assertIn("couldn't fetch", bodies[0])


    def test_branch_moving_during_a_fix_is_skipped_not_blamed_on_the_token(self):
        sha = self.branch("feat", {"items.py": "ITEMS = [\n    'a',\n    'pr',\n]\n"})
        other = self.branch("feat2", {"other.txt": "x\n"})
        self.main_moves({"items.py": "ITEMS = [\n    'a',\n    'main',\n]\n"})
        answer = {"ok": True, "why": "", "hunks": [{"id": 1, "text": "    'pr',\n    'main',\n"}]}
        out = self.run_update([self.pr(7, "feat", sha)], answer=answer, env_extra={
            "FAKE_CLAUDE_SIDE_EFFECT": f"git --git-dir {self.remote} update-ref refs/heads/feat {other}"})
        self.assertIn("branch moved", out)
        self.assertEqual(self.comments_posted(out), [])
        self.assertEqual(self.remote_sha("feat"), other)

    def test_a_failed_comment_does_not_stop_the_other_prs(self):
        bad = self.branch("feat", {"items.py": "ITEMS = [\n    'a',\n    'pr',\n]\n"})
        good = self.branch("clean", {"other.txt": "x\n"})
        self.main_moves({"items.py": "ITEMS = [\n    'a',\n    'main',\n]\n"})
        out = self.run_update([self.pr(7, "feat", bad), self.pr(8, "clean", good)],
                              env_extra={"FAKE_GH_FAIL_POST": "1", "PR_UPDATE": "all"})
        self.assertIn("couldn't tell the owner", out)
        self.assertIn("#8: brought up to date", out)
        self.assertNotEqual(self.remote_sha("clean"), good)


    def test_an_error_on_a_run_for_all_prs_still_tells_the_owner(self):
        self.main_moves({"README.md": "hi there\n"})
        out = self.run_update([self.pr(7, "gone", "0" * 40)])
        bodies = self.comments_posted(out)
        self.assertEqual(len(bodies), 1, out)
        self.assertIn("couldn't bring this PR up to date", bodies[0])


    def test_env_example_setting_removed_on_main_is_not_brought_back(self):
        self.g("checkout", "--quiet", "main")
        self.commit({"x/.env.example": "A=1\nOLD=\nB=2\n"}, "more settings")
        self.g("push", "--quiet", "origin", "main")
        sha = self.branch("feat", {"x/.env.example": "A=1\nOLD=\nPR_NEW=\nB=2\n"})
        self.main_moves({"x/.env.example": "A=1\nB=2\n"})
        out = self.run_update([self.pr(7, "feat", sha)])
        self.assertEqual(self.remote_sha("feat"), sha)
        bodies = self.comments_posted(out)
        self.assertEqual(len(bodies), 1, out)
        self.assertIn("`OLD`", bodies[0])


class ParseTest(unittest.TestCase):
    def test_diff3_blocks(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("pr_update", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        text = "x\n<<<<<<< HEAD\no\n||||||| base\nb\n=======\nt\n>>>>>>> main\ny\n"
        lines, blocks = mod.parse_conflicts(text)
        self.assertEqual(len(blocks), 1)
        self.assertEqual((blocks[0]["ours"], blocks[0]["base"], blocks[0]["theirs"]), (["o\n"], ["b\n"], ["t\n"]))
        self.assertEqual((blocks[0]["start"], blocks[0]["end"]), (1, 7))
        with self.assertRaises(mod.CantFix):
            mod.parse_conflicts("<<<<<<< HEAD\no\n=======\n")


class HookTest(unittest.TestCase):
    """The hook install-pi-gate-runner.sh writes lets main's pr-update.yml run on push and by hand only."""

    def run_hook(self, wf, event):
        hook = GATE_INSTALLER.read_text().split("<<'HOOKEOF'\n", 1)[1].split("\nHOOKEOF", 1)[0]
        with tempfile.TemporaryDirectory() as d:
            ev = Path(d) / "ev.json"
            ev.write_text(json.dumps({"repository": {"default_branch": "main", "owner": {"login": "your-github-user"}}}))
            env = {"PATH": os.environ["PATH"], "GITHUB_REPOSITORY": "your-github-user/homelab-as-code",
                   "GITHUB_WORKFLOW_REF": f"your-github-user/homelab-as-code/.github/workflows/{wf}",
                   "GITHUB_EVENT_NAME": event, "GITHUB_EVENT_PATH": str(ev)}
            return subprocess.run(["bash", "-c", hook], env=env, capture_output=True, text=True).returncode

    def test_push_and_dispatch_from_main_only(self):
        self.assertEqual(self.run_hook("pr-update.yml@refs/heads/main", "push"), 0)
        self.assertEqual(self.run_hook("pr-update.yml@refs/heads/main", "workflow_dispatch"), 0)
        self.assertNotEqual(self.run_hook("pr-update.yml@refs/heads/feature", "push"), 0)
        self.assertNotEqual(self.run_hook("pr-update.yml@refs/heads/main", "pull_request_target"), 0)
        self.assertNotEqual(self.run_hook("pr-update.yml@refs/heads/main", "pull_request"), 0)


class WorkflowPermissionsTest(unittest.TestCase):
    """GitHub refuses a comment on a PR from a token with only issues: write (HTTP 403, seen on #483),
    so the conflict notes and the "couldn't update it" notes to the owner need pull-requests: write."""

    def test_update_job_can_comment_on_prs(self):
        wf = (ROOT / ".github" / "workflows" / "pr-update.yml").read_text()
        perms = wf.split("\n    permissions:\n", 1)[1].split("\n    steps:", 1)[0]
        lines = {ln.split("#")[0].strip() for ln in perms.splitlines()}
        self.assertIn("pull-requests: write", lines)
        self.assertIn("issues: write", lines)
        self.assertIn("contents: read", lines)   # it pushes with PR_UPDATE_TOKEN, never GITHUB_TOKEN


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class GateDispatchTest(unittest.TestCase):
    """A PR whose clean review can't merge because of a conflict goes to pr-update, not to the owner."""

    def setUp(self):
        from test_ai_review_gate import GateHarness, PR, run  # the gate's own test harness
        self.PR, self.run = PR, run

        class H(GateHarness):
            def runTest(self):
                pass
        self.h = H()
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)

    def gate(self, mstate, extra_env=None):
        import test_ai_review_gate as t
        old = t.PR
        t.PR = {**old, "mergeable": False, "mergeable_state": mstate}
        try:
            return self.h.gate([self.run("scripts", "completed", "success")], env_extra=extra_env)
        finally:
            t.PR = old

    def test_conflict_starts_pr_update_for_that_pr(self):
        out = self.gate("dirty")
        self.assertIn("actions/workflows/pr-update.yml/dispatches", out)
        self.assertIn("inputs[pr]=7", out)
        self.assertIn("inputs[gate_head]=", out)
        self.assertNotIn("pulls/7/merge", out)
        self.assertNotIn("can't merge it as is", out)

    def test_pr_update_off_hands_it_to_the_owner(self):
        for value in ("off", " Off ", "OFF"):
            with self.subTest(value=value):
                out = self.gate("dirty", {"PR_UPDATE": value})
                self.assertNotIn("pr-update.yml/dispatches", out)
                self.assertIn("can't merge it as is", out)

    def test_a_merge_starts_pr_update_for_the_others(self):
        out = self.h.gate([self.run("scripts", "completed", "success")])
        self.assertIn("pulls/7/merge", out)
        self.assertIn("pr-update.yml/dispatches", out)


if __name__ == "__main__":
    unittest.main()
