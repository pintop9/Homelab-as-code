#!/usr/bin/env python3
"""A small live snapshot for the public demo site: real figures, nothing that names a host or a person.

What it writes (one JSON object, schema version 1, checked by check() before anything is written):
  generated   when it ran, rounded down to 10 minutes (UTC, "YYYY-MM-DDTHH:MMZ")
  days        how many days the figures cover (LIVE_DAYS, default 14)
  deploys     PRs merged into main per UTC day, oldest first (every merge deploys to the Pi)
  lead_minutes_median   median minutes from a PR being opened to it merging
  ci          finished workflow runs: count, % that passed, median minutes
  pi          optional, read on the Pi itself: uptime in days, CPU temperature, containers running / total

Only counts, percentages and durations leave: no repo, branch, workflow, job, runner, host or user names,
no titles, no addresses. check() rejects any key, type or range outside that list, so a change here that
would leak more fails before the file is written.

Env: GH_TOKEN (read-only is enough), REPO (owner/name of the repo to measure), optional LIVE_DAYS,
     GITHUB_API_URL. Args: --out FILE (default stdout), --no-pi (skip the Pi figures).
On the Pi's gate runner the container counts are left out: its user isn't in the docker group, on purpose.
Stdlib only, so it runs on a Pi runner without installing anything.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import statistics
import subprocess
import sys
import urllib.parse
import urllib.request

UTC = dt.timezone.utc
VERSION = 1
FINISHED_OK = {"success"}
FINISHED_BAD = {"failure", "timed_out", "startup_failure"}
MAX_PAGES = 10


def env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(os.environ.get(name, "") or default)
    except ValueError:
        v = default
    return max(lo, min(hi, v))


def parse_ts(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    try:
        return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def api_get(path: str) -> dict | list:
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    req = urllib.request.Request(api + path, headers={
        "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
        **({"Authorization": f"Bearer {token}"} if token else {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def fetch_runs(get, repo: str, since: dt.datetime) -> list[dict]:
    """Workflow runs created since `since` (newest first, up to MAX_PAGES pages)."""
    out: list[dict] = []
    q = urllib.parse.quote(f">={since.strftime('%Y-%m-%d')}")
    for page in range(1, MAX_PAGES + 1):
        data = get(f"/repos/{repo}/actions/runs?per_page=100&page={page}&created={q}")
        runs = data.get("workflow_runs", []) if isinstance(data, dict) else []
        out += runs
        if len(runs) < 100:
            break
    return out


def fetch_merged(get, repo: str, since: dt.datetime) -> list[dict]:
    """PRs merged into main since `since`."""
    out: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        prs = get(f"/repos/{repo}/pulls?state=closed&base=main&sort=updated&direction=desc&per_page=100&page={page}")
        if not isinstance(prs, list):
            break
        for p in prs:
            merged = parse_ts(p.get("merged_at"))
            if merged and merged >= since:
                out.append(p)
        oldest = parse_ts(prs[-1].get("updated_at")) if prs else None
        if len(prs) < 100 or (oldest and oldest < since):
            break
    return out


def median(xs: list[float]) -> float | None:
    return statistics.median(xs) if xs else None


def build(runs: list[dict], prs: list[dict], pi: dict | None, now: dt.datetime, days: int) -> dict:
    start = (now - dt.timedelta(days=days - 1)).date()
    deploys = [0] * days
    leads: list[float] = []
    for p in prs:
        merged, opened = parse_ts(p.get("merged_at")), parse_ts(p.get("created_at"))
        if not merged:
            continue
        i = (merged.date() - start).days
        if 0 <= i < days:
            deploys[i] += 1
            if opened and merged >= opened:
                leads.append((merged - opened).total_seconds() / 60)
    ok = bad = 0
    mins: list[float] = []
    for r in runs:
        c = r.get("conclusion")
        if c not in FINISHED_OK | FINISHED_BAD:
            continue
        a, b = parse_ts(r.get("run_started_at") or r.get("created_at")), parse_ts(r.get("updated_at"))
        if a and b and a.date() >= start and b >= a:
            mins.append((b - a).total_seconds() / 60)
        ok += c in FINISHED_OK
        bad += c in FINISHED_BAD
    total = ok + bad
    snap: dict = {
        "v": VERSION,
        "generated": now.replace(minute=now.minute - now.minute % 10, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%MZ"),
        "days": days,
        "deploys": deploys,
        "lead_minutes_median": round(median(leads)) if leads else None,
        "ci": {
            "runs": total,
            "success_pct": round(ok / total * 100, 1) if total else None,
            "median_minutes": round(median(mins), 1) if mins else None,
        },
    }
    if pi:
        snap["pi"] = pi
    return snap


def pi_stats() -> dict | None:
    """Uptime, CPU temperature and container counts, read without sudo. Missing parts are left out."""
    out: dict = {}
    try:
        with open("/proc/uptime") as f:
            out["up_days"] = round(float(f.read().split()[0]) / 86400, 1)
    except (OSError, ValueError, IndexError):
        pass
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            out["temp_c"] = round(int(f.read().strip()) / 1000)
    except (OSError, ValueError):
        pass
    if shutil.which("docker"):
        try:
            states = subprocess.run(["docker", "ps", "-a", "--format", "{{.State}}"], capture_output=True,
                                    text=True, timeout=15, check=True).stdout.split()
            out["containers_total"] = len(states)
            out["containers_running"] = sum(s == "running" for s in states)
        except (OSError, subprocess.SubprocessError):
            pass
    return out or None


def _num(v, lo: float, hi: float, integer: bool = False, nullable: bool = False) -> None:
    if v is None and nullable:
        return
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (integer and not isinstance(v, int)):
        raise ValueError(f"not a number: {v!r}")
    if not lo <= v <= hi:
        raise ValueError(f"out of range: {v!r}")


def _keys(d: dict, allowed: set[str], required: set[str]) -> None:
    if not isinstance(d, dict):
        raise ValueError("not an object")
    if set(d) - allowed:
        raise ValueError(f"unexpected keys: {sorted(set(d) - allowed)}")
    if required - set(d):
        raise ValueError(f"missing keys: {sorted(required - set(d))}")


def check(s: dict) -> dict:
    """Raise ValueError unless `s` is exactly the schema above: numbers in sane ranges and one timestamp."""
    _keys(s, {"v", "generated", "days", "deploys", "lead_minutes_median", "ci", "pi"},
          {"v", "generated", "days", "deploys", "lead_minutes_median", "ci"})
    if s["v"] != VERSION:
        raise ValueError("wrong version")
    if not isinstance(s["generated"], str) or len(s["generated"]) != 17:
        raise ValueError("bad timestamp")
    dt.datetime.strptime(s["generated"], "%Y-%m-%dT%H:%MZ")
    _num(s["days"], 1, 31, integer=True)
    if not isinstance(s["deploys"], list) or len(s["deploys"]) != s["days"]:
        raise ValueError("deploys must have one count per day")
    for n in s["deploys"]:
        _num(n, 0, 500, integer=True)
    _num(s["lead_minutes_median"], 0, 60 * 24 * 365, integer=True, nullable=True)
    _keys(s["ci"], {"runs", "success_pct", "median_minutes"}, {"runs", "success_pct", "median_minutes"})
    _num(s["ci"]["runs"], 0, 100000, integer=True)
    _num(s["ci"]["success_pct"], 0, 100, nullable=True)
    _num(s["ci"]["median_minutes"], 0, 60 * 24, nullable=True)
    if "pi" in s:
        p = s["pi"]
        _keys(p, {"up_days", "temp_c", "containers_running", "containers_total"}, set())
        if "up_days" in p:
            _num(p["up_days"], 0, 3650)
        if "temp_c" in p:
            _num(p["temp_c"], -40, 120, integer=True)
        for k in ("containers_running", "containers_total"):
            if k in p:
                _num(p[k], 0, 500, integer=True)
        if p.get("containers_running", 0) > p.get("containers_total", 500):
            raise ValueError("more running than total")
    return s


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", help="write here instead of stdout")
    ap.add_argument("--no-pi", action="store_true", help="leave out the Pi's own figures")
    a = ap.parse_args(argv)
    repo = os.environ.get("REPO", "")
    if not repo or repo.count("/") != 1:
        print("REPO=owner/name is required", file=sys.stderr)
        return 2
    days = env_int("LIVE_DAYS", 14, 1, 31)
    now = dt.datetime.now(UTC)
    since = dt.datetime.combine((now - dt.timedelta(days=days - 1)).date(), dt.time(), UTC)
    snap = check(build(fetch_runs(api_get, repo, since), fetch_merged(api_get, repo, since),
                       None if a.no_pi else pi_stats(), now, days))
    text = json.dumps(snap, separators=(",", ":")) + "\n"
    if a.out:
        tmp = a.out + ".tmp"
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, a.out)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
