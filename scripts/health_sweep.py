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
  uplink       the uplink monitor's state now (router, internet, DNS, tunnel, public address), and
               the incidents the bot recorded in the window: timeouts logged while the line was
               bad are the line's, not each app's

Known-harmless lines are filtered with scripts/health-sweep.ignore (one regex per line,
optionally "container: regex"; every entry must say WHY in a comment above it).
Exit code: 0 nothing found · 1 findings · 2 the sweep itself failed.
Read-only: it never restarts, edits or deletes anything. No sudo needed.
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
IGNORE_FILE = os.path.join(HERE, "health-sweep.ignore")
KEY_SERVICES = ["gsbot", "docker", "ssh", "fail2ban", "ufw", "pi-github-webhook", "offsite-watch",
                "offsite-sync.timer", "pi-ci-switch.timer", "pi-steps.socket"]
# may be switched off on purpose (disabled): no finding then. Not the firewall, Docker, SSH or the bot.
OPTIONAL_SERVICES = {"pi-github-webhook", "offsite-watch", "offsite-sync.timer", "pi-ci-switch.timer", "pi-steps.socket"}
POOLS = ["/storage/shows", "/storage/movies"]
UPLINK_STATUS_URL = os.environ.get("UPLINK_STATUS_URL", "http://127.0.0.1:9104/status")
UPLINK_STATE_FILE = os.environ.get("UPLINK_STATE_FILE", os.path.join(HERE, "gsbot", "uplink_state.json"))
UPLINK_WORDS = {"degraded": "the line is dropping packets", "public": "Jellyfin's public address doesn't answer",
                "tunnel": "the tunnel to Cloudflare is down", "dns": "DNS doesn't answer",
                "internet": "no internet (the router answers)", "router": "the router doesn't answer"}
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


# A log line can carry a key in a URL (Sonarr logs Jackett's as ...&apikey=<key>&...). The report is
# shown in Telegram and pasted into chats, so the value never leaves this script.
_SECRET_RX = re.compile(r"(?i)\b(api_?key|access_?token|token|password|passwd|secret|x-api-key)(\s*[=:]\s*)"
                        r"(?!\(removed\))[^\s&\"',;)]{6,}")


def hide_secrets(text: str) -> str:
    return _SECRET_RX.sub(r"\1\2(removed)", text or "")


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


def local(iso: str) -> str:
    """One of Docker's timestamps (UTC) on the Pi's clock: "2026-12-25 08:39:00"."""
    try:
        t = calendar.timegm(time.strptime((iso or "")[:19], "%Y-%m-%dT%H:%M:%S"))
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
    except (ValueError, OverflowError):
        return iso or "?"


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
                      "detail": f"exit {st.get('ExitCode')} · finished {local(st.get('FinishedAt', ''))}"
                                + (" · OUT OF MEMORY" if st.get("OOMKilled") else "")
                                + (f" · {st['Error']}" if st.get("Error") else "")})
        # Docker keeps a stopped container's last health result: only a running one is unhealthy
        # (a stopped one that should run is reported above; one stopped on purpose is fine).
        if health == "unhealthy" and st.get("Running"):
            log = ((st.get("Health") or {}).get("Log") or [{}])[-1]
            f.append({"level": "PROBLEM", "where": name, "what": "healthcheck says unhealthy",
                      "detail": (log.get("Output") or "").strip()[:200]})
        if st.get("OOMKilled") and st.get("Running"):
            f.append({"level": "WARNING", "where": name, "what": "was killed for lack of memory before",
                      "detail": f"restarts {c.get('RestartCount')}"})
        elif (c.get("RestartCount") or 0) >= 3 and st.get("Running"):
            f.append({"level": "WARNING", "where": name, "what": f"restarted {c['RestartCount']} times",
                      "detail": f"running since {local(st.get('StartedAt', ''))}"})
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


TS_RX = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\S* ?")
MAX_LINES = 20000


def newest(lines: list[str]) -> str:
    """The latest of Docker's own timestamps (UTC, so they compare as text), "" when there is none."""
    return max((m.group(1) for m in map(TS_RX.match, lines) if m), default="")


def read_log(name: str, minutes: int) -> tuple[list[str], tuple[str, str] | None]:
    """The container's log lines of the last `minutes`, and the stretch that can't be read, if any.
    A power cut leaves zero bytes in the log file, and `docker logs` stops there without a word: every newer
    line is missing (on 2026-12-25 six apps looked silent for hours after a cut). Reading from the end
    works as long as it doesn't reach the damage, so the most lines that still can be read are found."""
    def read(tail: int) -> list[str]:
        return sh(["docker", "logs", "-t", "--since", f"{minutes}m", "--tail", str(tail), name], timeout=90)[1].splitlines()
    lines, hole = read(MAX_LINES), None
    last, seen = newest(read(1)), newest(lines)
    if last > seen:                                   # there is a newer line than what came back
        low, high, best = 1, MAX_LINES, []
        while low <= high:
            mid = (low + high) // 2
            got = read(mid)
            if newest(got) >= last:
                best, low = got, mid + 1
                if len(got) < mid:                    # the whole window, and all of it readable
                    break
            else:
                high = mid - 1
        after = [ln for ln in best if (m := TS_RX.match(ln)) and m.group(1) > seen]
        if len(after) > 5:                            # a few lines: just written while we read
            hole = (seen, min(TS_RX.match(ln).group(1) for ln in after))
        lines += after
    return [TS_RX.sub("", ln) for ln in lines], hole


def check_logs(cs: list[dict], hours: float, ignores) -> list[dict]:
    f = []
    for c in cs:
        name = c["Name"].lstrip("/")
        lines, hole = read_log(name, int(hours * 60))
        if hole:
            f.append({"level": "WARNING", "where": name, "what": "part of its log can't be read",
                      "detail": f"damaged by a power cut: lines may be missing between {local(hole[0]) if hole[0] else 'the start'} and {local(hole[1])}",
                      "pattern": "log damaged", "count": 1})
        groups: Counter = Counter()
        example: dict[str, str] = {}
        for line in lines:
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
            continue                                  # not installed here (e.g. no offsite box)
        code, out = sh(["systemctl", "is-active", s])
        state = out.strip()
        if state == "inactive" and s in OPTIONAL_SERVICES:
            _, enabled = sh(["systemctl", "show", "-p", "UnitFileState", "--value", s])
            if enabled.strip() in ("disabled", "masked"):
                continue                              # switched off on purpose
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


def uplink_now() -> dict | None:
    """The uplink monitor's answer (monitoring/uplink/exporter.py), None when it isn't running."""
    try:
        with urllib.request.urlopen(UPLINK_STATUS_URL, timeout=5) as r:
            st = json.loads(r.read(200_000))
        return st if isinstance(st, dict) and st.get("fresh") else None
    except Exception:  # noqa: BLE001  (monitoring off, or not deployed: nothing to say)
        return None


def uplink_incidents() -> list[dict]:
    """What the bot's /uplink recorded (scripts/gsbot/uplink_state.json): past incidents, then an open one."""
    try:
        with open(UPLINK_STATE_FILE, encoding="utf-8") as fh:
            saved = json.load(fh)
    except (OSError, ValueError):
        return []
    if not isinstance(saved, dict):
        return []
    items = [i for i in saved.get("incidents") or [] if isinstance(i, dict)]
    if isinstance(saved.get("open"), dict):
        items.append(saved["open"])
    return items


def _minutes(seconds: float) -> str:
    m = int(max(0, seconds) // 60)
    return f"{m // 60} h {m % 60} min" if m >= 60 else f"{m} min"


def check_uplink(st: dict | None, incidents: list[dict], hours: float, now: float | None = None) -> list[dict]:
    now = now or time.time()
    f = []
    state = (st or {}).get("state")
    if state in UPLINK_WORDS:
        since = float(st.get("since") or now)
        f.append({"level": "WARNING" if state == "degraded" else "PROBLEM", "where": "uplink",
                  "what": f"{UPLINK_WORDS[state]}, for {_minutes(now - since)} now",
                  "detail": "the bot's /uplink and Grafana's Uplink dashboard show each part"})
    for inc in incidents:
        try:
            start, end = float(inc["start"]), inc.get("end")
            if end is None or float(end) < now - hours * 3600:
                continue                      # still running (reported above), or before the window
            end = float(end)
        except (KeyError, TypeError, ValueError):
            continue
        worst = UPLINK_WORDS.get(inc.get("worst"), str(inc.get("worst")))
        loss = inc.get("max_loss") or 0
        f.append({"level": "WARNING", "where": "uplink",
                  "what": (f"incident {time.strftime('%d %b %H:%M', time.localtime(start))}"
                           f"–{time.strftime('%H:%M', time.localtime(end))} ({_minutes(end - start)}): {worst}"
                           + (f", up to {loss * 100:.0f}% of packets re-sent" if loss >= 0.01 else "")),
                  "detail": "timeouts and connection errors logged in that time are the line's, not each app's"})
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
        findings = check_containers(cs) + check_missing(cs, expected_containers()) + check_storage() + \
            check_uplink(uplink_now(), uplink_incidents(), a.hours) + check_services(a.hours, ignores) + \
            check_logs(cs, a.hours, ignores)
    except Exception as e:  # noqa: BLE001
        print(f"health sweep failed: {e}", file=sys.stderr)
        return 2
    findings.sort(key=lambda x: (x["level"] != "PROBLEM", x["where"]))
    for x in findings:
        for field in ("what", "detail"):
            if x.get(field):
                x[field] = hide_secrets(x[field])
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
