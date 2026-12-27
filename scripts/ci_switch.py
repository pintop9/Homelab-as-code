#!/usr/bin/env python3
"""Move CI off what is out of allowance, and back once it is open again.

Runs on the Pi every 10 minutes (scripts/install-ci-switch.sh) as the repo's owner, with their
`gh` sign-in (`gh auth login`, once). Three repo variables, read by the workflows:

HOSTED_CI (GitHub's own, paid runners)
  When the account's spending limit is reached, GitHub refuses jobs on its runners ("recent account
  payments have failed or your spending limit needs to be increased"). On the first refused job this
  sets HOSTED_CI=off: compose-smoke, ps1-check and hermes-image then run on the PC's runners, doing
  what they can there (no Docker, no Windows) and marking the rest "Waiting for GitHub's runners"
  (hermes-image also fails on main then: no image was built, hermes/build-on-pc.sh builds it on the PC).
  The refused runs are started again, now on the PC (pihole-deploy-test needs Docker and port 53, so
  it is skipped instead and doesn't run again later). While it is off, every PROBE_HOURS a one-line
  job (hosted-probe.yml) tries GitHub's runners again; a refused job costs nothing. Once one runs,
  HOSTED_CI=on, and the waiting runs (open PRs' newest commits, main's newest run) run again on
  GitHub's runners.

CODEX_GITHUB (Codex's review on GitHub)
  When Codex answers a PR with its usage-limit notice, CODEX_GITHUB=off: the merge gate treats
  Codex as at its limit on every PR and goes straight to the review on the Pi
  (codex-backup-review.sh, then Claude), instead of waiting for Codex to say so on each PR. Codex
  still looks at new PRs by itself; once it finishes a review again, CODEX_GITHUB=on.

PAD_CI (NpuLaptop's runner for the scripts check)
  The scripts check in pi-checks.yml takes ~7 minutes on the Pi's one runner, where it queues behind
  the bot and Pi-hole tests. NpuLaptop (the NPU laptop) can run it instead, on its own locked-down
  runners (`sudo bash hermes/ci/install-ci-runner.sh --pad` in its WSL, label pad-ci). NpuLaptop isn't
  always on, so this follows its runner: PAD_CI=on while a pad-ci runner is online, off when none is.
  On the way off, a scripts check still waiting for NpuLaptop is cancelled and started again, now on
  the Pi, so the crucial check never waits for a closed laptop. Only runs the switch cancelled itself
  are started again (it keeps their ids in ~/.local/state/ci-switch/, or $CI_SWITCH_STATE), so a check
  you cancel by hand stays cancelled. Nothing happens until a pad-ci runner has been registered once.

PC_CI (the PC's runners for the scripts check, when NpuLaptop is off)
  On 2026-12-22 about 20 PRs waited hours for the Pi's one runner while NpuLaptop was off and the PC's
  pc-ci runners sat idle. So the scripts check goes: NpuLaptop (PAD_CI=on), else the PC (PC_CI=on),
  else the Pi. PC_CI follows the PC's pc-ci runners exactly as PAD_CI follows NpuLaptop's: on while
  one is online, off when none is or MAINTENANCE has pc, and a check left waiting for the PC is
  cancelled and started again (its own list of cancelled runs, pc-cancelled.json).
  The lists and secrets jobs of pi-checks.yml go to the PC with it (PC_JOBS) and are rescued the same
  way; they never go to NpuLaptop. The bot and Pi-hole tests need the Pi and stay there.
  The other way round, PC_CI=off also sends a PR's PC-only checks (PC_FALLBACK: helm and terraform in
  checks.yml, compile in bot-check.yml) to the Pi, and one that has waited PC_FALLBACK_MINUTES (15) for
  the PC is cancelled and started again there. Pushes to main and pwsh stay on the PC.

MAINTENANCE (set by hand: what is paused while a machine is away, e.g. the PC being reinstalled)
  A list of words, e.g. "pc,hermes". pc: jobs on the PC's runners are skipped instead of waiting in
  the queue (Dependabot's PRs still wait for the PC, so nothing of theirs merges untested); pad: the
  scripts check stays on the Pi; hermes: hermes-health is skipped. --status shows it; nothing here
  changes it. Delete the variable (or set it empty) when the machine is back.

Only evidence newer than HOSTED_CI's / CODEX_GITHUB's last change counts, so setting one by hand sticks until
something new happens. Repo variable CI_SWITCH=off stops the automatic switching altogether.
Each switch is sent to Telegram (gsbot's bot, scripts/gsbot/.env).

Usage: ci_switch.py [--dry-run] [--status]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BOT_ENV = ROOT / "scripts" / "gsbot" / ".env"

PROBE_WORKFLOW = "hosted-probe.yml"
# the workflows that ask for GitHub's runners (HOSTED_CI decides where they run)
SWITCHED = ("compose-smoke.yml", "ps1-check.yml", "hermes-image.yml", "pihole-deploy-test.yml")
HOSTED_PREFIXES = ("ubuntu-", "windows-", "macos-")
BILLING_RE = re.compile(r"spending limit|account payments have failed", re.I)
# the title of the warning a job writes when it ran on the PC and left part of its work for GitHub's runners
DEFERRED_TITLE = "Waiting for GitHub's runners"
PROBE_HOURS = float(os.environ.get("CI_SWITCH_PROBE_HOURS", "3"))
RERUN_DAYS = 30

# NpuLaptop's runner for the scripts check (PAD_CI)
PAD_LABEL = "pad-ci"
PAD_WORKFLOW = "pi-checks.yml"
PAD_JOB = "scripts"
PAD_RESCUE_DAYS = 2
PAD_CANCEL_WAIT = 90   # seconds for a cancelled run to finish before it can be started again
WAITING = ("queued", "waiting", "pending", "requested")
# how GitHub ends a job whose self-hosted runner went away mid-job (NpuLaptop slept or closed WSL)
RUNNER_LOST_RE = re.compile(r"lost communication with the server|received a shutdown signal", re.I)
PAD_MAX_ATTEMPTS = 3   # a run lost on NpuLaptop this many times is left to you
# the runs this switch cancelled itself, so a check you cancelled by hand is never started again
PAD_STATE = Path(os.environ.get("CI_SWITCH_STATE")
                 or Path.home() / ".local" / "state" / "ci-switch" / "pad-cancelled.json")
# the PC's runners take the scripts check when NpuLaptop is off (PC_CI): same rescue, its own list
PC_LABEL = "pc-ci"
# on the PC the short lists and secrets jobs go along with scripts: none of the three needs the Pi,
# and on the Pi's one runner they waited behind the bot and Pi-hole tests (2026-12-22)
PC_JOBS = ("scripts", "secrets", "lists")
PC_STATE = PAD_STATE.with_name("pc-cancelled.json")
# the PC-only checks a PR's run sends to the Pi while PC_CI=off (2026-12-25: they waited up to 4 hours while
# the PC's runners were away). A run already waiting for the PC is started again on the Pi once the job has
# waited PC_FALLBACK_MINUTES; pushes to main stay on the PC (the Pi's runner takes PRs only). pwsh needs the
# PC's PowerShell and stays there.
PC_FALLBACK = {"checks.yml": ("helm", "terraform"), "bot-check.yml": ("compile",)}
PC_FALLBACK_MINUTES = float(os.environ.get("CI_SWITCH_PC_FALLBACK_MINUTES", "15"))

CODEX_BOT = "chatgpt-codex-connector[bot]"
CODEX_LIMIT_TEXT = "reached your Codex usage limits"
CODEX_STATE_RE = re.compile(r"codex-review-state:v1 (\{.*?\}) -->", re.S)


class GhError(RuntimeError):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


# A read that never got an answer from GitHub (connection reset, TLS timeout) is tried again, a few times per
# run in all: one blip failed the whole service (2026-12-26). The unit is stopped after 300 s, so no more than that.
RETRY_WAITS = [5, 15]


def gh_api(path: str, *, method: str = "GET", fields: dict | None = None):
    """`gh api` with the owner's sign-in. Returns the parsed JSON (None for an empty body)."""
    while True:
        try:
            return _gh_api(path, method, fields)
        except GhError as e:
            if e.status is not None or method != "GET" or not RETRY_WAITS:
                raise
            time.sleep(RETRY_WAITS.pop(0))


def _gh_api(path: str, method: str, fields: dict | None):
    cmd = ["gh", "api", "-H", "Accept: application/vnd.github+json", "-X", method, path]
    for k, v in (fields or {}).items():
        cmd += ["-f", f"{k}={v}"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        m = re.search(r"HTTP (\d{3})", p.stderr)
        raise GhError(p.stderr.strip()[:300] or f"gh api {path} failed", int(m.group(1)) if m else None)
    return json.loads(p.stdout) if p.stdout.strip() else None


def repo_slug() -> str:
    if os.environ.get("CI_SWITCH_REPO"):
        return os.environ["CI_SWITCH_REPO"]
    url = subprocess.run(["git", "-C", str(ROOT), "remote", "get-url", "origin"],
                         capture_output=True, text=True, check=True).stdout.strip()
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url)
    if not m:
        raise SystemExit(f"✘ origin isn't a GitHub repo: {url}")
    return m.group(1)


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_ago(hours: float) -> str:
    t = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- pure decisions (tested)

def hosted_job_state(job: dict, annotations) -> str | None:
    """'open' when GitHub's runner took this job, 'blocked' when billing refused it, None otherwise.
    `annotations()` returns the job's annotations (only called for a failed job that never started)."""
    if not any(str(l).startswith(HOSTED_PREFIXES) for l in job.get("labels") or []):
        return None
    if job.get("runner_name") or job.get("steps"):
        return "open"
    if job.get("conclusion") == "failure":
        if any(BILLING_RE.search(a.get("message") or "") for a in annotations()):
            return "blocked"
    return None


def job_refused(job: dict, annotations) -> bool:
    return hosted_job_state(job, annotations) == "blocked"


def codex_evidence(comments: list[dict]) -> tuple[str, str] | None:
    """Newest sign of Codex's GitHub review: ('limited', when) for its usage-limit notice,
    ('open', when) for a review it finished. None when there's neither."""
    best: tuple[str, str] | None = None
    for c in comments:
        if (c.get("user") or {}).get("login") != CODEX_BOT:
            continue
        body = c.get("body") or ""
        ev = None
        if CODEX_LIMIT_TEXT in body:
            ev = (c.get("created_at") or "", "limited")
        else:
            m = CODEX_STATE_RE.search(body)
            if m:
                try:
                    status = (json.loads(m.group(1)).get("code_review") or {}).get("status")
                except ValueError:
                    status = None
                if status == "completed":
                    ev = (c.get("updated_at") or c.get("created_at") or "", "open")
        if ev and (best is None or ev[0] > best[1]):
            best = (ev[1], ev[0])
    return best


def decide(current: str, evidence: tuple[str, str] | None, since: str,
           off_word: str, on_word: str) -> str | None:
    """New value for a switch variable, or None to leave it. `current` is 'on' or 'off';
    evidence (state, when) counts only when it's newer than `since` (the variable's last change)."""
    if not evidence or evidence[1] <= since:
        return None
    state = evidence[0]
    if current != "off" and state == off_word:
        return "off"
    if current == "off" and state == on_word:
        return "on"
    return None


# ---------------------------------------------------------------- GitHub reads and writes

class Repo:
    def __init__(self, slug: str, dry_run: bool = False):
        self.slug = slug
        self.dry = dry_run
        self._ann: dict[int, list] = {}
        self._default_branch: str | None = None
        self.pad_state = PAD_STATE
        self.pc_state = PC_STATE

    def _cancelled_file(self, label: str) -> Path:
        return self.pc_state if label == PC_LABEL else self.pad_state

    def pad_cancelled(self, label: str = PAD_LABEL) -> dict[str, str]:
        """Run id -> when this switch cancelled it (only the last PAD_RESCUE_DAYS days)."""
        try:
            data = json.loads(self._cancelled_file(label).read_text())
        except (OSError, ValueError):
            return {}
        cut = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=PAD_RESCUE_DAYS)).isoformat()
        return {k: v for k, v in data.items() if isinstance(v, str) and v >= cut} if isinstance(data, dict) else {}

    def _save_pad_cancelled(self, data: dict[str, str], label: str = PAD_LABEL) -> None:
        state = self._cancelled_file(label)
        try:
            state.parent.mkdir(parents=True, exist_ok=True)
            tmp = state.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(state)
        except OSError as e:
            print(f"  ⚠ couldn't save {state}: {e}")

    def mark_pad_cancelled(self, run_id: int, cancelled: bool, label: str = PAD_LABEL) -> None:
        if self.dry:
            return
        data = self.pad_cancelled(label)
        if cancelled:
            data[str(run_id)] = dt.datetime.now(dt.timezone.utc).isoformat()
        else:
            data.pop(str(run_id), None)
        self._save_pad_cancelled(data, label)

    def api(self, path: str, **kw):
        return gh_api(f"repos/{self.slug}/{path}" if path else f"repos/{self.slug}", **kw)

    @property
    def default_branch(self) -> str:
        if self._default_branch is None:
            self._default_branch = (self.api("") or {}).get("default_branch") or "main"
        return self._default_branch

    # variables
    def var(self, name: str) -> tuple[str, str]:
        """(value, updated_at); ('', '') when the variable isn't set."""
        try:
            v = self.api(f"actions/variables/{name}") or {}
        except GhError as e:
            if e.status == 404:
                return "", ""
            raise
        return (v.get("value") or "").strip().lower(), v.get("updated_at") or ""

    def set_var(self, name: str, value: str, exists: bool) -> None:
        if self.dry:
            print(f"  (dry run) would set {name}={value}")
            return
        if exists:
            self.api(f"actions/variables/{name}", method="PATCH", fields={"name": name, "value": value})
        else:
            self.api("actions/variables", method="POST", fields={"name": name, "value": value})

    # runs and jobs
    def annotations(self, job_id: int) -> list:
        if job_id not in self._ann:
            try:
                self._ann[job_id] = self.api(f"check-runs/{job_id}/annotations?per_page=50") or []
            except GhError:
                self._ann[job_id] = []
        return self._ann[job_id]

    def runs(self, workflow: str, query: str = "") -> list[dict]:
        try:
            return (self.api(f"actions/workflows/{workflow}/runs?{query}") or {}).get("workflow_runs") or []
        except GhError as e:
            if e.status == 404:   # workflow not on the default branch (yet)
                return []
            raise

    def jobs(self, run_id: int) -> list[dict]:
        return (self.api(f"actions/runs/{run_id}/jobs?per_page=100") or {}).get("jobs") or []

    def hosted_evidence(self, since: str) -> tuple[str, str] | None:
        """Newest (state, when) from jobs that asked for GitHub's runners, since `since`."""
        best = None
        for wf in (PROBE_WORKFLOW,) + SWITCHED:
            for run in self.runs(wf, "per_page=5&status=completed"):
                if (run.get("updated_at") or "") <= since:
                    break
                found = False
                for job in self.jobs(run["id"]):
                    st = hosted_job_state(job, lambda j=job: self.annotations(j["id"]))
                    if st:
                        found = True
                        when = job.get("completed_at") or job.get("started_at") or run.get("updated_at") or ""
                        if best is None or when > best[1]:
                            best = (st, when)
                if found:
                    break   # this workflow's newest word
        return best

    def run_is_current(self, run: dict, open_prs: dict[int, str]) -> bool:
        """A run worth starting again: an open PR's newest commit, or the default branch."""
        if run.get("event") in ("pull_request", "pull_request_target"):
            return any(open_prs.get(p.get("number")) == run.get("head_sha") for p in run.get("pull_requests") or [])
        return run.get("head_branch") == self.default_branch

    def open_prs(self) -> dict[int, str]:
        prs = self.api("pulls?state=open&per_page=100") or []
        return {p["number"]: p["head"]["sha"] for p in prs}

    def job_waits(self, job: dict) -> bool:
        """This job ran on our runner and left work for GitHub's."""
        return ("self-hosted" in (job.get("labels") or [])
                and any(a.get("title") == DEFERRED_TITLE for a in self.annotations(job["id"])))

    def rerun_candidates(self, kind: str) -> list[dict]:
        """kind 'refused': failed runs whose failed jobs GitHub refused for billing.
        kind 'deferred': runs that ran on the PC and left work for GitHub's runners. On main such a run can
        be a failed one (hermes-image: no image built), when every failed job says it waits.
        Only each PR's / branch's newest run, and only open PRs' newest commits or the default branch."""
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=RERUN_DAYS)).strftime("%Y-%m-%d")
        prs = self.open_prs()
        out = []
        for wf in SWITCHED:
            seen = set()
            for run in self.runs(wf, f"per_page=50&created=%3E%3D{since}"):
                key = (tuple(sorted(p.get("number") for p in run.get("pull_requests") or []))
                       or run.get("head_branch"), run.get("event") == "pull_request")
                if key in seen:
                    continue
                seen.add(key)
                if run.get("status") != "completed" or not self.run_is_current(run, prs):
                    continue
                jobs = self.jobs(run["id"])
                failed = [j for j in jobs if j.get("conclusion") == "failure"]
                if kind == "refused":
                    hit = run.get("conclusion") == "failure" and failed and all(
                        job_refused(j, lambda j=j: self.annotations(j["id"])) for j in failed)
                else:
                    if run.get("conclusion") == "success":
                        hit = any(self.job_waits(j) for j in jobs)
                    else:
                        hit = (run.get("conclusion") == "failure" and run.get("event") != "pull_request"
                               and failed and all(self.job_waits(j) for j in failed))
                if hit:
                    out.append(run)
        return out

    def rerun(self, run: dict) -> bool:
        what = f"{run.get('name')} #{run.get('run_number')} ({run.get('head_branch')} {str(run.get('head_sha'))[:7]})"
        if self.dry:
            print(f"  (dry run) would start again: {what}")
            return True
        try:
            self.api(f"actions/runs/{run['id']}/rerun", method="POST")
            print(f"  started again: {what}")
            return True
        except GhError as e:
            print(f"  ⚠ couldn't start {what} again: {e}")
            return False

    def pad_runners(self, label: str = PAD_LABEL) -> tuple[int, int]:
        """(registered, online) runners with the pad-ci label (or the PC's pc-ci: exactly that label,
        so not Dependabot's pc-ci-dep runners). Needs the owner's admin sign-in."""
        runners = (self.api("actions/runners?per_page=100") or {}).get("runners") or []
        pad = [r for r in runners if label in {(l or {}).get("name") for l in r.get("labels") or []}]
        return len(pad), sum(1 for r in pad if r.get("status") == "online")

    def pad_stranded(self, label: str = PAD_LABEL) -> list[tuple[dict, str]]:
        """Pi checks runs whose scripts job NpuLaptop didn't finish: (run, 'waiting') while the job
        still waits for a pad-ci runner, (run, 'cancelled') once it was cancelled before a runner took
        it, (run, 'lost') when a pad-ci runner took it and went away mid-job. Only each PR's newest run,
        only open PRs' newest commits or the default branch; a lost run not after PAD_MAX_ATTEMPTS attempts.
        For the PC (pc-ci) also the PC_FALLBACK checks of PRs, 'waiting' only after PC_FALLBACK_MINUTES."""
        if label == PC_LABEL:
            targets = [(PAD_WORKFLOW, PC_JOBS, False, 0.0)]
            targets += [(wf, names, True, PC_FALLBACK_MINUTES) for wf, names in PC_FALLBACK.items()]
        else:
            targets = [(PAD_WORKFLOW, (PAD_JOB,), False, 0.0)]
        prs = self.open_prs()
        mine = self.pad_cancelled(label)
        out = []
        for workflow, names, prs_only, wait_minutes in targets:
            out += self._stranded_in(workflow, names, prs_only, wait_minutes, label, prs, mine)
        return out

    def _stranded_in(self, workflow: str, names: tuple[str, ...], prs_only: bool, wait_minutes: float,
                     label: str, prs: dict[int, str], mine: dict[str, str]) -> list[tuple[dict, str]]:
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=PAD_RESCUE_DAYS)).strftime("%Y-%m-%d")
        cut = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=wait_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        out, seen = [], set()
        for run in self.runs(workflow, f"per_page=50&created=%3E%3D{since}"):
            if prs_only and run.get("event") != "pull_request":
                continue   # a push's run can't go to the Pi: leave it for the PC
            key = (tuple(sorted(p.get("number") for p in run.get("pull_requests") or []))
                   or run.get("head_branch"), run.get("event") == "pull_request")
            if key in seen:
                continue
            seen.add(key)
            done = run.get("status") == "completed"
            if (done and run.get("conclusion") not in ("cancelled", "failure")) or not self.run_is_current(run, prs):
                continue
            mine_jobs = [j for j in self.jobs(run["id"])
                         if j.get("name") in names and label in (j.get("labels") or [])]
            # one answer per run, the most urgent first: a job still waiting, then one this switch
            # cancelled before a runner took it, then one lost mid-job
            states = set()
            for j in mine_jobs:
                st = self._stranded_job(run, j, done, mine, label)
                if st == "waiting" and wait_minutes and (j.get("created_at") or run.get("created_at") or "") > cut:
                    st = None   # hasn't waited long enough for the PC yet
                states.add(st)
            st = next((x for x in ("waiting", "cancelled", "lost") if x in states), None)
            if st:
                out.append((run, st))
        return out

    def _stranded_job(self, run: dict, job: dict, done: bool, mine: dict, label: str) -> str | None:
        """'waiting', 'cancelled' or 'lost' for one job that asked for this label; None = leave it."""
        if job.get("status") in WAITING:
            return "waiting"
        if not done:
            return None
        if job.get("conclusion") == "cancelled" and not job.get("runner_name"):
            # this switch cancelled it; one you cancelled stays cancelled
            return "cancelled" if str(run["id"]) in mine else None
        if (run.get("run_attempt") or 1) >= PAD_MAX_ATTEMPTS:
            return None   # lost this many times: left to you
        if (job.get("conclusion") in ("failure", "cancelled")
                and str(job.get("runner_name") or "").startswith(label)
                and any(RUNNER_LOST_RE.search(a.get("message") or "") for a in self.annotations(job["id"]))):
            return "lost"   # the machine went away mid-job: not the PR's failure
        return None

    def cancel(self, run: dict) -> bool:
        if self.dry:
            print(f"  (dry run) would cancel {run.get('name')} #{run.get('run_number')}")
            return True
        try:
            self.api(f"actions/runs/{run['id']}/cancel", method="POST")
            return True
        except GhError as e:
            print(f"  ⚠ couldn't cancel {run.get('name')} #{run.get('run_number')}: {e}")
            return False

    def wait_completed(self, run_id: int, seconds: float = PAD_CANCEL_WAIT) -> bool:
        if self.dry:
            return True
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if (self.api(f"actions/runs/{run_id}") or {}).get("status") == "completed":
                return True
            time.sleep(5)
        return False

    def probe_due(self, off_since: str) -> bool:
        runs = self.runs(PROBE_WORKFLOW, "per_page=1")
        if not runs:
            return True
        last = runs[0]
        if last.get("status") != "completed":
            return False   # one is queued or running
        created = last.get("created_at") or ""
        return created <= off_since or created <= iso_ago(PROBE_HOURS)

    def dispatch_probe(self) -> None:
        if self.dry:
            print(f"  (dry run) would start {PROBE_WORKFLOW}")
            return
        try:
            self.api(f"actions/workflows/{PROBE_WORKFLOW}/dispatches", method="POST",
                     fields={"ref": self.default_branch})
            print(f"  asked GitHub's runners again ({PROBE_WORKFLOW})")
        except GhError as e:
            print(f"  ⚠ couldn't start {PROBE_WORKFLOW}: {e}")

    def codex_comments(self) -> list[dict]:
        return self.api("issues/comments?sort=updated&direction=desc&per_page=100") or []


# ---------------------------------------------------------------- Telegram

def notify(text: str, dry: bool = False) -> None:
    if dry:
        print(f"  (dry run) Telegram: {text}")
        return
    env = {}
    try:
        for line in BOT_ENV.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("'\"")
    except OSError:
        return
    token, chat = env.get("TELEGRAM_BOT_TOKEN"), env.get("TELEGRAM_ALLOWED_USER_ID")
    if not token or not chat:
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=15).read()
    except Exception as e:  # noqa: BLE001 - a lost message mustn't stop the switch
        print(f"  ⚠ Telegram message failed: {type(e).__name__}")


# ---------------------------------------------------------------- the two switches

def hosted_tick(repo: Repo, status_only: bool) -> None:
    value, updated = repo.var("HOSTED_CI")
    current = "off" if value == "off" else "on"
    since = updated or iso_ago(72)
    ev = repo.hosted_evidence(since)
    print(f"HOSTED_CI={value or '(unset: on)'} since {updated or '-'}; newest sign from GitHub's runners: "
          f"{f'{ev[0]} at {ev[1]}' if ev else 'none since then'}")
    if status_only:
        return
    new = decide(current, ev, since, "blocked", "open")
    if new == "off":
        repo.set_var("HOSTED_CI", "off", bool(updated))
        print("→ HOSTED_CI=off: GitHub refuses jobs (billing); those workflows run on the PC now")
        reruns = [r for r in repo.rerun_candidates("refused") if repo.rerun(r)]
        notify("💳 GitHub's runners refuse jobs (spending limit). compose-smoke, ps1-check and hermes-image run "
               f"on the PC now; what needs Docker or Windows waits for GitHub.{f' Started {len(reruns)} refused run(s) again.' if reruns else ''}",
               repo.dry)
    elif new == "on":
        repo.set_var("HOSTED_CI", "on", bool(updated))
        print("→ HOSTED_CI=on: GitHub's runners take jobs again")
        reruns = [r for r in repo.rerun_candidates("deferred") if repo.rerun(r)]
        notify("✅ GitHub's runners take jobs again: CI is back on them."
               f"{f' Started {len(reruns)} waiting run(s) again.' if reruns else ''}", repo.dry)
    elif current == "off" and repo.probe_due(since):
        repo.dispatch_probe()


def codex_tick(repo: Repo, status_only: bool) -> None:
    value, updated = repo.var("CODEX_GITHUB")
    current = "off" if value == "off" else "on"
    ev = codex_evidence(repo.codex_comments())
    print(f"CODEX_GITHUB={value or '(unset: on)'} since {updated or '-'}; Codex's newest word: "
          f"{f'{ev[0]} at {ev[1]}' if ev else 'none'}")
    if status_only:
        return
    new = decide(current, ev, updated, "limited", "open")
    if new:
        repo.set_var("CODEX_GITHUB", new, bool(updated))
        if new == "off":
            print("→ CODEX_GITHUB=off: Codex is at its usage limit; the gate reviews on the Pi")
            notify("⏳ Codex is at its usage limit: the merge gate reviews risky PRs on the Pi "
                   "(Codex, then Claude) until Codex reviews again.", repo.dry)
        else:
            print("→ CODEX_GITHUB=on: Codex reviews again")
            notify("✅ Codex reviews again: the merge gate waits for Codex's GitHub review again.", repo.dry)


def rescue_pad_runs(repo: Repo, offline: bool, label: str = PAD_LABEL) -> int:
    """Start again the scripts checks NpuLaptop didn't finish; they go where PAD_CI now points.
    Runs this switch cancelled (kept in PAD_STATE; one you cancel by hand is left alone) and
    lost-mid-job runs every tick, so one left over (a cancel that took
    too long, a failed re-run) is picked up even after NpuLaptop is back. Runs still waiting for
    NpuLaptop only while it's offline: they're cancelled first, and if the cancel hasn't finished in
    time, the next tick starts them again."""
    started = 0
    for run, st in repo.pad_stranded(label):
        if st == "waiting" and not offline:
            continue
        if st == "waiting":
            if not repo.cancel(run):
                continue
            repo.mark_pad_cancelled(run["id"], True, label)
            if not repo.wait_completed(run["id"]):
                continue
        if repo.rerun(run):
            started += 1
            if st != "lost":
                repo.mark_pad_cancelled(run["id"], False, label)
    return started


def pad_tick(repo: Repo, status_only: bool) -> None:
    value, updated = repo.var("PAD_CI")
    registered, online = repo.pad_runners()
    print(f"PAD_CI={value or '(unset: off)'} since {updated or '-'}; NpuLaptop's pad-ci runners: "
          f"{online} of {registered} online")
    if status_only or (not registered and not value):
        return   # NpuLaptop's runner was never set up: nothing to switch
    current = "on" if value == "on" else "off"
    if online and current == "off":
        repo.set_var("PAD_CI", "on", bool(updated))
        print("→ PAD_CI=on: the scripts check runs on NpuLaptop")
        notify("💻 NpuLaptop's CI runner is online: the scripts check runs there now, not on the Pi.", repo.dry)
    elif not online and current == "on":
        repo.set_var("PAD_CI", "off", bool(updated))
        print("→ PAD_CI=off: the scripts check runs on the Pi")
    started = rescue_pad_runs(repo, offline=not online)
    where = "on NpuLaptop" if online else "on the Pi"
    again = f" Started {started} scripts check(s) NpuLaptop didn't finish again, {where}." if started else ""
    if not online and current == "on":
        notify("💤 NpuLaptop's CI runner is offline: the scripts check runs on the Pi again." + again, repo.dry)
    elif started:
        notify("🔁" + again, repo.dry)


def pc_tick(repo: Repo, status_only: bool) -> None:
    """PC_CI: the scripts check runs on the PC's pc-ci runners while one is online (and NpuLaptop,
    which goes first, is off). Like pad_tick; MAINTENANCE=pc counts as the PC being away."""
    value, updated = repo.var("PC_CI")
    registered, online = repo.pad_runners(PC_LABEL)
    paused = "pc" in maintenance_words(repo.var("MAINTENANCE")[0])
    print(f"PC_CI={value or '(unset: off)'} since {updated or '-'}; the PC's pc-ci runners: "
          f"{online} of {registered} online" + (" (MAINTENANCE has pc: not used)" if paused else ""))
    if status_only or (not registered and not value):
        return   # the PC's runners were never set up: nothing to switch
    usable = bool(online) and not paused
    current = "on" if value == "on" else "off"
    if usable and current == "off":
        repo.set_var("PC_CI", "on", bool(updated))
        print("→ PC_CI=on: the scripts check runs on the PC while NpuLaptop is off")
        notify("🖥 The PC's CI runners are online: the scripts check runs there (NpuLaptop first when "
               "it's on), not on the Pi.", repo.dry)
    elif not usable and current == "on":
        repo.set_var("PC_CI", "off", bool(updated))
        print("→ PC_CI=off: the scripts check runs on the Pi (or NpuLaptop)")
    started = rescue_pad_runs(repo, offline=not usable, label=PC_LABEL)
    again = f" Started {started} check run(s) the PC didn't finish again, on the Pi." if started else ""
    if not usable and current == "on":
        notify("💤 The PC's CI runners are away: the scripts check, and a PR's helm, terraform and compile, "
               "run on the Pi until they're back." + again, repo.dry)
    elif started:
        notify("🔁" + again, repo.dry)


MAINTENANCE_WORDS = {
    "pc": "the PC's runners (checks, bot-check, docs-sync, the deploy ping, HOSTED_CI=off fallbacks) are skipped, and the scripts check stays off the PC",
    "pad": "the scripts check never goes to NpuLaptop, even with PAD_CI=on",
    "hermes": "hermes-health is skipped",
}


def maintenance_words(value: str) -> list[str]:
    """MAINTENANCE="pc, hermes" → ["pc", "hermes"]: the words the workflows look for, in order."""
    return [w for w in (x.strip().lower() for x in re.split(r"[,\s]+", value or "")) if w]


def maintenance_tick(repo: Repo, status_only: bool) -> None:
    value, updated = repo.var("MAINTENANCE")
    words = maintenance_words(value)
    if not words:
        print("MAINTENANCE=(unset: nothing paused)")
        return
    print(f"MAINTENANCE={value} since {updated or '-'}:")
    for w in words:
        print(f"  {w}: {MAINTENANCE_WORDS.get(w, 'unknown word: no workflow reads it')}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="decide and print, change nothing")
    ap.add_argument("--status", action="store_true", help="only print the switches and what GitHub shows")
    a = ap.parse_args(argv)
    repo = Repo(repo_slug(), dry_run=a.dry_run)
    try:
        off = not a.status and repo.var("CI_SWITCH")[0] == "off"
    except (GhError, subprocess.SubprocessError, OSError) as e:
        print(f"✘ GitHub can't be reached, nothing changed: {e}", file=sys.stderr)
        return 1
    if off:
        print("CI_SWITCH=off: automatic switching is off; set HOSTED_CI / CODEX_GITHUB / PAD_CI / PC_CI by hand.")
        return 0
    rc = 0
    for tick in (maintenance_tick, hosted_tick, codex_tick, pad_tick, pc_tick):
        try:
            tick(repo, a.status)
        except (GhError, subprocess.SubprocessError, OSError) as e:
            print(f"✘ {tick.__name__}: {e}", file=sys.stderr)
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
