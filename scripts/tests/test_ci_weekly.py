"""Tests for .github/scripts/ci-weekly.py (the weekly CI health message) and the gate runner's hook for it.

Run: python3 -m unittest discover -s scripts/tests -v
GitHub is a stand-in (a dict of API paths); nothing leaves the machine.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github" / "scripts" / "ci-weekly.py"
GATE_INSTALLER = ROOT / "scripts" / "ci" / "install-pi-gate-runner.sh"
spec = importlib.util.spec_from_file_location("ci_weekly", SCRIPT)
cw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cw)

NOW = dt.datetime(2026, 12, 20, 6, 0, tzinfo=dt.timezone.utc)
UTC = dt.timezone.utc


def ts(days_ago: float = 0, hours_ago: float = 0) -> str:
    return (NOW - dt.timedelta(days=days_ago, hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(i, name, conclusion, hours_ago, event="pull_request", branch=None):
    return {"id": i, "name": name, "conclusion": conclusion, "status": "completed", "event": event,
            "head_branch": branch or f"b{i}", "created_at": ts(hours_ago=hours_ago)}


def comment(pr, who, body, hours_ago=1):
    return {"issue_url": f"https://api.github.com/repos/o/r/issues/{pr}", "user": {"login": who},
            "body": body, "created_at": ts(hours_ago=hours_ago)}


SKIP_NOTE = ("Skipped (the PC's runners didn't start them in 15 min, so the PC is probably off): `smoke` `helm`. "
             "They run when it's back, and you get a Telegram if one fails.")
MERGED = "✅ **Merged automatically**: the AI review found no issues. [Gate run](u)"


class FailingTest(unittest.TestCase):
    def test_failing_now_and_recovered(self):
        runs = [run(i, "smoke", "failure", 50 - i) for i in range(4)]          # 4 PRs in a row, failing now
        runs += [run(10 + i, "checks", "failure", 40 - i) for i in range(3)]
        runs += [run(20, "checks", "success", 1)]                              # recovered
        runs += [run(30, "picc", "failure", 30), run(31, "picc", "success", 20)]  # one failure: fine
        out = {w["name"]: w for w in cw.failing_workflows(runs, set(), 3)}
        self.assertEqual(set(out), {"smoke", "checks"})
        self.assertEqual((out["smoke"]["now"], out["smoke"]["failed"]), (4, 4))
        self.assertEqual((out["checks"]["now"], out["checks"]["longest"]), (0, 3))

    def test_a_pr_counts_once_at_its_newest_run(self):
        runs = [run(i, "checks", "failure", 30 - i, branch="same") for i in range(6)]
        runs.append(run(9, "checks", "success", 1, branch="same"))
        self.assertEqual(cw.failing_workflows(runs, set(), 3), [])

    def test_main_runs_count_one_by_one(self):
        runs = [run(i, "deploy", "failure", 10 - i, event="push", branch="main") for i in range(3)]
        self.assertEqual(cw.failing_workflows(runs, set(), 3)[0]["now"], 3)

    def test_ignored_and_unfinished_runs_left_out(self):
        runs = [run(i, "probe", "failure", 10 - i, event="workflow_dispatch") for i in range(5)]
        runs += [run(10 + i, "x", c, 5 - i) for i, c in enumerate(["cancelled", "skipped", None, "action_required"])]
        self.assertEqual(cw.failing_workflows(runs, {"probe"}, 3), [])

    def test_runs_that_never_started_left_out(self):
        def quick(i, name, seconds):
            r = run(i, name, "failure", 10 - i)
            r["updated_at"] = (cw.parse_time(r["created_at"]) + dt.timedelta(seconds=seconds)).isoformat()
            return r
        runs = [quick(i, "checks", 1) for i in range(4)]              # failed in 1 s with no job
        runs += [quick(10 + i, "title check", 2) for i in range(3)]    # failed in 2 s, but a job ran
        runs += [quick(20 + i, "smoke", 180) for i in range(3)]        # slow real failures: never looked up
        runs += [run(30 + i, "pi", "startup_failure", 10 - i) for i in range(3)]
        jobless = {r["id"] for r in runs if r["name"] == "checks"}
        get = FakeGitHub({"repos/o/r/actions/runs/": lambda p: {
            "total_count": 0 if int(p.split("/runs/")[1].split("/")[0]) in jobless else 1}})
        self.assertEqual(cw.mark_jobless(get, "o/r", runs), 4)
        self.assertEqual(len(get.calls), 7)
        out = cw.failing_workflows(runs, set(), 3)
        self.assertEqual(sorted((w["name"], w["now"]) for w in out), [("smoke", 3), ("title check", 3)])

    def test_an_empty_jobs_answer_keeps_the_failure(self):
        runs = []
        for i in range(3):
            r = run(i, "checks", "failure", 10 - i)
            r["updated_at"] = r["created_at"]
            runs.append(r)
        for answer in (None, {}, {"jobs": []}):
            self.assertEqual(cw.mark_jobless(FakeGitHub({"repos/o/r/actions/runs/": lambda p, a=answer: a}),
                                             "o/r", runs), 0)
        self.assertEqual(cw.failing_workflows(runs, set(), 3)[0]["now"], 3)


class RunnerTest(unittest.TestCase):
    def job(self, label, runner, hours_ago, status="completed", conclusion="success", waited_hours=1):
        t = ts(hours_ago=hours_ago)
        return {"labels": ["self-hosted", "linux", label], "runner_name": runner, "status": status,
                "conclusion": conclusion, "created_at": t, "started_at": t,
                "completed_at": ts(hours_ago=hours_ago - waited_hours)}

    def test_quiet_group_has_jobs_with_no_runner_after_its_last_job(self):
        jobs = [self.job("pc-ci", "pc-1", 72), self.job("pc-ci", "", 48, conclusion="cancelled"),
                self.job("pc-ci", "", 2, status="queued", conclusion=None),
                self.job("pi", "pi-raspberrypi", 1),
                self.job("pi", "", 0.1, status="queued", conclusion=None)]   # queued 6 min: not waiting yet
        r = cw.runner_health(jobs, NOW, 30)
        self.assertEqual(r["pc-ci"]["waiting"], 2)
        self.assertEqual(r["pc-ci"]["names"], ["pc-1"])
        self.assertEqual(r["pi"]["waiting"], 0)

    def test_old_waits_before_the_last_job_dont_count(self):
        jobs = [self.job("pc-ci", "", 48, conclusion="cancelled"), self.job("pc-ci", "pc-2", 3)]
        self.assertEqual(cw.runner_health(jobs, NOW, 30)["pc-ci"]["waiting"], 0)

    def test_a_job_cancelled_at_once_by_a_newer_push_is_not_a_wait(self):
        jobs = [self.job("pi", "pi-raspberrypi", 5), self.job("pi", "", 1, conclusion="cancelled", waited_hours=0.01)]
        self.assertEqual(cw.runner_health(jobs, NOW, 30)["pi"]["waiting"], 0)

    def test_hosted_labels_are_one_group(self):
        self.assertEqual(cw.runner_group(["ubuntu-latest"]), cw.HOSTED_GROUP)
        self.assertEqual(cw.runner_group(["self-hosted", "linux", "pi-gate"]), "pi-gate")


class CommentTest(unittest.TestCase):
    def test_stats(self):
        comments = [
            comment(1, cw.GATE_BOT, MERGED + "\n\n" + SKIP_NOTE),
            comment(2, cw.GATE_BOT, MERGED + "\n\nSkipped (the PC's runners didn't start them in 15 min, "
                                             "so the PC is probably off): `smoke`. They run when it's back."),
            comment(3, cw.GATE_BOT, MERGED),
            comment(3, "your-github-user", "@codex review"),
            comment(4, cw.GATE_BOT, "@codex review\n\nasked by the gate"),
            comment(4, cw.CODEX_BOT, "You have reached your Codex usage limits for code reviews."),
            comment(4, "ghgate", "<!-- claude-backup-review:v1 sha=abc verdict=clean -->\nok"),
            comment(5, "ghgate", "<!-- claude-backup-review:v1 sha=def verdict=issues -->\nhm"),
            comment(5, "someone", "please @codex review this"),   # not an ask: not at the start
        ]
        s = cw.gate_comment_stats(comments)
        self.assertEqual((s["merged"], s["skipped_prs"]), (3, 2))
        self.assertEqual(dict(s["skipped"]), {"smoke": 2, "helm": 1})
        self.assertEqual((s["asks"], s["ask_prs"], s["limit_prs"]), (2, 2, 1))
        self.assertEqual(s["backups"][("claude", "clean")], 1)

    def test_newest_verdict_wins(self):
        held = comment(7, cw.GATE_BOT, "@your-github-user **AI review gate: not merged.** this PR touches `.github/`.\n\nmore",
                       hours_ago=1)
        old = comment(7, cw.GATE_BOT, MERGED, hours_ago=5)
        verdict, reason, _ = cw.gate_verdict([old, held, comment(7, "your-github-user", "@your-github-user **AI review gate: not merged.** x")])
        self.assertEqual((verdict, reason), ("held", "this PR touches .github/."))
        self.assertEqual(cw.gate_verdict([comment(7, "your-github-user", "hi")])[0], "none")


class FakeGitHub:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, path):
        self.calls.append(path)
        for prefix, value in self.routes.items():
            if path.startswith(prefix):
                return value(path) if callable(value) else value
        raise RuntimeError(f"no route for {path}")


class MessageTest(unittest.TestCase):
    def fake(self):
        runs = [run(i, "Compose smoke test", "failure", 30 - i) for i in range(4)]
        runs.append(dict(run(99, "checks", None, 1), status="queued"))
        jobs = {"jobs": [{"labels": ["self-hosted", "linux", "pi"], "runner_name": "pi-raspberrypi",
                          "status": "completed", "conclusion": "success", "created_at": ts(hours_ago=1),
                          "started_at": ts(hours_ago=1)}]}

        def runs_for(path):
            day = path.split("created=")[1][:10]
            return {"workflow_runs": [r for r in runs if r["created_at"].startswith(day)]}

        pr = {"number": 12, "title": "Add a weekly CI health message to Telegram, from the Pi gate runner",
              "draft": False, "created_at": ts(days_ago=2)}
        return FakeGitHub({
            "repos/o/r/actions/runs?created=": runs_for,
            "repos/o/r/actions/runs/": jobs,
            "repos/o/r/pulls?state=open": [pr, dict(pr, number=13, draft=True)],
            "repos/o/r/issues/12/comments": [comment(12, cw.GATE_BOT, "@your-github-user **AI review gate: not merged.** "
                                                                     "the AI review is clean, but this PR needs your merge.")],
            "repos/o/r/issues/comments?since=": [comment(3, cw.GATE_BOT, MERGED + "\n\n" + SKIP_NOTE),
                                                 comment(3, "your-github-user", "@codex review")],
        })

    def test_message(self):
        gh = self.fake()
        with mock.patch.dict(os.environ, {"HOSTED_CI": "off", "CODEX_GITHUB": "off"}):
            text = cw.build_message(cw.collect(gh, "o/r", NOW), UTC)
        self.assertIn("Held now (1):\n- #12 Add a weekly CI health message to Telegram, from…: the AI review is clean", text)
        self.assertIn("Compose smoke test: its last 4 runs failed", text)
        self.assertIn("on 1 merged PR: smoke ×1, helm ×1", text)
        self.assertIn("Runners: all answered (pi).", text)
        self.assertIn("GitHub's own runners are off", text)
        self.assertIn("Codex: asked 1 time on 1 PR", text)
        self.assertIn("Codex on GitHub is off now", text)
        self.assertNotIn("#13", text)
        self.assertNotIn("Couldn't read", text)
        self.assertLess(len(text), 4000)
        # one runs query per day (the API lists at most 1000 runs per query), 8 days for a 7-day week
        self.assertEqual(sum(1 for c in gh.calls if "runs?created=" in c), 8)

    def test_a_failed_read_is_named_and_the_rest_still_reported(self):
        gh = self.fake()
        del gh.routes["repos/o/r/pulls?state=open"]
        text = cw.build_message(cw.collect(gh, "o/r", NOW), UTC)
        self.assertIn("Couldn't read: open PRs", text)
        self.assertIn("Compose smoke test", text)

    def test_dry_run_sends_nothing(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"REPO": "o/r", "DRY_RUN": "1", "TELEGRAM_BOT_TOKEN": "t",
                                             "TELEGRAM_CHAT_ID": "c", "GITHUB_STEP_SUMMARY": f"{d}/s"}), \
                mock.patch.object(cw, "gh", self.fake()), \
                mock.patch.object(cw.urllib.request, "urlopen") as urlopen, \
                mock.patch("builtins.print"):
            self.assertEqual(cw.main(), 0)
            self.assertIn("Weekly CI health", Path(f"{d}/s").read_text())
        urlopen.assert_not_called()


class GateHookTest(unittest.TestCase):
    """The hook install-pi-gate-runner.sh writes lets main's ci-weekly.yml run on schedule and by hand only."""

    def run_hook(self, wf, event):
        hook = GATE_INSTALLER.read_text().split("<<'HOOKEOF'\n", 1)[1].split("\nHOOKEOF", 1)[0]
        with tempfile.TemporaryDirectory() as d:
            ev = Path(d) / "ev.json"
            ev.write_text(json.dumps({"repository": {"default_branch": "main", "owner": {"login": "your-github-user"}}}))
            env = {"PATH": os.environ["PATH"], "GITHUB_REPOSITORY": "your-github-user/homelab-as-code",
                   "GITHUB_WORKFLOW_REF": f"your-github-user/homelab-as-code/.github/workflows/{wf}",
                   "GITHUB_EVENT_NAME": event, "GITHUB_EVENT_PATH": str(ev)}
            return subprocess.run(["bash", "-c", hook], env=env, capture_output=True, text=True).returncode

    def test_schedule_and_dispatch_from_main_only(self):
        self.assertEqual(self.run_hook("ci-weekly.yml@refs/heads/main", "schedule"), 0)
        self.assertEqual(self.run_hook("ci-weekly.yml@refs/heads/main", "workflow_dispatch"), 0)
        self.assertNotEqual(self.run_hook("ci-weekly.yml@refs/heads/feature", "workflow_dispatch"), 0)
        self.assertNotEqual(self.run_hook("ci-weekly.yml@refs/heads/main", "pull_request_target"), 0)

    def test_live_data_on_schedule_and_dispatch_from_main_only(self):
        self.assertEqual(self.run_hook("public-live-data.yml@refs/heads/main", "schedule"), 0)
        self.assertEqual(self.run_hook("public-live-data.yml@refs/heads/main", "workflow_dispatch"), 0)
        self.assertNotEqual(self.run_hook("public-live-data.yml@refs/heads/feature", "workflow_dispatch"), 0)
        self.assertNotEqual(self.run_hook("public-live-data.yml@refs/heads/main", "pull_request"), 0)


if __name__ == "__main__":
    unittest.main()
