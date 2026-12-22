"""container_check: one container in depth, read-only, ending in a verdict on whether a restart helps.

Runs ON the Pi (sent by hermes-ssh's container_check tool) as the SSH user, no sudo, standard library only.
Usage: python3 container_check.py <container> [minutes of logs, default 30]

It gathers state, CPU/memory (3 samples), the busiest processes and threads, CPU throttling, the
network container it depends on (gluetun) and the recent logs, then prints FINDING / CAUSE / RESTART /
VERDICT lines so the 8B model can explain the cause instead of reaching for restart_container.
analyze() is pure (no docker calls) so it can be unit-tested.
"""
import calendar
import json
import re
import subprocess
import sys
import time

ERR = re.compile(r"error|fatal|panic|exception|traceback|out of memory|oom|killed|denied|refused|"
                 r"timed? ?out|unreachable|no such|not found|cannot|can't|failed|missing|invalid", re.I)
DEPENDENCY = re.compile(r"refused|unreachable|timed? ?out|no route to host|name resolution|could not resolve|"
                        r"temporary failure in name|host not found|connection reset|econnrefused", re.I)
CONFIG = re.compile(r"missing|not set|no such file|permission denied|invalid|parse error|syntax error|"
                    r"unknown (option|flag|key)|bad config|config.*(error|invalid)", re.I)
DISK = re.compile(r"no space left|read-only file system|input/output error|disk.*full|database disk image is malformed", re.I)


def sh(cmd, timeout=20):
    try:
        return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def ago(seconds):
    s = int(max(seconds, 0))
    if s < 3600:
        return f"{s // 60} min"
    if s < 86400:
        return f"{s // 3600} h {s % 3600 // 60} min"
    return f"{s // 86400} d {s % 86400 // 3600} h"


def since(iso, now):
    """Seconds since a docker timestamp (UTC), or None."""
    try:
        return now - calendar.timegm(time.strptime((iso or "")[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None


def pct(text):
    try:
        return float((text or "").strip().rstrip("%"))
    except ValueError:
        return 0.0


def cut(line, n=200):
    line = line.rstrip()
    return line if len(line) <= n else line[:n] + "..."


def masked_counts(lines):
    """Error lines grouped with digits masked, most frequent first: [(count, line)]."""
    counts = {}
    for l in lines:
        k = re.sub(r"\d+", "N", l.strip())
        counts[k] = counts.get(k, 0) + 1
    return sorted(((n, k) for k, n in counts.items()), reverse=True)


def squeeze(lines):
    """Collapse runs of the same line so repeated output costs one line."""
    out, prev, n = [], None, 0
    for l in lines:
        if l == prev:
            n += 1
            continue
        if n:
            out.append(f"  [same line {n} more times]")
        out.append(l)
        prev, n = l, 0
    if n:
        out.append(f"  [same line {n} more times]")
    return out


def limit_cores(hc):
    nano, quota, period = hc.get("NanoCpus") or 0, hc.get("CpuQuota") or 0, hc.get("CpuPeriod") or 0
    if nano:
        return nano / 1e9
    if quota > 0 and period > 0:
        return quota / period
    return None


# ---------------------------------------------------------------------------------------------------
def analyze(c, now, cpu=None, mem_pct=0.0, top=None, log_lines=None, dep=None, throttled=None):
    """Decide what is wrong and whether a restart helps. Pure: everything is passed in.

    c: docker inspect object. cpu: CPU% samples. top: [(pid, pcpu, etime, args)] busiest first.
    log_lines: recent log lines. dep: (name, state, health) of the container whose network it uses.
    throttled: share (0-1) of CPU periods throttled during the samples.
    Returns (findings, cause, restart, verdict, next_steps).
    """
    st, hc = c.get("State") or {}, c.get("HostConfig") or {}
    name = (c.get("Name") or "").lstrip("/")
    cpu, top, log_lines = cpu or [], top or [], log_lines or []
    running, restarting = bool(st.get("Running")), bool(st.get("Restarting"))
    exitc, oom, rcount = st.get("ExitCode", 0), bool(st.get("OOMKilled")), c.get("RestartCount", 0)
    health = (st.get("Health") or {}).get("Status", "")
    up = since(st.get("StartedAt"), now) if running else None
    errs = [l for l in log_lines if ERR.search(l)]
    grouped = masked_counts(errs)
    top_err = grouped[0][1] if grouped else ""
    dep_err = [l for l in errs if DEPENDENCY.search(l)]
    cfg_err = [l for l in errs if CONFIG.search(l)]
    disk_err = [l for l in errs if DISK.search(l)]
    findings, nxt = [], []

    def out(cause, restart, verdict):
        return findings, cause, restart, verdict, nxt

    # 1. the network container it depends on (qbittorrent, jackett, flaresolverr -> gluetun)
    if dep and (dep[1] != "running" or dep[2] == "unhealthy"):
        findings.append(f"it uses {dep[0]}'s network, and {dep[0]} is {dep[1]}{', ' + dep[2] if dep[2] else ''}")
        nxt.append(f"container_check(container=\"{dep[0]}\")")
        return out(f"{dep[0]} is down, so {name} has no network",
                   f"won't help yet: fix {dep[0]} first; after that, restarting {name} is the usual step",
                   f"PROBLEM: {name} depends on {dep[0]}, which is {dep[1]}")
    # 2. memory limit
    if oom:
        findings.append(f"the kernel killed it for using all its memory (OOMKilled=true, exit {exitc})")
        nxt.append("ssh_diagnose(check=\"oom\")")
        return out("it hit its memory limit (mem_limit) or the Pi ran out of RAM",
                   "stopgap only: it will be killed again; propose a higher mem_limit or find what grew",
                   f"PROBLEM: {name} was OOM-killed")
    # 3. crash loop
    if restarting or (rcount >= 3 and (up is None or up < 3600)):
        findings.append(f"restart loop: {rcount} restarts" + (f", up only {ago(up)}" if up is not None else ""))
        if top_err:
            findings.append(f"the error it keeps hitting: {cut(top_err, 160)}")
        cause = ("a dependency it can't reach" if dep_err else "a config, env or file problem" if cfg_err
                 else "a storage problem" if disk_err else "the error in its logs")
        nxt.append(f"log_search(text=\"<a phrase from that error>\", where=\"{name}\")")
        return out(cause, "won't help: Docker is already restarting it and it fails the same way",
                   f"PROBLEM: {name} is crash-looping")
    # 4. stopped
    if not running:
        if exitc == 0:
            findings.append("it exited with code 0: it finished on its own, nothing crashed")
            return out("normal exit (a one-shot job, or someone stopped it)",
                       "not needed, unless it should run all the time",
                       f"OK: {name} is stopped after a clean exit")
        meaning = {126: "its command can't be executed (image or entrypoint problem)",
                   127: "its command was not found (image or entrypoint problem)",
                   137: "it was killed with SIGKILL (docker stop/kill, or the Pi ran out of memory)",
                   139: "it crashed (segfault)", 143: "it was stopped with SIGTERM (a normal stop)",
                   1: "the app quit with an error", 2: "the app quit with an error (often bad config or arguments)"}
        findings.append(f"stopped, exit {exitc}: {meaning.get(exitc, 'the app quit with an error')}")
        if top_err:
            findings.append(f"last error: {cut(top_err, 160)}")
        if exitc in (126, 127):
            return out("the image or its entrypoint is broken", "won't help: it will fail to start the same way",
                       f"PROBLEM: {name} can't start (exit {exitc})")
        if cfg_err:
            return out("a config, env or file problem", "won't help until the config is fixed",
                       f"PROBLEM: {name} stopped on a config error")
        if dep_err:
            nxt.append("network_check(check=\"internet\") or container_check on the service it names")
            return out("a dependency it couldn't reach", "may help once that dependency answers again: check it first",
                       f"PROBLEM: {name} stopped, it couldn't reach a dependency")
        if disk_err:
            nxt.append("ssh_diagnose(check=\"mergerfs\")")
            return out("a storage problem (full or read-only disk)", "won't help until the storage is fixed",
                       f"PROBLEM: {name} stopped on a storage error")
        if exitc == 143:
            return out("someone or something stopped it", "a start is fine if it should be running",
                       f"WARNING: {name} was stopped")
        if exitc == 137:
            nxt.append("ssh_diagnose(check=\"oom\")")
        return out("see the last error above", "may help if the error was a one-off; say what you saw first",
                   f"PROBLEM: {name} is stopped (exit {exitc})")
    # 5. running: CPU
    peak = max(cpu) if cpu else 0.0
    cores = limit_cores(hc)
    cap = cores * 100 if cores else None
    high = peak >= 80 or (cap is not None and peak >= 0.8 * cap)
    if high:
        lim = f" of its {cores:g}-core limit" if cores else " (no CPU limit)"
        findings.append(f"CPU {peak:.0f}% (100% = one core){lim}; samples {', '.join(f'{x:.0f}%' for x in cpu)}")
        if top:
            pid, pc, et, args = top[0]
            findings.append(f"busiest process: PID {pid} at {pc}% CPU, running for {et}: {cut(args, 120)}")
        if throttled is not None and throttled >= 0.2:
            findings.append(f"throttled in {throttled:.0%} of CPU periods: its limit holds it back, so it is slow, not broken")
        spread = sum(1 for x in cpu if x >= 0.7 * peak)
        if spread < 2:
            why = "a short spike: it dropped in the other samples"
        elif grouped and grouped[0][0] >= 20 and (dep_err or "retry" in top_err.lower() or "reconnect" in top_err.lower()):
            why = f"a retry loop: the same error {grouped[0][0]} times ({cut(top_err, 100)})"
        elif mem_pct >= 90:
            why = f"memory pressure: it uses {mem_pct:.0f}% of its memory limit, so it spends CPU on garbage collection or swapping"
        elif up is not None and up < 900:
            why = f"startup work: it started {ago(up)} ago (scans, migrations, cache warm-up are normal)"
        elif not log_lines:
            why = "busy with no log output: a long job or a loop inside the app; the process and threads above say which"
        else:
            why = "real work: see what the busiest process is doing in the last log lines"
        return out(why, "won't fix high CPU: it comes back after a restart; explain the process and fix the cause"
                   + (" (a runaway loop can be restarted as a stopgap if the owner agrees)" if why.startswith("busy with no log") else ""),
                   f"WARNING: {name} is using {peak:.0f}% CPU")
    # 6. running: unhealthy
    if health == "unhealthy":
        hl = ((st.get("Health") or {}).get("Log") or [{}])[-1]
        findings.append(f"healthcheck failing (streak {(st.get('Health') or {}).get('FailingStreak', '?')}): "
                        f"{cut((hl.get('Output') or '').strip() or 'exit ' + str(hl.get('ExitCode')), 160)}")
        if dep_err:
            return out("a dependency it can't reach", "won't help: fix what it can't reach",
                       f"PROBLEM: {name} is unhealthy, it can't reach a dependency")
        if cfg_err or disk_err:
            return out("config or storage errors in its logs", "won't help until that is fixed",
                       f"PROBLEM: {name} is unhealthy")
        return out("the app stopped answering its healthcheck and the logs show no other cause",
                   "may help (a hung app); quote the healthcheck failure when you ask the owner",
                   f"PROBLEM: {name} is unhealthy")
    # 7. running, errors in the logs
    if len(errs) >= 5:
        findings.append(f"{len(errs)} error lines in the recent logs; most common: {cut(top_err, 160)}")
        cause = ("a dependency it can't reach" if dep_err else "a config problem" if cfg_err
                 else "a storage problem" if disk_err else "see the error lines")
        return out(cause, "not needed while it runs; fix the cause of the errors",
                   f"WARNING: {name} is running but logging errors")
    findings.append(f"running {ago(up) if up is not None else '?'}, {rcount} restarts, CPU {peak:.0f}%, "
                    f"health {health or 'no healthcheck'}, no error pattern in the recent logs")
    return out("nothing wrong found", "not needed", f"OK: {name} looks fine")


# ---------------------------------------------------------------------------------------------------
def cgroup_cpu_stat(cid):
    for p in (f"/sys/fs/cgroup/system.slice/docker-{cid}.scope/cpu.stat", f"/sys/fs/cgroup/docker/{cid}/cpu.stat",
              f"/sys/fs/cgroup/cpu,cpuacct/docker/{cid}/cpu.stat", f"/sys/fs/cgroup/cpu/docker/{cid}/cpu.stat"):
        try:
            with open(p, encoding="utf-8") as f:
                return {k: int(v) for k, v in (l.split() for l in f if len(l.split()) == 2)}
        except (OSError, ValueError):
            continue
    return None


def main(name, minutes):
    now = time.time()
    try:
        c = json.loads(sh(f"docker inspect {name}") or "[]")[0]
    except (ValueError, IndexError):
        names = sh("docker ps -a --format '{{.Names}}'").split()
        print(f"ERROR: no container named '{name}'. Containers: {', '.join(sorted(names)) or 'none (is Docker running?)'}")
        return
    st, hc = c["State"], c["HostConfig"]
    running = st.get("Running") and not st.get("Restarting")
    health = (st.get("Health") or {}).get("Status", "-")
    up = since(st.get("StartedAt"), now)
    state = "restarting" if st.get("Restarting") else st.get("Status", "?")
    print(f"== {name}: {state}" + (f" for {ago(up)}" if running and up is not None else "")
          + f", restarts {c.get('RestartCount', 0)}, health {health}, exit {st.get('ExitCode')}, "
            f"oom {'YES' if st.get('OOMKilled') else 'no'}, restart policy {hc['RestartPolicy']['Name'] or 'no'}")
    if not running and not st.get("FinishedAt", "").startswith("0001"):
        fin = since(st.get("FinishedAt"), now)
        if fin is not None:
            print(f"stopped {ago(fin)} ago")
    cores = limit_cores(hc)
    mem = hc.get("Memory") or 0
    print(f"image {c['Config']['Image']}; limits: CPU {f'{cores:g} core(s)' if cores else 'none'}, "
          f"memory {f'{mem // 1048576} MB' if mem else 'none'}")
    dep = None
    nm = hc.get("NetworkMode") or ""
    if nm.startswith("container:"):
        try:
            d = json.loads(sh(f"docker inspect {nm.split(':', 1)[1]}") or "[]")[0]
            dep = (d["Name"].lstrip("/"), "restarting" if d["State"].get("Restarting") else d["State"].get("Status", "?"),
                   (d["State"].get("Health") or {}).get("Status", ""))
            print(f"network: uses {dep[0]}'s network ({dep[0]} is {dep[1]}{', ' + dep[2] if dep[2] else ''})")
        except (ValueError, IndexError, KeyError):
            print(f"network: uses another container's network ({nm}), which was not found")
            dep = ("its network container", "missing", "")

    cpu, mem_pct, top, throttled = [], 0.0, [], None
    if running:
        t0 = cgroup_cpu_stat(c["Id"])
        print("\n== CPU and memory, 3 samples (100% = one full core)")
        for _ in range(3):
            row = sh(f"docker stats --no-stream --format '{{{{.CPUPerc}}}}|{{{{.MemUsage}}}}|{{{{.MemPerc}}}}|{{{{.PIDs}}}}' {name}", 20)
            f = (row.split("|") + ["", "", "", ""])[:4]
            cpu.append(pct(f[0]))
            mem_pct = max(mem_pct, pct(f[2]))
            print(f"  CPU {f[0]:>7}  memory {f[1]} ({f[2]})  processes {f[3]}")
        t1 = cgroup_cpu_stat(c["Id"])
        if t0 and t1 and t1.get("nr_periods", 0) > t0.get("nr_periods", 0):
            throttled = (t1.get("nr_throttled", 0) - t0.get("nr_throttled", 0)) / (t1["nr_periods"] - t0["nr_periods"])
            print(f"  throttled by its CPU limit in {throttled:.0%} of periods during the samples")
        rows = sh(f"docker top {name} -eo pid,pcpu,pmem,etime,args", 15).splitlines()[1:]
        for r in rows:
            p = r.split(None, 4)
            if len(p) == 5:
                top.append((p[0], p[1], p[3], p[4]))
        top.sort(key=lambda t: pct(t[1]), reverse=True)
        print(f"\n== busiest processes in {name} (host PIDs)")
        print("    PID  %CPU  RUNNING FOR  COMMAND")
        for pid, pc, et, args in top[:6]:
            print(f"  {pid:>5} {pc:>5}  {et:>11}  {cut(args, 110)}")
        if len(top) > 6:
            print(f"  (+{len(top) - 6} more)")
        if top and max(cpu or [0]) >= min(80, 0.8 * (limit_cores(hc) or 1) * 100):
            th = sh(f"ps -L -o tid=,pcpu=,comm= -p {top[0][0]} | sort -k2 -rn | head -n 5")
            if th and len(th.splitlines()) > 1:
                print(f"\n== busiest threads of PID {top[0][0]} (TID %CPU NAME)")
                print("  " + th.replace("\n", "\n  "))

    window = f"--since {minutes}m " if running else ""
    logs = sh(f"docker logs {window}--tail 300 {name} 2>&1", 30).splitlines()
    errs = [l for l in logs if ERR.search(l)]
    where = f"past {minutes} min" if running else "before it stopped"
    print(f"\n== logs ({where}, last 300 lines at most): {len(logs)} lines, {len(errs)} look like errors")
    if errs:
        print("  most repeated errors (count, digits masked):")
        for n, l in masked_counts(errs)[:4]:
            print(f"  {n:>5}  {cut(l, 180)}")
    if logs:
        print("  last lines:")
        for l in squeeze([cut(x, 180) for x in logs[-10:]]):
            print("    " + l if not l.startswith("  [") else "  " + l)
    elif running:
        print(f"  (nothing logged in {minutes} min)")

    findings, cause, restart, verdict, nxt = analyze(c, now, cpu, mem_pct, top, logs, dep, throttled)
    print()
    for f in findings:
        print(f"FINDING: {f}")
    print(f"CAUSE: {cause}")
    print(f"RESTART: {restart}")
    for n in nxt:
        print(f"next: {n}")
    print(f"VERDICT: {verdict}")


if __name__ == "__main__":
    if len(sys.argv) < 2 or not re.match(r"^[A-Za-z0-9@._-]{1,128}$", sys.argv[1]):
        sys.exit("ERROR: usage: container_check.py <container> [minutes]")
    try:
        mins = max(5, min(int(sys.argv[2]), 1440)) if len(sys.argv) > 2 else 30
    except ValueError:
        mins = 30
    main(sys.argv[1], mins)
