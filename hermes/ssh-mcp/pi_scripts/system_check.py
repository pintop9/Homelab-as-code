"""system_check: focused read-only checks on the Pi, each with a plain-words verdict.

Runs ON the Pi (sent by hermes-ssh's system_check tool) as the SSH user, no sudo, standard library only.
Usage: python3 system_check.py <check>
Checks: hardware, processes, oom, boots, time, timers, security, containers, endpoints.
"""
import calendar
import json
import os
import re
import subprocess
import sys
import time


def sh(cmd, timeout=15):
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


def verdict(problems, warnings):
    if problems:
        print(f"VERDICT: PROBLEM: {problems[0]}" + (f" (+{len(problems) - 1} more above)" if len(problems) > 1 else ""))
    elif warnings:
        print(f"VERDICT: WARNING: {warnings[0]}" + (f" (+{len(warnings) - 1} more above)" if len(warnings) > 1 else ""))
    else:
        print("VERDICT: OK")


# ---------------------------------------------------------------------------------------------------
THROTTLE = {0: "under-voltage", 1: "ARM frequency capped", 2: "throttled", 3: "soft temperature limit"}


def hardware():
    p, w = [], []
    model = open("/proc/device-tree/model").read().strip("\x00\n ") if os.path.exists("/proc/device-tree/model") else "?"
    print(f"model: {model}")
    t = re.search(r"([\d.]+)", sh("vcgencmd measure_temp"))
    temp = float(t.group(1)) if t else None
    print(f"CPU temperature: {temp if temp is not None else '?'}C (Pi 4/5: soft limit 80C, hard limit 85C)")
    if temp is not None and temp >= 80:
        p.append(f"CPU at {temp:.0f}C: cooling problem")
    elif temp is not None and temp >= 70:
        w.append(f"CPU warm at {temp:.0f}C")
    m = re.search(r"0x[0-9a-fA-F]+", sh("vcgencmd get_throttled"))
    if m:
        v = int(m.group(0), 16)
        now = [n for b, n in THROTTLE.items() if v & (1 << b)]
        past = [n for b, n in THROTTLE.items() if v & (1 << (b + 16))]
        print(f"throttle code {m.group(0)}: now: {', '.join(now) or 'nothing'}; since boot: {', '.join(past) or 'nothing'}")
        if "under-voltage" in now:
            p.append("UNDER-VOLTAGE right now: the power supply or USB-C cable is too weak (USB drives can drop)")
        elif now:
            p.append("CPU is being slowed right now: " + ", ".join(now))
        elif "under-voltage" in past:
            w.append("under-voltage happened since boot: power supply or cable is marginal")
        elif past:
            w.append("throttling happened since boot: " + ", ".join(past))
    arm = re.search(r"=(\d+)", sh("vcgencmd measure_clock arm"))
    mx = re.search(r"=(\d+)", sh("vcgencmd get_config arm_freq"))
    print(f"ARM clock: {int(arm.group(1)) // 1000000 if arm else '?'} MHz now, max {mx.group(1) if mx else '?'} MHz")
    print(f"core voltage: {sh('vcgencmd measure_volts core').replace('volt=', '') or '?'}")
    uv = sh("journalctl -k -b --no-pager 2>/dev/null | grep -ciE 'under-?voltage detected'")
    print(f"'Undervoltage detected' kernel messages this boot: {uv or 0}")
    if uv and uv != "0" and not any("voltage" in x for x in p + w):
        w.append(f"{uv} under-voltage messages in the kernel log this boot")
    fw = sh("vcgencmd version | head -n 1")
    bl = sh("vcgencmd bootloader_version | head -n 1")
    print(f"firmware: {fw or '?'}; bootloader: {bl or '?'}")
    # SD card / boot drive
    root = sh("findmnt -n -o SOURCE /")
    dev = re.sub(r"p?\d+$", "", os.path.basename(root))
    base = f"/sys/block/{dev}/device"
    if dev.startswith("mmcblk") and os.path.isdir(base):
        name = sh(f"cat {base}/name"); date = sh(f"cat {base}/date")
        print(f"boot drive: SD card {name} made {date} ({root})")
        life = sh(f"cat {base}/life_time 2>/dev/null")
        if life:
            print(f"  wear estimate (life_time, 0x01=0-10% ... 0x0b=worn out): {life}")
    else:
        print(f"boot drive: {root} ({dev})")
    sd_err = sh("journalctl -k -b --no-pager 2>/dev/null | grep -iE 'mmc[0-9].*(error|timeout)|mmcblk.*error' | tail -n 3")
    if sd_err:
        w.append("SD card errors in the kernel log this boot")
        print("SD card errors:\n  " + sd_err.replace("\n", "\n  "))
    ro = [l.split()[1] for l in open("/proc/mounts") if l.split()[1] == "/" and "ro" in l.split()[3].split(",")]
    if ro:
        p.append("the root filesystem is READ-ONLY (SD card errors?)")
    swaps = [l.split() for l in open("/proc/swaps").read().splitlines()[1:]]
    for s in swaps:
        print(f"swap {s[0]} ({'compressed RAM' if 'zram' in s[0] else 'disk'}): {int(s[3]) // 1024} of {int(s[2]) // 1024} MB used")
    verdict(p, w)


# ---------------------------------------------------------------------------------------------------
def processes():
    p, w = [], []
    n = os.cpu_count() or 4
    l1, l5, l15 = os.getloadavg()
    print(f"load 1/5/15 min: {l1:.2f} {l5:.2f} {l15:.2f} on {n} cores (above {n} = more work than cores)")
    if l5 > 2 * n:
        p.append(f"overloaded: 5-min load {l5:.1f} on {n} cores")
    elif l5 > n:
        w.append(f"busy: 5-min load {l5:.1f} on {n} cores")
    print("\n== top CPU over the last 2 seconds (containers show as their program name)")
    top = sh("top -b -n 2 -d 2 -w 200 | awk '/^top -/{n++} n==2' | sed -n '/^ *PID/,$p'", 15).splitlines()
    rows = [l for l in top[1:] if l.split() and l.split()[-1] not in ("top", "awk", "sed")
            and l.split()[0] != str(os.getpid())]
    print("    PID USER       %CPU %MEM COMMAND")
    for l in rows[:8]:
        f = l.split()
        if len(f) >= 12:
            print(f"{f[0]:>7} {f[1]:10} {f[8]:>5} {f[9]:>4} {' '.join(f[11:])[:40]}")
    print("\n== top memory (RSS MB)")
    print(sh("ps -eo pid,user:10,rss,comm --sort=-rss | head -n 9 | awk 'NR==1{print \"  PID USER        RSS_MB COMMAND\"; next} {printf \"%5d %-10s %7.0f %s\\n\", $1, $2, $3/1024, $4}'"))
    states = sh("ps -eo stat=").split()
    z = sum(1 for s in states if s.startswith("Z"))
    d = sh("ps -eo stat=,pid=,comm=,wchan:20= | awk '$1 ~ /^D/'")
    print(f"\nprocesses: {len(states)} total, {z} zombie, {len(d.splitlines()) if d else 0} stuck waiting on disk (D)")
    if d:
        print("  " + d.replace("\n", "\n  "))
        w.append("processes stuck waiting on disk (a slow or failing drive)")
    if z > 5:
        w.append(f"{z} zombie processes (a parent is not reaping its children)")
    vm = sh("vmstat 1 3 | tail -n 1").split()
    if len(vm) >= 16:
        print(f"CPU right now: user {vm[12]}%, system {vm[13]}%, idle {vm[14]}%, waiting on disk {vm[15]}%")
        if int(vm[15]) >= 30:
            w.append(f"CPU spends {vm[15]}% waiting on disk: storage is the bottleneck")
    print("\n== per container (docker stats)")
    print(sh("docker stats --no-stream --format 'table {{.Name}}\\t{{.CPUPerc}}\\t{{.MemUsage}}\\t{{.MemPerc}}' 2>&1", 30))
    verdict(p, w)


# ---------------------------------------------------------------------------------------------------
def oom():
    w = []
    log = sh("journalctl -k --since -7d --no-pager 2>/dev/null | grep -E 'Killed process|Memory cgroup out of memory|invoked oom-killer' | tail -n 40", 30)
    kills = re.findall(r"^(\w{3} \d+ [\d:]+).*Killed process \d+ \(([^)]+)\).*?anon-rss:(\d+)kB", log, re.M)
    cg = len(re.findall(r"Memory cgroup out of memory", log))
    print(f"== OOM kills in the kernel log, last 7 days (journal kept since {sh('journalctl --list-boots --no-pager | sed -n 2p | cut -c38-60') or '?'})")
    if kills:
        for when, proc, rss in kills[-12:]:
            print(f"  {when}  {proc}  (was using {int(rss) // 1024} MB)")
        print(f"  {cg} of these came from a container's memory limit (mem_limit), the rest from the whole Pi running out")
        w.append(f"{len(kills)} processes killed for lack of memory in 7 days")
    else:
        print("  none")
    print("\n== containers: memory limit, use now, OOM-killed flag")
    rows = sh("docker stats --no-stream --format '{{.Name}}|{{.MemUsage}}|{{.MemPerc}}' 2>/dev/null", 30).splitlines()
    for r in sorted(rows):
        name, usage, pct = (r.split("|") + ["", "", ""])[:3]
        flag = sh(f"docker inspect --format '{{{{.State.OOMKilled}}}}' {name}")
        mark = ""
        try:
            if float(pct.rstrip("%")) >= 90:
                mark = "  <-- NEAR ITS LIMIT"
                w.append(f"{name} uses {pct} of its memory limit")
        except ValueError:
            pass
        if flag == "true":
            mark += "  <-- WAS OOM KILLED"
            w.append(f"{name} was OOM killed")
        print(f"  {name:14} {usage:24} {pct:>7}{mark}")
    print("(a fix is a higher mem_limit in docker-compose.yml: propose it to the owner, never edit compose)")
    verdict([], w)


# ---------------------------------------------------------------------------------------------------
def boots():
    p, w = [], []
    up = float(open("/proc/uptime").read().split()[0])
    print(f"up for {ago(up)} (since {sh('uptime -s')})")
    print("\n== boots the journal remembers")
    print(sh("journalctl --list-boots --no-pager 2>/dev/null | tail -n 8") or "(journal keeps only this boot)")
    prev = sh("journalctl -b -1 -n 25 --no-pager -o short-iso 2>/dev/null", 20)
    if prev:
        clean = re.search(r"Reached target.*(Power-Off|Reboot|Shutdown)|systemd-shutdown|Journal stopped", prev)
        print(f"\n== how the previous boot ended: {'clean shutdown/reboot' if clean else 'NOT CLEAN (power loss, crash or hard reset)'}")
        print("  " + "\n  ".join(prev.splitlines()[-6:]))
        if not clean:
            w.append("the previous boot ended without a clean shutdown (power cut, crash or watchdog)")
        errs = sh("journalctl -b -1 -p err -n 10 --no-pager -o short 2>/dev/null | cut -c1-200", 20)
        if errs:
            print("\n== last errors of the previous boot\n  " + errs.replace("\n", "\n  "))
    else:
        print("\n(no previous boot in the journal, so how the last boot ended is unknown)")
    if up < 3600:
        w.append(f"the Pi rebooted {ago(up)} ago")
    if os.path.exists("/var/run/reboot-required"):
        print("\nREBOOT REQUIRED by OS updates (The owner decides when)")
    panic = sh("journalctl -k -b --no-pager 2>/dev/null | grep -E 'Kernel panic|\\bOops\\b|\\bBUG: |soft lockup|hard LOCKUP|"
               "blocked for more than [0-9]+ seconds|Unable to handle kernel' | tail -n 5")
    if panic:
        p.append("kernel errors (Oops/BUG/watchdog) in this boot")
        print("\n== kernel errors this boot\n  " + panic.replace("\n", "\n  "))
    verdict(p, w)


# ---------------------------------------------------------------------------------------------------
def timecheck():
    w = []
    info = dict(l.split("=", 1) for l in sh("timedatectl show").splitlines() if "=" in l)
    print(f"local time: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}, timezone {info.get('Timezone', '?')}")
    print(f"NTP enabled: {info.get('NTP', '?')}, clock synchronized: {info.get('NTPSynchronized', '?')}")
    ts = sh("timedatectl timesync-status 2>/dev/null | grep -E 'Server|Offset|Poll|Packet count'")
    if ts:
        print("  " + ts.replace("\n", "\n  "))
    print(f"timesyncd: {sh('systemctl is-active systemd-timesyncd')}, chrony: {sh('systemctl is-active chrony')}")
    if info.get("NTPSynchronized") != "yes":
        w.append("the clock is not NTP-synchronized (HTTPS, VPN and logs can break); the Pi 4 has no battery clock")
    verdict([], w)


# ---------------------------------------------------------------------------------------------------
def timers():
    p, w = [], []
    out = sh("systemctl list-timers --all --no-legend --no-pager 2>/dev/null")
    print("== scheduled jobs (systemd timers): last run result")
    for line in out.splitlines():
        m = re.search(r"(\S+\.timer)\s+(\S+\.service)\s*$", line)
        if not m:
            continue
        svc = m.group(2)
        info = dict(l.split("=", 1) for l in sh(f"systemctl show {svc} -p Result -p ExecMainStatus "
                                                 f"-p ExecMainExitTimestamp -p ActiveState").splitlines() if "=" in l)
        last = info.get("ExecMainExitTimestamp") or "never"
        res, code = info.get("Result", "?"), info.get("ExecMainStatus", "?")
        bad_run = res not in ("success", "?") or code not in ("0", "", "?")
        print(f"  {svc:32} last finished {last[:24]:24}  result {res}, exit {code}" + ("  <-- FAILED" if bad_run else ""))
        if bad_run:
            (p if svc.startswith(("pi-auto-update", "kagent-backup")) else w).append(f"{svc} failed (exit {code})")
    cron = sh("crontab -l 2>/dev/null | grep -vE '^\\s*(#|$)'")
    print("\n== pi's crontab\n  " + (cron.replace("\n", "\n  ") if cron else "(empty)"))
    print("\n(for a failed job: ssh_diagnose(check=\"service_logs\", service=\"<name>.service\"))")
    verdict(p, w)


# ---------------------------------------------------------------------------------------------------
def security():
    p, w = [], []
    act = {s: sh(f"systemctl is-active {s}") for s in ("ssh", "fail2ban", "ufw", "unattended-upgrades")}
    print("services: " + ", ".join(f"{k} {v}" for k, v in act.items()))
    if act["fail2ban"] != "active":
        w.append("fail2ban is not running (no protection against SSH password guessing)")
    if act["unattended-upgrades"] != "active":
        w.append("automatic security updates (unattended-upgrades) are off")
    cfg = sh("cat /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf 2>/dev/null | grep -iE '^\\s*(PasswordAuthentication|PermitRootLogin|PubkeyAuthentication)'")
    print("sshd settings: " + (cfg.replace("\n", "; ") if cfg else "(defaults: password login allowed, root login only with key)"))
    if re.search(r"(?im)^\s*PermitRootLogin\s+yes", cfg):
        p.append("SSH allows root login with a password")
    log = sh("journalctl -u ssh --since -24h --no-pager 2>/dev/null | grep -E 'Failed password|Invalid user|Accepted'", 20)
    fails = re.findall(r"(?:Failed password for (?:invalid user )?\S+|Invalid user \S+) from ([\d.:a-f]+)", log)
    acc = re.findall(r"Accepted (\w+) for (\S+) from ([\d.:a-f]+)", log)
    by_ip = {}
    for ip in fails:
        by_ip[ip] = by_ip.get(ip, 0) + 1
    print(f"\nSSH last 24 h: {len(acc)} successful logins, {len(fails)} failed")
    for ip, c in sorted(by_ip.items(), key=lambda x: -x[1])[:6]:
        lan = ip.startswith(("10.", "192.168.", "172.")) or ip.startswith("fe80")
        print(f"  failed from {ip}: {c}" + ("" if lan else "  <-- FROM THE INTERNET"))
        if not lan:
            p.append(f"failed SSH logins from the internet ({ip}): is port 22 forwarded on the router?")
    logins = {}
    for how, user, ip in acc:
        logins[(user, ip, how)] = logins.get((user, ip, how), 0) + 1
    for (user, ip, how), c in sorted(logins.items(), key=lambda x: -x[1])[:5]:
        lan = ip.startswith(("10.", "192.168.", "172."))
        print(f"  logged in: {user} from {ip} with {how} x{c}" + ("" if lan else "  <-- NOT FROM THE LAN"))
        if not lan:
            w.append(f"{user} logged in from outside the LAN ({ip})")
    bans = sh("grep -hE '\\] (Ban|Unban) ' /var/log/fail2ban.log 2>/dev/null | tail -n 5")
    print("\nfail2ban latest bans:\n  " + (bans.replace("\n", "\n  ") if bans else "(none in the current log)"))
    print("\n== TCP ports open to the network (not only localhost)")
    published = {}
    for l in sh("docker ps --format '{{.Names}} {{.Ports}}'").splitlines():
        name, _, spec = l.partition(" ")
        for port in re.findall(r"(?:0\.0\.0\.0|\[::\]):(\d+)->", spec):
            published[port] = f"container {name}"
    known = {"22": "ssh", "139": "samba", "445": "samba", "5900": "vnc", "3389": "remote desktop", "111": "rpcbind"}
    ports = {}
    for l in sh("ss -Htlnp 2>/dev/null").splitlines():
        f = l.split()
        if len(f) < 4 or f[3].startswith(("127.", "[::1]", "::1", "[::ffff:127.")):
            continue
        port = f[3].rsplit(":", 1)[-1]
        prog = re.search(r'\(\("([^"]+)"', l)
        ports[port] = published.get(port) or (prog.group(1) if prog else known.get(port, "system service (root)"))
    for port in sorted(ports, key=lambda x: int(x) if x.isdigit() else 0):
        print(f"  {port:>6}  {ports[port]}")
    print("(all of these are reachable from the LAN; they are only reachable from the internet if the router "
          "forwards them; Jellyfin from outside goes through the Cloudflare tunnel, not an open port)")
    up = sh("apt list --upgradable 2>/dev/null | grep -ci security", 30)
    print(f"\npending security updates: {up or 0}")
    if up and up != "0":
        w.append(f"{up} security updates are waiting (suggest them to the owner; never run apt)")
    verdict(p, w)


# ---------------------------------------------------------------------------------------------------
def containers():
    p, w = [], []
    ids = sh("docker ps -aq", 15).split()
    try:
        info = json.loads(sh("docker inspect " + " ".join(ids), 30) or "[]") if ids else []
    except ValueError:
        info = []
    if not info:
        print("docker answers nothing: is the Docker daemon running?")
        verdict(["docker is not answering"], [])
        return
    now = time.time()
    print("container       state      health     up for       restarts  exit  oom  image")
    for c in sorted(info, key=lambda c: c["Name"]):
        name, st = c["Name"].lstrip("/"), c["State"]
        health = (st.get("Health") or {}).get("Status", "-")
        started = st.get("StartedAt", "")[:19]
        try:                                     # StartedAt is UTC
            up = now - calendar.timegm(time.strptime(started, "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            up = 0
        state = "restarting" if st.get("Restarting") else st.get("Status", "?")
        print(f"{name:15} {state:10} {health:10} {ago(up) if st.get('Running') else '-':12} {c['RestartCount']:>8}"
              f"  {st.get('ExitCode', 0):>4}  {'YES' if st.get('OOMKilled') else 'no':3}  {c['Config']['Image'][:40]}")
        if st.get("Restarting"):
            p.append(f"{name} is in a restart loop")
        elif not st.get("Running") and c["HostConfig"]["RestartPolicy"]["Name"] not in ("no", ""):
            p.append(f"{name} is stopped (exit {st.get('ExitCode')})")
        elif health == "unhealthy":
            log = (st.get("Health") or {}).get("Log") or [{}]
            p.append(f"{name} is unhealthy: {(log[-1].get('Output') or '').strip()[:120]}")
        elif st.get("Running") and up < 600 and c["RestartCount"] > 0:
            w.append(f"{name} restarted {ago(up)} ago (restart count {c['RestartCount']})")
        elif st.get("OOMKilled"):
            w.append(f"{name} was OOM killed")
    want = set(sh(f"cd ~/Drive && timeout 30 docker compose config --services 2>/dev/null", 35).split())
    have = {c["Config"]["Labels"].get("com.docker.compose.service") for c in info}
    missing = sorted(want - have)
    extra = sorted(c["Name"].lstrip("/") for c in info if not c["Config"]["Labels"].get("com.docker.compose.service"))
    print(f"\ncompose services for this Pi's roles: {len(want)}; without a container: {', '.join(missing) or 'none'}")
    if extra:
        print(f"containers not from docker-compose.yml: {', '.join(extra)}")
    if missing:
        p.append("compose services with no container: " + ", ".join(missing))
    print("(exit 137 = killed (OOM or docker stop), 139 = crashed, 1 = app error: read its logs)")
    verdict(p, w)


# ---------------------------------------------------------------------------------------------------
ENDPOINTS = [  # (container, url on the Pi, what a healthy answer is)
    ("plex", "http://localhost:32400/identity", "200"),
    ("jellyfin", "http://localhost:8096/health", "200"),
    ("sonarr", "http://localhost:8989/ping", "200"),
    ("radarr", "http://localhost:7878/ping", "200"),
    ("bazarr", "http://localhost:6767/", "200,302,401"),
    ("qbittorrent", "http://localhost:8080/", "200,401,403"),
    ("jackett", "http://localhost:9117/", "200,301,302"),
    ("flaresolverr", "http://localhost:8191/", "200"),
    ("pihole", "http://localhost:8053/admin/", "200,302"),
]


def endpoints():
    p = []
    have = set(sh("docker ps -a --format '{{.Names}}'").split())
    print("app           answer        time    url (from the Pi itself)")
    for name, url, good in ENDPOINTS:
        if name not in have:
            continue
        r = sh(f"curl -s -o /dev/null -m 8 -w '%{{http_code}} %{{time_total}}' {url}", 12).split()
        code, secs = (r + ["000", "0"])[:2]
        ok = code in good.split(",")
        label = f"HTTP {code}" if code != "000" else "NO ANSWER"
        print(f"{name:13} {label:12} {float(secs):5.2f}s  {url}" + ("" if ok else "  <-- DOWN"))
        if not ok:
            p.append(f"{name} web UI does not answer ({label})")
        elif float(secs) > 3:
            print(f"   ({name} is slow to answer)")
    print("(401/403/302 = up and asking for a login; NO ANSWER = the app or its container is down;"
          " qbittorrent, jackett and flaresolverr answer through the gluetun VPN container)")
    verdict(p, [])


CHECKS = {"hardware": hardware, "processes": processes, "oom": oom, "boots": boots, "time": timecheck,
          "timers": timers, "security": security, "containers": containers, "endpoints": endpoints}
if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else ""
    if which not in CHECKS:
        sys.exit(f"ERROR: unknown check '{which}'. Use one of: {', '.join(CHECKS)}")
    CHECKS[which]()
