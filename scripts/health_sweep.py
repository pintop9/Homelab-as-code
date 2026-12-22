#!/usr/bin/env python3
"""
health_sweep.py — one read-only report of everything that looks wrong on this machine.

    python3 scripts/health_sweep.py               # last 24 h, text report
    python3 scripts/health_sweep.py --hours 6     # shorter window
    python3 scripts/health_sweep.py --json        # for tools (Claude's pi-doctor skill, the bot, Hermes)

Checks, each finding tagged PROBLEM (needs fixing) or WARNING (look at it):
  containers   state, health, restart loops, crash exit codes, out-of-memory kills, and a service
               compose should run that has no container at all
  logs         every container's error lines in the window, grouped by message pattern
               (timestamps / numbers / paths / ids replaced) so 500 copies show as one line x500
  services     systemctl --failed, plus the services this Pi depends on
  bot          gsbot tracebacks and errors (journalctl -u gsbot)
  system       journal priority err, drives in the mergerfs pools answering, disks over 90%

Known-harmless lines are filtered with scripts/health-sweep.ignore (one regex per line,
optionally "container: regex"; every entry must say WHY in a comment above it).
Exit code: 0 nothing found · 1 findings · 2 the sweep itself failed.
Read-only: it never restarts, edits or deletes anything. No sudo needed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
IGNORE_FILE = os.path.join(HERE, "health-sweep.ignore")
KEY_SERVICES = ["gsbot", "docker", "ssh", "fail2ban", "ufw", "pi-auto-update.timer"]
POOLS = ["/storage/shows", "/storage/movies"]
# containers that are allowed to be stopped (they exit on purpose, or are off by choice)
MAY_BE_STOPPED = {s for s in os.environ.get("SWEEP_MAY_BE_STOPPED", "").split(",") if s}

ERR_RX = re.compile(
    r"(?i)(\[(ERR|ERROR|FTL|FATAL|CRIT)\]|\blevel=(error|fatal|panic)\b|\b(ERROR|FATAL|CRITICAL|PANIC)\b[:\] ]"
    r"|Traceback \(most recent call last\)|\bException\b|\bsegfault\b|\bOOM\b|out of memory"
    r"|\bpermission denied\b|\bno space left\b|\bread-only file system\b|\bI/O error\b"
    r"|\bconnection refused\b|\btimed? ?out\b.*\b(error|fail)|\bfailed to\b|\bunhandled\b)")


# lines that only continue an error already counted, or are informational despite a scary word
NOISE_RX = re.compile(
    r"(?i)^\s*(The above exception was the direct cause|During handling of the above exception"
    r"|--- End of inner exception stack trace ---|at [\w.<>`]+\(|File \")"
    r"|\b(level=info|INFO|\[INF\]|\[DBG\]|level=debug)\b")


def sh(cmd: list[str] | str, timeout: int = 60) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True, text=True,
                           timeout=timeout, errors="replace")
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, f"(timed out after {timeout}s)"
    except FileNotFoundError as e:
        return 127, str(e)


def load_ignores() -> list[tuple[str, re.Pattern]]:
    out = []
    try:
        with open(IGNORE_FILE, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                scope, rx = "", line
                m = re.match(r"^([A-Za-z0-9_.-]+):\s+(.*)$", line)
                if m:
                    scope, rx = m.group(1), m.group(2)
                try:
                    out.append((scope, re.compile(rx)))
                except re.error as e:
                    print(f"health-sweep.ignore: bad regex {rx!r}: {e}", file=sys.stderr)
    except OSError:
        pass
    return out


def ignored(scope: str, line: str, ignores) -> bool:
    return any((not s or s == scope) and rx.search(line) for s, rx in ignores)


_TS = re.compile(r"^\s*(\[?\d{4}-\d\d-\d\d[T ][\d:.,]+Z?\]?|\[?\d\d:\d\d:\d\d[.\d]*\]?|\d{2}-\d{2} \d\d:\d\d:\d\d)\s*")


def pattern(line: str) -> str:
    """Same message, different numbers/paths/ids → same pattern."""
    s = _TS.sub("", line.strip())
    s = re.sub(r"time=\"[^\"]*\"", "", s)
    s = re.sub(r"(/[\w@.+\-\[\]()' ]+)+(\.\w{2,4})?", "<path>", s)
    s = re.sub(r"\b[0-9a-f]{12,}\b", "<id>", s)
    s = re.sub(r"\b\d+(\.\d+)*\b", "<n>", s)
    s = re.sub(r"\s+", " ", s)
    return s[:180]


def containers() -> list[dict]:
    code, out = sh(["docker", "ps", "-aq"])
    if code != 0:
        raise RuntimeError(f"docker ps failed: {out.strip()[:200]}")
    ids = out.split()
    if not ids:
        return []
    code, out = sh(["docker", "inspect", *ids], timeout=60)
    return json.loads(out) if code == 0 else []


def check_containers(cs: list[dict]) -> list[dict]:
    f = []
    for c in cs:
        name = c["Name"].lstrip("/")
        st = c["State"]
        policy = (c.get("HostConfig") or {}).get("RestartPolicy", {}).get("Name", "")
        health = (st.get("Health") or {}).get("Status")
        if st.get("Restarting"):
            f.append({"level": "PROBLEM", "where": name, "what": "restart loop (keeps crashing)",
                      "detail": f"exit {st.get('ExitCode')} · restarts {c.get('RestartCount')}"})
        elif not st.get("Running") and policy in ("always", "unless-stopped", "on-failure") \
                and name not in MAY_BE_STOPPED:
            f.append({"level": "PROBLEM", "where": name, "what": "stopped but should be running",
                      "detail": f"exit {st.get('ExitCode')} · finished {st.get('FinishedAt', '')[:19]}"
                                + (" · OUT OF MEMORY" if st.get("OOMKilled") else "")
                                + (f" · {st['Error']}" if st.get("Error") else "")})
        if health == "unhealthy":
            log = ((st.get("Health") or {}).get("Log") or [{}])[-1]
            f.append({"level": "PROBLEM", "where": name, "what": "healthcheck says unhealthy",
                      "detail": (log.get("Output") or "").strip()[:200]})
        if st.get("OOMKilled") and st.get("Running"):
            f.append({"level": "WARNING", "where": name, "what": "was killed for lack of memory before",
                      "detail": f"restarts {c.get('RestartCount')}"})
        elif (c.get("RestartCount") or 0) >= 3 and st.get("Running"):
            f.append({"level": "WARNING", "where": name, "what": f"restarted {c['RestartCount']} times",
                      "detail": f"running since {st.get('StartedAt', '')[:19]}"})
    return f


def expected_containers() -> dict[str, int]:
    """{container name: how many compose wants} for this machine: the repo's compose file with the
    machine's own override and the roles in .env, so a service switched off on purpose
    (`scale: 0` in docker-compose.override.yml, or a role this machine doesn't have) isn't expected."""
    repo = os.path.dirname(HERE)
    cmd = ["docker", "compose", "--project-directory", repo, "-f", os.path.join(repo, "docker-compose.yml")]
    override = os.path.join(repo, "docker-compose.override.yml")
    if os.path.isfile(override):
        cmd += ["-f", override]
    code, out = sh(cmd + ["config", "--format", "json"], timeout=60)
    if code != 0:
        return {}
    try:
        services = (json.loads(out).get("services") or {})
    except ValueError:
        return {}
    want = {}
    for svc, d in services.items():
        n = d.get("scale")
        if n is None:
            n = (d.get("deploy") or {}).get("replicas")
        want[d.get("container_name") or svc] = 1 if n is None else int(n)
    return want


def check_missing(cs: list[dict], want: dict[str, int]) -> list[dict]:
    """A service compose should run that has no container at all (not even a stopped one): an
    update that removed it and failed before creating the new one leaves exactly this."""
    have = {c["Name"].lstrip("/") for c in cs}
    return [{"level": "PROBLEM", "where": name, "what": "container missing (compose expects it)",
             "detail": "no container by this name, running or stopped · docker compose up -d " + name}
            for name, n in sorted(want.items())
            if n > 0 and name not in have and name not in MAY_BE_STOPPED]


def check_logs(cs: list[dict], hours: float, ignores) -> list[dict]:
    f = []
    for c in cs:
        name = c["Name"].lstrip("/")
        since = f"{int(hours * 60)}m"
        code, out = sh(["docker", "logs", "--since", since, "--tail", "20000", name], timeout=90)
        groups: Counter = Counter()
        example: dict[str, str] = {}
        for line in out.splitlines():
            if not ERR_RX.search(line) or NOISE_RX.search(line) or ignored(name, line, ignores):
                continue
            p = pattern(line)
            groups[p] += 1
            example.setdefault(p, line.strip()[:300])
        for p, n in groups.most_common(8):
            f.append({"level": "WARNING", "where": name, "what": f"log error x{n}", "detail": example[p],
                      "pattern": p, "count": n})
    return f


def check_services(hours: float, ignores) -> list[dict]:
    f = []
    _, out = sh(["systemctl", "--failed", "--no-legend", "--plain"])
    for line in out.splitlines():
        unit = line.split()[0] if line.split() else ""
        if unit and not ignored("systemd", unit, ignores):
            f.append({"level": "PROBLEM", "where": unit, "what": "systemd unit failed", "detail": line.strip()[:200]})
    for s in KEY_SERVICES:
        _, load = sh(["systemctl", "show", "-p", "LoadState", "--value", s])
        if load.strip() in ("not-found", ""):
            continue                                  # not installed here (e.g. deploys moved to the webhook)
        code, out = sh(["systemctl", "is-active", s])
        state = out.strip()
        if state not in ("active",) and not ignored("systemd", s, ignores):
            f.append({"level": "PROBLEM" if state in ("failed", "inactive") else "WARNING",
                      "where": s, "what": f"service is {state or 'unknown'}", "detail": ""})
    # the bot: tracebacks and errors
    _, out = sh(["journalctl", "-u", "gsbot", "--since", f"-{int(hours * 60)}min", "--no-pager", "-o", "cat"], timeout=60)
    groups: Counter = Counter()
    example: dict[str, str] = {}
    lines = out.splitlines()
    for i, line in enumerate(lines):
        if not ERR_RX.search(line) or ignored("gsbot", line, ignores):
            continue
        if NOISE_RX.search(line) and "Traceback" not in line:
            continue
        if "Traceback" in line:                      # use the last line of the traceback as the message
            j = i + 1
            while j < len(lines) and (lines[j].startswith((" ", "\t")) or not lines[j].strip()):
                j += 1
            line = "Traceback → " + (lines[j] if j < len(lines) else "?")
        p = pattern(line)
        groups[p] += 1
        example.setdefault(p, line.strip()[:300])
    for p, n in groups.most_common(8):
        f.append({"level": "WARNING", "where": "gsbot (bot)", "what": f"bot error x{n}", "detail": example[p],
                  "pattern": p, "count": n})
    # system journal, priority err and worse
    _, out = sh(["journalctl", "-p", "err", "--since", f"-{int(hours * 60)}min", "--no-pager", "-o", "cat"], timeout=60)
    groups = Counter()
    example = {}
    for line in out.splitlines():
        if not line.strip() or ignored("journal", line, ignores):
            continue
        p = pattern(line)
        groups[p] += 1
        example.setdefault(p, line.strip()[:300])
    for p, n in groups.most_common(8):
        f.append({"level": "WARNING", "where": "system journal", "what": f"error x{n}", "detail": example[p],
                  "pattern": p, "count": n})
    return f


def check_storage() -> list[dict]:
    f = []
    for p in POOLS:
        code, _ = sh(["timeout", "8", "ls", p], timeout=12)
        if code != 0:
            f.append({"level": "PROBLEM", "where": p, "what": "pool not readable (drive gone or mergerfs hung)", "detail": f"ls exit {code}"})
    _, out = sh("df -P -x tmpfs -x devtmpfs -x overlay -x squashfs 2>/dev/null | tail -n +2")
    for line in out.splitlines():
        cols = line.split()
        if len(cols) >= 6 and cols[4].rstrip("%").isdigit() and int(cols[4].rstrip("%")) >= 90:
            f.append({"level": "WARNING", "where": cols[5], "what": f"disk {cols[4]} full", "detail": line.strip()})
    return f


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    ignores = load_ignores()
    t0 = time.time()
    try:
        cs = containers()
        findings = check_containers(cs) + check_missing(cs, expected_containers()) + check_storage() + check_services(a.hours, ignores) + \
            check_logs(cs, a.hours, ignores)
    except Exception as e:  # noqa: BLE001
        print(f"health sweep failed: {e}", file=sys.stderr)
        return 2
    findings.sort(key=lambda x: (x["level"] != "PROBLEM", x["where"]))
    if a.json:
        print(json.dumps({"hours": a.hours, "containers": len(cs), "seconds": round(time.time() - t0, 1),
                          "findings": findings}, indent=1))
        return 1 if findings else 0
    probs = [x for x in findings if x["level"] == "PROBLEM"]
    warns = [x for x in findings if x["level"] == "WARNING"]
    print(f"Health sweep · last {a.hours:g} h · {len(cs)} containers · {time.time() - t0:.0f} s")
    print(f"{len(probs)} PROBLEM · {len(warns)} WARNING" + ("  ✅ all clear" if not findings else ""))
    by = defaultdict(list)
    for x in findings:
        by[x["where"]].append(x)
    for where, xs in by.items():
        print(f"\n== {where}")
        for x in xs:
            print(f"  {x['level']}: {x['what']}")
            if x.get("detail"):
                print(f"     {x['detail']}")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
