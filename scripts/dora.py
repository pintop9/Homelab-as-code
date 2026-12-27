#!/usr/bin/env python3
"""DORA metrics for the Pi: how often merges reach it, how fast, how often they fail, how fast it's fixed.

pi-deploy.sh records each deploy, and node-exporter hands the numbers to VictoriaMetrics
(textfile collector), so Grafana's "Raspberry Pi" dashboard shows them (role monitoring).

    dora.py record --result ok|rolled_back|unhealthy --old SHA --new SHA [--repo DIR]
    dora.py metrics                       # write dora.prom again (windows move with time)
    dora.py show                          # the same numbers, readable

Files in DORA_DIR (default: .deploys/ in the repo, git-ignored; node-exporter reads it there):
  history.jsonl   one line per deploy: when, from/to, result, each commit's age when it arrived
  dora.prom       the metrics (Prometheus text format, world-readable for node-exporter)

What each number means here:
  deployment frequency  deploys that went through (ok) in the last 7 / 30 days
  lead time             from a commit (its author time) to running on the Pi; median and 90th
                        percentile over the commits deployed in the window. A squash merge's
                        commit is dated at the merge, so for those it counts from the merge.
  change failure rate   failed deploys out of all deploys in the window: rolled back (health
                        check, or bot code that didn't compile), or left running unhealthy
                        because nothing could roll them back (report mode, no snapshot)
  time to restore       from a failed deploy to the next deploy that went through
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

WINDOWS = {"7d": 7 * 86400, "30d": 30 * 86400}
RESULTS = ("ok", "rolled_back", "unhealthy")
FAILED = ("rolled_back", "unhealthy")   # change failures; only "ok" counts as a deploy that went through
MAX_COMMITS = 200          # per deploy line, so one huge merge can't bloat the file


def data_dir() -> Path:
    d = Path(os.environ.get("DORA_DIR") or Path(__file__).resolve().parents[1] / ".deploys")
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o755)  # node-exporter reads it as user nobody
    except PermissionError:
        pass
    return d


def commit_times(repo: str, old: str, new: str) -> list[int]:
    """Author times of the commits that `new` brings over `old` (merged branches included)."""
    try:
        out = subprocess.run(["git", "-C", repo, "log", "--format=%at", f"{old}..{new}"],
                             capture_output=True, text=True, timeout=30, check=True).stdout
    except (subprocess.SubprocessError, OSError):
        return []
    return [int(x) for x in out.split() if x.isdigit()][:MAX_COMMITS]


def load(path: Path) -> list[dict]:
    out = []
    try:
        for ln in path.read_text().splitlines():
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("result") in RESULTS and isinstance(e.get("ts"), (int, float)):
                out.append(e)
    except FileNotFoundError:
        pass
    return sorted(out, key=lambda e: e["ts"])


def quantile(xs: list[float], q: float) -> float:
    """Linear interpolation between the closest ranks (q=0.5 is the median)."""
    xs = sorted(xs)
    k = (len(xs) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def compute(events: list[dict], now: float) -> dict:
    """{window: {deploys, failures, lead_p50, lead_p90, restore_p50}} and the all-time totals."""
    out = {"totals": {r: sum(1 for e in events if e["result"] == r) for r in RESULTS},
           "last": {r: max((e["ts"] for e in events if e["result"] == r), default=None) for r in RESULTS}}
    for name, span in WINDOWS.items():
        recent = [e for e in events if now - e["ts"] <= span]
        ok = [e for e in recent if e["result"] == "ok"]
        failed = [e for e in recent if e["result"] in FAILED]
        leads = [max(e["ts"] - t, 0) for e in ok for t in e.get("commit_times", [])]
        restores = []
        for f in failed:
            nxt = next((e for e in events if e["ts"] > f["ts"] and e["result"] == "ok"), None)
            if nxt:
                restores.append(nxt["ts"] - f["ts"])
        out[name] = {
            "deploys": len(ok),
            "attempts": len(recent),
            "failure_ratio": (len(failed) / len(recent)) if recent else None,
            "lead_p50": quantile(leads, 0.5) if leads else None,
            "lead_p90": quantile(leads, 0.9) if leads else None,
            "restore_p50": statistics.median(restores) if restores else None,
        }
    return out


def fmt_num(val) -> str:
    if isinstance(val, float) and val.is_integer():
        val = int(val)
    return str(val) if isinstance(val, int) else repr(val)


def render(m: dict, now: float) -> str:
    lines = []

    def metric(name, typ, help_, samples):
        lines.extend([f"# HELP {name} {help_}", f"# TYPE {name} {typ}"])
        # every digit: `:g` keeps only 6, which turns a Unix time into 1.79771e+09 (off by up to ~1.4 h)
        lines.extend(f"{name}{lbl} {fmt_num(val)}" for lbl, val in samples)

    metric("pi_deploys_total", "counter", "Deploys to this machine since records began, by result",
           [(f'{{result="{r}"}}', m["totals"][r]) for r in RESULTS])
    metric("pi_deploy_last_timestamp_seconds", "gauge", "When the last deploy with this result ended",
           [(f'{{result="{r}"}}', m["last"][r]) for r in RESULTS if m["last"][r] is not None])
    w = WINDOWS
    metric("pi_dora_deploys", "gauge", "Deploys that went through in the window (deployment frequency)",
           [(f'{{window="{n}"}}', m[n]["deploys"]) for n in w])
    metric("pi_dora_change_failure_ratio", "gauge", "Failed deploys (rolled back or left unhealthy) out of all deploys in the window",
           [(f'{{window="{n}"}}', round(m[n]["failure_ratio"], 4)) for n in w if m[n]["failure_ratio"] is not None])
    metric("pi_dora_lead_time_seconds", "gauge", "Commit to running on the Pi, over commits deployed in the window",
           [(f'{{window="{n}",quantile="{q}"}}', round(m[n][k])) for n in w
            for q, k in (("0.5", "lead_p50"), ("0.9", "lead_p90")) if m[n][k] is not None])
    metric("pi_dora_time_to_restore_seconds", "gauge", "Median time from a failed deploy to the next good one",
           [(f'{{window="{n}"}}', round(m[n]["restore_p50"])) for n in w if m[n]["restore_p50"] is not None])
    metric("pi_dora_generated_timestamp_seconds", "gauge", "When these numbers were worked out",
           [("", round(now))])
    return "\n".join(lines) + "\n"


def write_metrics(d: Path, now: float | None = None) -> str:
    now = time.time() if now is None else now
    text = render(compute(load(d / "history.jsonl"), now), now)
    tmp = d / ".dora.prom.tmp"
    tmp.write_text(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, d / "dora.prom")       # node-exporter never sees half a file
    return text


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    r.add_argument("--result", choices=RESULTS, required=True)
    r.add_argument("--old", required=True)
    r.add_argument("--new", required=True)
    r.add_argument("--repo", default=str(Path(__file__).resolve().parents[1]))
    sub.add_parser("metrics")
    sub.add_parser("show")
    a = ap.parse_args(argv)
    d = data_dir()
    if a.cmd == "record":
        now = time.time()
        last = (load(d / "history.jsonl") or [{}])[-1]
        if last.get("result") == a.result and last.get("new") == a.new:
            # the same commit failing again on the next 5-minute try (bot code that doesn't
            # compile is retried until main moves on): one failure, not one every 5 minutes
            write_metrics(d, now)
            return 0
        e = {"ts": round(now), "old": a.old, "new": a.new, "result": a.result,
             "commit_times": commit_times(a.repo, a.old, a.new)}
        with open(d / "history.jsonl", "a") as fh:
            fh.write(json.dumps(e) + "\n")
        os.chmod(d / "history.jsonl", 0o644)
        write_metrics(d, now)
    elif a.cmd == "metrics":
        write_metrics(d)
    else:
        m = compute(load(d / "history.jsonl"), time.time())
        for n in WINDOWS:
            x = m[n]
            fmt = lambda s: "—" if s is None else (f"{s / 3600:.1f} h" if s < 172800 else f"{s / 86400:.1f} days")
            fr = "—" if x["failure_ratio"] is None else f"{x['failure_ratio']:.0%}"
            print(f"{n}: {x['deploys']} deploys, lead time median {fmt(x['lead_p50'])} (90%: {fmt(x['lead_p90'])}), "
                  f"failure rate {fr}, time to restore {fmt(x['restore_p50'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
