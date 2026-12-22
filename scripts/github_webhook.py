#!/usr/bin/env python3
"""Authenticated GitHub push receiver for the Raspberry Pi deploy hook.

A signed push to main runs scripts/pi-deploy.sh within seconds. The same process is also the
self-healing fallback: every PI_DEPLOY_FALLBACK_SECONDS (default 300, 0 turns it off) it asks
GitHub for main's commit with one `git ls-remote` and runs the deploy only when the Pi is behind,
for example after a missed webhook or a power cut. Both paths share one lock, so two deploys
never overlap, and a commit whose deploy failed is retried at most once an hour. A push that arrives
while a deploy runs is accepted and queued: one more deploy runs as soon as the current one ends
(several queued pushes need only one, since pi-deploy.sh pulls main's newest commit).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(os.environ.get("PI_REPO_DIR", Path(__file__).resolve().parents[1])).resolve()
SECRET = os.environ.get("GITHUB_WEBHOOK_SECRET", "").encode()
EXPECTED_REPO = os.environ.get("GITHUB_WEBHOOK_REPOSITORY", "your-github-user/homelab-as-code")
DEPLOY = REPO / "scripts" / "pi-deploy.sh"
MAX_BODY = 1024 * 1024
FALLBACK_SECONDS = int(os.environ.get("PI_DEPLOY_FALLBACK_SECONDS", "300") or 0)
FAILED_RETRY_SECONDS = 3600
_seen_lock = threading.Lock()
_deploy_lock = threading.Lock()
_seen: set[str] = set()
# delivery that arrived while a deploy ran (guarded by _seen_lock); at most one is kept
_pending: list[str] = []
# (commit or "" when not known yet, time) of the last deploy that failed
_last_failure: list[tuple[str, float]] = []


def run_deploy_script(reason: str) -> int:
    """Run pi-deploy.sh once. The caller holds _deploy_lock. Returns its exit code."""
    logging.info("%s: starting deploy", reason)
    try:
        result = subprocess.run(
            ["/bin/bash", str(DEPLOY)],
            cwd=REPO,
            env={**os.environ, "PI_REPO_DIR": str(REPO)},
            check=False,
        )
        code = result.returncode
    except Exception:
        logging.exception("%s: deploy failed to start", reason)
        code = -1
    logging.info("%s: deploy exited %s", reason, code)
    _last_failure.clear()
    if code != 0:
        _last_failure.append(("", time.time()))
    return code


def finish_deploys() -> None:
    """Called by whoever holds _deploy_lock once its deploy ends: run the queued deploy, if a push
    came in meanwhile, then release the lock. The check and the release happen under _seen_lock, so a
    push either sees the lock held (and queues) or takes the lock itself: none is dropped."""
    while True:
        with _seen_lock:
            if not _pending:
                _deploy_lock.release()
                return
            delivery = _pending.pop()
            _pending.clear()
        try:
            run_deploy_script(f"GitHub delivery {delivery} (queued behind the last deploy)")
        except Exception:  # never leave the lock held
            logging.exception("queued deploy failed")


def git(*args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(REPO), *args],
        capture_output=True, text=True, timeout=timeout, check=False,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )


def remote_main() -> str:
    """main's commit on GitHub, or "" when it can't be read (offline, GitHub down)."""
    try:
        out = git("ls-remote", "--quiet", "origin", "refs/heads/main")
    except (OSError, subprocess.SubprocessError):
        return ""
    words = out.stdout.split()
    return words[0] if out.returncode == 0 and words and len(words[0]) == 40 else ""


def local_has(commit: str) -> bool:
    """True when the checkout already contains commit (same, or the Pi is ahead of it)."""
    try:
        return git("merge-base", "--is-ancestor", commit, "HEAD").returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def fallback_due(remote: str, head: str, failure: tuple[str, float] | None, now: float) -> bool:
    """Should the fallback deploy now? Pure, so it is easy to test."""
    if not remote or remote == head:
        return False
    if failure and failure[0] == remote and now - failure[1] < FAILED_RETRY_SECONDS:
        return False
    return True


def fallback_check() -> bool:
    """One fallback round: deploy if the Pi is behind GitHub's main. Returns True if it deployed."""
    remote = remote_main()
    if not remote:
        return False
    try:
        head = git("rev-parse", "HEAD").stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    if _last_failure and not _last_failure[0][0]:
        # a deploy just failed: it was for the commit main is on now
        _last_failure[0] = (remote, _last_failure[0][1])
    failure = _last_failure[0] if _last_failure else None
    if not fallback_due(remote, head, failure, time.time()) or local_has(remote):
        return False
    if not _deploy_lock.acquire(blocking=False):
        return False  # a webhook deploy is running; it brings the same commit
    try:
        run_deploy_script(f"fallback check: Pi at {head[:7]}, GitHub main at {remote[:7]}")
        if _last_failure:
            _last_failure[0] = (remote, _last_failure[0][1])
    finally:
        finish_deploys()
    return True


def fallback_loop(interval: int) -> None:
    time.sleep(min(60, interval))  # soon after boot: catch up on anything missed while off
    while True:
        try:
            fallback_check()
        except Exception:  # never let the fallback take the receiver down
            logging.exception("fallback check failed")
        time.sleep(interval)


class Handler(BaseHTTPRequestHandler):
    server_version = "PiGitHubWebhook/1.0"

    def respond(self, status: int, message: str) -> None:
        body = (message + "\n").encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path != "/health":
            self.respond(404, "not found")
            return
        self.respond(200, "ok")

    def do_POST(self) -> None:
        if self.path != "/github":
            self.respond(404, "not found")
            return
        if not SECRET:
            self.respond(503, "webhook secret is not configured")
            return
        body = self.read_body()
        if body is None:
            return
        supplied = self.headers.get("X-Hub-Signature-256", "")
        expected = "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(supplied, expected):
            self.respond(401, "invalid signature")
            return
        event = self.headers.get("X-GitHub-Event", "")
        if event == "ping":
            self.respond(200, "pong")
            return
        if event != "push":
            self.respond(202, "ignored event")
            return
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.respond(400, "invalid JSON")
            return
        if payload.get("repository", {}).get("full_name") != EXPECTED_REPO:
            self.respond(403, "unexpected repository")
            return
        if payload.get("ref") != "refs/heads/main" or payload.get("deleted"):
            self.respond(202, "ignored: not a push to main")
            return
        delivery = self.headers.get("X-GitHub-Delivery", "")
        if not delivery:
            self.respond(400, "missing delivery id")
            return
        with _seen_lock:
            if delivery in _seen:
                self.respond(202, "duplicate delivery")
                return
            busy = not _deploy_lock.acquire(blocking=False)
            if busy:
                # a deploy is running and may have pulled main before this push: run once more after it
                _pending[:] = [delivery]
            if len(_seen) > 2048:
                _seen.clear()
            _seen.add(delivery)
        if busy:
            self.respond(202, "queued: deploys as soon as the running deploy ends")
            return
        self.respond(202, "accepted")
        threading.Thread(target=self.run_deploy, args=(delivery,), daemon=True).start()

    def read_body(self) -> bytes | None:
        """Read the request body, sized or chunked, refusing anything over MAX_BODY.

        Through a Cloudflare Tunnel the request can arrive chunked with no
        Content-Length, so both forms are accepted. On error a response is sent
        and None is returned.
        """
        encoding = self.headers.get("Transfer-Encoding", "").strip().lower()
        if encoding:
            if encoding != "chunked":
                self.respond(400, "unsupported transfer encoding")
                return None
            try:
                body = self.read_chunked()
            except ValueError:
                self.respond(400, "invalid chunked body")
                return None
            if body is None or not body:
                self.respond(413, "invalid payload size")
                return None
            return body
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.respond(400, "invalid content length")
            return None
        if length <= 0 or length > MAX_BODY:
            self.respond(413, "invalid payload size")
            return None
        return self.rfile.read(length)

    def read_chunked(self) -> bytes | None:
        """Return the de-chunked body, or None if it would exceed MAX_BODY."""
        parts: list[bytes] = []
        total = 0
        while True:
            line = self.rfile.readline(1024)
            if not line.endswith(b"\n"):
                raise ValueError("chunk size line too long or truncated")
            size = int(line.split(b";", 1)[0].strip(), 16)
            if size < 0:
                raise ValueError("negative chunk size")
            if size == 0:
                # Skip optional trailers up to the blank line.
                for _ in range(32):
                    trailer = self.rfile.readline(1024)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                else:
                    raise ValueError("too many trailers")
                return b"".join(parts)
            total += size
            if total > MAX_BODY:
                return None
            chunk = self.rfile.read(size)
            if len(chunk) != size or self.rfile.read(2) not in (b"\r\n",):
                raise ValueError("truncated chunk")
            parts.append(chunk)

    def run_deploy(self, delivery: str) -> None:
        try:
            run_deploy_script(f"GitHub delivery {delivery}")
        finally:
            finish_deploys()

    def log_message(self, fmt: str, *args: object) -> None:
        logging.info("%s - %s", self.address_string(), fmt % args)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not SECRET:
        raise SystemExit("GITHUB_WEBHOOK_SECRET must be configured")
    host = os.environ.get("GITHUB_WEBHOOK_HOST", "127.0.0.1")
    port = int(os.environ.get("GITHUB_WEBHOOK_PORT", "8766"))
    if not DEPLOY.is_file():
        raise SystemExit(f"deploy script not found: {DEPLOY}")
    logging.info("Listening on %s:%s for %s pushes", host, port, EXPECTED_REPO)
    if FALLBACK_SECONDS > 0:
        logging.info("Fallback: checking GitHub's main every %ss", FALLBACK_SECONDS)
        threading.Thread(target=fallback_loop, args=(FALLBACK_SECONDS,), daemon=True).start()
    ThreadingHTTPServer((host, port), Handler).serve_forever()
