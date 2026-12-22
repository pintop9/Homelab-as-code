"""Tests for scripts/github_webhook.py: signature checks and request bodies.

Run: python3 -m unittest discover -s scripts/tests -v
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from ci_ports import local_server

SECRET = "test-secret-not-real"
os.environ["GITHUB_WEBHOOK_SECRET"] = SECRET
os.environ["GITHUB_WEBHOOK_REPOSITORY"] = "your-github-user/homelab-as-code"

_spec = importlib.util.spec_from_file_location(
    "github_webhook", Path(__file__).resolve().parents[1] / "github_webhook.py"
)
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)


def sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def push_body(ref: str = "refs/heads/main") -> bytes:
    return json.dumps(
        {"repository": {"full_name": "your-github-user/homelab-as-code"}, "ref": ref, "deleted": False}
    ).encode()


class ServerCase(unittest.TestCase):
    """The receiver on a loopback port, with deploys stubbed out (no tests of its own)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = local_server(ThreadingHTTPServer, hook.Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        hook._seen.clear()
        hook._pending.clear()
        self.addCleanup(hook._pending.clear)
        patcher = mock.patch.object(hook.Handler, "run_deploy", self.fake_deploy)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.deploys: list[str] = []
        self.deployed = threading.Event()

    def fake_deploy(self, delivery: str) -> None:  # stands in for Handler.run_deploy
        self.deploys.append(delivery)
        hook._deploy_lock.release()
        self.deployed.set()

    def wait_deploys(self) -> list[str]:
        self.deployed.wait(2)
        return self.deploys

    def post(self, body: bytes, headers: dict[str, str], chunked: bool = False):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        if chunked:
            conn.putrequest("POST", "/github")
            for k, v in headers.items():
                conn.putheader(k, v)
            conn.putheader("Transfer-Encoding", "chunked")
            conn.endheaders()
            mid = len(body) // 2
            for part in (body[:mid], body[mid:]):
                if part:
                    conn.send(b"%x\r\n" % len(part) + part + b"\r\n")
            conn.send(b"0\r\n\r\n")
        else:
            conn.request("POST", "/github", body=body, headers=headers)
        resp = conn.getresponse()
        text = resp.read().decode().strip()
        conn.close()
        return resp.status, text

    def headers(self, body: bytes, event: str = "push", delivery: str = "d1") -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": delivery,
            "X-Hub-Signature-256": sign(body),
        }


class WebhookTest(ServerCase):
    def test_signed_push_to_main_deploys(self) -> None:
        body = push_body()
        self.assertEqual(self.post(body, self.headers(body)), (202, "accepted"))
        self.assertEqual(self.wait_deploys(), ["d1"])

    def test_chunked_signed_push_deploys(self) -> None:
        body = push_body()
        status, text = self.post(body, self.headers(body, delivery="c1"), chunked=True)
        self.assertEqual((status, text), (202, "accepted"))
        self.assertEqual(self.wait_deploys(), ["c1"])

    def test_bad_signature_refused(self) -> None:
        body = push_body()
        h = self.headers(body)
        h["X-Hub-Signature-256"] = sign(body, "wrong-secret")
        self.assertEqual(self.post(body, h)[0], 401)
        self.assertEqual(self.deploys, [])

    def test_missing_signature_refused_chunked(self) -> None:
        body = push_body()
        h = self.headers(body)
        del h["X-Hub-Signature-256"]
        self.assertEqual(self.post(body, h, chunked=True)[0], 401)
        self.assertEqual(self.deploys, [])

    def test_ping_answers_pong(self) -> None:
        body = b'{"zen":"hi"}'
        self.assertEqual(self.post(body, self.headers(body, event="ping")), (200, "pong"))

    def test_other_branch_ignored(self) -> None:
        body = push_body("refs/heads/feature")
        self.assertEqual(self.post(body, self.headers(body))[0], 202)
        self.assertEqual(self.deploys, [])

    def test_duplicate_delivery_ignored(self) -> None:
        body = push_body()
        self.post(body, self.headers(body, delivery="dup"))
        self.wait_deploys()
        status, text = self.post(body, self.headers(body, delivery="dup"))
        self.assertEqual((status, text), (202, "duplicate delivery"))
        self.assertEqual(self.deploys, ["dup"])

    def test_oversized_chunked_body_refused(self) -> None:
        # Announce one chunk bigger than MAX_BODY: refused before any of it is read.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest("POST", "/github")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        conn.send(b"%x\r\n" % (hook.MAX_BODY + 1))
        self.assertEqual(conn.getresponse().status, 413)
        conn.close()

    def test_bad_chunk_size_refused(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest("POST", "/github")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        conn.send(b"zz\r\nhello\r\n0\r\n\r\n")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 400)
        conn.close()

    def test_other_paths_not_found(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/deploy", body=b"{}")
        self.assertEqual(conn.getresponse().status, 404)
        conn.close()


GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def sh(*args: str, cwd: Path) -> str:
    return subprocess.run(args, cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True).stdout.strip()


class BusyTest(ServerCase):
    """A push that lands while a deploy runs (two merges a minute apart) is queued, not refused."""

    def setUp(self) -> None:
        super().setUp()
        self.assertTrue(hook._deploy_lock.acquire(blocking=False))   # a deploy is running
        self.addCleanup(lambda: hook._deploy_lock.locked() and hook._deploy_lock.release())

    def test_push_while_deploying_is_queued(self) -> None:
        body = push_body()
        status, text = self.post(body, self.headers(body, delivery="d2"))
        self.assertEqual(status, 202)
        self.assertIn("queued", text)
        self.assertEqual(self.deploys, [])
        self.assertEqual(hook._pending, ["d2"])
        status, text = self.post(body, self.headers(body, delivery="d2"))   # GitHub's retry
        self.assertEqual((status, text), (202, "duplicate delivery"))

    def test_running_deploy_runs_the_queued_one_then_releases(self) -> None:
        body = push_body()
        for d in ("d2", "d3"):                     # two more merges: one more deploy is enough
            self.assertEqual(self.post(body, self.headers(body, delivery=d))[0], 202)
        runs: list[str] = []
        with mock.patch.object(hook, "run_deploy_script", side_effect=lambda r: runs.append(r) or 0):
            hook.finish_deploys()
        self.assertEqual(len(runs), 1)
        self.assertIn("d3", runs[0])
        self.assertEqual(hook._pending, [])
        self.assertFalse(hook._deploy_lock.locked())

    def test_nothing_queued_just_releases(self) -> None:
        with mock.patch.object(hook, "run_deploy_script") as run:
            hook.finish_deploys()
        run.assert_not_called()
        self.assertFalse(hook._deploy_lock.locked())

    def test_webhook_deploy_runs_what_came_in_meanwhile(self) -> None:
        runs: list[str] = []

        def deploy(reason: str) -> int:
            runs.append(reason)
            if len(runs) == 1:                     # a push lands during the first deploy
                body = push_body()
                self.assertEqual(self.post(body, self.headers(body, delivery="d2"))[0], 202)
            return 0

        with mock.patch.object(hook, "run_deploy_script", side_effect=deploy):
            self.real_run_deploy(mock.Mock(), "d1")
        self.assertEqual(len(runs), 2)
        self.assertIn("d1", runs[0])
        self.assertIn("d2", runs[1])
        self.assertFalse(hook._deploy_lock.locked())

    def test_crashing_queued_deploy_still_releases(self) -> None:
        hook._pending[:] = ["d2"]
        with mock.patch.object(hook, "run_deploy_script", side_effect=RuntimeError("boom")), \
                self.assertLogs(level="ERROR"):
            hook.finish_deploys()
        self.assertFalse(hook._deploy_lock.locked())

    real_run_deploy = staticmethod(hook.Handler.run_deploy)


class FallbackDueTest(unittest.TestCase):
    def test_nothing_to_do_when_up_to_date_or_offline(self) -> None:
        self.assertFalse(hook.fallback_due("a" * 40, "a" * 40, None, 0))
        self.assertFalse(hook.fallback_due("", "a" * 40, None, 0))

    def test_behind_deploys(self) -> None:
        self.assertTrue(hook.fallback_due("b" * 40, "a" * 40, None, 0))

    def test_failed_commit_waits_an_hour(self) -> None:
        failure = ("b" * 40, 1000.0)
        self.assertFalse(hook.fallback_due("b" * 40, "a" * 40, failure, 1000 + 60))
        self.assertTrue(hook.fallback_due("b" * 40, "a" * 40, failure, 1000 + hook.FAILED_RETRY_SECONDS + 1))
        # a newer commit on main is tried at once
        self.assertTrue(hook.fallback_due("c" * 40, "a" * 40, failure, 1000 + 60))


@unittest.skipUnless(shutil.which("git"), "needs git")
class FallbackCheckTest(unittest.TestCase):
    """fallback_check() against a real clone whose origin is a local bare repo."""

    def setUp(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.origin, self.work, self.pi = tmp / "origin.git", tmp / "work", tmp / "pi"
        sh("git", "init", "-q", "--bare", "-b", "main", str(self.origin), cwd=tmp)
        sh("git", "clone", "-q", str(self.origin), str(self.work), cwd=tmp)
        sh("git", "checkout", "-q", "-b", "main", cwd=self.work)
        self.commit("one")
        sh("git", "clone", "-q", str(self.origin), str(self.pi), cwd=tmp)
        self.marker = tmp / "deploys"
        deploy = tmp / "pi-deploy.sh"   # stands in for scripts/pi-deploy.sh: count runs, fast-forward
        deploy.write_text(f'echo run >> "{self.marker}"\n'
                          '{ git fetch -q origin main && git merge -q --ff-only FETCH_HEAD; } >/dev/null 2>&1\n'
                          'exit "${FAKE_DEPLOY_EXIT:-0}"\n')
        for name, value in (("REPO", self.pi), ("DEPLOY", deploy)):
            patcher = mock.patch.object(hook, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {k: v for k, v in GIT_ENV.items() if k.startswith("GIT_")})
        env.start()
        self.addCleanup(env.stop)
        hook._last_failure.clear()
        self.addCleanup(hook._last_failure.clear)

    def commit(self, name: str) -> None:
        (self.work / name).write_text(name)
        sh("git", "add", name, cwd=self.work)
        sh("git", "commit", "-q", "-m", name, cwd=self.work)
        sh("git", "push", "-q", "origin", "main", cwd=self.work)

    def runs(self) -> int:
        return len(self.marker.read_text().splitlines()) if self.marker.exists() else 0

    def test_up_to_date_does_nothing(self) -> None:
        self.assertFalse(hook.fallback_check())
        self.assertEqual(self.runs(), 0)

    def test_missed_push_is_deployed_once(self) -> None:
        self.commit("two")                       # pushed, but no webhook reached the Pi
        self.assertTrue(hook.fallback_check())
        self.assertEqual(self.runs(), 1)
        self.assertEqual(sh("git", "rev-parse", "HEAD", cwd=self.pi), sh("git", "rev-parse", "HEAD", cwd=self.work))
        self.assertFalse(hook.fallback_check())  # caught up: no second run
        self.assertEqual(self.runs(), 1)

    def test_pi_ahead_of_main_is_left_alone(self) -> None:
        (self.pi / "local").write_text("x")
        sh("git", "add", "local", cwd=self.pi)
        sh("git", "commit", "-q", "-m", "local", cwd=self.pi)
        self.assertFalse(hook.fallback_check())
        self.assertEqual(self.runs(), 0)

    def test_failed_deploy_is_not_retried_every_round(self) -> None:
        self.commit("two")
        with mock.patch.dict(os.environ, {"FAKE_DEPLOY_EXIT": "1"}):
            (self.pi / "two").write_text("local edit blocks the merge")   # like pi-deploy's refusal
            self.assertTrue(hook.fallback_check())
            self.assertFalse(hook.fallback_check())   # same commit, within the hour: skipped
        self.assertEqual(self.runs(), 1)
        self.commit("three")                          # a new commit is tried at once
        self.assertTrue(hook.fallback_check())
        self.assertEqual(self.runs(), 2)

    def test_busy_lock_skips_the_round(self) -> None:
        self.commit("two")
        self.assertTrue(hook._deploy_lock.acquire(blocking=False))
        try:
            self.assertFalse(hook.fallback_check())
        finally:
            hook._deploy_lock.release()
        self.assertEqual(self.runs(), 0)

    def test_push_during_fallback_deploy_runs_after_it(self) -> None:
        self.commit("two")
        real = hook.run_deploy_script
        calls: list[str] = []

        def deploy(reason: str) -> int:
            calls.append(reason)
            if len(calls) == 1:
                self.commit("three")                 # merged while the fallback deploy runs
                with hook._seen_lock:
                    hook._pending[:] = ["d9"]        # what the webhook does when the lock is held
            return real(reason)

        with mock.patch.object(hook, "run_deploy_script", side_effect=deploy):
            self.assertTrue(hook.fallback_check())
        self.assertEqual(len(calls), 2)
        self.assertEqual(sh("git", "rev-parse", "HEAD", cwd=self.pi), sh("git", "rev-parse", "HEAD", cwd=self.work))
        self.assertFalse(hook._deploy_lock.locked())

    def test_offline_does_nothing(self) -> None:
        sh("git", "remote", "set-url", "origin", str(self.origin) + "-missing", cwd=self.pi)
        self.assertFalse(hook.fallback_check())
        self.assertEqual(self.runs(), 0)


if __name__ == "__main__":
    unittest.main()
