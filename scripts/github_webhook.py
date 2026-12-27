#!/usr/bin/env python3
"""Authenticated GitHub push receiver for the Raspberry Pi deploy hook.

A signed push to main runs scripts/pi-deploy.sh within seconds. The same process is also the
self-healing fallback: every PI_DEPLOY_FALLBACK_SECONDS (default 300, 0 turns it off) it asks
GitHub for main's commit with one `git ls-remote` and runs the deploy only when the Pi is behind,
for example after a missed webhook or a power cut. Both paths share one lock, so two deploys
never overlap, and a commit whose deploy failed is retried at most once an hour (a deploy that only
couldn't reach GitHub, exit 4, is retried at the next check instead). A push that arrives
while a deploy runs is accepted and queued: one more deploy runs as soon as the current one ends
(several queued pushes need only one, since pi-deploy.sh pulls main's newest commit). A deploy that
runs longer than PI_DEPLOY_MAX_SECONDS (default 2700) is stopped with everything it started and counts
as failed, so a hang can't hold up later pushes.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import signal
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
# pi-deploy.sh exits with this when its download from GitHub failed or timed out: nothing was
# changed and the cause is the line, so the next fallback round tries again
UNREACHABLE_EXIT = 4
# the longest a deploy may take (they take 2 minutes at most), and how long a stopped one gets to end
# by itself before it's killed
MAX_SECONDS = int(os.environ.get("PI_DEPLOY_MAX_SECONDS", "2700") or 0)
if MAX_SECONDS <= 0:
    MAX_SECONDS = 2700
STOP_GRACE = 20
OVERRUN_EXIT = 124
_seen_lock = threading.Lock()
_deploy_lock = threading.Lock()
_seen: set[str] = set()
# delivery that arrived while a deploy ran (guarded by _seen_lock); at most one is kept
_pending: list[str] = []
# (commit or "" when not known yet, time, seconds to wait before retrying) of the last deploy that failed
_last_failure: list[tuple] = []
# where scripts/pi-deploy.sh notes the last commit it fully applied (the same rule as its STATE_DIR)
APPLIED_FILE = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "pi-deploy-applied"
# the commit whose deploy looked unfinished at the last fallback round, and the last one finished here
_unfinished_seen: list[str] = []
_resumed: list[str] = []


def session_pids(sid: int) -> list[int]:
    """Every running process of session sid, its leader first."""
    pids = []
    for f in Path("/proc").glob("[0-9]*/stat"):
        try:
            state, _ppid, _pgrp, session = f.read_text(errors="replace").rpartition(")")[2].split()[:4]
        except (OSError, ValueError):
            continue
        if int(session) == sid and state not in ("Z", "X"):
            pids.append(int(f.parent.name))
    return sorted(pids, key=lambda p: (p != sid, p))


def stop_session(sid: int) -> bool:
    """End all of session sid: TERM, then KILL after STOP_GRACE. By session, not by process group:
    `timeout` in pi-deploy.sh gives its command a group of its own. False if something is left."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + STOP_GRACE
        sent: set[int] = set()
        while pids := session_pids(sid):
            if time.monotonic() >= deadline:
                break
            for pid in pids:
                if pid not in sent:
                    sent.add(pid)
                    try:
                        os.kill(pid, sig)
                    except OSError:
                        pass  # gone meanwhile, or root's (sudo)
            time.sleep(0.1)
        else:
            return True
    return False


def notify_failure(text: str) -> None:
    """Telegram to the owner with the bot's own .env, like fail() in pi-deploy.sh: the same failure
    once, and again after 6 h. It shares that script's note, so its "works again" follows."""
    note = APPLIED_FILE.with_name("pi-deploy-last-error")
    sig = hashlib.md5(text.encode()).hexdigest()[:16]
    try:
        last = note.read_text().split()
        if last[0] == sig and time.time() - int(last[1]) <= 21600:
            return
    except (OSError, ValueError, IndexError):
        pass
    try:
        env: dict[str, str] = {}
        for line in (REPO / "scripts" / "gsbot" / ".env").read_text().splitlines():
            key, _, value = line.partition("=")
            env.setdefault(key, value.strip(" \"'\r"))
        token, chat = env.get("TELEGRAM_BOT_TOKEN"), env.get("TELEGRAM_ALLOWED_USER_ID")
        if token and chat:
            subprocess.run(["curl", "-s", "-m", "15", f"https://api.telegram.org/bot{token}/sendMessage",
                            "--data-urlencode", f"chat_id={chat}", "--data-urlencode", f"text={text}"],
                           stdout=subprocess.DEVNULL, timeout=30, check=False)
        note.write_text(f"{sig} {int(time.time())}\n")
    except (OSError, subprocess.SubprocessError) as e:
        # never the exception itself: a timeout's text has the command, and the token with it
        logging.warning("couldn't tell the owner on Telegram (%s)", type(e).__name__)


def run_deploy_script(reason: str) -> int:
    """Run pi-deploy.sh once. The caller holds _deploy_lock. Returns its exit code."""
    logging.info("%s: starting deploy", reason)
    overran = False
    try:
        proc = subprocess.Popen(
            ["/bin/bash", str(DEPLOY)],
            cwd=REPO,
            env={**os.environ, "PI_REPO_DIR": str(REPO)},
            start_new_session=True,
        )
        try:
            code = proc.wait(timeout=MAX_SECONDS)
        except subprocess.TimeoutExpired:
            overran, code = True, OVERRUN_EXIT
            logging.error("%s: deploy still running after %ss, stopping it", reason, MAX_SECONDS)
            if not stop_session(proc.pid):
                logging.error("%s: part of the deploy couldn't be stopped", reason)
            proc.poll()
    except Exception:
        logging.exception("%s: deploy failed to start", reason)
        code = -1
    logging.info("%s: deploy exited %s", reason, code)
    _last_failure.clear()
    if code != 0:
        _last_failure.append(("", time.time(), 0 if code == UNREACHABLE_EXIT else FAILED_RETRY_SECONDS))
    if overran:
        notify_failure(f"🚀❌ Pi auto-update failed: the deploy hung, so it was stopped after {MAX_SECONDS // 60} min. "
                       "It's tried again within about an hour, or on the next push.\n"
                       "Log: journalctl -u pi-github-webhook -n 50")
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


def deploy_running() -> bool:
    """Is a pi-deploy.sh running, started by hand or by the bot?"""
    for f in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            args = f.read_bytes().split(b"\0")
        except OSError:
            continue
        if any(a.endswith(b"pi-deploy.sh") for a in args[:3]):
            return True
    return False


def unfinished_deploy(head: str) -> bool:
    """The code is at head, but pi-deploy.sh never noted head as applied: it was cut off after its pull.
    On 2026-12-25 the Pi lost power during a deploy. The code was already at main, so every round said
    "up to date", and the new container was never created. A Pi with no note yet is left alone."""
    try:
        applied = APPLIED_FILE.read_text().strip()
    except (OSError, UnicodeDecodeError):
        return False
    if len(applied) != 40 or applied == head:
        return False
    try:
        return git("merge-base", "--is-ancestor", applied, head).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def resume_due(remote: str, head: str) -> bool:
    """Finish a cut-off deploy of head now? Only once it looked unfinished two rounds in a row (one started
    by hand is unfinished while it runs), with none running, and once per commit: a deploy that ends
    well but can't write its note must not run again every round."""
    if remote != head or head in _resumed or not unfinished_deploy(head):
        _unfinished_seen.clear()
        return False
    if _unfinished_seen != [head]:
        _unfinished_seen[:] = [head]
        return False
    return not deploy_running()


def fallback_due(remote: str, head: str, failure: tuple | None, now: float) -> bool:
    """Should the fallback deploy now? Pure, so it is easy to test.
    failure is (commit, when) or (commit, when, seconds to wait); without the third, an hour."""
    if not remote or remote == head:
        return False
    wait = failure[2] if failure and len(failure) > 2 else FAILED_RETRY_SECONDS
    if failure and failure[0] == remote and now - failure[1] < wait:
        return False
    return True


def fallback_check() -> bool:
    """One fallback round: deploy if the Pi is behind GitHub's main, or if the deploy of the commit it is
    on was cut off (see unfinished_deploy). Returns True if it deployed."""
    remote = remote_main()
    if not remote:
        return False
    try:
        head = git("rev-parse", "HEAD").stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    if _last_failure and not _last_failure[0][0]:
        # a deploy just failed: it was for the commit main is on now
        _last_failure[0] = (remote, *_last_failure[0][1:])
    failure = _last_failure[0] if _last_failure else None
    if remote == head:
        # "" as the Pi's commit: a failure of this commit still waits its hour, the rest is resume_due's
        if not resume_due(remote, head) or not fallback_due(remote, "", failure, time.time()):
            return False
        reason = f"fallback check: the deploy of {head[:7]} was cut off, finishing it"
    elif not fallback_due(remote, head, failure, time.time()) or local_has(remote):
        return False
    else:
        reason = f"fallback check: Pi at {head[:7]}, GitHub main at {remote[:7]}"
    if not _deploy_lock.acquire(blocking=False):
        return False  # a webhook deploy is running; it brings the same commit
    try:
        if run_deploy_script(reason) == 0 and remote == head:
            _resumed[:] = [head]
        if _last_failure:
            _last_failure[0] = (remote, *_last_failure[0][1:])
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
