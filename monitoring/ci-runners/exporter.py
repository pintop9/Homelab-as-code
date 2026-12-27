#!/usr/bin/env python3
"""The repo's CI runners and jobs, as Prometheus metrics for the "CI runners" dashboard.

Reads GitHub's API (read only): the self-hosted runners (online, busy) and the workflow runs of
the last WINDOW_HOURS with their jobs (which runner took each job, how long it waited, how long it
ran, how it ended). A background loop asks GitHub every POLL_SECONDS; a scrape only reads what the
last round found, so VictoriaMetrics never waits on GitHub. Standard library only.

API cost: the runner list and the run list are asked with ETags (an unchanged answer is free).
A finished run's jobs are read once and kept; only runs still going are read again each round.
About 2-6 calls a minute when CI is busy, out of the token's 5000 an hour (shared with /ghr).
When fewer than LOW_RATE calls are left it waits twice as long between rounds.

Token: the bot's own, read from its env file (its folder is mounted read-only): GHR_GITHUB_TOKEN, or
GITHUB_TOKEN when that isn't set, the same as /ghr. Only those two lines are used; the file is
read again each round, so a new token works without a restart. CI_RUNNERS_TOKEN in the
environment wins over the file. The token is never printed, logged or put in a metric.
It needs, for this repo: Administration read-only (runner list) and Actions read-only (runs, jobs).

  TOKEN_FILE      the bot's env file inside the container (default /run/gsbot/.env)
  CI_RUNNERS_REPO owner/repo (default: GSBOT_GITHUB_REPO from that file, else your-github-user/homelab-as-code)
  POLL_SECONDS    seconds between rounds (default 60, at least 30)
  WINDOW_HOURS    how far back jobs are counted (default 24)
  MAX_PAGES       pages of 100 runs read per round at most (default 5)
  MAX_JOB_READS   runs whose jobs are read per round at most (default 60)
  LISTEN          address:port (default 0.0.0.0:9102; compose publishes it on 127.0.0.1 only)
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _int(name: str, default: int, low: int = 1) -> int:
    try:
        return max(low, int(os.environ.get(name, default)))
    except ValueError:
        return default


API = "https://api.github.com"
TOKEN_FILE = os.environ.get("TOKEN_FILE", "/run/gsbot/.env")
POLL_SECONDS = _int("POLL_SECONDS", 60, 30)
WINDOW_HOURS = _int("WINDOW_HOURS", 24)
MAX_PAGES = _int("MAX_PAGES", 5)
MAX_JOB_READS = _int("MAX_JOB_READS", 60)   # runs whose jobs are read per round (the first fill spreads out)
LOW_RATE = 500
TIMEOUT = 20
HOSTED = "github-hosted"
WAITING = {"queued", "pending", "waiting", "requested"}
UNFINISHED_RUNS = ("queued", "in_progress", "waiting")      # also read outside the window
# labels every self-hosted runner has: left out of the label list shown for a queued job
DEFAULT_LABELS = {"self-hosted"}

# name → (type, help). The dashboard test checks every pi_ci_* it uses is here.
METRICS = {
    "pi_ci_up": ("gauge", "1 if the last round read the runs from GitHub"),
    "pi_ci_token_set": ("gauge", "1 if a GitHub token was found"),
    "pi_ci_runners_readable": ("gauge", "1 if the token may read the runner list (Administration: read)"),
    "pi_ci_api_rate_remaining": ("gauge", "GitHub API calls left this hour for the token"),
    "pi_ci_api_requests_total": ("counter", "Calls made to GitHub, by answer code"),
    "pi_ci_last_poll_timestamp_seconds": ("gauge", "When the last round ended"),
    "pi_ci_poll_seconds": ("gauge", "How long the last round took"),
    "pi_ci_window_hours": ("gauge", "How far back the window_* numbers look"),
    "pi_ci_runner_online": ("gauge", "1 if the self-hosted runner is connected to GitHub"),
    "pi_ci_runner_busy": ("gauge", "1 if the runner is running a job now"),
    "pi_ci_runner_info": ("gauge", "1 per runner, with its labels"),
    "pi_ci_jobs_waiting": ("gauge", "Jobs waiting for a runner now, by the labels they ask for"),
    "pi_ci_job_wait_oldest_seconds": ("gauge", "How long the oldest waiting job has waited"),
    "pi_ci_jobs_running": ("gauge", "Jobs running now, by runner and workflow"),
    "pi_ci_window_jobs": ("gauge", "Finished jobs in the window, by runner, workflow and result"),
    "pi_ci_window_job_seconds": ("gauge", "Job run time in the window (avg, p90, max)"),
    "pi_ci_window_wait_seconds": ("gauge", "Wait for a runner in the window (avg, p90, max)"),
    "pi_ci_last_job_timestamp_seconds": ("gauge", "When the newest job of each runner/workflow/job ended"),
}


# =============================================================
# 🔐 the token: two keys of the bot's env file, nothing else
# =============================================================
def parse_env(text: str, keys: tuple[str, ...]) -> dict[str, str]:
    """{key: value} for the wanted keys of a KEY=value file (export, quotes and comments allowed)."""
    out = {}
    for ln in text.splitlines():
        m = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", ln)
        if not m or m.group(1) not in keys:
            continue
        v = m.group(2)
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        else:
            v = re.sub(r"\s+#.*$", "", v)
        if v:
            out[m.group(1)] = v
    return out


def settings() -> tuple[str, str]:
    """(token, repo). Token: CI_RUNNERS_TOKEN, else GHR_GITHUB_TOKEN, else GITHUB_TOKEN from the file."""
    found: dict[str, str] = {}
    try:
        with open(TOKEN_FILE, encoding="utf-8", errors="replace") as f:
            found = parse_env(f.read(), ("GHR_GITHUB_TOKEN", "GITHUB_TOKEN", "GSBOT_GITHUB_REPO"))
    except OSError:
        pass
    token = (os.environ.get("CI_RUNNERS_TOKEN", "").strip()
             or found.get("GHR_GITHUB_TOKEN", "") or found.get("GITHUB_TOKEN", ""))
    repo = (os.environ.get("CI_RUNNERS_REPO", "").strip() or found.get("GSBOT_GITHUB_REPO", "")
            or "your-github-user/homelab-as-code")
    return token, repo


# =============================================================
# 🌐 GitHub, with ETags
# =============================================================
class GitHub:
    def __init__(self, token: str):
        self.token = token
        self.etags: dict[str, tuple[str, object]] = {}   # url → (etag, last body)
        self.rate_remaining: int | None = None
        self.codes: dict[str, int] = {}

    def get(self, path: str):
        """The JSON answer; a 304 gives the kept one. Raises urllib.error.HTTPError / OSError."""
        url = path if path.startswith("http") else API + path
        h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
             "User-Agent": "pi-ci-runners", "Authorization": f"Bearer {self.token}"}
        kept = self.etags.get(url)
        if kept:
            h["If-None-Match"] = kept[0]
        req = urllib.request.Request(url, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                self._count(r.status, r.headers)
                body = json.load(r)
                if r.headers.get("ETag"):
                    self.etags[url] = (r.headers["ETag"], body)
                return body
        except urllib.error.HTTPError as e:
            self._count(e.code, e.headers)
            if e.code == 304 and kept:
                return kept[1]
            raise

    def _count(self, code: int, headers) -> None:
        self.codes[str(code)] = self.codes.get(str(code), 0) + 1
        try:
            self.rate_remaining = int(headers.get("X-RateLimit-Remaining"))
        except (TypeError, ValueError):
            pass

    def forget(self, keep: set[str]) -> None:
        """Drop kept answers of URLs not asked any more (old windows, finished runs)."""
        for url in list(self.etags):
            if url not in keep:
                del self.etags[url]


# =============================================================
# 🧮 from GitHub's answers to numbers (pure: tested)
# =============================================================
def ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


JOB_FIELDS = ("status", "conclusion", "workflow_name", "name", "created_at", "started_at", "completed_at",
              "runner_name", "runner_group_name", "labels")


def slim(job: dict) -> dict:
    """Only what the numbers need (a job's steps would cost memory for nothing)."""
    return {k: job.get(k) for k in JOB_FIELDS}


def runner_of(job: dict) -> str:
    """The runner's name, or github-hosted for GitHub's own machines; '' if none took it yet."""
    name = job.get("runner_name") or ""
    group = job.get("runner_group_name") or ""
    if group == "GitHub Actions" or name.startswith("GitHub Actions"):
        return HOSTED
    return name


def asked_labels(job: dict) -> str:
    labels = [x for x in (job.get("labels") or []) if x not in DEFAULT_LABELS]
    return ",".join(sorted(labels)) or "self-hosted"


def pct(values: list[float], p: float) -> float:
    v = sorted(values)
    if not v:
        return 0.0
    k = max(0, min(len(v) - 1, int(round(p * (len(v) - 1)))))
    return v[k]


def esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def lbl(**kw) -> str:
    return "{" + ",".join(f'{k}="{esc(v)}"' for k, v in kw.items()) + "}"


def summarize(runners: list[dict] | None, jobs: list[dict], now: float, window_hours: int) -> dict:
    """Everything the dashboard shows, from the runner list and the window's jobs."""
    since = now - window_hours * 3600
    waiting: dict[str, int] = {}
    oldest: dict[str, float] = {}
    running: dict[tuple[str, str], int] = {}
    done: dict[tuple[str, str, str], int] = {}
    run_time: dict[tuple[str, str], list[float]] = {}
    wait_time: dict[str, list[float]] = {}
    last: dict[tuple[str, str, str], tuple[float, str]] = {}
    for j in jobs:
        status = j.get("status") or ""
        wf = j.get("workflow_name") or "?"
        created, started, ended = ts(j.get("created_at")), ts(j.get("started_at")), ts(j.get("completed_at"))
        if status in WAITING:
            key = asked_labels(j)
            waiting[key] = waiting.get(key, 0) + 1
            if created:
                oldest[key] = max(oldest.get(key, 0.0), max(0.0, now - created))
            continue
        runner = runner_of(j)
        if status == "in_progress":
            k2 = (runner or "?", wf)
            running[k2] = running.get(k2, 0) + 1
            continue
        if status != "completed" or not ended or ended < since:
            continue
        concl = j.get("conclusion") or "unknown"
        if concl == "skipped" or not runner:       # never ran on a runner
            continue
        done[(runner, wf, concl)] = done.get((runner, wf, concl), 0) + 1
        if started and ended >= started:
            run_time.setdefault((runner, wf), []).append(ended - started)
        if created and started and started >= created:
            wait_time.setdefault(runner, []).append(started - created)
        k3 = (runner, wf, j.get("name") or "?")
        if k3 not in last or ended > last[k3][0]:
            last[k3] = (ended, concl)
    return {"runners": runners, "waiting": waiting, "oldest": oldest, "running": running, "done": done,
            "run_time": run_time, "wait_time": wait_time, "last": last}


def render(s: dict | None, health: dict) -> str:
    """Prometheus text from summarize() and the collector's own state."""
    rows: dict[str, list[str]] = {k: [] for k in METRICS}

    def add(name: str, value, **labels):
        rows[name].append(f"{name}{lbl(**labels) if labels else ''} {value}")

    add("pi_ci_up", 1 if health.get("up") else 0)
    add("pi_ci_token_set", 1 if health.get("token") else 0)
    add("pi_ci_runners_readable", 1 if health.get("runners_ok") else 0)
    if health.get("rate") is not None:
        add("pi_ci_api_rate_remaining", health["rate"])
    for code, n in sorted((health.get("codes") or {}).items()):
        add("pi_ci_api_requests_total", n, code=code)
    if health.get("last_poll"):
        add("pi_ci_last_poll_timestamp_seconds", f"{health['last_poll']:.0f}")
    add("pi_ci_poll_seconds", f"{health.get('took', 0.0):.3f}")
    add("pi_ci_window_hours", health.get("window_hours", WINDOW_HOURS))
    if s:
        for r in s["runners"] or []:
            name, os_ = r.get("name") or "?", r.get("os") or "?"
            add("pi_ci_runner_online", 1 if r.get("status") == "online" else 0, runner=name, os=os_)
            add("pi_ci_runner_busy", 1 if r.get("busy") else 0, runner=name, os=os_)
            labels = sorted(x.get("name", "") for x in r.get("labels") or []
                            if x.get("type") == "custom" and x.get("name") not in DEFAULT_LABELS)
            add("pi_ci_runner_info", 1, runner=name, os=os_, labels=",".join(labels))
        for k, n in sorted(s["waiting"].items()):
            add("pi_ci_jobs_waiting", n, labels=k)
            add("pi_ci_job_wait_oldest_seconds", f"{s['oldest'].get(k, 0.0):.0f}", labels=k)
        for (runner, wf), n in sorted(s["running"].items()):
            add("pi_ci_jobs_running", n, runner=runner, workflow=wf)
        for (runner, wf, concl), n in sorted(s["done"].items()):
            add("pi_ci_window_jobs", n, runner=runner, workflow=wf, conclusion=concl)
        for (runner, wf), v in sorted(s["run_time"].items()):
            for stat, x in (("avg", sum(v) / len(v)), ("p90", pct(v, 0.9)), ("max", max(v))):
                add("pi_ci_window_job_seconds", f"{x:.0f}", runner=runner, workflow=wf, stat=stat)
        for runner, v in sorted(s["wait_time"].items()):
            for stat, x in (("avg", sum(v) / len(v)), ("p90", pct(v, 0.9)), ("max", max(v))):
                add("pi_ci_window_wait_seconds", f"{x:.0f}", runner=runner, stat=stat)
        for (runner, wf, job), (ended, concl) in sorted(s["last"].items()):
            add("pi_ci_last_job_timestamp_seconds", f"{ended:.0f}",
                runner=runner, workflow=wf, job_name=job, conclusion=concl)
    out = []
    for name, (typ, help_) in METRICS.items():
        out += [f"# HELP {name} {help_}", f"# TYPE {name} {typ}", *rows[name]]
    return "\n".join(out) + "\n"


# =============================================================
# 🔁 the loop
# =============================================================
class Collector:
    def __init__(self, gh_factory=GitHub):
        self.gh_factory = gh_factory
        self.gh: GitHub | None = None
        self.jobs_of: dict[int, tuple[str, list[dict]]] = {}   # run id → (run's updated_at, its jobs)
        self.summary: dict | None = None
        self.health: dict = {"window_hours": WINDOW_HOURS}
        self.lock = threading.Lock()

    def window_start(self, now: float) -> str:
        # whole hours, so the run list's URL (and its ETag) stays the same for an hour
        start = int(now - WINDOW_HOURS * 3600) // 3600 * 3600
        return datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def poll(self, now: float | None = None) -> None:
        t0 = time.monotonic()
        now = now or time.time()
        token, repo = settings()
        health = {"token": bool(token), "window_hours": WINDOW_HOURS, "up": False, "runners_ok": False}
        if not token:
            self.gh = None
            with self.lock:
                self.summary, self.health = None, {**health, "took": time.monotonic() - t0, "last_poll": time.time()}
            return
        if self.gh is None or self.gh.token != token:
            self.gh = self.gh_factory(token)
        gh, base = self.gh, f"/repos/{repo}/actions"
        asked: set[str] = set()

        runners = None
        try:
            url = f"{base}/runners?per_page=100"
            asked.add(API + url)
            runners = gh.get(url).get("runners", [])
            health["runners_ok"] = True
        except (OSError, ValueError):     # 403 = no Administration: read; the jobs still work
            pass

        runs: list[dict] = []
        try:
            since = urllib.parse.quote(">=" + self.window_start(now), safe="")
            for page in range(1, MAX_PAGES + 1):
                url = f"{base}/runs?per_page=100&created={since}&page={page}"
                asked.add(API + url)
                got = gh.get(url).get("workflow_runs", [])
                runs += got
                if len(got) < 100:
                    break
            # runs still waiting or going, however old (a PC that's off can leave a job queued for days)
            seen = {r.get("id") for r in runs}
            for status in UNFINISHED_RUNS:
                url = f"{base}/runs?per_page=100&status={status}"
                asked.add(API + url)
                for r in gh.get(url).get("workflow_runs", []):
                    if r.get("id") not in seen:
                        seen.add(r.get("id"))
                        runs.append(r)
            health["up"] = True
        except (OSError, ValueError):
            runs = []

        jobs: list[dict] = []
        if health["up"]:
            keep: dict[int, tuple[str, list[dict]]] = {}
            reads = 0
            for run in runs:
                rid, upd = run.get("id"), run.get("updated_at") or ""
                kept = self.jobs_of.get(rid)
                if kept and kept[0] == upd and run.get("status") == "completed":
                    keep[rid] = kept               # a finished run's jobs don't change: read once
                    jobs += kept[1]
                    continue
                if reads >= MAX_JOB_READS:         # the rest next round (first fill, or a busy hour)
                    if kept:
                        keep[rid] = ("", kept[1])
                        jobs += kept[1]
                    continue
                reads += 1
                url = f"{base}/runs/{rid}/jobs?per_page=100"
                if run.get("status") != "completed":
                    asked.add(API + url)           # keep its ETag: an unchanged answer is free
                try:
                    got = [slim(j) for j in gh.get(url).get("jobs", [])]
                except (OSError, ValueError):
                    got, upd = (kept[1] if kept else []), ""     # read again next round
                for j in got:
                    j["workflow_name"] = j.get("workflow_name") or run.get("name")
                keep[rid] = (upd, got)
                jobs += got
            self.jobs_of = keep
            gh.forget(asked)
        summary = summarize(runners, jobs, now, WINDOW_HOURS) if health["up"] else None
        health.update(rate=gh.rate_remaining, codes=dict(gh.codes), took=time.monotonic() - t0,
                      last_poll=time.time())
        with self.lock:
            # GitHub didn't answer: keep showing the last numbers, with pi_ci_up 0
            if summary is not None or self.summary is None:
                self.summary = summary
            self.health = health

    def text(self) -> str:
        with self.lock:
            return render(self.summary, self.health)

    def loop(self) -> None:
        while True:
            try:
                self.poll()
            except Exception as e:   # noqa: BLE001 — never die; the type only, nothing that could hold a token
                print(f"round failed: {type(e).__name__}", flush=True)
            rate = self.health.get("rate")
            time.sleep(POLL_SECONDS * (2 if rate is not None and rate < LOW_RATE else 1))


COLLECTOR = Collector()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            body, code = b"ok\n", 200
        elif self.path == "/metrics":
            body, code = COLLECTOR.text().encode(), 200
        else:
            body, code = b"see /metrics\n", 404
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):   # quiet: one line per scrape would fill the log
        pass


if __name__ == "__main__":
    threading.Thread(target=COLLECTOR.loop, daemon=True).start()
    host, _, port = os.environ.get("LISTEN", "0.0.0.0:9102").rpartition(":")
    ThreadingHTTPServer((host or "0.0.0.0", int(port)), Handler).serve_forever()
