"""Tests for scripts/docs_targets.py: which docs docs-sync hands to Claude after a merge."""
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import docs_targets as dt  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DOCS = {
    "README.md": "# Lab\nSee the docs.\n",
    "docs/HOW_IT_WORKS.md": "# How\nThe webhook deploys.\n",
    "docs/HOMELAB.md": "# Homelab\n",
    "docs/CI.md": "Set `DOCS_SYNC_MODEL` to change the model. The `/ratio` command shows it.\n",
    "docs/SEEDBOX.md": "Sync runs `scripts/seedbox/seedbox_sync.py` every 2 min.\n",
    "scripts/gsbot/README.md": "# Bot\n",
    "pc/README.md": "Run `install.sh`.\n",
    ".claude/skills/x/SKILL.md": "mentions seedbox_sync.py\n",
}


def diff_for(path, added=(), removed=(), new=False):
    head = f"diff --git a/{path} b/{path}\n" + ("new file mode 100644\n" if new else "")
    head += f"--- {'/dev/null' if new else 'a/' + path}\n+++ b/{path}\n@@ -1 +1 @@\n"
    return head + "".join(f"-{x}\n" for x in removed) + "".join(f"+{x}\n" for x in added)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        subprocess.run(["git", "init", "-q", self.root], check=True)
        for rel, text in DOCS.items():
            p = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(text)
        subprocess.run(["git", "-C", self.root, "add", "-A"], check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def targets(self, files, diff="", stale=""):
        return dt.targets(self.root, files, diff, stale)


class Relevant(unittest.TestCase):
    def test_tests_lockfiles_images_and_docs_are_left_out(self):
        files = ["scripts/tests/test_x.py", "picc/tests/helpers.py", "test_top.py", "whatsapp-bot/x.test.js",
                 "pc/tests/auto-update.tests.ps1", "whatsapp-bot/package-lock.json", "docs/images/a.png",
                 "README.md", "scripts/gsbot/menu.py"]
        self.assertEqual(dt.relevant(files), ["scripts/gsbot/menu.py"])

    def test_workflows_count(self):
        # the docs describe the CI, so a workflow change can make them wrong
        self.assertEqual(dt.relevant([".github/workflows/docs-sync.yml"]), [".github/workflows/docs-sync.yml"])


class Targets(Base):
    def test_nearest_readme_and_overview(self):
        got = self.targets(["scripts/gsbot/ratio.py"])
        self.assertIn("scripts/gsbot/README.md", got)
        self.assertIn("docs/HOW_IT_WORKS.md", got)
        self.assertIn("docs/HOMELAB.md", got)
        self.assertNotIn("README.md", got)          # the root README isn't everyone's nearest README
        self.assertNotIn("docs/SEEDBOX.md", got)

    def test_doc_naming_the_file(self):
        self.assertIn("docs/SEEDBOX.md", self.targets(["scripts/seedbox/seedbox_sync.py"]))

    def test_generic_names_dont_pick(self):
        self.assertNotIn("pc/README.md", self.targets(["hermes/install.sh"]))

    def test_settings_and_commands_in_the_diff(self):
        diff = diff_for("scripts/gsbot/x.py", added=['MODEL = os.getenv("DOCS_SYNC_MODEL")',
                                                    'app.add_handler(CommandHandler("ratio", cmd))'])
        self.assertIn("docs/CI.md", self.targets(["scripts/gsbot/x.py"], diff))
        diff = diff_for("scripts/gsbot/x.py", added=["x = 1"])
        self.assertNotIn("docs/CI.md", self.targets(["scripts/gsbot/x.py"], diff))

    def test_new_root_file_picks_readme(self):
        self.assertIn("README.md", self.targets(["newtool.sh"], diff_for("newtool.sh", ["echo"], new=True)))
        self.assertNotIn("README.md", self.targets(["newtool.sh"], diff_for("newtool.sh", ["echo"])))

    def test_only_tests_or_docs_pick_nothing(self):
        diff = diff_for("scripts/tests/test_x.py", added=["DOCS_SYNC_MODEL"])
        self.assertEqual(self.targets(["scripts/tests/test_x.py", "docs/CI.md"], diff), [])

    def test_stale_docs_are_picked(self):
        stale = "- docs/SEEDBOX.md:1: `scripts/x.py` names a path that isn't in the repo\n- gone.md:3: x\n"
        self.assertEqual(self.targets(["docs/CI.md"], stale=stale), ["docs/SEEDBOX.md"])

    def test_never_claude_or_github(self):
        got = self.targets(["scripts/seedbox/seedbox_sync.py"])
        self.assertFalse(any(p.startswith((".claude/", ".github/")) for p in got))


class CommandLine(Base):
    def test_cli(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("scripts/seedbox/seedbox_sync.py\nscripts/tests/test_a.py\n")
        try:
            out = subprocess.run([sys.executable, "-I", os.path.join(REPO, "scripts/docs_targets.py"),
                                  "--root", self.root, "--files", fh.name, "--stale", "/nonexistent"],
                                 capture_output=True, text=True, check=True).stdout.split()
            self.assertIn("docs/SEEDBOX.md", out)
            rel = subprocess.run([sys.executable, "-I", os.path.join(REPO, "scripts/docs_targets.py"),
                                  "--relevant", "--files", fh.name], capture_output=True, text=True,
                                 check=True).stdout.split()
            self.assertEqual(rel, ["scripts/seedbox/seedbox_sync.py"])
        finally:
            os.unlink(fh.name)


class Workflow(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(REPO, ".github/workflows/docs-sync.yml"), encoding="utf-8") as fh:
            self.text = fh.read()

    def test_paths_ignore_matches_ignored(self):
        if "paths-ignore:" not in self.text:
            self.skipTest("the public copy's docs-sync starts by hand only")
        block = self.text.split("paths-ignore:", 1)[1].split("workflow_dispatch:", 1)[0]
        got = tuple(line.strip()[2:].strip().strip('"') for line in block.splitlines()
                    if line.strip().startswith("- "))
        self.assertEqual(got, dt.IGNORED)

    def test_a_docs_pr_merged_right_away_starts_no_checks(self):
        """Each one left 3 to 5 runs that never ran a job, many shown as failed (26 of 34 failures on 2026-12-24).
        "[skip ci]" on the PR's commit stops them; main's commit must not carry it, or the deploy is skipped."""
        self.assertEqual(self.text.count('-m "[skip ci] '), 1)
        marked = next(ln for ln in self.text.splitlines() if '-m "[skip ci] ' in ln)
        before = self.text.split(marked, 1)[0].rstrip().splitlines()[-1]
        self.assertIn('if [ "$AUTOMERGE" = true ]', before)          # only a PR that is merged at once
        merge = self.text.split("/merge\" -f merge_method=squash", 1)[1].split(">/dev/null", 1)[0]
        self.assertIn('-f commit_title="$title (#$num)"', merge)      # pr-update.yml knows it by this title
        self.assertIn("-f commit_message=", merge)
        self.assertNotIn("skip ci", merge)
        update = open(os.path.join(REPO, ".github/workflows/pr-update.yml"), encoding="utf-8").read()
        self.assertIn("startsWith(github.event.head_commit.message, 'Docs: update for PR')", update)
        self.assertIn('title="Docs: update for PR $LABEL"', self.text)
        # a PR that could not be merged waits for the owner: its commit loses the mark so checks can start
        left = self.text.split("It stays open for you.", 1)[1].split("\n            fi\n", 1)[0]
        self.assertIn('commit -q --amend -m "Docs: update for PR $LABEL"', left)
        self.assertIn('--force-with-lease="$branch:$head_sha"', left)

    def test_job_conditions_close_every_bracket(self):
        # An unclosed "(" in a job's if: makes GitHub reject the whole file: every push then shows a
        # failed run with no jobs, and docs-sync never runs (what #466's merge did).
        for block in self.text.split("\n    if: >-\n")[1:]:
            lines = []
            for line in block.splitlines():
                if not line.startswith("      "):
                    break
                lines.append(line)
            cond = "\n".join(lines)
            self.assertEqual(cond.count("("), cond.count(")"), cond)

    def test_one_run_per_burst(self):
        docs = self.text.split("\n  docs:\n", 1)[1].split("\n    steps:\n", 1)[0]
        self.assertIn("group: docs-sync", docs)                  # on the job, not the workflow
        self.assertIn("cancel-in-progress: false", docs)         # a running sync is never cut off
        self.assertNotIn("\nconcurrency:", self.text.split("\njobs:\n", 1)[0])

    def test_exit_codes_survive_bash_e(self):
        # steps run with bash -e: "cmd; rc=$?" never reaches rc=$? when cmd exits 1
        self.assertNotRegex(self.text, r"; rc=\$\?")

    def test_claude_only_with_targets_and_public_only_when_docs_changed(self):
        self.assertIn("steps.targets.outputs.any == 'true'", self.text)
        self.assertIn("needs.docs.outputs.docs_changed == 'true'", self.text)


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class OpenStep(unittest.TestCase):
    """The step that opens and merges the docs PR, run for real in a scratch repo with a stand-in `gh`."""

    HELD = ("CLAUDE.md", "sub/AGENTS.md", "CLAUDE.local.md", "AGENTS.override.md", "hermes/ssh-mcp/playbooks/ssh.md",
            "helm/pi-stack/templates/x.md")

    def run_step(self, *edited):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo, bindir = os.path.join(tmp.name, "repo"), os.path.join(tmp.name, "bin")
        log, summary = os.path.join(tmp.name, "log"), os.path.join(tmp.name, "summary")
        os.mkdir(bindir)
        with open(os.path.join(bindir, "gh"), "w", encoding="utf-8") as fh:
            fh.write('#!/bin/sh\necho "$*" >> "$FAKE_LOG"\necho \'{"html_url": "https://x/9", "number": 9}\'\n')
        os.chmod(os.path.join(bindir, "gh"), 0o755)

        def git(*a):
            return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *a], cwd=repo,
                                  check=True, capture_output=True, text=True).stdout
        subprocess.run(["git", "init", "-q", "--bare", os.path.join(tmp.name, "origin")], check=True)
        subprocess.run(["git", "init", "-q", repo], check=True)
        for rel in ("README.md", *self.HELD):
            os.makedirs(os.path.dirname(os.path.join(repo, rel)), exist_ok=True)
            with open(os.path.join(repo, rel), "w", encoding="utf-8") as fh:
                fh.write("old\n")
        git("add", "-A")
        git("commit", "-q", "-m", "x")
        git("remote", "add", "origin", os.path.join(tmp.name, "origin"))
        for rel in edited:
            with open(os.path.join(repo, rel), "a", encoding="utf-8") as fh:
                fh.write("new\n")

        with open(os.path.join(REPO, ".github/workflows/docs-sync.yml"), encoding="utf-8") as fh:
            step = fh.read().split("- name: Open a docs PR if anything changed", 1)[1]
        body = step.split("        run: |\n", 1)[1].split("\n  # The public copy", 1)[0]
        env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_LOG": log, "AUTOMERGE": "true",
               "GITHUB_STEP_SUMMARY": summary, "GITHUB_OUTPUT": os.path.join(tmp.name, "out"),
               "GITHUB_REPOSITORY": "o/r", "GITHUB_SERVER_URL": "https://x", "BASE": "main",
               "LABEL": "#5", "NEWEST": "5", "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}
        p = subprocess.run(["bash", "-e", "-c", textwrap.dedent(body)], cwd=repo, env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)      # never a red docs job
        with open(log, encoding="utf-8") as fh:
            calls = fh.read()
        with open(summary, encoding="utf-8") as fh:
            return calls, git("log", "-1", "--format=%B", "origin/docs/auto-pr-5"), fh.read()

    def test_ordinary_docs_merge_at_once(self):
        calls, commit, _ = self.run_step("README.md")
        self.assertIn("pulls/9/merge", calls)
        self.assertIn("[skip ci]", commit)

    def test_agent_instructions_wait_for_the_owner(self):
        for name in self.HELD:
            with self.subTest(name=name):
                calls, commit, summary = self.run_step("README.md", name)
                self.assertIn("title=Docs: update for PR #5", calls)     # the PR is opened
                self.assertNotIn("/merge", calls)
                self.assertNotIn("[skip ci]", commit)                    # it waits, so its checks may start
                self.assertIn(f"Waits for your merge: it changes `{name}`", calls)
                self.assertIn(f"Waits for your merge: it changes `{name}`", summary)


if __name__ == "__main__":
    unittest.main()
