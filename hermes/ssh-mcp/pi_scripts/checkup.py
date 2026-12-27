"""pi_checkup: one read-only pass over the whole Pi, printed as verdicts (PROBLEM / WARNING / OK).

Runs ON the Pi (sent by hermes-ssh's pi_checkup tool), as the SSH user, no sudo. Standard library only.
Every external command has its own timeout, so a hung drive or Docker can't stall the whole report.
The output is short and already interpreted, so the small model only has to repeat it.
"""
import json
import os
import re
import socket
import subprocess
import time

REPO = os.path.expanduser("~/Drive")
REAL_FS = {"ext4", "ext3", "ext2", "vfat", "exfat", "ntfs", "ntfs3", "fuseblk", "btrfs", "xfs", "fuse.mergerfs"}
CORE_SERVICES = ("gsbot", "docker", "ssh")
problems, warnings, oks = [], [], []


def sh(cmd, timeout=10):
    """stdout of a shell command, "" on error or timeout (never raises)."""
    try:
        return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def bad(area, msg, nxt=""):
    problems.append((area, msg, nxt))


def warn(area, msg, nxt=""):
    warnings.append((area, msg, nxt))


def ok(text):
    oks.append(text)


def check_temperature():
    m = re.search(r"temp=([\d.]+)", sh("vcgencmd measure_temp"))
    t = float(m.group(1)) if m else None
    if t is None:
        try:
            t = int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000
        except (OSError, ValueError):
            warn("temperature", "could not read the CPU temperature")
            return
    if t >= 80:
        bad("temperature", f"CPU is {t:.0f}C (throttles at 80-85C): check the fan / airflow",
            'ssh_diagnose(check="hardware")')
    elif t >= 70:
        warn("temperature", f"CPU is warm: {t:.0f}C", 'ssh_diagnose(check="hardware")')
    else:
        ok(f"temperature {t:.0f}C")


THROTTLE_BITS = {0: "UNDER-VOLTAGE", 1: "CPU frequency capped", 2: "CPU throttled", 3: "soft temperature limit"}


def check_power():
    m = re.search(r"throttled=(0x[0-9a-fA-F]+)", sh("vcgencmd get_throttled"))
    if not m:
        warn("power", "vcgencmd get_throttled not available")
        return
    v = int(m.group(1), 16)
    now = [name for bit, name in THROTTLE_BITS.items() if v & (1 << bit)]
    past = [name for bit, name in THROTTLE_BITS.items() if v & (1 << (bit + 16))]
    if now:
        bad("power", f"happening NOW: {', '.join(now)} (code {m.group(1)}). Under-voltage = weak power supply or "
            "cable, and can drop USB drives", 'ssh_diagnose(check="hardware")')
    elif past:
        warn("power", f"since the last boot: {', '.join(past)} (not right now; code {m.group(1)})",
             'ssh_diagnose(check="hardware")')
    else:
        ok("power (no under-voltage or throttling since boot)")


def check_load():
    n = os.cpu_count() or 4
    l1, l5, _ = os.getloadavg()
    if l5 > 2 * n:
        bad("load", f"load {l5:.1f} over 5 min on {n} cores: the Pi is overloaded",
            'ssh_diagnose(check="processes")')
    elif l5 > n:
        warn("load", f"load {l5:.1f} over 5 min on {n} cores: busy", 'ssh_diagnose(check="processes")')
    else:
        ok(f"load {l1:.1f}/{n} cores")


def meminfo():
    d = {}
    for line in open("/proc/meminfo"):
        k, v = line.split(":", 1)
        d[k] = int(v.split()[0])          # kB
    return d


def check_memory():
    m = meminfo()
    avail = 100 * m["MemAvailable"] / m["MemTotal"]
    swap_used = m["SwapTotal"] - m["SwapFree"]
    swap_pct = 100 * swap_used / m["SwapTotal"] if m["SwapTotal"] else 0
    if avail < 10:
        bad("memory", f"only {avail:.0f}% RAM available ({m['MemAvailable'] // 1024} MB)",
            'ssh_diagnose(host="pi", check="memory")')
    elif avail < 20:
        warn("memory", f"RAM getting low: {avail:.0f}% available ({m['MemAvailable'] // 1024} MB)",
             'ssh_diagnose(host="pi", check="memory")')
    if swap_pct > 75:
        warn("swap", f"swap {swap_pct:.0f}% used ({swap_used // 1024} MB)", 'ssh_diagnose(host="pi", check="memory")')
    if avail >= 20 and swap_pct <= 75:
        ok(f"memory {avail:.0f}% available, swap {swap_pct:.0f}% used")


def check_disks():
    out = sh("timeout 15 df -P -T -x tmpfs -x devtmpfs -x overlay -x squashfs -x autofs 2>/dev/null", 20)
    if not out:
        bad("disks", "df did not answer within 15 s: a drive or the mergerfs pool is probably hung",
            'ssh_diagnose(check="missing_drive")')
        return
    full, seen, worst = [], set(), (0, "")
    for line in out.splitlines()[1:]:
        f = line.split()
        if len(f) < 7 or f[1] not in REAL_FS or f[6] in seen:
            continue
        seen.add(f[6])
        pct = int(f[5].rstrip("%") or 0)
        worst = max(worst, (pct, f[6]))
        if pct >= 95:
            bad("disk full", f"{f[6]} is {pct}% full", f'ssh_diagnose(check="space_hogs", path="{f[6]}")'
                if f[6].startswith(("/storage", "/mnt", "/home/pi")) else 'ssh_diagnose(check="mergerfs")')
        elif pct >= 90:
            full.append(f"{f[6]} {pct}%")
    if full:
        warn("disk space", "nearly full: " + ", ".join(full), 'ssh_diagnose(check="mergerfs")')
    ro = []
    for line in open("/proc/mounts"):
        dev, mnt, fstype, opts = line.split()[:4]
        if fstype in REAL_FS and "ro" in opts.split(",") and not mnt.startswith("/boot"):
            ro.append(mnt)
    if ro:
        bad("read-only", "mounted READ-ONLY (usually after disk errors): " + ", ".join(sorted(set(ro))),
            'ssh_diagnose(check="fs_errors")')
    if not any(a == "disk full" for a, _, _ in problems) and not full:
        ok(f"disk space (fullest: {worst[1]} {worst[0]}%)")


def fstab_entries():
    rows = []
    try:
        for line in open("/etc/fstab"):
            f = line.split()
            if len(f) >= 3 and not f[0].startswith("#") and f[2] != "swap" and f[1] != "/" \
                    and not f[1].startswith("/boot") and "noauto" not in (f[3] if len(f) > 3 else ""):
                rows.append((f[1], f[2]))
    except OSError:
        pass
    return rows


def check_mounts():
    mounted = {}
    for target, fstype in fstab_entries():
        alive = subprocess.run(["timeout", "5", "ls", target], capture_output=True).returncode == 0
        mounted[target] = (fstype, alive)
    live = {line.split()[1]: line.split()[2] for line in open("/proc/mounts")}
    missing = [t for t, (fs, alive) in mounted.items() if live.get(t, "autofs") == "autofs"]
    dead = [t for t, (fs, alive) in mounted.items() if not alive and t not in missing]
    pools = [t for t, (fs, _) in mounted.items() if fs == "fuse.mergerfs"]
    if missing:
        bad("drives", "in /etc/fstab but NOT MOUNTED: " + ", ".join(missing),
            'ssh_diagnose(check="missing_drive")')
    if dead:
        bad("drives", "mounted but NOT RESPONDING (hung drive or crashed pool): " + ", ".join(dead),
            'ssh_diagnose(check="missing_drive")')
    if not missing and not dead:
        ok(f"drives ({len(mounted)} fstab mounts up, pools {', '.join(pools) or 'none'} readable)")


def check_units():
    failed = [l.split()[0] for l in sh("systemctl --failed --no-legend --plain").splitlines() if l.strip()]
    for u in failed:
        (bad if u.startswith(CORE_SERVICES) else warn)(
            "systemd", f"{u} has FAILED", f'ssh_diagnose(host="pi", check="service_status", service="{u}")')
    down = [s for s in CORE_SERVICES if sh(f"systemctl is-active {s}") != "active"]
    for s in down:
        if not any(s in u for u in failed):
            bad("services", f"{s} is not running" + (" (the Telegram bot is down)" if s == "gsbot" else ""),
                f'ssh_diagnose(host="pi", check="service_status", service="{s}")')
    if not failed and not down:
        ok("systemd (no failed units; bot, docker, ssh running)")


def check_containers():
    ids = sh("docker ps -aq", 15).split()
    if not ids:
        bad("docker", "docker answers nothing: is the Docker daemon running?", 'ssh_diagnose(host="pi", check="docker")')
        return {}
    try:
        info = json.loads(sh("docker inspect " + " ".join(ids), 30) or "[]")
    except ValueError:
        warn("docker", "could not read docker inspect")
        return {}
    now, by_name, issues = time.time(), {}, 0
    for c in info:
        name, st = c["Name"].lstrip("/"), c["State"]
        by_name[name] = c
        policy = c["HostConfig"]["RestartPolicy"]["Name"]
        nxt = f'ssh_diagnose(host="pi", check="container_logs", container="{name}")'
        health = (st.get("Health") or {}).get("Status", "")
        if st.get("Restarting"):
            bad("container", f"{name} is in a RESTART LOOP (restarts {c['RestartCount']}, last exit {st['ExitCode']})", nxt)
        elif not st.get("Running") and policy not in ("no", ""):
            why = " (OOM killed: out of memory)" if st.get("OOMKilled") else ""
            bad("container", f"{name} is STOPPED (exit code {st['ExitCode']}{why})", nxt)
        elif health == "unhealthy":
            bad("container", f"{name} is running but UNHEALTHY", nxt)
        else:
            if st.get("OOMKilled"):
                warn("container", f"{name} was OOM killed (out of memory) before its last start", nxt)
            elif c["RestartCount"] >= 3:
                warn("container", f"{name} restarted itself {c['RestartCount']} times", nxt)
            else:
                continue
        issues += 1
    running = sum(1 for c in info if c["State"].get("Running"))
    if not issues:
        ok(f"containers ({running}/{len(info)} running, none unhealthy)")
    return by_name


def check_compose(containers):
    if not os.path.isfile(os.path.join(REPO, "docker-compose.yml")):
        return
    want = set(sh(f"cd {REPO} && timeout 30 docker compose config --services 2>/dev/null", 35).split())
    have = set()
    for c in containers.values():
        svc = c["Config"]["Labels"].get("com.docker.compose.service")
        if svc:
            have.add(svc)
    missing = sorted(want - have)
    if want and missing:
        bad("compose", "services that should run but have NO container: " + ", ".join(missing),
            'stack_info(check="compose")')
    elif want:
        ok(f"compose ({len(want)} services for this Pi's roles all exist)")


def journal(since, *patterns):
    """Last 50 kernel-log lines since `since` matching any regex in `patterns` (no shell, case-insensitive)."""
    try:
        out = subprocess.run(["journalctl", "-k", "--since", since, "--no-pager"],
                             capture_output=True, text=True, timeout=20, errors="replace").stdout
    except Exception:  # noqa: BLE001
        return ""
    rx = re.compile("|".join(patterns), re.I)
    return "\n".join([l for l in out.splitlines() if rx.search(l)][-50:])


def check_kernel():
    oom = journal("-24h", "Killed process", "Out of memory")
    victims = sorted(set(re.findall(r"Killed process \d+ \(([^)]+)\)", oom)))
    if victims:
        warn("out of memory", "the kernel killed processes in the last 24 h: " + ", ".join(victims[:8]),
             'ssh_diagnose(check="oom")')
    io = journal("-24h", "I/O error", "EXT4-fs error", "remount.*read-only", "USB disconnect", "reset high-speed",
                 "reset SuperSpeed", "uas_eh", "Buffer I/O", "critical medium error").splitlines()
    if io:
        warn("storage errors", f"{len(io)} disk/USB error lines in the kernel log (24 h); last: {io[-1][-150:]}",
             'ssh_diagnose(check="fs_errors")')
    if not victims and not io:
        ok("kernel log (no OOM kills or disk errors in 24 h)")


def check_network(containers):
    if subprocess.run("ping -c 1 -W 3 1.1.1.1", shell=True, capture_output=True).returncode:
        bad("internet", "the Pi cannot ping 1.1.1.1: internet or router down", 'network_check(check="internet")')
        return
    try:
        socket.setdefaulttimeout(5)
        socket.getaddrinfo("github.com", 443)
        dns_ok = True
    except OSError:
        dns_ok = False
        bad("dns", "the Pi has internet but cannot resolve github.com (Pi-hole / DNS problem)",
            'network_check(check="dns", target="github.com")')
    g = containers.get("gluetun")
    vpn = ""
    if g and g["State"].get("Running"):
        vpn = sh("docker exec gluetun wget -qO- -T 6 http://ipinfo.io/ip 2>/dev/null", 10)
        if not re.match(r"^[\d.:a-fA-F]+$", vpn):
            bad("vpn", "gluetun is running but has NO internet through the VPN: downloads will stall",
                'network_check(check="vpn")')
            vpn = ""
    if dns_ok:
        ok("internet + DNS" + (", VPN has internet (run network_check vpn for the leak check)" if vpn else ""))


def check_clock():
    out = sh("timedatectl show -p NTPSynchronized --value")
    if out == "no":
        warn("clock", "the clock is NOT synced with NTP (wrong time breaks HTTPS and logs)", 'ssh_diagnose(check="time")')
    elif out == "yes":
        ok("clock synced")


def check_updates():
    if os.path.exists("/var/run/reboot-required"):
        warn("reboot", "a reboot is pending after OS updates (The owner's call; never reboot yourself)", 'stack_info(check="apt")')
    # Deploy on merge: GitHub calls the pi-github-webhook receiver, which runs pi-deploy.sh.
    state = sh("systemctl is-active pi-github-webhook.service")
    if state and state != "active":
        warn("auto-deploy", f"the webhook receiver is {state}: merges to main don't reach the Pi",
             'stack_info(check="deploy")')
    elif state:
        last = sh("journalctl -u pi-github-webhook.service -n 200 --no-pager -o cat 2>/dev/null "
                  "| grep 'deploy exited' | tail -n 1")
        code = last.rsplit(" ", 1)[-1] if last else ""
        if code and code != "0":
            warn("auto-deploy", f"the last deploy exited with {code}", 'stack_info(check="deploy")')
        else:
            ok("auto-deploy receiver running" + (", last deploy ok" if code == "0" else ""))
    if sh("systemctl is-enabled pi-auto-update.timer 2>/dev/null") == "enabled":
        warn("auto-deploy", "the old 5-minute polling timer is still on next to the webhook",
             'stack_info(check="deploy")')


def check_security():
    """What the old shell checkup also covered: security updates, fail2ban, and SSH login attempts."""
    sec = sum(1 for l in sh("apt list --upgradable 2>/dev/null", 25).splitlines() if "security" in l.lower())
    if sec:
        warn("updates", f"{sec} security updates waiting (The owner installs them)", 'stack_info(check="apt")')
    if sh("systemctl list-unit-files fail2ban.service --no-legend 2>/dev/null"):
        st = sh("systemctl is-active fail2ban")
        if st != "active":
            bad("fail2ban", f"fail2ban is {st or 'unknown'}: SSH brute-force attempts aren't being banned",
                'ssh_diagnose(host="pi", check="service_status", service="fail2ban")')
    tries = sh("journalctl -u ssh --since -24h --no-pager -o cat 2>/dev/null "
               "| grep -cE 'Failed password|Invalid user'", 20)
    if tries.isdigit() and int(tries) > 50:
        warn("ssh logins", f"{tries} failed SSH logins in 24 h", 'security_audit(check="failed_logins")')
    if not sec and not (tries.isdigit() and int(tries) > 50):
        ok("security (no security updates waiting, no SSH login storm)")


started = time.time()
for step in (check_temperature, check_power, check_load, check_memory, check_disks, check_mounts, check_units):
    try:
        step()
    except Exception as e:  # noqa: BLE001
        warn(step.__name__[6:], f"check failed: {type(e).__name__}: {e}")
try:
    cs = check_containers()
except Exception as e:  # noqa: BLE001
    cs = {}
    warn("containers", f"check failed: {type(e).__name__}: {e}")
for step, arg in ((check_compose, cs), (check_kernel, None), (check_network, cs), (check_clock, None),
                  (check_updates, None), (check_security, None)):
    try:
        step(arg) if arg is not None else step()
    except Exception as e:  # noqa: BLE001
        warn(step.__name__[6:], f"check failed: {type(e).__name__}: {e}")

up = float(open("/proc/uptime").read().split()[0])
print(f"PI CHECKUP {socket.gethostname()} at {time.strftime('%Y-%m-%d %H:%M')}, up {int(up // 86400)}d "
      f"{int(up % 86400 // 3600)}h, took {time.time() - started:.0f}s")
if not problems and not warnings:
    print("RESULT: ALL OK, nothing needs attention")
else:
    print(f"RESULT: {len(problems)} PROBLEM(S), {len(warnings)} WARNING(S)")
for area, msg, nxt in problems:
    print(f"PROBLEM  {area}: {msg}" + (f"\n         next: {nxt}" if nxt else ""))
for area, msg, nxt in warnings:
    print(f"WARNING  {area}: {msg}" + (f"\n         next: {nxt}" if nxt else ""))
if oks:
    print("OK: " + "; ".join(oks))
