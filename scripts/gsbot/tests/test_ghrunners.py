"""/ghr: runner list, a runner's latest job, the failed step's log, no secrets, no token leak on redirect."""
import email.message
import io
import os
import sys
import time
import unittest
import urllib.request
import urllib.response
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ghrunners as g  # noqa: E402


def iso(minutes_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


RUNNERS = [
    {"id": 1, "name": "pi-raspberrypi", "os": "Linux", "status": "online", "busy": False,
     "labels": [{"name": "self-hosted"}, {"name": "linux"}, {"name": "pi"}]},
    {"id": 2, "name": "pc-ci-GamingPC-1", "os": "Linux", "status": "offline", "busy": False,
     "labels": [{"name": "self-hosted"}, {"name": "pc-ci"}]},
    {"id": 3, "name": "pi-gate", "os": "Linux", "status": "online", "busy": True,
     "labels": [{"name": "self-hosted"}, {"name": "pi-gate"}]},
]

LOG = """﻿2026-12-14T19:06:18.5008887Z Current runner version: '2.338.2'
2026-12-14T19:06:21.3932487Z ##[group]Run actions/checkout@v7
2026-12-14T19:06:21.4023519Z ##[endgroup]
2026-12-14T19:06:25.3619616Z ##[group]Run python -m unittest discover -s scripts/tests -v
2026-12-14T19:06:25.3701713Z \x1b[36;1mpython -m unittest discover\x1b[0m
2026-12-14T19:06:25.3701714Z ##[endgroup]
2026-12-14T19:09:13.0418369Z ======================================================================
2026-12-14T19:09:13.0422328Z ERROR: test_ping (test_github_webhook.WebhookTest.test_ping)
2026-12-14T19:09:13.0422329Z   File "/home/ghrunner/actions-runner/_work/homelab-as-code/homelab-as-code/scripts/tests/test_x.py", line 3
2026-12-14T19:09:13.0422330Z TimeoutError: timed out
2026-12-14T19:09:13.0422331Z leaked: TELEGRAM_BOT_TOKEN=123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA and ghp_abcdefghijklmnopqrstuvwxyz0123
2026-12-14T19:09:13.0422332Z my-very-own-secret-value
2026-12-14T19:09:13.0565059Z FAILED (failures=1, errors=10, skipped=5)
2026-12-14T19:09:13.1268416Z ##[error]Process completed with exit code 1.
2026-12-14T19:09:13.2405722Z Post job cleanup.
"""


def job(jid, runner, minutes_ago, conclusion="success", status="completed", wf="checks", name="scripts", pr=None):
    j = {"id": jid, "run_id": jid * 10, "name": name, "workflow_name": wf, "runner_name": runner,
         "status": status, "conclusion": conclusion, "head_branch": "main",
         "started_at": iso(minutes_ago), "completed_at": iso(minutes_ago - 2) if status == "completed" else None,
         "html_url": f"https://github.com/o/r/actions/runs/{jid * 10}/job/{jid}", "event": "push",
         "run_title": "a change", "pr": pr,
         "steps": [{"number": 1, "name": "Set up job", "conclusion": "success"},
                   {"number": 4, "name": "unit tests", "conclusion": conclusion if conclusion == "failure" else "success"}]}
    return j


def data(jobs, runs=25):
    return {"runners": RUNNERS, "jobs": g._by_runner(jobs), "runs": runs, "t": time.time()}


def cbs(kb):
    return [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]


class ListScreen(unittest.TestCase):
    def test_states_and_last_job_per_runner(self):
        d = data([job(11, "pi-raspberrypi", 5, "failure", pr=250), job(10, "pi-raspberrypi", 60),
                  job(12, "pc-ci-GamingPC-1", 120)])
        text, kb = g.list_screen(d)
        self.assertIn("2/3 online · 1 busy", text)
        self.assertIn("🟢 <b>pi-raspberrypi</b> · idle", text)
        self.assertIn("⚪ <b>pc-ci-GamingPC-1</b> · offline", text)
        self.assertIn("🟠 <b>pi-gate</b> · busy", text)
        self.assertIn("❌ checks › scripts · PR #250 · 5 min ago", text)
        self.assertIn("no job in the last 25 runs", text)
        self.assertEqual(cbs(kb), ["gr:r:1", "gr:r:2", "gr:r:3", "gr:ls"])

    def test_no_runners(self):
        text, _ = g.list_screen({"runners": [], "jobs": {}, "runs": 0, "t": 0})
        self.assertIn("no self-hosted runners", text)

    def test_runs_without_a_runner_are_not_read(self):
        runs = [{"id": 1, "conclusion": "skipped", "status": "completed"},
                {"id": 2, "conclusion": "action_required", "status": "completed"},
                {"id": 3, "conclusion": None, "status": "queued"},
                {"id": 4, "conclusion": "failure", "status": "completed"},
                {"id": 5, "conclusion": None, "status": "in_progress"}]
        with mock.patch.object(g, "api", return_value={"workflow_runs": runs}):
            keep, more = g._useful_runs(1)
        self.assertEqual([r["id"] for r in keep], [4, 5])
        self.assertFalse(more)


class RunnerScreen(unittest.TestCase):
    def test_failed_job_shows_step_errors_and_tail_without_secrets(self):
        jobs = [job(11, "pi-raspberrypi", 5, "failure", wf="Pi checks"), job(10, "pi-raspberrypi", 60)]
        with mock.patch.dict(os.environ, {"OFFSITE_PASS": "my-very-own-secret-value"}):
            text, kb = g.runner_screen(RUNNERS[0], jobs, jobs[0], LOG)
        self.assertIn("❌ <b>Pi checks › scripts</b>: failure", text)
        self.assertIn("Failed step: <b>unit tests</b>", text)
        self.assertIn("ERROR: test_ping", text)
        self.assertIn("FAILED (failures=1, errors=10, skipped=5)", text)
        self.assertIn("❗ Process completed with exit code 1.", text)
        self.assertIn("scripts/tests/test_x.py", text)
        for bad in ("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "ghp_abc", "my-very-own-secret-value",
                    "/home/ghrunner", "\x1b", "Post job cleanup", "Current runner version"):
            self.assertNotIn(bad, text)
        self.assertLessEqual(len(text), 4096)
        self.assertIn("gr:f:11", cbs(kb))
        self.assertIn("gr:j:1:10", cbs(kb))
        self.assertIn("gr:lc", cbs(kb))
        self.assertTrue(all(len(c.encode()) <= 64 for c in cbs(kb)))

    def test_passed_job_has_no_log_part(self):
        jobs = [job(10, "pi-raspberrypi", 3)]
        text, kb = g.runner_screen(RUNNERS[0], jobs, jobs[0], None)
        self.assertIn("✅ <b>checks › scripts</b>: success", text)
        self.assertNotIn("<pre>", text)
        self.assertNotIn("gr:f:10", cbs(kb))

    def test_running_job(self):
        j = job(13, "pi-gate", 1, conclusion=None, status="in_progress")
        text, _ = g.runner_screen(RUNNERS[2], [j], j, None)
        self.assertIn("🔄", text)
        self.assertIn("running now", text)

    def test_huge_log_still_fits(self):
        big = "\n".join(f"2026-12-14T19:00:00Z ERROR: test_{i} " + "x" * 200 for i in range(3000))
        big = "2026-12-14T19:00:00Z ##[group]Run t\n" + big + "\n2026-12-14T19:00:00Z ##[error]exit 1\n"
        jobs = [job(11, "pi-raspberrypi", 5, "failure")]
        text, _ = g.runner_screen(RUNNERS[0], jobs, jobs[0], big)
        self.assertLessEqual(len(text), 4096)
        self.assertEqual(text.count("<pre>"), text.count("</pre>"))

    def test_no_job_anywhere(self):
        text, kb = g.runner_screen(RUNNERS[2], [], None, None, scanned=25)
        self.assertIn("No job on this runner", text)
        self.assertEqual(cbs(kb), ["gr:rr:3", "gr:lc"])

    def test_log_without_error_line_shows_the_end(self):
        title, lines = g.failed_section("2026-12-14T19:00:00Z a\n2026-12-14T19:00:01Z runner lost", "")
        self.assertEqual(lines[-1], "runner lost")
        self.assertEqual(title, "end of the log")


class Errors(unittest.TestCase):
    def test_no_token_explains_permissions(self):
        with mock.patch.object(g, "TOKEN", ""):
            text, kb = g.list_view(True)
        self.assertIn("needs a GitHub token", text)
        self.assertIn("Administration: Read-only", text)
        self.assertIn("Actions: Read-only", text)
        self.assertEqual(cbs(kb), ["gr:ls"])

    def test_refused_token_explains_permissions(self):
        with mock.patch.object(g, "scan", side_effect=g.GhError("perm", "HTTP 403 Resource not accessible")):
            text, _ = g.list_view(True)
        self.assertIn("refused", text)
        self.assertIn("Administration: Read-only", text)


class _FakeHTTPS(urllib.request.HTTPSHandler):
    """GitHub without a network: /logs answers 302 to a storage link; records what each call sent."""
    seen: list = []

    def https_open(self, req):
        _FakeHTTPS.seen.append((req.full_url, req.get_header("Authorization")))
        if req.full_url.endswith("/logs"):
            r = urllib.response.addinfourl(io.BytesIO(b""), email.message.Message(), req.full_url, 302)
            r.headers["Location"] = "https://blob.example/log.txt?sig=x"
        else:
            r = urllib.response.addinfourl(io.BytesIO(LOG.encode()), email.message.Message(), req.full_url, 200)
        r.msg = "fake"
        return r


class LogDownload(unittest.TestCase):
    def test_token_is_not_sent_to_the_log_host(self):
        real_build = urllib.request.build_opener
        _FakeHTTPS.seen = []

        def fake_urlopen(req, timeout=None):
            return real_build(_FakeHTTPS).open(req, timeout=timeout)

        with mock.patch.object(g, "TOKEN", "tok-123456"), \
             mock.patch("urllib.request.build_opener", lambda *h: real_build(*h, _FakeHTTPS)), \
             mock.patch("urllib.request.urlopen", fake_urlopen):
            text = g.job_log(42)
        self.assertIn("Process completed with exit code 1.", text)
        self.assertEqual(len(_FakeHTTPS.seen), 2, "the redirect must not be followed with the token")
        self.assertTrue(_FakeHTTPS.seen[0][0].endswith("/actions/jobs/42/logs"))
        self.assertEqual(_FakeHTTPS.seen[0][1], "Bearer tok-123456")
        self.assertEqual(_FakeHTTPS.seen[1], ("https://blob.example/log.txt?sig=x", None))

    def test_step_file_is_redacted(self):
        j = job(11, "pi-raspberrypi", 5, "failure")
        with mock.patch.object(g, "get_job", return_value=j), mock.patch.object(g, "job_log", return_value=LOG):
            data, name = g.step_file(11)
        text = data.decode()
        self.assertEqual(name, "pi-raspberrypi-11.txt")
        self.assertIn("ERROR: test_ping", text)
        self.assertNotIn("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", text)
        self.assertNotIn("ghp_abc", text)


class DeepSearch(unittest.TestCase):
    def test_runner_without_recent_job_is_searched_further_back(self):
        old = job(99, "pi-gate", 3000)
        runs = [{"id": i, "conclusion": "success", "status": "completed"} for i in range(40)]
        d = data([job(1, "pi-raspberrypi", 5)], runs=25)
        g._DEEP.clear()
        with mock.patch.object(g, "_useful_runs", return_value=(runs, False)), \
             mock.patch.object(g, "_read_jobs", side_effect=lambda rs: [old] if any(r["id"] == 30 for r in rs) else []) as rj:
            found = g.jobs_for("pi-gate", d)
            again = g.jobs_for("pi-gate", d)      # cached until the next scan
        self.assertEqual([j["id"] for j in found], [99])
        self.assertEqual(again, found)
        self.assertEqual(rj.call_count, 1)


if __name__ == "__main__":
    unittest.main()
