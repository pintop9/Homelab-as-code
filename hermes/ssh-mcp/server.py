"""hermes-ssh: MCP server that lets the Hermes IT agent reach servers over SSH.
kagent 1.0 sandboxes can't carry SSH, so SSH happens in this normal pod.
Only inventory hosts are reachable; host keys are verified; read-only tools run fixed
commands; ssh_run runs read-only commands at once, holds the rest for ssh_confirm (bound with
requireApproval: true) and refuses a few (reboot, mkfs, dd, reading secret files).
Requests that leave the home network are held the same way, for web_confirm.
"""

import os
import re
import shlex

import asyncssh
import yaml
from mcp.server.mcpserver import MCPServer

HOSTS_FILE = os.environ.get("HOSTS_FILE", "/config/hosts.yaml")
KEY_FILE = os.environ.get("SSH_KEY_FILE", "/secrets/id_ed25519")
KNOWN_HOSTS = os.environ.get("KNOWN_HOSTS_FILE", "/secrets/known_hosts")
MAX_OUTPUT = int(os.environ.get("MAX_OUTPUT_CHARS", "6000"))
DEFAULT_TIMEOUT = int(os.environ.get("SSH_TIMEOUT_SECONDS", "60"))

SERVICE_RE = re.compile(r"^(?!-)[A-Za-z0-9@._-]{1,128}\Z")      # never a flag: -Hname connects to another machine
LOG_PREFIXES = ("/var/log/",)

CHECKS = {
    "overview": "hostname; uptime; echo; df -h -x tmpfs -x devtmpfs; echo; free -h",
    "disk": "df -h -x tmpfs -x devtmpfs; echo; df -i -x tmpfs -x devtmpfs",
    "memory": "free -h; echo; ps -eo pid,user,%mem,rss,comm --sort=-%mem | head -n 15",
    "cpu": "uptime; echo; ps -eo pid,user,%cpu,comm --sort=-%cpu | head -n 15",
    "failed_units": "systemctl --failed --no-pager",
    "service_status": "systemctl status {service} --no-pager -l | head -n 40",
    "service_logs": "journalctl -u {service} -n 100 --no-pager",
    "journal_errors": "journalctl -p err -n 80 --no-pager --since '-2h'",
    "kernel_errors": "dmesg --level=err,warn -T 2>/dev/null | tail -n 50 || journalctl -k -p warning -n 50 --no-pager",
    "listening_ports": "ss -ltnup",
    "network": "ip -brief addr; echo; ip route; echo; cat /etc/resolv.conf",
    "docker": "docker ps -a --format 'table {{.Names}}\\t{{.Status}}\\t{{.Image}}' 2>&1 | head -n 40",
    "large_dirs": "du -xh --max-depth=2 /var 2>/dev/null | sort -rh | head -n 20",
    "pi_health": "vcgencmd measure_temp 2>&1; vcgencmd get_throttled 2>&1; uptime; free -h",
    "mounts": "findmnt -D -t fuse.mergerfs,ntfs,ntfs3,fuseblk,ext4,exfat,vfat 2>&1; echo; lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINT,LABEL; echo; grep -v '^#' /etc/fstab | grep -v '^$'",
    "storage_access": "for d in /storage /storage/shows /storage/movies; do printf '%s: ' $d; timeout 5 ls $d >/dev/null 2>&1 && echo ok || echo 'NOT ACCESSIBLE'; done; df -h /storage /storage/* 2>&1 | head -n 20",
    "usb_errors": "dmesg -T 2>/dev/null | grep -iE 'usb|voltage|i/o error|sd[a-z]|ntfs|mergerfs' | tail -n 40 || journalctl -k -n 200 --no-pager | grep -iE 'usb|voltage|i/o error|sd[a-z]|ntfs' | tail -n 40",
    "time_sync": "timedatectl 2>&1; echo; timedatectl timesync-status 2>/dev/null | head -n 12 || systemctl status systemd-timesyncd chrony --no-pager 2>&1 | head -n 15",
    "oom_kills": "timeout 20 journalctl -k --since -7d --no-pager 2>/dev/null | grep -iE 'out of memory|oom-kill|killed process' | tail -n 20; echo '(end; empty = no out-of-memory kills in 7 days)'; echo; docker inspect --format '{{.Name}} oom_killed={{.State.OOMKilled}}' $(docker ps -aq) 2>/dev/null | grep 'oom_killed=true'",
    "container_health": "docker ps -a --format '{{.Names}}' | sort | while read c; do docker inspect --format \"$c: {{.State.Status}} health={{if .State.Health}}{{.State.Health.Status}} (failing streak {{.State.Health.FailingStreak}}){{else}}-{{end}} restarts={{.RestartCount}} policy={{.HostConfig.RestartPolicy.Name}} started=$(date -d \"$(docker inspect --format '{{.State.StartedAt}}' $c)\" '+%F %T') exit={{.State.ExitCode}}\" $c; done 2>&1",
    "reboots": "echo '== recent boots (newest last)'; journalctl --list-boots --no-pager 2>/dev/null | tail -n 6; echo; last -x -n 12 reboot shutdown 2>/dev/null | head -n 12; echo; echo \"up since: $(uptime -s)\"; echo '(a reboot with no shutdown line before it = power loss or crash)'; echo; echo '== end of previous boot'; journalctl -b -1 -n 15 --no-pager 2>/dev/null | cut -c1-200",
    "boot_disk": "findmnt -no SOURCE,FSTYPE,OPTIONS / 2>&1; df -h / /boot/firmware 2>/dev/null; echo; d=$(findmnt -no SOURCE / | sed -E 's/p?[0-9]+$//' | xargs -r basename); echo \"disk: $d\"; cat /sys/block/$d/device/life_time 2>/dev/null && echo '(life_time: 0x01 = 0-10% worn ... 0x0b = worn out)'; echo; timeout 15 journalctl -k --since -7d --no-pager 2>/dev/null | grep -iE \"$d|mmc|EXT4-fs (error|warning)|read-only\" | tail -n 15; echo '(end)'",
    "docker_stats": "docker stats --no-stream --format 'table {{.Name}}\\t{{.CPUPerc}}\\t{{.MemUsage}}' 2>&1",
    "container_logs": "docker logs --tail 80 {container} 2>&1",
    "container_inspect": "docker inspect --format 'status={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} restarts={{.RestartCount}} started='\"$(date -d \"$(docker inspect --format '{{.State.StartedAt}}' {container} 2>/dev/null)\" '+%F %T')\"' error={{.State.Error}}' {container} 2>&1",
    # "I can't SSH into the Pi": services, port 22, fail2ban bans, whether the LAN is exempt. No sudo needed.
    "ssh_access": (
        "for s in ssh ufw fail2ban; do printf '%s: ' $s; systemctl is-active $s; done; echo; "
        "ss -ltn | grep -E ':22\\b' || echo 'NOTHING LISTENING ON PORT 22'; echo; "
        "echo 'fail2ban sshd (latest Found/Ban/Unban):'; "
        "grep -hE 'sshd.*(Found|Ban|Unban) ' /var/log/fail2ban.log 2>/dev/null | tail -n 15 || echo 'fail2ban log not readable'; echo; "
        "printf 'LAN exempt from bans (ignoreip): '; "
        "r=$(grep -hsE '^ignoreip' /etc/fail2ban/jail.local /etc/fail2ban/jail.d/*.conf | tail -n 1); "
        "echo \"${r:-NO: home devices can be banned}\"; echo; "
        "echo 'sshd log:'; journalctl -u ssh -n 20 --no-pager 2>/dev/null | grep -vE 'Server listening|Starting|Started' | tail -n 12; "
        "date '+checked at %F %T'"
    ),
}
NEEDS_SERVICE = {"service_status", "service_logs"}
NEEDS_CONTAINER = {"container_logs", "container_inspect"}

# ---- storage_diagnose: read-only, no sudo, every command time-limited -----------------------
# Mounts use x-systemd.automount, so each check first touches the mount (timeout 5 ls) to wake it.
_FSTAB_TARGETS = "awk '$1 !~ /^#/ && NF>=3 && $3!=\"swap\" && $2!=\"/\" && $2!~\"^/boot\" {print $2}' /etc/fstab"
STORAGE_CHECKS = {
    "block_devices": (
        "lsblk -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINTS,MODEL,SERIAL,STATE,ROTA,TRAN 2>&1; echo; "
        "echo '== blkid'; timeout 10 /usr/sbin/blkid 2>&1 | head -n 30 || true; "
        "[ -n \"$(timeout 10 /usr/sbin/blkid 2>/dev/null)\" ] || echo '(blkid shows nothing without root)'; echo; "
        "echo '== USB tree (hubs, speed, uas driver)'; lsusb -t 2>&1"),
    "mergerfs": (
        "for m in $(awk '$3==\"fuse.mergerfs\" && $1 !~ /^#/ {print $2}' /etc/fstab); do "
        "echo \"== pool $m\"; timeout 5 ls \"$m\" >/dev/null 2>&1 || echo '  POOL NOT ACCESSIBLE (crashed or not mounted)'; "
        "grep \" $m fuse\" /proc/mounts | awk '{print \"  mounted, options: \" $4}' | head -n 1; "
        "for a in category.create minfreespace; do printf '  %s = ' $a; "
        "timeout 5 getfattr --only-values -n user.mergerfs.$a \"$m/.mergerfs\" 2>/dev/null || printf '?'; echo; done; "
        "echo '  branches:'; "
        "for br in $(timeout 5 getfattr --only-values -n user.mergerfs.branches \"$m/.mergerfs\" 2>/dev/null | tr ':' ' '); do "
        "b=${br%%=*}; mode=${br##*=}; r=$(timeout 5 df -h --output=size,avail,pcent \"$b\" 2>/dev/null | tail -n 1); "
        "if [ -n \"$r\" ]; then set -- $r; echo \"    $b: size $1, FREE $2, USED $3 [$mode]\"; "
        "elif [ -d \"$(dirname \"$b\")\" ] && timeout 5 ls \"$(dirname \"$b\")\" >/dev/null 2>&1 && [ ! -e \"$b\" ]; "
        "then echo \"    $b [$mode] FOLDER MISSING (drive is fine; this branch is skipped by the pool)\"; "
        "else echo \"    $b [$mode] NOT RESPONDING (drive missing or hung)\"; fi; done; echo; done"),
    "inodes": "timeout 20 df -i -x tmpfs -x devtmpfs -x overlay -x squashfs -x autofs 2>&1",
    "space_hogs": ("timeout 60 nice -n 19 ionice -c3 du -xh --max-depth=1 {path} 2>/dev/null | sort -h | tail -n 15; "
                   "echo; timeout 10 df -h {path} 2>&1 | tail -n 1"),
    "io_pressure": (
        "if [ -r /proc/pressure/io ]; then echo '== PSI io'; cat /proc/pressure/io; else echo '(no /proc/pressure/io on this kernel)'; fi; echo; "
        "echo '== per disk over 2 seconds'; "
        "{ cat /proc/diskstats; echo ---; sleep 2; cat /proc/diskstats; } | awk '"
        "/^---$/ {s=1; next} $3 !~ /^sd[a-z]+$/ {next} "
        "!s {r[$3]=$6; w[$3]=$10; t[$3]=$13; next} "
        "{printf \"  %-4s read %6.1f MB/s  write %6.1f MB/s  busy %3.0f%%\\n\", $3, ($6-r[$3])*512/2/1048576, ($10-w[$3])*512/2/1048576, ($13-t[$3])/20}'; "
        "echo '  (disk -> mount)'; lsblk -nro NAME,MOUNTPOINTS | awk '$2!=\"\" && $1 ~ /^sd/ {print \"    \" $1 \" -> \" $2}'; echo; "
        "echo '== CPU waiting on disk (vmstat, wa column)'; vmstat 1 3 2>&1 | tail -n 3; echo; "
        "echo '== processes stuck waiting on disk (state D)'; ps -eo state,pid,comm,wchan | awk '$1==\"D\"' | head -n 20; echo '(end)'"),
    "fs_errors": (
        "P='EXT4-fs (error|warning)|XFS|btrfs|I/O error|remount.*read-only|Buffer I/O|reset (high|super)[- ]speed|uas_eh|USB disconnect|fuse|ntfs|blk_update_request|critical medium error'; "
        "out=$(timeout 20 journalctl -k --since -48h --no-pager 2>/dev/null | grep -iE \"$P\" | tail -n 40); "
        "if [ -z \"$out\" ]; then out=$(timeout 10 dmesg -T 2>/dev/null | grep -iE \"$P\" | tail -n 40); fi; "
        "echo \"${out:-No storage errors in the kernel log for the last 48 hours.}\"; echo; "
        "echo '== ntfs-3g / mount unit messages (48 h)'; timeout 20 journalctl --since -48h --no-pager 2>/dev/null "
        "| grep -iE 'ntfs-3g|mergerfs|mount.*fail|Transport endpoint' | grep -viE 'garbage collection|scripts/' | tail -n 15; echo '(end)'"),
    "fstab_vs_mounts": (
        f"for t in $({_FSTAB_TARGETS}); do timeout 5 ls \"$t\" >/dev/null 2>&1; "
        "line=$(awk -v t=\"$t\" '$2==t && $3!=\"autofs\"' /proc/mounts | head -n 1); "
        "if [ -z \"$line\" ]; then echo \"NOT MOUNTED  $t\"; "
        "else o=$(echo \"$line\" | awk '{print $4}'); case \",$o,\" in *,ro,*) s='READ-ONLY  ';; *) s='ok         ';; esac; "
        "echo \"$s  $t  ($(echo \"$line\" | awk '{print $3}'))\"; fi; done"),
    "smart": (
        "denied=0; for d in $(lsblk -dno NAME | grep '^sd'); do echo \"== /dev/$d ($(lsblk -dno MODEL /dev/$d))\"; "
        "o=$(timeout 15 /usr/sbin/smartctl -H -A /dev/$d 2>&1); echo \"$o\" | grep -qi 'permission denied' && denied=1; "
        "echo \"$o\" | grep -iE 'overall-health|result|Reallocated_Sector|Current_Pending|Offline_Uncorrectable|UDMA_CRC|Power_On_Hours|Temperature_Cel|Percentage Used|Media and Data|Permission denied|Unknown USB bridge' | head -n 12; done; "
        "[ $denied = 1 ] && echo && echo 'NOTE: smartctl needs root and sudo asks for a password, so live SMART data is not available. "
        "A sudoers rule for /usr/sbin/smartctl would enable it. smartd (runs as root) logs problems below.'; echo; "
        "echo '== smartd log, 7 days (temperature noise removed)'; timeout 20 journalctl -u smartmontools --since -7d --no-pager 2>/dev/null "
        "| grep -viE 'Temperature_Cel(sius)? changed|Airflow_Temperature|same Attribute has different ID|SLEEP mode|state (written to|read from)|Started smartmontools|Opened configuration|Configuration file|Monitoring [0-9]|smartd .* starting|Device: .*, opened|Device: .*, found in smartd database|Device: .*, is SMART capable|Device: .*, ATA|Device: .*, type changed' | tail -n 20; "
        "echo '(end of smartd log; lines above are only routine attribute changes unless they mention FAILED, Prefailure, Reallocated, Pending or Uncorrectable)'"),
    "docker_disk": (
        "timeout 60 docker system df 2>&1; echo; echo '== container log files'; "
        "for c in $(docker ps -aq 2>/dev/null); do n=$(docker inspect --format '{{.Name}}' $c | tr -d /); "
        "p=$(docker inspect --format '{{.LogPath}}' $c); s=$(timeout 5 du -h \"$p\" 2>/dev/null | cut -f1); echo \"$n ${s:-not readable without root}\"; done | sort | head -n 20; "
        "echo '(compose caps each container log at 3 x 10 MB)'"),
    "downloads": (
        "c=/qbittorrent/appdata/qBittorrent/qBittorrent.conf; echo '== qBittorrent paths (inside the container)'; "
        "grep -E '^Session\\\\(DefaultSavePath|TempPath|TempPathEnabled)=' $c 2>/dev/null || echo '(config not readable)'; "
        "echo '(container /downloads = /mnt/HDD/downloads on the Pi; /storage = /storage; /shows_downloads -> /storage/shows, /movies_downloads -> /storage/movies)'; echo; "
        "echo '== sizes'; for p in /mnt/HDD/downloads /mnt/HDD/downloads/incomplete; do "
        "[ -d $p ] && echo \"$(timeout 60 nice -n 19 ionice -c3 du -sh $p 2>/dev/null | cut -f1)  $p\"; done; "
        "timeout 10 df -h /mnt/HDD 2>&1 | tail -n 1; echo; "
        "echo '== files over 2 GB changed in the last 24 h'; timeout 90 nice -n 19 ionice -c3 find /mnt/HDD/downloads /storage/movies /storage/shows "
        "-type f -size +2G -mmin -1440 -printf '%TY-%Tm-%Td %TH:%TM  %s  %p\\n' 2>/dev/null | awk '{printf \"%s %s  %.1f GB  \", $1, $2, $3/1073741824; $1=$2=$3=\"\"; print substr($0,4)}' | sort | tail -n 20; echo '(end)'"),
}
STORAGE_CHECKS["missing_drive"] = (
    "echo '##### 1. every drive in /etc/fstab'; " + STORAGE_CHECKS["fstab_vs_mounts"] + "; echo; "
    "echo '##### 2. the /storage pools and their branch drives'; " + STORAGE_CHECKS["mergerfs"] + "; "
    "echo '##### 3. disks the Pi can see right now'; lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINTS,MODEL,STATE,TRAN 2>&1; echo; "
    "echo '##### 4. storage errors in the kernel log (48 h)'; " + STORAGE_CHECKS["fs_errors"]
)
STORAGE_PATH_ROOTS = ("/storage", "/mnt", "/home/pi")
STORAGE_PATH_RE = re.compile(r"^/[A-Za-z0-9 _.,()\[\]'&+@-]+(/[A-Za-z0-9 _.,()\[\]'&+@-]+)*/?$")


def load_hosts() -> dict:
    with open(HOSTS_FILE) as f:
        data = yaml.safe_load(f) or {}
    return data.get("hosts", {})


def clip(text: str) -> str:
    if len(text) <= MAX_OUTPUT:
        return text
    return text[: MAX_OUTPUT // 2] + "\n...[output truncated]...\n" + text[-MAX_OUTPUT // 2 :]


async def run_on(host: str, command: str, timeout: int, full: bool = False) -> str:
    """Run `command` on `host` over SSH. full=True skips clip(), for data the server parses itself
    (never hand that to the model unclipped)."""
    hosts = load_hosts()
    if host not in hosts:
        return f"ERROR: unknown host '{host}'. Known hosts: {', '.join(sorted(hosts)) or 'none'}"
    h = hosts[host]
    try:
        async with asyncssh.connect(
            h["address"],
            port=int(h.get("port", 22)),
            username=h["user"],
            client_keys=[KEY_FILE],
            known_hosts=KNOWN_HOSTS,
            connect_timeout=15,
        ) as conn:
            result = await conn.run(command, check=False, timeout=timeout)
    except asyncssh.TimeoutError:
        return f"ERROR: command timed out after {timeout}s"
    except (OSError, asyncssh.Error) as e:
        return f"ERROR: SSH to {host} failed: {e}"
    out = f"$ {command}\n[exit {result.exit_status}]\n{result.stdout or ''}"
    if result.stderr:
        out += f"\n[stderr]\n{result.stderr}"
    return out if full else clip(out)


# ---- media library: read-only scans + reversible "remove" (rename into a hidden trash name) ----
# Runs as a small Python script on the Pi (sent base64-encoded, so names with spaces/quotes are safe).
_LIB_PY = r'''
import os, re, sys, time
from datetime import datetime
ROOTS = ["/storage/shows", "/storage/movies"]
VIDEO = (".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov", ".wmv", ".mpg", ".mpeg", ".webm")
TRASH = re.compile(r"^\.hermes-trash-(\d{8})-(.+)$")
SHOW_RE = re.compile(r"^/storage/shows/(?!\.)[^/\x00]+$")
SEASON_RE = re.compile(r"^/storage/shows/(?!\.)[^/\x00]+/(Season \d{1,4}|Specials)$")
MOVIE_RE = re.compile(r"^/storage/movies/(?!\.)[^/\x00]+$")
mode, arg = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "")
deadline = time.time() + 110
now = time.time()

def hsize(n):
    for u in ("B", "K", "M", "G", "T"):
        if n < 1024 or u == "T":
            return f"{n:.0f}{u}" if u == "B" else f"{n:.1f}{u}"
        n /= 1024

def day(t):
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d") if t else "no video"

def scan(d):
    total = newest = 0
    for dp, dns, fns in os.walk(d):
        dns[:] = [x for x in dns if not x.startswith(".hermes-trash-")]
        for f in fns:
            try:
                st = os.lstat(os.path.join(dp, f))
            except OSError:
                continue
            total += st.st_size
            if f.lower().endswith(VIDEO) and st.st_mtime > newest:
                newest = st.st_mtime
        if time.time() > deadline:
            raise TimeoutError
    return total, newest

def folders():
    for r in ROOTS:
        try:
            names = sorted(os.listdir(r), key=str.lower)
        except OSError as e:
            print(f"ERROR: cannot read {r}: {e}")
            continue
        for n in names:
            p = os.path.join(r, n)
            if not n.startswith(".") and os.path.isdir(p) and not os.path.islink(p):
                yield p

def trash_dirs():
    out = []
    for r in ROOTS:
        try:
            for n in os.listdir(r):
                p = os.path.join(r, n)
                if TRASH.match(n) and os.path.isdir(p):
                    out.append(p)
                elif r.endswith("shows") and not n.startswith(".") and os.path.isdir(p) and not os.path.islink(p):
                    for s in os.listdir(p):
                        if TRASH.match(s) and os.path.isdir(os.path.join(p, s)):
                            out.append(os.path.join(p, s))
        except OSError as e:
            print(f"ERROR: cannot read {r}: {e}")
    return sorted(out)

def age(t):
    return f"{int((now - t) // 86400)} days" if t else "no video"

if mode == "old_media":
    days = int(arg) if arg else None
    allf, rows, cut = list(folders()), [], False
    for p in allf:
        try:
            s, n = scan(p)
        except TimeoutError:
            cut = True
            break
        rows.append((n, s, p))
    if days is not None:
        rows = [r for r in rows if not r[0] or (now - r[0]) / 86400 >= days]
    rows.sort(key=lambda r: r[0])
    print(f"oldest first (newest video date, age, size, folder){'; only older than %d days' % days if days is not None else ''}:")
    for n, s, p in rows[:25]:
        print(f"{day(n)}  ({age(n)})  {hsize(s):>7}  {p}")
    if not rows:
        print("nothing matches")
    print(f"({len(rows)} matching of {len(allf)} folders; showing {min(len(rows), 25)})")
    if cut:
        print(f"NOTE: scan stopped after 110 s, only {len(rows)} folders checked; the list may be incomplete")

elif mode == "find":
    q = arg.lower().strip()
    hits = [p for p in folders() if q and q in os.path.basename(p).lower()]
    if not hits:
        print(f"no folder under /storage/shows or /storage/movies contains '{arg}'")
    for p in hits[:10]:
        try:
            s, n = scan(p)
        except TimeoutError:
            print(f"{p}  (scan timed out)")
            continue
        print(f"{p}  size {hsize(s)}  newest video {day(n)} ({age(n)})")
        subs = sorted(x for x in os.listdir(p) if not x.startswith(".") and os.path.isdir(os.path.join(p, x)))
        for x in subs[:30]:
            try:
                ss, nn = scan(os.path.join(p, x))
                print(f"    {os.path.join(p, x)}  size {hsize(ss)}  newest video {day(nn)}")
            except TimeoutError:
                break
    if len(hits) > 10:
        print(f"(+{len(hits) - 10} more matches; ask with a longer name)")

elif mode == "trash":
    t = trash_dirs()
    if not t:
        print("Trash is empty.")
    for p in t:
        m = TRASH.match(os.path.basename(p))
        d = datetime.strptime(m.group(1), "%Y%m%d")
        try:
            s, _ = scan(p)
        except TimeoutError:
            s = 0
        print(f"{d:%Y-%m-%d} ({(datetime.now() - d).days} days in trash)  {hsize(s):>7}  {p}  "
              f"(restores to {os.path.join(os.path.dirname(p), m.group(2))})")

elif mode == "remove":
    p = arg
    if not (SHOW_RE.match(p) or SEASON_RE.match(p) or MOVIE_RE.match(p)):
        sys.exit("ERROR: path must be /storage/shows/<Show>, /storage/shows/<Show>/<Season NN or Specials> or /storage/movies/<Movie>")
    if not os.path.isdir(p) or os.path.islink(p):
        sys.exit(f"ERROR: {p} does not exist or is not a real folder")
    if os.path.realpath(p) != p:
        sys.exit(f"ERROR: {p} is a link or alias (realpath {os.path.realpath(p)}); refusing")
    new = os.path.join(os.path.dirname(p), f".hermes-trash-{datetime.now():%Y%m%d}-{os.path.basename(p)}")
    if os.path.lexists(new):
        sys.exit(f"ERROR: {new} already exists; restore or empty it first")
    os.rename(p, new)      # a rename, never a copy: fails instead of copying if it would cross drives
    print(f"moved: {p} -> {new}")

elif mode == "restore":
    name = arg.rstrip("/")
    cands = [t for t in trash_dirs() if t == name or os.path.basename(t) == name]
    if len(cands) != 1:
        sys.exit(f"ERROR: {'no' if not cands else 'more than one'} trash folder matches '{arg}'. Use the full path from library check=trash.")
    t = cands[0]
    orig = os.path.join(os.path.dirname(t), TRASH.match(os.path.basename(t)).group(2))
    if os.path.lexists(orig):
        sys.exit(f"ERROR: {orig} exists again; rename or remove it first")
    os.rename(t, orig)
    print(f"restored: {t} -> {orig}")
'''
_LIB_B64 = __import__("base64").b64encode(_LIB_PY.encode()).decode()
_REMOVE_RE = (re.compile(r"^/storage/shows/(?!\.)[^/\x00]+$"),
              re.compile(r"^/storage/shows/(?!\.)[^/\x00]+/(Season \d{1,4}|Specials)$"),
              re.compile(r"^/storage/movies/(?!\.)[^/\x00]+$"))


_SEEN: dict[str, float] = {}        # paths library printed recently -> time; remove/restore only accept these
_SEEN_TTL = 30 * 60
_PATH_IN_LINE = re.compile(r"(/storage/(?:shows|movies)/[^\n]*?)(?=  size |  \(restores to |$)")


def _remember_paths(out: str) -> None:
    now = __import__("time").time()
    for line in out.splitlines():
        line = line.strip()
        m = re.search(r"\s(/storage/(?:shows|movies)/.+)$", line) if re.match(r"^\d{4}-\d{2}-\d{2}  \(", line) else None
        if m:                                          # old_media: "...  41.2G  /storage/shows/X"
            _SEEN[m.group(1)] = now
            continue
        m = _PATH_IN_LINE.search(line)                 # find / trash lines
        if m:
            _SEEN[m.group(1).rstrip()] = now
    for k in [k for k, t in _SEEN.items() if now - t > _SEEN_TTL]:
        _SEEN.pop(k, None)


def _seen(path: str) -> bool:
    t = _SEEN.get(path)
    return bool(t) and __import__("time").time() - t < _SEEN_TTL


async def _lib(host: str, mode: str, arg: str = "", timeout: int = 125) -> tuple[bool, str]:
    """Run the library script on the host. Returns (ok, output without the command echo)."""
    cmd = (f"timeout {timeout - 5} nice -n 19 ionice -c3 python3 -c \"$(echo {_LIB_B64} | base64 -d)\" "
           f"{shlex.quote(mode)} {shlex.quote(arg)}")
    raw = await run_on(host, cmd, timeout)
    if raw.startswith("ERROR:"):
        return False, raw
    m = re.match(r"^\$ .*?\n\[exit (-?\d+)\]\n", raw, re.S)
    body = raw[m.end():] if m else raw
    code = int(m.group(1)) if m else 1
    body = body.replace("\n[stderr]\n", "\n").strip()
    if code == 124:
        body += "\nERROR: timed out"
    return code == 0, body


mcp = MCPServer("hermes-ssh")


# ---- web_read: plain-text page fetch, small enough for the 8B model's 16k context --------------
import html.parser as _hp
import ipaddress as _ip
import socket as _sock
import urllib.parse as _up
import urllib.request as _ur

_WEB_ALLOW_NETS = [_ip.ip_network("192.168.1.0/24")]          # the home LAN (Pi, PC)
_WEB_BLOCK_NETS = [_ip.ip_network(n) for n in (
    "127.0.0.0/8", "::1/128", "169.254.0.0/16", "fe80::/10", "0.0.0.0/8",
    "10.96.0.0/12", "10.244.0.0/16", "192.168.49.0/24", "172.16.0.0/12")]   # cluster, minikube, docker
_NAT64_NET = _ip.ip_network("64:ff9b::/96")
_SKIP_TAGS = {"script", "style", "noscript", "svg", "head", "template", "iframe"}
_BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article",
               "header", "footer", "table", "ul", "ol", "dt", "dd", "blockquote", "pre", "td", "th"}


class _Text(_hp.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip, self.title, self._in_title = [], 0, "", False

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self.skip += 1
        if tag == "title":
            self._in_title = True
        if tag in _BLOCK_TAGS:
            self.out.append("\n")
        if tag == "td":
            self.out.append(" ")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self.skip:
            self.skip -= 1
        if tag == "title":
            self._in_title = False
        if tag in _BLOCK_TAGS:
            self.out.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self.skip:
            self.out.append(data)


def _web_ip_blocked(ip) -> bool:
    """True for an address these tools must not reach: anything that isn't the public internet
    or the home LAN. An IPv4 address wrapped in IPv6 (::ffff:10.96.0.1, 6to4, NAT64) counts as
    the IPv4 address inside it, so the cluster can't be reached by writing it another way."""
    if ip.version == 6:
        inner = ip.ipv4_mapped or ip.sixtofour
        if inner is None and ip in _NAT64_NET:
            inner = _ip.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            ip = inner
    if any(ip.version == n.version and ip in n for n in _WEB_ALLOW_NETS):
        return False
    if any(ip.version == n.version and ip in n for n in _WEB_BLOCK_NETS):
        return True
    return (not ip.is_global) or ip.is_multicast      # private, loopback, link-local, unspecified (:: / 0.0.0.0)…


def _home_addr(name: str) -> str | None:
    """The home LAN address for a 192.168.1.x address or a name in hosts.yaml, without any DNS lookup.
    None for everything else."""
    n = (name or "").strip("[]").lower()
    try:
        hosts = load_hosts()
    except (OSError, yaml.YAMLError):
        hosts = {}
    n = next((str(h.get("address", "")) for k, h in hosts.items() if str(k).lower() == n), n)
    try:
        ip = _ip.ip_address(n)
    except ValueError:
        return None
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return str(ip) if any(ip in net for net in _WEB_ALLOW_NETS) else None


def _outside(host: str) -> bool:
    """True if reaching this host leaves the home network. Any name that isn't in hosts.yaml counts:
    looking it up already sends it out."""
    if _home_addr(host) or host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        return not _web_ip_blocked(_ip.ip_address(host))
    except ValueError:
        return True


def _web_ok(host: str) -> str | None:
    """None if the host may be fetched, else the reason. Looks the name up, so call it only for a home
    address or after the owner's Allow."""
    if host == "localhost" or host.endswith(".localhost"):
        return f"{host} is an internal address and is blocked"
    try:
        addrs = {ai[4][0] for ai in _sock.getaddrinfo(host, None)}
    except OSError as e:
        return f"cannot resolve {host}: {e}"
    for a in addrs:
        ip = _ip.ip_address(a.split("%")[0])
        if _web_ip_blocked(ip):
            return f"{host} ({ip}) is an internal address and is blocked"
    return None


class _NoRedirect(_ur.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None                          # redirects are followed by hand, so each hop is checked


MAX_URL = 300           # The owner reads the whole URL on the approval card, so it must fit there
_NETLOC_RE = re.compile(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?")


class _Held(Exception):
    """This URL leaves the home network and the owner hasn't allowed it."""
    def __init__(self, url: str):
        super().__init__(url)
        self.url = url


def _url_problem(url: str) -> str | None:
    """Why a URL is refused, or None. It must be short and must not hide where it goes."""
    if len(url) > MAX_URL:
        return (f"the URL is too long ({len(url)} characters, at most {MAX_URL}): The owner has to be able to read it "
                "before he allows it. Use a shorter one")
    if re.search(r"[^\x21-\x7e]|\\", url):
        return "the URL has spaces, backslashes or special characters; percent-encode them"
    try:
        u = _up.urlparse(url)
        u.port
    except ValueError as e:
        return f"bad URL ({e})"
    if u.scheme not in ("http", "https") or not u.hostname:
        return "only http(s) URLs with a host"
    if not _NETLOC_RE.fullmatch(u.netloc):
        return "the host part must be a plain name or address (no user:password@, no special characters)"
    return None


def _same_site(a: str, b: str) -> bool:
    return a.lower().removeprefix("www.") == b.lower().removeprefix("www.")


def _hop(url: str, approved: str = "") -> str:
    """Check one URL before it is fetched, and return it with a hosts.yaml name turned into its address.
    approved: the URL the owner allowed, which covers its own site only. Raises ValueError (refused) or _Held."""
    why = _url_problem(url)
    if why:
        raise ValueError(why)
    u = _up.urlparse(url)
    if _outside(u.hostname) and not (approved and _same_site(u.hostname, _up.urlparse(approved).hostname)):
        raise _Held(url)
    addr = _home_addr(u.hostname)
    why = _web_ok(addr or u.hostname)
    if why:
        raise ValueError(why)
    if addr and addr != u.hostname:
        url = u._replace(netloc=addr + (f":{u.port}" if u.port else "")).geturl()
    return url


# request_id -> {tool, url, method, headers, args, created}: outside requests waiting for web_confirm.
# In memory like PENDING below, and each id works once.
WEB_PENDING: dict = {}


def _hold_web(tool: str, url: str, method: str = "GET", headers: dict | None = None, redirected: bool = False,
              **args) -> str:
    """Keep an outside request for web_confirm, which the owner approves. Sends nothing and looks nothing up."""
    headers = {} if redirected else dict(headers or {})      # headers meant for one site never go to the next
    if redirected and redact(url) != url:
        return (f"ERROR: the page redirects outside the home network with what looks like a key or password "
                f"in the URL, so it was not followed: {redact(url)}")
    if sum(len(k) + len(v) + 2 for k, v in headers.items()) > MAX_URL:
        return (f"ERROR: the headers are too long (at most {MAX_URL} characters outside the home network): "
                "The owner has to be able to read them before he allows the request.")
    now = _gate_time.time()
    for r in [r for r, p in WEB_PENDING.items() if now - p["created"] > PENDING_TTL]:
        WEB_PENDING.pop(r, None)
    rid = _gate_secrets.token_hex(3)
    WEB_PENDING[rid] = {"tool": tool, "url": url, "method": method, "headers": headers, "args": args, "created": now}
    call = f'request_id="{rid}", url="{url}"' + (f', method="{method}"' if method != "GET" else "") \
        + (", headers=<the same headers>" if headers else "")
    return (f"HELD for approval ({'a redirect ' if redirected else ''}outside the home network, nothing was sent there yet).\n"
            f"request_id: {rid}\nurl: {url}\nmethod: {method}\n"
            f"Next: call web_confirm({call}, reason=<what you want to find out>) right away; the owner gets "
            f"Allow / Deny for it. Don't ask him in text first, and don't try other URLs meanwhile. "
            f"It expires in {PENDING_TTL // 60} min.")


def _fetch(url: str, max_bytes: int = 2_000_000, approved: str = "") -> tuple[str, str]:
    opener = _ur.build_opener(_NoRedirect)
    for _ in range(5):
        url = _hop(url, approved)
        req = _ur.Request(url, headers={"User-Agent": "Mozilla/5.0 (Hermes web_read)", "Accept": "text/html,*/*"})
        try:
            with opener.open(req, timeout=15) as r:
                ctype = r.headers.get("Content-Type", "")
                body = r.read(max_bytes)
                charset = r.headers.get_content_charset() or "utf-8"
                return url, body.decode(charset, errors="replace") if "html" in ctype or "text" in ctype or not ctype \
                    else f"(not a text page: {ctype})"
        except _ur.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                url = _up.urljoin(url, e.headers["Location"])
                continue
            raise
    raise ValueError("too many redirects")


@mcp.tool()
def web_read(url: str, find: str = "", max_chars: int = 6000) -> str:
    """Read a web page as plain text (fast, small). Use this for public sites and docs.

    A page outside the home network is HELD: call web_confirm with the request_id and url it returns, and
    The owner taps Allow or Deny. So pass one good URL instead of guessing several. Home addresses load at once.
    find: optional words to look for; then only the matching passages are returned.
    max_chars: cap on the text returned (default 6000, max 12000).
    JavaScript apps (e.g. Jellyfin, Sonarr UIs) show little text here.
    """
    return _read_page((url or "").strip(), find or "", max_chars)


def _read_page(url: str, find: str, max_chars: int, approved: str = "") -> str:
    max_chars = max(500, min(int(max_chars or 6000), 12000))
    try:
        final, page = _fetch(url, approved=approved)
    except _Held as h:
        return _hold_web("web_read", h.url, redirected=h.url != url, find=find, max_chars=max_chars)
    except Exception as e:  # noqa: BLE001
        return f"ERROR: could not read {url[:MAX_URL]}: {type(e).__name__}: {e}"
    p = _Text()
    try:
        p.feed(page)
    except Exception:  # noqa: BLE001
        pass
    lines = [" ".join(l.split()) for l in "".join(p.out).splitlines()]
    text = "\n".join(l for l in lines if l)
    head = f"URL: {final}\nTitle: {' '.join(p.title.split()) or '-'}\n"
    if find.strip():
        words = [w.lower() for w in find.split() if w.strip()]
        hits = [l for l in text.splitlines() if any(w in l.lower() for w in words)]
        body = "\n".join(hits) or f"(no line contains: {find})"
    else:
        body = text
    if len(body) > max_chars:
        body = body[:max_chars] + f"\n[... {len(body) - max_chars} more characters cut; use find= to search]"
    return head + "\n" + body


# ---- http_request / http_send: curl for Hermes (APIs, health endpoints, status codes) -------------
# Same address rules as web_read (the home LAN is allowed; loopback, the cluster and docker nets are
# not), every redirect hop checked again. Output is capped and passed through redact(), and header
# values Hermes sends are never echoed back, so a token in a header doesn't end up in the chat.
# http_request only reads (GET / HEAD / OPTIONS); http_send changes things and needs the owner's Allow.
# A read outside the home network is held for web_confirm before anything is looked up or sent.
HTTP_READ = ("GET", "HEAD", "OPTIONS")
HTTP_WRITE = ("POST", "PUT", "PATCH", "DELETE")
_HTTP_MAX_BYTES = 1_000_000
_HTTP_SHOW = ("content-type", "content-length", "location", "server", "date", "last-modified", "etag",
              "cache-control", "www-authenticate", "retry-after", "x-ratelimit-limit",
              "x-ratelimit-remaining", "x-ratelimit-reset", "access-control-allow-origin")
_HTTP_SECRET = {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key", "api-key",
                "x-plex-token", "x-emby-token", "x-mediabrowser-token", "x-auth-token"}
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}$")


def _http_headers(headers) -> dict:
    """Headers as a dict, a JSON object, or "Name: value" lines (curl -H style)."""
    if not headers:
        return {}
    if isinstance(headers, str):
        s = headers.strip()
        if s.startswith("{"):
            headers = _json.loads(s)
        else:
            headers = dict(ln.split(":", 1) for ln in s.splitlines() if ":" in ln)
    if not isinstance(headers, dict):
        raise ValueError("headers must be an object or 'Name: value' lines")
    out = {}
    for k, v in headers.items():
        k, v = str(k).strip(), str(v).strip()
        if not _HEADER_NAME_RE.match(k) or "\n" in v or "\r" in v:
            raise ValueError(f"bad header {k[:40]!r}")
        out[k] = v
    return out


def _http_body(raw: bytes, ctype: str, charset: str | None, max_chars: int) -> str:
    if not raw:
        return "(empty body)"
    text_like = any(t in ctype for t in ("json", "text", "xml", "html", "javascript", "yaml", "x-www-form")) or not ctype
    if not text_like:
        return f"({len(raw)} bytes of {ctype}, not shown)"
    text = raw.decode(charset or "utf-8", errors="replace")
    if "json" in ctype or text.lstrip()[:1] in ("{", "["):
        try:
            text = _json.dumps(_json.loads(text), indent=1, ensure_ascii=False)
        except ValueError:
            pass
    elif "html" in ctype:
        p = _Text()
        try:
            p.feed(text)
        except Exception:  # noqa: BLE001
            pass
        lines = [" ".join(ln.split()) for ln in "".join(p.out).splitlines()]
        text = (f"[HTML page, title: {' '.join(p.title.split()) or '-'}; shown as text]\n"
                + "\n".join(ln for ln in lines if ln))
    text = redact(text)
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n[... {len(text) - max_chars} more characters cut]"
    return text


def _http(method: str, url: str, headers=None, body: str = "", timeout: int = 15,
          max_chars: int = 3000, follow_redirects: bool = True, approved: str = "") -> str:
    """The one place both HTTP tools go through. Never raises: errors come back as text.
    approved: the URL the owner allowed ("" = none), see _hop."""
    import time as _time
    method = (method or "GET").strip().upper()
    timeout = max(1, min(int(timeout or 15), 60))
    max_chars = max(200, min(int(max_chars or 3000), 12000))
    url = (url or "").strip()
    try:
        hdrs = _http_headers(headers)
    except (ValueError, TypeError) as e:
        return f"ERROR: {e}"
    given = dict(hdrs)
    data = None
    if body and method in HTTP_WRITE:
        data = body.encode("utf-8") if isinstance(body, str) else _json.dumps(body).encode("utf-8")
        if not any(k.lower() == "content-type" for k in hdrs):
            try:
                _json.loads(body if isinstance(body, str) else data)
                is_json = True
            except ValueError:
                is_json = False
            hdrs["Content-Type"] = "application/json" if is_json else "text/plain; charset=utf-8"
    hdrs.setdefault("User-Agent", "Hermes-http/1.0")
    hdrs.setdefault("Accept", "application/json, text/plain, */*")
    opener = _ur.build_opener(_NoRedirect)
    first_origin = None
    hops = []
    t0 = _time.monotonic()
    for _ in range(6):
        try:
            url = _hop(url, approved)
        except _Held as h:
            return _hold_web("http_request", h.url, method, given, redirected=bool(hops), timeout=timeout,
                             max_chars=max_chars, follow_redirects=follow_redirects)
        except ValueError as e:
            return f"ERROR: {e} (got {redact(url)[:200]})"
        u = _up.urlparse(url)
        origin = (u.scheme, u.hostname.lower(), u.port or (443 if u.scheme == "https" else 80))
        if first_origin is None:
            first_origin = origin
        elif origin != first_origin:        # never hand a token to another origin (host, port, http) on a redirect
            hdrs = {k: v for k, v in hdrs.items() if k.lower() not in _HTTP_SECRET}
        req = _ur.Request(url, data=data, headers=hdrs, method=method)
        try:
            r = opener.open(req, timeout=timeout)
            status, reason, rh = r.status, r.reason, r.headers
            raw = b"" if method == "HEAD" else r.read(_HTTP_MAX_BYTES + 1)
            r.close()
        except _ur.HTTPError as e:
            status, reason, rh = e.code, e.reason, e.headers
            loc = rh.get("Location") if rh else None
            if status in (301, 302, 303, 307, 308) and loc and follow_redirects and method in HTTP_READ:
                hops.append(f"{status} → {redact(_up.urljoin(url, loc))}")
                url = _up.urljoin(url, loc)
                continue
            try:
                raw = b"" if method == "HEAD" else e.read(_HTTP_MAX_BYTES + 1)
            except Exception:  # noqa: BLE001
                raw = b""
        except _ur.URLError as e:
            reason = getattr(e, "reason", e)
            if isinstance(reason, (_sock.timeout, TimeoutError)):
                return f"ERROR: {method} {redact(url)}: no answer after {timeout}s (timeout)"
            return f"ERROR: {method} {redact(url)}: {redact(str(reason))[:300]}"
        except (_sock.timeout, TimeoutError):
            return f"ERROR: {method} {redact(url)}: no answer after {timeout}s (timeout)"
        except (OSError, ValueError) as e:
            return f"ERROR: {method} {redact(url)}: {type(e).__name__}: {redact(str(e))[:300]}"
        ms = int((_time.monotonic() - t0) * 1000)
        ctype = (rh.get("Content-Type") or "") if rh else ""
        cut = len(raw) > _HTTP_MAX_BYTES
        raw = raw[:_HTTP_MAX_BYTES]
        lines = [f"{method} {redact(url)}", f"HTTP {status} {reason or ''}".rstrip() + f" · {ms} ms"
                 + ("" if method == "HEAD" else f" · {len(raw)} bytes" + (" (cut at 1 MB)" if cut else ""))]
        if hops:
            lines.append("redirects: " + " ; ".join(hops))
        shown = []
        for k, v in (rh.items() if rh else []):
            kl = k.lower()
            if kl in _HTTP_SECRET:
                shown.append(f"{k}: [hidden]")
            elif kl in _HTTP_SHOW or kl.startswith("x-ratelimit"):
                shown.append(f"{k}: {redact(str(v))[:200]}")
        if shown:
            lines += ["headers:"] + [f"  {s}" for s in shown[:16]]
        if method != "HEAD":
            charset = rh.get_content_charset() if rh and hasattr(rh, "get_content_charset") else None
            lines += ["body:", _http_body(raw, ctype.lower(), charset, max_chars)]
        return "\n".join(lines)
    return f"ERROR: {method} {redact(url)}: too many redirects"


@mcp.tool()
def http_request(url: str, method: str = "GET", headers: str = "", timeout: int = 15,
                 max_chars: int = 3000, follow_redirects: bool = True) -> str:
    """curl for reading: check a URL or an API and see the status code, timing, key headers and the body.

    method: GET (default), HEAD (status and headers only) or OPTIONS. To POST/PUT/PATCH/DELETE use http_send.
    headers: optional, "Name: value" lines or a JSON object, e.g. "Accept: application/json".
      Sonarr/Radarr API keys stay on the Pi: for those use media_apps, not this tool.
    timeout: seconds, 1-60 (default 15). max_chars: body cap, 200-12000 (default 3000).
    JSON is pretty-printed, HTML is shown as text, binary bodies are not shown. Secrets are redacted.
    Home addresses (192.168.1.x, or a name from list_hosts) answer at once. Anything outside is HELD: call
    web_confirm with what it returns, and the owner taps Allow or Deny. So pass one good URL, don't guess several.
    """
    m = (method or "GET").strip().upper()
    if m not in HTTP_READ:
        return f"ERROR: http_request only does {', '.join(HTTP_READ)}. Use http_send for {m} (it asks the owner first)."
    return _http(m, url, headers, "", timeout, max_chars, follow_redirects)


@mcp.tool()
def http_send(url: str, method: str, body: str = "", headers: str = "", timeout: int = 15,
              max_chars: int = 3000, reason: str = "") -> str:
    """curl that changes something: POST, PUT, PATCH or DELETE to a URL or API. Needs the owner's Allow tap.

    body: the request body (JSON text gets Content-Type: application/json unless headers set one).
    headers: "Name: value" lines or a JSON object. reason: one line on what this call does and why.
    Redirects are not followed (the reply shows the Location). Output like http_request.
    """
    m = (method or "").strip().upper()
    if m not in HTTP_WRITE + HTTP_READ:
        return f"ERROR: unknown method {m[:20]!r}; use one of {', '.join(HTTP_WRITE)}"
    # bound with requireApproval, so the owner has already allowed this URL
    return _http(m, url, headers, body, timeout, max_chars, follow_redirects=False, approved=(url or "").strip())


@mcp.tool()
async def web_confirm(request_id: str, url: str, method: str = "GET", headers: str = "", reason: str = "") -> str:
    """Send an outside request that web_read, http_request or network_check HELD. The owner must approve every call.

    Pass the request_id and the exact url you got back (and the same method and headers, if you gave any), so
    The owner sees exactly where it goes. reason: one line on what you want to find out. Each request_id works once.
    """
    request_id = (request_id or "").strip()
    p = WEB_PENDING.get(request_id)
    if not p or _gate_time.time() - p["created"] > PENDING_TTL:
        WEB_PENDING.pop(request_id, None)
        return ("ERROR: unknown or expired request_id. Make the request again to get a new one. "
                "Do not retry with a made-up id.")
    try:
        hdrs = _http_headers(headers)
    except (ValueError, TypeError) as e:
        return f"ERROR: {e}"
    if ((url or "").strip(), (method or "GET").strip().upper(), hdrs) != (p["url"], p["method"], p["headers"]):
        return (f"ERROR: url, method or headers don't match request {request_id}. It holds url={p['url']} "
                f"method={p['method']} headers={', '.join(p['headers']) or 'none'}. Call web_confirm again with exactly those.")
    WEB_PENDING.pop(request_id, None)
    a = p["args"]
    if p["tool"] == "network_check":
        return await _net_run(a["check"], a["target"], a["host"])
    if p["tool"] == "web_read":
        return await _gate_aio.to_thread(_read_page, p["url"], a["find"], a["max_chars"], p["url"])
    return await _gate_aio.to_thread(_http, p["method"], p["url"], p["headers"], "", a["timeout"], a["max_chars"],
                                     a["follow_redirects"], p["url"])


# ---- GitHub issues: the model fills short fields, the server writes the body -----------------
import datetime as _dt
from zoneinfo import ZoneInfo
import json as _json

ISSUE_REPO = "your-github-user/homelab-as-code"
ISSUE_AREAS = ("bot", "media", "network", "storage", "hermes", "other")
ISSUE_SEVERITIES = ("low", "medium", "high")
_VAGUE = {"issue", "problem", "bug", "error", "broken", "help", "fix", "todo", "test", "a", "an", "the",
          "new", "some", "there", "is", "it", "report", "found", "on", "github"}
_LABEL_COLORS = {"low": "0e8a16", "medium": "fbca04", "high": "d93f0b", "hermes": "5319e7"}
_REDACTIONS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[REDACTED PRIVATE KEY]"),
    (re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"), "[REDACTED TELEGRAM TOKEN]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,})"), "[REDACTED GITHUB TOKEN]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)\b(X-Plex-Token|api[_-]?key|apikey|access[_-]?token|token|secret|password|passwd|pwd|"
                r"private[_-]?key|preshared[_-]?key|auth)(\s*[=:]\s*|\"\s*:\s*\")([^\s\"'&,;]{4,})"), r"\1\2[REDACTED]"),
    (re.compile(r"\b[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]="), "[REDACTED KEY]"),            # WireGuard / 32-byte base64
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED AWS KEY]"),
    # XML like Sonarr/Radarr config.xml: <ApiKey>...</ApiKey>, <Password>...</Password>
    (re.compile(r"<(\w*(?:key|pass|token|secret|pwd)\w*)>[^<]+</\1>", re.I), r"<\1>[REDACTED]</\1>"),
    # env-style NAME=value where the name holds a secret word (WIREGUARD_PRIVATE_KEY=, OPENVPN_PASSWORD=)
    (re.compile(r"\b([A-Za-z0-9_]*(?:PASS|PWD|TOKEN|SECRET|KEY|PSK|CREDENTIAL|AUTH)[A-Za-z0-9_]*)"
                r"=(?!\[REDACTED)[^\s\"',]+"), r"\1=[REDACTED]"),
    (re.compile(r"(://)[^/\s:@]+:[^/\s@]+@"), r"\1[REDACTED]@"),
]


def redact(text: str) -> str:
    for rx, rep in _REDACTIONS:
        text = rx.sub(rep, text)
    return text


def _issue_title(area: str, title: str) -> tuple[bool, str]:
    t = " ".join((title or "").split())
    t = re.sub(r"^\[[a-z]+\]\s*", "", t, flags=re.I)              # we add the prefix ourselves
    words = set(re.findall(r"[a-z0-9]+", t.lower()))
    if not words or words <= _VAGUE:
        return False, ("ERROR: the title is too vague. Say what is broken and where, e.g. "
                       "\"Sonarr can't reach qBittorrent after VPN restart\".")
    full = f"[{area}] {t}"
    if not 8 <= len(t) or len(full) > 80:
        return False, f"ERROR: the title must be 8-80 characters including the [{area}] prefix (now {len(full)})."
    return True, full


def _block(text: str, limit: int = 1800) -> str:
    text = redact(text).replace("```", "'''").strip() or "(empty)"
    if len(text) > limit:
        text = "...(older lines cut)...\n" + text[-limit:]
    return f"```text\n{text}\n```"


def _strip_run(out: str) -> str:
    """run_on output without the '$ command' / '[exit N]' header."""
    m = re.match(r"^\$ .*?\n\[exit -?\d+\]\n", out, re.S)
    return out[m.end():] if m else out


def _title_from_summary(summary: str, room: int) -> str:
    """First sentence of the summary, cut at a word boundary to fit `room` characters.
    Returns "" when there is nothing usable (the title rules then refuse it)."""
    text = " ".join((summary or "").split())
    if not text or room < 8:
        return ""
    first = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0].rstrip(".!?")
    if len(first) <= room:
        return first
    cut = first[:max(room - 3, 1)]
    if " " in cut:
        cut = cut[:cut.rindex(" ")]
    return cut + "..."


async def _render_issue(title, summary, steps, expected, actual, suggested_fix, area, severity, container, host):
    area = (area or "other").strip().lower()
    severity = (severity or "medium").strip().lower()
    if area not in ISSUE_AREAS:
        return None, f"ERROR: area must be one of {', '.join(ISSUE_AREAS)}"
    if severity not in ISSUE_SEVERITIES:
        return None, f"ERROR: severity must be one of {', '.join(ISSUE_SEVERITIES)}"
    if not (title or "").strip():          # the 8B model often forgets the title: derive it from the summary
        title = _title_from_summary(summary, room=80 - len(f"[{area}] "))
    ok, full_title = _issue_title(area, title)
    if not ok:
        return None, full_title
    if not (summary or "").strip():
        return None, "ERROR: summary is required: one or two sentences on what is wrong."
    container = (container or "").strip()
    if area == "bot" and container.lower() in ("gsbot", "bot", "telegram"):
        container = ""                     # the bot is a systemd service, its journal is collected below
    if container and not SERVICE_RE.match(container):
        return None, "ERROR: container must be a single container name, e.g. sonarr"
    host = (host or "pi").strip()
    if host not in load_hosts():
        return None, f"ERROR: unknown host '{host}'"
    head = _strip_run(await run_on(host, "git -C ~/Drive log -1 --format='%h %s' 2>&1", 20)).strip()
    now = _dt.datetime.now(ZoneInfo("Europe/Berlin")).strftime("%Y-%m-%d %H:%M (Germany time)")   # the pod's own clock is UTC
    evidence = []
    if container:
        q = shlex.quote(container)
        ps = _strip_run(await run_on(host, f"docker ps -a --filter name=^/{q}$ --format "
                                           "'{{.Names}}  {{.Status}}  {{.Image}}' 2>&1", 30)).strip()
        if ps:
            logs = _strip_run(await run_on(host, f"docker logs --tail 40 {q} 2>&1", 40))
            evidence += [(f"docker ps ({container})", ps), (f"docker logs --tail 40 {container}", logs)]
        else:
            evidence.append((f"container {container}", "no container with this name on the host"))
    if area == "bot":
        errs = _strip_run(await run_on(host, "journalctl -u gsbot -n 400 --no-pager 2>&1 | "
                                             "grep -iE 'error|exception|traceback|failed|warn' | tail -n 20", 40)).strip()
        tail = _strip_run(await run_on(host, "journalctl -u gsbot -n 15 --no-pager 2>&1", 40))
        if errs:
            evidence.append(("journalctl -u gsbot: errors/warnings in the last 400 lines", errs))
        evidence.append(("journalctl -u gsbot (last 15 lines)", tail))
    clean = lambda s: redact((s or "").strip())
    parts = ["## Summary", clean(summary), "",
             "## Where", f"- Area: {area}", f"- Severity: {severity}", f"- Host: {host}"]
    if container:
        parts.append(f"- Container: `{container}`")
    parts += [f"- Pi checkout: `{head[:80]}`", f"- Time: {now}", ""]
    if evidence:
        parts.append("## Evidence")
        for name, text in evidence:
            parts += [f"**{name}**", _block(text), ""]
    if (steps or "").strip():
        parts += ["## Steps to reproduce", clean(steps), ""]
    if (expected or "").strip() or (actual or "").strip():
        parts.append("## Expected vs actual")
        if (expected or "").strip():
            parts.append(f"**Expected:** {clean(expected)}")
        if (actual or "").strip():
            parts.append(f"**Actual:** {clean(actual)}")
        parts.append("")
    if (suggested_fix or "").strip():
        parts += ["## Suggested fix", clean(suggested_fix), ""]
    parts += ["---", "_Filed by Hermes (hermes3-it) after owner approval_"]
    body = "\n".join(parts)
    if len(body) > 6000:
        body = body[:5900] + "\n\n...(cut to 6 KB)...\n\n---\n_Filed by Hermes (hermes3-it) after owner approval_"
    return {"title": full_title, "body": body, "labels": list(dict.fromkeys([area, severity, "hermes"]))}, None


def _gh(method: str, path: str, token: str, data: dict | None = None) -> tuple[int, dict | list]:
    req = _ur.Request(f"https://api.github.com{path}", method=method,
                      data=_json.dumps(data).encode() if data is not None else None,
                      headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "hermes-ssh-mcp"})
    try:
        with _ur.urlopen(req, timeout=20) as r:
            raw = r.read().decode()
            return r.status, (_json.loads(raw) if raw else {})
    except _ur.HTTPError as e:
        try:
            return e.code, _json.loads(e.read().decode() or "{}")
        except ValueError:
            return e.code, {}


def _post_issue(issue: dict, token: str) -> str:
    st, existing = _gh("GET", f"/repos/{ISSUE_REPO}/issues?state=open&per_page=100", token)
    if st == 401:
        return "ERROR: GitHub rejected the token (401). Ask the owner to check the github-mcp token."
    if st == 200:
        for it in existing:
            if "pull_request" not in it and it.get("title", "").strip().lower() == issue["title"].lower():
                return f"already open: #{it['number']} {it['html_url']} (not filed again)"
    for name in issue["labels"]:
        s, _ = _gh("GET", f"/repos/{ISSUE_REPO}/labels/{_up.quote(name)}", token)
        if s == 404:
            _gh("POST", f"/repos/{ISSUE_REPO}/labels", token,
                {"name": name, "color": _LABEL_COLORS.get(name, "1d76db")})
    st, res = _gh("POST", f"/repos/{ISSUE_REPO}/issues", token, issue)
    if st == 201:
        return f"filed: #{res['number']} {res['html_url']}"
    return f"ERROR: GitHub answered {st}: {str(res.get('message', res))[:200]}"


@mcp.tool()
async def preview_issue(title: str = "", summary: str = "", steps: str = "", expected: str = "", actual: str = "",
                        suggested_fix: str = "", area: str = "other", severity: str = "medium",
                        container: str = "", host: str = "pi") -> str:
    """Draft a GitHub issue for your-github-user/homelab-as-code and show it, without filing it. No approval needed.
    Fill only the short fields: the server adds the evidence (docker logs, bot journal), the template and
    the labels. area: bot, media, network, storage, hermes or other. severity: low, medium or high."""
    issue, err = await _render_issue(title, summary, steps, expected, actual, suggested_fix,
                                     area, severity, container, host)
    if err:
        return err
    note = "" if _issue_token() else "\n(note: GitHub token missing, file_issue cannot post yet)"
    return f"DRAFT (not filed)\nTitle: {issue['title']}\nLabels: {', '.join(issue['labels'])}{note}\n\n{issue['body']}"


def _issue_token() -> str:
    """The same GitHub token the GitHub MCP uses (Secret github-mcp, key authorization,
    value "Bearer <token>"), copied into this namespace. A bare token works too."""
    t = os.environ.get("GITHUB_ISSUES_TOKEN", "").strip()
    return t[7:].strip() if t.lower().startswith("bearer ") else t


@mcp.tool()
async def file_issue(title: str = "", summary: str = "", steps: str = "", expected: str = "", actual: str = "",
                     suggested_fix: str = "", area: str = "other", severity: str = "medium",
                     container: str = "", host: str = "pi") -> str:
    """File the issue on GitHub (your-github-user/homelab-as-code). Needs the owner's approval. Call preview_issue first with
    the same arguments. Returns 'filed: #N <url>', or the existing issue if one with this title is open."""
    issue, err = await _render_issue(title, summary, steps, expected, actual, suggested_fix,
                                     area, severity, container, host)
    if err:
        return err
    token = _issue_token()
    if not token:
        return f"token missing: nothing was filed. This is the issue that would be filed:\nTitle: {issue['title']}\n\n{issue['body']}"
    import asyncio as _aio
    return await _aio.to_thread(_post_issue, issue, token)


# ---- Coder: small bot changes as pull requests (scripts/gsbot/ only) --------------------------
# The Coder agent reads the bot's code on main, stages exact find/replace edits here (nothing leaves
# the server), and open_pr (The owner's approval) pushes them to a new coder/* branch and opens a pull
# request. The server enforces the limits, not the model: only scripts/gsbot/ .py/.md/.sh files,
# Python must compile, a few files per change, and it never writes to main. CI tests the PR; the owner merges.
# CODE_SOURCE_DIR (tests, a local trial): read the code from that checkout instead of GitHub;
# open_pr then refuses.
import asyncio as _caio
import base64 as _cb64
import difflib as _difflib
import posixpath as _pp
import secrets as _secrets
import time as _ctime

CODE_DIR = "scripts/gsbot/"
CODE_EXTS = (".py", ".md", ".sh")
CODE_MAX_FILES = 3
CODE_MAX_EDITS = 12
CODE_TTL = 2 * 3600
# kagent opens a new MCP session for each tool call, so the server can't tell one chat from the next.
# A change with no edit for this long is treated as an earlier chat's: the next stage_edit is refused
# once with what is staged, so the Coder doesn't silently add to someone else's change (2026-12-17 trial).
CODE_IDLE = 10 * 60
CODE_READ_MAX = 150
CODE_SOURCE_DIR = os.environ.get("CODE_SOURCE_DIR", "")
_ENV_RE = re.compile(r"(^|/)\.env")
_NUM_PREFIX = re.compile(r"(?m)^ *\d+\| ?")
_FLAKE_LINE = re.compile(r" (?:from |on )?line \d+")

_code: dict = {"base": "", "at": 0.0, "files": {}, "texts": {}}   # main: commit, checked at, {path: blob}, {blob: text}
_change: dict = {}                                                # the one staged change


def _code_path(path: str) -> tuple[str, str]:
    """(normalized path, "") or ("", error)."""
    p = _pp.normpath((path or "").strip().replace("\\", "/").lstrip("/"))
    if not p.startswith(CODE_DIR) or ".." in p.split("/"):
        return "", f"ERROR: only files under {CODE_DIR}, e.g. {CODE_DIR}hermes.py"
    if _ENV_RE.search(p):
        return "", "ERROR: .env files hold secrets: never read or change them"
    if not p.endswith(CODE_EXTS):
        return "", "ERROR: only .py, .md and .sh files"
    return p, ""


def _code_refresh() -> str:
    """Load main's file list (at most every 60 s). Returns an error, or ""."""
    if CODE_SOURCE_DIR:
        files = {}
        for root, dirs, names in os.walk(os.path.join(CODE_SOURCE_DIR, CODE_DIR)):
            dirs[:] = sorted(d for d in dirs if d != "__pycache__")
            for n in sorted(names):
                rel = os.path.relpath(os.path.join(root, n), CODE_SOURCE_DIR).replace(os.sep, "/")
                if rel.endswith(CODE_EXTS) and not _ENV_RE.search(rel):
                    files[rel] = "local:" + rel
        _code.update(base="local", files=files, texts={}, at=_ctime.time())
        return ""
    if _code["base"] and _ctime.time() - _code["at"] < 60:
        return ""
    token = _issue_token()
    if not token:
        return "ERROR: the GitHub token is missing (Secret github-mcp); the repo is private, so the code can't be read."
    st, ref = _gh("GET", f"/repos/{ISSUE_REPO}/git/ref/heads/main", token)
    if st != 200:
        return f"ERROR: GitHub answered {st} when reading main: {str((ref or {}).get('message', ''))[:150]}"
    sha = ref["object"]["sha"]
    if sha != _code["base"]:
        st, tree = _gh("GET", f"/repos/{ISSUE_REPO}/git/trees/{sha}?recursive=1", token)
        if st != 200:
            return f"ERROR: GitHub answered {st} when listing the files"
        files = {t["path"]: t["sha"] for t in tree.get("tree", [])
                 if t.get("type") == "blob" and t["path"].startswith(CODE_DIR)
                 and t["path"].endswith(CODE_EXTS) and not _ENV_RE.search(t["path"])}
        _code.update(base=sha, files=files)
    _code["at"] = _ctime.time()
    return ""


def _code_main_text(path: str) -> str | None:
    """main's version of path, None if it doesn't exist."""
    blob = _code["files"].get(path)
    if not blob:
        return None
    if blob not in _code["texts"]:
        if CODE_SOURCE_DIR:
            with open(os.path.join(CODE_SOURCE_DIR, path), encoding="utf-8", newline="") as f:
                text = f.read()
        else:
            st, b = _gh("GET", f"/repos/{ISSUE_REPO}/git/blobs/{blob}", _issue_token())
            if st != 200:
                return None
            text = _cb64.b64decode(b.get("content", "")).decode("utf-8", errors="replace")
        _code["texts"][blob] = text
        while len(_code["texts"]) > 200:
            _code["texts"].pop(next(iter(_code["texts"])))
    return _code["texts"][blob]


def _code_text(path: str) -> str | None:
    """The file as the Coder sees it: with the staged edits, if any."""
    if _change and path in _change["files"]:
        return _change["files"][path]["new"]
    return _code_main_text(path)


def _change_alive() -> None:
    if _change and _ctime.time() - _change["ts"] > CODE_TTL:
        _change.clear()


def _ago(ts: float) -> str:
    mins = int((_ctime.time() - ts) // 60)
    return "just now" if mins < 1 else f"{mins} min ago"


def _earlier_change() -> str:
    """An error if the staged change looks like an earlier chat's (idle > CODE_IDLE) and that wasn't
    said in the last CODE_IDLE; "" otherwise. A stage_edit soon after the warning adds to it; a warning
    nobody acted on expires, so a later chat is warned again."""
    now = _ctime.time()
    if not _change or now - _change["ts"] <= CODE_IDLE:
        return ""
    warned = _change.get("warned_at", 0.0)
    if warned >= _change["ts"] and now - warned <= CODE_IDLE:
        return ""
    _change["warned_at"] = now
    return (f"ERROR: change {_change['id']} from an earlier chat is still staged ({_change['edits']} edit(s) in "
            f"{', '.join(_change['files'])}; last edit {_ago(_change['ts'])}). Nothing was staged. "
            "If it is part of this task, call stage_edit again to add to it. If not, tell the owner what it is "
            "(show_change) and ask before discard_change: it may be work he still wants.")


def _flakes(path: str, text: str) -> list[str] | None:
    """pyflakes warnings for one Python file, without line numbers (they move with every edit).
    None when pyflakes isn't installed or the text doesn't parse."""
    try:
        import ast
        from pyflakes import checker
        tree = ast.parse(text, filename=path)
    except (ImportError, SyntaxError, ValueError):
        return None
    # some messages name a line ("redefinition of unused 'os' from line 3"): drop it, it moves with edits
    return sorted(_FLAKE_LINE.sub("", m.message % m.message_args)
                  for m in checker.Checker(tree, filename=path).messages)


def _flakes_note(path: str, old: str | None, new: str) -> str:
    """What the change did to pyflakes's warnings: fixed / new, so a lint fix can be checked."""
    if not path.endswith(".py"):
        return ""
    after = _flakes(path, new)
    if after is None:
        return ""
    before = _flakes(path, old) if old is not None else []
    before = before or []
    fixed, added = list(before), []
    for w in after:
        if w in fixed:
            fixed.remove(w)
        else:
            added.append(w)
    if not fixed and not added:
        return f"{path}: pyflakes: no warnings fixed or added"
    out = []
    if fixed:
        out.append(f"{path}: pyflakes fixed: " + "; ".join(fixed[:8]))
    if added:
        out.append(f"{path}: pyflakes NEW warnings: " + "; ".join(added[:8]))
    return "\n".join(out)


def _diff(path: str, old: str, new: str, limit: int = 3500) -> str:
    d = "".join(_difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                      fromfile=f"a/{path}", tofile=f"b/{path}", n=2))
    return d if len(d) <= limit else d[:limit] + "\n...(diff cut; show_change shows all of it)"


def _compiles(path: str, text: str) -> str:
    if not path.endswith(".py"):
        return ""
    try:
        compile(text, path, "exec")
    except SyntaxError as e:
        return f"line {e.lineno}: {e.msg}"
    return ""


def _code_files_sync() -> str:
    err = _code_refresh()
    if err:
        return err
    lines = [f"{p}" for p in sorted(_code["files"])]
    src = "the local checkout" if CODE_SOURCE_DIR else f"main @ {_code['base'][:7]}"
    return f"{len(lines)} files in {CODE_DIR} ({src}):\n" + "\n".join(lines)


def _code_search_sync(pattern: str, path: str) -> str:
    err = _code_refresh()
    if err:
        return err
    pattern = (pattern or "").strip()
    if not pattern:
        return "ERROR: pattern is required, e.g. pattern=\"def hermes_cmd\""
    try:
        rx = re.compile(pattern, re.I)
    except re.error:
        rx = re.compile(re.escape(pattern), re.I)
    if path:
        p, perr = _code_path(path)
        if perr:
            return perr
        paths = [p]
    else:
        paths = sorted(_code["files"])
    hits = []
    for p in paths:
        text = _code_text(p)
        if text is None:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                hits.append(f"{p}:{n}: {line.strip()[:200]}")
                if len(hits) >= 40:
                    return "\n".join(hits) + "\n(first 40 hits; narrow the pattern or pass path=)"
    return "\n".join(hits) if hits else f"no match for {pattern!r}"


def _code_read_sync(path: str, start: int, lines: int) -> str:
    p, perr = _code_path(path)
    if perr:
        return perr
    err = _code_refresh()
    if err:
        return err
    text = _code_text(p)
    if text is None:
        return f"ERROR: {p} doesn't exist on main. code_files lists the files."
    all_lines = text.splitlines()
    start = max(1, int(start or 1))
    n = max(1, min(int(lines or 80), CODE_READ_MAX))
    part = all_lines[start - 1:start - 1 + n]
    if not part:
        return f"ERROR: {p} has {len(all_lines)} lines; start={start} is past the end."
    width = len(str(start + len(part)))
    staged = " (with your staged edits)" if _change and p in _change["files"] else ""
    body = "\n".join(f"{i:>{width}}| {ln}" for i, ln in enumerate(part, start))
    return (f"{p} lines {start}-{start + len(part) - 1} of {len(all_lines)}{staged}. "
            f"Copy lines for stage_edit WITHOUT the number and '| ':\n{body}")


def _stage_edit_sync(path: str, find: str, replace: str) -> str:
    p, perr = _code_path(path)
    if perr:
        return perr
    _change_alive()
    err = _code_refresh()
    if err:
        return err
    find, replace = (find or "").replace("\r\n", "\n"), (replace or "").replace("\r\n", "\n")
    if not find.strip():
        return "ERROR: find is required: 2-6 whole lines copied from code_read."
    if len(find) > 4000 or len(replace) > 6000:
        return "ERROR: too big for one edit: change fewer lines at a time."
    files = _change.get("files", {})
    if p not in files and len(files) >= CODE_MAX_FILES:
        return f"ERROR: one change may touch at most {CODE_MAX_FILES} files."
    if _change.get("edits", 0) >= CODE_MAX_EDITS:
        return f"ERROR: at most {CODE_MAX_EDITS} edits per change. Open the PR, or discard_change."
    current = _code_text(p)
    if current is None:
        return f"ERROR: {p} doesn't exist on main (new files aren't supported)."
    nl = "\r\n" if "\r\n" in current else "\n"
    cur = current.replace("\r\n", "\n")
    count = cur.count(find)
    if count == 0 and _NUM_PREFIX.search(find):
        stripped = _NUM_PREFIX.sub("", find)          # the model copied the "123| " prefixes too
        if cur.count(stripped) == 1:
            if _NUM_PREFIX.search(replace):
                replace = _NUM_PREFIX.sub("", replace)
            find, count = stripped, 1
    if count == 0:
        first = next((ln for ln in find.splitlines() if ln.strip()), "")
        close = _difflib.get_close_matches(first, cur.splitlines(), n=1, cutoff=0.6)
        hint = ""
        if close:
            n = cur.splitlines().index(close[0]) + 1
            hint = f"\nThe closest line is {n}: {close[0].strip()[:160]!r}. Read around it with code_read and copy exactly."
        return f"ERROR: find was not found in {p} (it must match exactly, indentation included).{hint}"
    if count > 1:
        return f"ERROR: find appears {count} times in {p}: include more lines so it is unique."
    new = cur.replace(find, replace, 1)
    if new == cur:
        return ("ERROR: replace is the same as find, so this edit changes nothing. Nothing was staged. "
                "show_change shows what is staged already.")
    bad = _compiles(p, new)
    if bad:
        return f"ERROR: after this edit {p} doesn't compile ({bad}). Nothing was staged."
    earlier = _earlier_change()
    if earlier:
        return earlier
    if not _change:
        _change.update(id=_secrets.token_hex(3), base=_code["base"], files={}, edits=0, ts=_ctime.time())
    entry = _change["files"].setdefault(p, {"old": _code_main_text(p), "blob": _code["files"].get(p)})
    before = entry.get("new", entry["old"]).replace("\r\n", "\n")
    entry["new"] = new.replace("\n", nl) if nl != "\n" else new
    _change["edits"] += 1
    _change["ts"] = _ctime.time()
    return (f"staged in change {_change['id']} ({_change['edits']} edit(s), files: "
            f"{', '.join(_change['files'])}). This edit:\n{_diff(p, before, new)}")


def _show_change_sync() -> str:
    _change_alive()
    if not _change:
        return "Nothing is staged. Use stage_edit."
    parts = [f"change {_change['id']}: {_change['edits']} edit(s) on "
             f"{'the local checkout' if _change['base'] == 'local' else 'main @ ' + _change['base'][:7]}, "
             f"last edit {_ago(_change['ts'])}"]
    for p, f in _change["files"].items():
        parts.append(_diff(p, f["old"], f["new"], limit=6000))
        bad = _compiles(p, f["new"])
        parts.append(f"{p}: " + (f"DOES NOT COMPILE ({bad})" if bad else ("compiles" if p.endswith(".py") else "not Python")))
        if not bad:
            note = _flakes_note(p, f["old"], f["new"])
            if note:
                parts.append(note)
    parts.append(f'To open it as a pull request: open_pr(change_id="{_change["id"]}", title="...", summary="...")')
    return "\n".join(parts)


def _pr_title(title: str) -> tuple[str, str]:
    t = " ".join((title or "").split())
    t = re.sub(r"^\[coder\]\s*", "", t, flags=re.I)
    words = set(re.findall(r"[a-z0-9]+", t.lower()))
    if not words or words <= _VAGUE:
        return "", "ERROR: the title is too vague. Say what the change does, e.g. \"Fix /hermes status crash when the PC is off\"."
    if not 8 <= len(t) <= 72:
        return "", f"ERROR: the title must be 8-72 characters (now {len(t)})."
    return t, ""


def _open_pr_sync(change_id: str, title: str, summary: str) -> str:
    _change_alive()
    if not _change:
        return "ERROR: nothing is staged. Use stage_edit first."
    if (change_id or "").strip() != _change["id"]:
        return f"ERROR: the staged change is {_change['id']}, not {change_id!r}. Call show_change."
    if CODE_SOURCE_DIR or _change["base"] == "local":
        return "ERROR: local trial mode (CODE_SOURCE_DIR): no pull request is opened. The change is still staged."
    t, err = _pr_title(title)
    if err:
        return err
    if not (summary or "").strip():
        return "ERROR: summary is required: what was wrong and what the change does, in 1-3 sentences."
    for p, f in _change["files"].items():
        if _compiles(p, f["new"]):
            return f"ERROR: {p} doesn't compile. Fix it before opening the PR."
    token = _issue_token()
    if not token:
        return "ERROR: the GitHub token is missing (Secret github-mcp): no pull request was opened."
    no_write = ("The GitHub token needs Contents: Read and write and Pull requests: Read and write on "
                "your-github-user/homelab-as-code (The owner edits the token on GitHub).")
    slug = re.sub(r"[^a-z0-9]+", "-", t.lower()).strip("-")[:40].strip("-") or "change"
    branch = f"coder/{slug}-{_change['id']}"
    st, res = _gh("POST", f"/repos/{ISSUE_REPO}/git/refs", token,
                  {"ref": f"refs/heads/{branch}", "sha": _change["base"]})
    if st in (403, 404):
        return f"ERROR: GitHub refused to create the branch (HTTP {st}). {no_write}"
    if st != 201:
        return f"ERROR: GitHub answered {st} when creating {branch}: {str((res or {}).get('message', ''))[:150]}"
    for p, f in _change["files"].items():
        if f["new"] == f["old"]:
            continue
        st, res = _gh("PUT", f"/repos/{ISSUE_REPO}/contents/{_up.quote(p)}", token,
                      {"message": f"{t}\n\n{p}", "branch": branch, "sha": f["blob"],
                       "content": _cb64.b64encode(f["new"].encode("utf-8")).decode()})
        if st not in (200, 201):
            hint = no_write if st in (403, 404) else str((res or {}).get("message", ""))[:150]
            return f"ERROR: GitHub answered {st} when committing {p} to {branch} (the branch exists now). {hint}"
    files = "\n".join(f"- `{p}`" for p in _change["files"])
    body = "\n".join([
        redact(summary.strip()), "", "## Files", files, "",
        "## Checks", "- Python files compile (checked by the tool server before staging).",
        "- The Coder did not run the bot's tests. CI runs them on this pull request, including on the Pi.",
        "", "---", "_Opened by the Coder agent after the owner's approval in Telegram. Merging deploys the bot._"])
    st, pr = _gh("POST", f"/repos/{ISSUE_REPO}/pulls", token,
                 {"title": f"[coder] {t}", "head": branch, "base": "main", "body": body})
    if st in (403, 404):
        return f"ERROR: GitHub refused to open the pull request (HTTP {st}); branch {branch} exists. {no_write}"
    if st != 201:
        return f"ERROR: GitHub answered {st} when opening the pull request: {str((pr or {}).get('message', ''))[:150]}"
    _change.clear()
    return f"opened: #{pr['number']} {pr['html_url']} (branch {branch})"


@mcp.tool()
async def code_files() -> str:
    """Coder: list the bot's files (scripts/gsbot/ on main). Read-only."""
    return await _caio.to_thread(_code_files_sync)


@mcp.tool()
async def code_search(pattern: str, path: str = "") -> str:
    """Coder: find lines in the bot's code (scripts/gsbot/ on main). Read-only.
    pattern: a regular expression or plain words, case-insensitive. path: one file, empty = all files.
    Returns up to 40 'file:line: text' hits; read around a hit with code_read."""
    return await _caio.to_thread(_code_search_sync, pattern, path)


def _read_args(start, lines) -> tuple[int, int]:
    """start/lines as ints. qwen3.5:9b sometimes sends start="1270, lines=50": read both from that."""
    s, n = str(start or "1"), str(lines or "80")
    m = re.search(r"lines\s*[=:]\s*(\d+)", s)
    if m:
        n = m.group(1)
    first = re.search(r"\d+", s)
    num = re.search(r"\d+", n)
    return (int(first.group()) if first else 1), (int(num.group()) if num else 80)


@mcp.tool()
async def code_read(path: str, start: int | str = 1, lines: int | str = 80) -> str:
    """Coder: read numbered lines of one file in scripts/gsbot/ (max 150 per call). Read-only.
    start and lines are numbers, e.g. code_read(path="scripts/gsbot/hermes.py", start=1270, lines=50).
    For stage_edit, copy lines WITHOUT the number and '| ', keeping the indentation."""
    s, n = _read_args(start, lines)
    return await _caio.to_thread(_code_read_sync, path, s, n)


@mcp.tool()
async def stage_edit(path: str, find: str, replace: str) -> str:
    """Coder: change one place in a file of scripts/gsbot/. No approval needed: nothing leaves the server.
    find: 2-6 whole lines copied exactly from code_read (no line numbers), found exactly once.
    replace: those lines as they should be. Python that doesn't compile is refused, so is replace == find.
    Edits pile up into one change (max 3 files); show_change shows it, open_pr opens it. If a change from
    an earlier chat is staged, the first stage_edit is refused with what it is: ask the owner, then call again
    to add to it, or discard_change."""
    return await _caio.to_thread(_stage_edit_sync, path, find, replace)


@mcp.tool()
async def show_change() -> str:
    """Coder: the staged change as a diff, its change_id, whether the Python compiles, and which pyflakes
    warnings it fixed or added. Read-only. Call it before open_pr and report from it."""
    return await _caio.to_thread(_show_change_sync)


@mcp.tool()
async def discard_change() -> str:
    """Coder: throw the staged change away (only on this server; nothing was sent anywhere)."""
    had = bool(_change)
    _change.clear()
    return "discarded" if had else "nothing was staged"


@mcp.tool()
async def open_pr(change_id: str, title: str, summary: str) -> str:
    """Coder: open the staged change as a pull request on your-github-user/homelab-as-code. Needs the owner's approval.
    Pushes to a new coder/* branch (never main) and opens the PR; the owner reviews and merges it.
    Returns 'opened: #N <url>'. title: what the change does (8-72 chars). summary: what was wrong and the fix."""
    return await _caio.to_thread(_open_pr_sync, change_id, title, summary)


@mcp.tool()
async def recent_commits(n: int = 5) -> str:
    """The last n commits (default 5, max 20) of the homelab-as-code repo's main branch on GitHub, newest first:
    short hash, date, author and message. Read from the Pi's checkout, which syncs with GitHub every 5 minutes."""
    n = max(1, min(int(n or 5), 20))
    cmd = (f"git -C ~/Drive log origin/main -n {n} --date=format:'%Y-%m-%d %H:%M' "
           "--format='%h  %ad  %an%n    %s' 2>&1; echo; "
           "echo '(from the Pi copy of main, which syncs with GitHub every 5 minutes)'")
    return await run_on("pi", cmd, 30)


@mcp.tool()
def list_hosts() -> str:
    """List the servers you are allowed to reach, with their role and notes."""
    hosts = load_hosts()
    if not hosts:
        return "No hosts configured."
    lines = []
    for name, h in sorted(hosts.items()):
        lines.append(f"- {name}: {h.get('user')}@{h.get('address')} role={h.get('role', '-')} notes={h.get('notes', '-')}")
    return "\n".join(lines)


# ssh_diagnose is Hermes's one read-only check tool: it runs the plain checks above, the storage
# checks and the Pi system checks (system_check.py), and reads a /var/log file. storage_diagnose,
# system_check and ssh_read_log stay on the server for other agents, but Hermes isn't bound to them.
# Checks kept only for older callers (not listed in the docstring, since a newer check covers them):
_OLD_CHECKS = {"overview", "cpu", "network", "docker", "listening_ports", "pi_health", "mounts",
               "storage_access", "usb_errors", "docker_stats", "container_inspect", "inodes",
               # Detailed aliases kept for the Hermes prompt; the offered names are the shorter system checks.
               "time_sync", "oom_kills", "container_health", "reboots", "boot_disk"}


def _diagnose_checks() -> list[str]:
    """The check names ssh_diagnose lists in its errors (the old ones still work but aren't offered)."""
    names = [c for c in CHECKS if c not in _OLD_CHECKS] + list(SYSTEM_CHECKS)
    names += [c for c in STORAGE_CHECKS if c not in _OLD_CHECKS] + ["log_file"]
    return names


async def _read_log(host: str, path: str, lines: int = 100) -> str:
    norm = os.path.normpath(path or "")
    if not norm.startswith(LOG_PREFIXES) or ".." in (path or ""):
        return "ERROR: only files under /var/log/ can be read, e.g. path=\"/var/log/syslog\""
    lines = max(1, min(int(lines), 500))
    return await run_on(host, f"tail -n {lines} {shlex.quote(norm)}", DEFAULT_TIMEOUT)


async def _storage(host: str, check: str, path: str) -> str:
    cmd = STORAGE_CHECKS[check]
    if check == "space_hogs":
        norm = os.path.normpath(path or "")
        if (not STORAGE_PATH_RE.match(norm) or ".." in norm.split("/")
                or not any(norm == r or norm.startswith(r + "/") for r in STORAGE_PATH_ROOTS)):
            return "ERROR: 'path' must be a folder under /storage, /mnt or /home/pi, e.g. /storage/shows"
        cmd = cmd.replace("{path}", shlex.quote(norm))
    return await run_on(host, cmd, 150)


@mcp.tool()
async def ssh_diagnose(check: str, host: str = "pi", service: str = "", container: str = "", path: str = "") -> str:
    """Read-only check of the Pi, one named check per call. No approval needed.

    check is one of:
      pi:         hardware (temperature, under-voltage, SD card), processes (load, top CPU and RAM, per container),
                  memory (RAM, swap), oom (OOM kills, 7 days), boots (reboots, clean shutdown), time (NTP sync),
                  timers (backups, auto-update), security (logins, fail2ban, open ports), ssh_access (can't SSH in)
      services:   failed_units, service_status and service_logs (need service=, a systemd unit, e.g. gsbot),
                  journal_errors (2 h), kernel_errors, log_file (path= a file under /var/log)
      containers: containers (all: state, health, restarts, OOM), endpoints (do the web UIs answer),
                  container_logs (needs container=). One container in depth: container_check
      storage:    disk (df: SD card and drives), mergerfs (/storage pools, free space per drive),
                  missing_drive (ALL-IN-ONE for "a drive is missing / Plex can't see files"), space_hogs (path=
                  a folder under /storage, /mnt or /home/pi), large_dirs (/var), block_devices, fstab_vs_mounts,
                  fs_errors (I/O errors, USB resets, read-only), io_pressure (slow disk), smart (drive health),
                  docker_disk, downloads (qBittorrent folders, big new files)
    hardware to endpoints end with a VERDICT line.
    """
    c = (check or "").strip().lower()
    if c in CHECKS:
        if c in NEEDS_SERVICE:
            if not SERVICE_RE.match(service or ""):
                return "ERROR: a valid systemd unit name is required in 'service' for this check"
            cmd = CHECKS[c].format(service=shlex.quote(service))
        elif c in NEEDS_CONTAINER:
            if not SERVICE_RE.match(container or ""):
                return "ERROR: a valid container name is required in 'container' for this check"
            cmd = CHECKS[c].replace("{container}", shlex.quote(container))
        else:
            cmd = CHECKS[c]
        return await run_on(host, cmd, DEFAULT_TIMEOUT)
    if c in SYSTEM_CHECKS:
        return await _py_on(host, _SYSCHECK_PY, [c], 90)
    if c in STORAGE_CHECKS:
        return await _storage(host, c, path)
    if c == "log_file":
        return await _read_log(host, path)
    return f"ERROR: unknown check '{check}'. Use one of: {', '.join(_diagnose_checks())}"


@mcp.tool()
async def ssh_read_log(host: str, path: str, lines: int = 100) -> str:
    """Read the last N lines (max 500) of a log file under /var/log on a server. Read-only."""
    return await _read_log(host, path, lines)


@mcp.tool()
async def storage_diagnose(host: str, check: str, path: str = "") -> str:
    """Read-only storage checks on a server: drives, mergerfs pool, space, errors, health. No approval needed.

    check is one of:
      mergerfs         the /storage pools: each branch drive's free space and % used, which is full or missing
      space_hogs       biggest folders inside 'path' (path required, under /storage, /mnt or /home/pi)
      inodes           inode usage per filesystem
      block_devices    every disk: size, model, serial, USB link, filesystem, where it is mounted
      fstab_vs_mounts  every drive in /etc/fstab: mounted ok, NOT MOUNTED, or READ-ONLY
      fs_errors        kernel log, last 48 h: I/O errors, USB resets/disconnects, read-only remounts, ntfs/fuse
      missing_drive    ALL-IN-ONE for "a drive is missing / Plex can't see files": fstab mounts + pool branches +
                       disks seen + kernel errors
      io_pressure      read/write MB/s and % busy per disk, CPU waiting on disk, processes stuck on disk
      smart            drive health (SMART) and the smartd log
      docker_disk      Docker images / containers / volumes disk use
      downloads        qBittorrent download + incomplete folders, big files written in the last 24 h
    """
    if check not in STORAGE_CHECKS:
        return f"ERROR: unknown check '{check}'. Use one of: {', '.join(STORAGE_CHECKS)}"
    return await _storage(host, check, path)


@mcp.tool()
async def library(host: str, check: str, name: str = "", days: int | None = None) -> str:
    """Read-only look at the media library (/storage/shows and /storage/movies). No approval needed.

    check is one of:
      old_media  every show/movie folder with its size and the date of its newest video, oldest first
                 (top 25). days=N: only folders whose newest video is older than N days.
      find       folders whose name contains 'name' (case-insensitive), with size, newest video and
                 season folders. Use the exact path it prints for remove_media.
      trash      folders removed with remove_media (kept 14 days, then emptied), with size and date.
    """
    if check == "old_media":
        if days is not None and (not isinstance(days, int) or days < 0 or days > 36500):
            return "ERROR: days must be a whole number of days, e.g. 365"
        ok, out = await _lib(host, "old_media", "" if days is None else str(int(days)))
    elif check == "find":
        if not (name or "").strip() or len(name) > 120 or "\x00" in name:
            return "ERROR: 'name' is required for check=find, e.g. name=\"the office\""
        ok, out = await _lib(host, "find", name.strip())
    elif check == "trash":
        ok, out = await _lib(host, "trash")
    else:
        return "ERROR: unknown check. Use one of: old_media, find, trash"
    _remember_paths(out)
    return clip(out)


@mcp.tool()
async def remove_media(host: str, path: str, reason: str = "") -> str:
    """Remove a show, a season or a movie from the library (needs the owner's approval).

    ALWAYS call library(check="find", name=<title>) first: folder names include the year, so never guess.
    path must be EXACTLY a path printed by library(check="find"): /storage/shows/<Show>,
    /storage/shows/<Show>/<Season NN> or /storage/movies/<Movie>. Nothing is deleted: the folder is
    renamed to a hidden .hermes-trash-YYYYMMDD-<name> folder that Plex and Jellyfin skip, kept for
    14 days, and can be put back with restore_media.
    """
    p = path or ""
    if os.path.normpath(p) != p or not any(r.match(p) for r in _REMOVE_RE):
        return ("ERROR: path must be exactly /storage/shows/<Show>, /storage/shows/<Show>/<Season NN or Specials> "
                "or /storage/movies/<Movie>, as printed by library check=find")
    if not _seen(p):
        return (f"ERROR: {p} was not printed by library in the last 30 minutes, so nothing was changed. "
                "Folder names usually include the year (e.g. 'Jarhead (2005)'). Call library(check=\"find\", "
                "name=\"<title>\") now and use the exact path it prints.")
    ok, out = await _lib(host, "remove", p, timeout=40)
    return out if ok else (out if out.startswith("ERROR") else f"ERROR: {out}")


@mcp.tool()
async def restore_media(host: str, name: str) -> str:
    """Put a removed show/season/movie back (needs the owner's approval). name: the trash folder's full path
    or its .hermes-trash-YYYYMMDD-<name> folder name, as printed by library(check="trash")."""
    n = (name or "").strip()
    if not n or "\x00" in n or ".." in n.split("/") or ".hermes-trash-" not in n:
        return "ERROR: name must be a .hermes-trash-... folder from library check=trash"
    if n.startswith("/") and not _seen(n):
        return "ERROR: call library(check=\"trash\") first and use the exact trash path it prints; nothing was changed."
    ok, out = await _lib(host, "restore", n, timeout=40)
    return out if ok else (out if out.startswith("ERROR") else f"ERROR: {out}")


@mcp.tool()
async def restart_container(host: str, container: str, reason: str = "") -> str:
    """Restart ONE Docker container on a server (e.g. container="sonarr"). Use this for any restart.

    A human must approve every call. Fill 'reason' with why it needs a restart.
    """
    if not SERVICE_RE.match(container or ""):
        return "ERROR: 'container' must be a single container name, e.g. sonarr"
    name = shlex.quote(container)
    check = await run_on(host, f"docker inspect --format '{{{{.State.Status}}}}' {name}", 20)
    if "[exit 0]" not in check:
        return f"ERROR: container '{container}' not found on {host}.\n{check}"
    out = await run_on(
        host,
        f"timeout 90 docker restart {name} 2>&1; echo; echo -n 'status now: '; "
        f"docker inspect --format '{{{{.State.Status}}}}' {name}; "
        f"echo \"started $(date -d \"$(docker inspect --format '{{{{.State.StartedAt}}}}' {name})\" '+%F %T')\"",
        120,
    )
    return out


# ---- ssh_run approval gate ---------------------------------------------------------------------
import asyncio as _gate_aio
import secrets as _gate_secrets
import time as _gate_time

# Sorts a free-form command into readonly (runs at once), needs_approval (held until ssh_confirm,
# which the owner approves) or blocked (never runs). Anything not proven read-only needs approval.
# Keep the lists small and obvious; tests/test_gate.py has the cases.
PENDING_TTL = int(os.environ.get("PENDING_TTL_SECONDS", "900"))
MAX_COMMAND = 1200       # the bot's approval card shows a command this long in full
READONLY_CMDS = {
    "cat", "head", "tail", "grep", "egrep", "fgrep", "zgrep", "zcat", "wc", "sort", "uniq",
    "cut", "tr", "column", "echo", "printf", "true", "ls", "stat", "file", "readlink",
    "realpath", "basename", "dirname", "pwd", "df", "du", "free", "uptime", "hostname",
    "whoami", "id", "groups", "date", "uname", "ps", "pgrep", "pstree", "ss", "netstat",
    "lsblk", "findmnt", "lsof", "lsusb", "lscpu", "lspci", "nproc", "vmstat", "iostat",
    "last", "w", "who", "ping", "dig", "nslookup", "host", "getent", "which", "type",
    "test", "[", "tree", "md5sum", "sha256sum", "diff", "cmp",
}
# Commands that are read-only only with some subcommands / without some flags.
READONLY_SUB = {
    "systemctl": {"status", "is-active", "is-enabled", "is-failed", "list-units",
                  "list-unit-files", "list-timers", "list-sockets", "show", "cat"},
    "docker": {"ps", "logs", "inspect", "stats", "images", "info", "version", "top", "port",
               "network", "volume", "image", "container", "compose", "system"},
    "ip": {"addr", "address", "a", "route", "r", "link", "l", "neigh", "n", "rule"},   # the object word
    "vcgencmd": {"measure_temp", "get_throttled", "measure_volts", "measure_clock",
                 "get_mem", "get_config", "version"},
    "apt": {"list", "show", "policy", "search"},
    "dpkg": {"-l", "-L", "-s", "--list", "--status", "--listfiles"},
}
# For multi-word subcommands, the next word must be read-only too.
DOCKER_SUB2 = {
    "network": {"ls", "inspect"}, "volume": {"ls", "inspect"}, "image": {"ls", "inspect", "history"},
    "container": {"ls", "inspect", "logs", "top", "port", "stats"},
    "compose": {"ps", "logs", "ls", "images", "top"}, "system": {"df", "info"},
}
IP_FLAGS = {"-brief", "-br", "-4", "-6", "-s", "-stats", "-c", "-color", "-d", "-details", "-j", "-json",
            "-p", "-pretty"}
SYSTEMCTL_FLAGS = {"--no-pager", "-l", "--full", "--all", "-a", "--failed", "--no-legend", "--plain", "-q",
                   "--quiet"}
# these take the next word as their value, so they are only allowed after the verb ("status plex -n 50");
# before it, "systemctl -p status restart plex" would pass "status" off as the verb
SYSTEMCTL_VALUE_FLAGS = {"-n", "--lines", "-p", "--property", "-t", "--type", "--state", "-o", "--output"}
SYSTEMCTL_FLAG_PREFIXES = ("--type=", "--state=", "--property=", "--lines=", "--output=")
IP_WRITE_WORDS = {"exec", "netns", "save", "restore", "add", "del", "delete", "change", "replace", "set", "flush", "append"}
# Flags that turn a read-only tool into a writer.
WRITE_FLAGS = {
    "journalctl": ("--vacuum", "--rotate", "--flush", "--sync", "--relinquish", "--setup-keys"),
    "dmesg": ("-c", "-C", "-D", "-E", "-n", "--clear", "--read-clear", "--console"),
    "find": ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls"),
    "sort": ("-o", "--output", "--compress-program"),
    "tree": ("-o",),
    "date": ("-s", "--set"),
    "ss": ("-K", "--kill"),
    "file": ("-C", "--compile"),
}
# Names a glob or a quoted word could still reach: a glob like .e* or sha*ow is checked against these.
SECRET_NAMES = (".env", "vpn.env", "tunnel.env", "watchsync.env", "offsite.env", "config.yml", "shadow",
                "id_ed25519", "id_rsa", "key.pem", "environ", "secrets", "known_hosts", "config.xml",
                "qBittorrent.conf", "pihole.toml", "setupVars.conf", ".htpasswd", "credentials")
GLOB_CHARS = set("*?[")
READONLY_CMDS |= {"journalctl", "dmesg", "find"}

# Never run, even with approval. The agent must hand these to a human.
BLOCKED_CMDS = {"reboot", "shutdown", "poweroff", "halt", "init", "telinit", "mkfs", "fdisk",
                "parted", "wipefs", "shred", "dd", "fsck"}
BLOCKED_PATTERNS = [
    re.compile(r"\brm\s+(-[a-zA-Z]*[rR][a-zA-Z]*\s+)*(-[a-zA-Z]*\s+)*/(\s|$|\*)"),  # rm -rf /
    re.compile(r"\bmkfs(\.\w+)?\b"),
    re.compile(r"\bsystemctl\s+(reboot|poweroff|halt|kexec)\b"),
    # secret files: every *.env (vpn.env, tunnel.env, gsbot's .env...), Kometa's config.yml, keys,
    # /etc/shadow, the pod's /secrets, a process's environment
    # and the apps' own config files with API keys or password hashes (Sonarr/Radarr config.xml,
    # qBittorrent.conf, Pi-hole's pihole.toml / setupVars.conf)
    re.compile(r"\.env\b|config\.yml|/shadow\b|id_ed25519|id_rsa|\.pem\b|/secrets/|/environ\b"
               r"|(?i:config\.xml|qBittorrent\.conf|pihole\.toml|setupVars\.conf|\.htpasswd|credentials)"),
    re.compile(r"\bdocker\s+(system\s+prune\s+.*-a|volume\s+(rm|prune))\b"),
    re.compile(r"\biptables\s+-F\b"),
]
SEPARATORS = {"|", "||", "&&", ";", "|&"}
# Words that run the next word as a command; with their own flags that take a value.
WRAPPERS = {"sudo", "doas", "env", "timeout", "nice", "ionice", "nohup", "stdbuf", "setsid", "xargs", "exec",
            "command", "builtin", "busybox", "chroot", "time", "watch", "unbuffer", "taskset", "chrt"}
# Per wrapper: its flags that take the next word as their value (sudo -n takes none: -n reboot is reboot).
WRAPPER_VALUE_FLAGS = {
    "sudo": {"-u", "-g", "-C", "-h", "-p", "-U", "-r", "-t", "-D", "-R", "-T", "--user", "--group", "--host",
             "--prompt", "--other-user", "--role", "--type", "--chdir", "--chroot", "--command-timeout"},
    "doas": {"-u", "-C"}, "env": {"-u", "-C", "-S", "--unset", "--chdir", "--split-string"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"}, "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p", "-P", "-u", "--class", "--classdata"}, "stdbuf": {"-i", "-o", "-e"},
    "xargs": {"-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s", "--arg-file", "--delimiter", "--max-args"},
    "watch": {"-n", "-d", "--interval"}, "taskset": set(), "chrt": set(), "chroot": {"--userspec"},
}
SHELLS = {"sh", "bash", "dash", "zsh", "ash", "ksh"}


def _tokens(command: str) -> list:
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""   # shlex would cut "echo a#; rm x" at the #, but the shell runs all of it
    return list(lex)


def _writes(cmd: str, args: list) -> bool:
    """True if a flag makes this read-only tool write: -oFILE, -no (short flags run together),
    --output=F, -fprint0 (find's long flags take a prefix), or uniq's second file (its output)."""
    if cmd == "ip":     # -b / -batch FILE runs every line of FILE (but -br is -brief); -force goes with it
        return any(x.lstrip("-").startswith(("b", "force")) and not (len(x.lstrip("-")) > 1 and "brief".startswith(x.lstrip("-")))
                   for x in args if x.startswith("-"))
    for f in WRITE_FLAGS.get(cmd, ()):
        for a in args:
            if a == f or a.startswith(f + "="):
                return True
            if len(f) > 2 and a.startswith(f):              # --vacuum-size, -fprint0, -batch
                return True
            if len(f) == 2 and a[:1] == "-" and a[1:2] != "-" and f[1] in a[1:]:   # -oFILE, -no
                return True
    if cmd == "uniq" and len([a for a in args if not a.startswith("-")]) > 1:
        return True
    if cmd == "hostname" and any(not a.startswith("-") for a in args):
        return True                                           # hostname NAME sets it
    return False


# docker inspect --format may only read these top-level fields (no .Config: it holds .Env, VPN keys)
INSPECT_FIELDS = {"State", "Name", "RestartCount", "Id", "Image", "Created", "HostConfig", "NetworkSettings",
                  "Mounts", "LogPath", "Platform", "Driver", "SizeRw", "SizeRootFs", "Path", "Status"}


def _safe_inspect_format(args: list) -> bool:
    fmts = [args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-f", "--format")]
    fmts += [a.split("=", 1)[1] for a in args if a.startswith("--format=")]
    if not fmts:
        return False
    for f in fmts:
        if re.search(r"(^|[\s({|$])\.(\s|}|\)|$)", f):        # a bare "." is the whole object
            return False
        if re.search(r"\b(index|slice|call|template|define|block)\b", f):
            return False
        if any(x not in INSPECT_FIELDS for x in re.findall(r"(?<![\w.])\.([A-Za-z_]\w*)", f)):
            return False
    return True


def _follows(cmd: str, args: list) -> bool:
    """tail -f / -F, journalctl -f, docker [compose|container] logs -f, docker [container] stats without
    --no-stream: they stream until killed."""
    def short_has(a, letters):
        return a[:1] == "-" and a[1:2] != "-" and any(c in a[1:] for c in letters)
    if cmd in ("tail", "journalctl", "dmesg"):
        return any(a in ("--follow", "--retry") or a.startswith("--follow=")
                   or short_has(a, "fF" if cmd == "tail" else "fw") for a in args)
    if cmd == "ping":       # runs until killed unless it has a count (-c 3) or a deadline (-w 5)
        return not any(short_has(a, "cw") or a.startswith(("--count", "--deadline")) for a in args)
    if cmd in ("vmstat", "iostat"):   # "vmstat 1" repeats forever; "vmstat 1 5" stops after 5
        return len([a for a in args if a.isdigit()]) == 1
    if cmd == "free":       # free -s N repeats unless -c N
        return any(short_has(a, "s") or a.startswith("--seconds") for a in args) and not any(
            short_has(a, "c") or a.startswith("--count") for a in args)
    if cmd == "lsof":       # -r / +r repeat mode
        return any(a.startswith(("-r", "+r")) for a in args)
    if cmd == "docker":
        if "logs" in args and any(a == "--follow" or short_has(a, "f") for a in args):
            return True
        if ("stats" in args or "events" in args) and "--no-stream" not in args:
            return True
    return False


def _maybe_secret(word: str) -> bool:
    """A word with a glob that could expand to a secret file (.e*, id_ed2551*, /etc/sha*ow, dir/*)."""
    import fnmatch
    for part in word.split("/"):
        if GLOB_CHARS & set(part) and any(fnmatch.fnmatchcase(n, part) for n in SECRET_NAMES):
            return True
    return False


# ---- which files a command may read --------------------------------------------------------------
# Login files are blocked however the path is written. Of the rest, only a short list (_read_ok) is read
# without the owner's Allow. A path or a flag these functions don't know for sure needs approval.
# tests/test_secret_reads.py has the cases.
HOME_DIR = os.environ.get("REMOTE_HOME", "/home/pi")     # where ssh_run's commands start on the server
REPO_DIR = HOME_DIR + "/Drive"
_LOGIN_NAMES = ("ssh", "codex", "claude", "docker", "aws", "kube", "netrc", "git-credentials")
_LOGIN_RE = re.compile(
    r"(?:(?<!\w)|(?<=\s-\w))\.(?!ssh/[\w-][\w.-]*\.pub(?![\w./*?\[{$-]))(?:" + "|".join(_LOGIN_NAMES) + r")(?!\w)"
    r"|\.config/gh(?![\w-])|\.git/config(?!\w)|/etc/gsbot")
# App data and home backups: their names and sizes may still be listed (METADATA_CMDS), never their contents.
_DATA_RE = re.compile(r"(?<!\w)appdata(?![\w-])|scripts/gsbot/[^/\s]*\.json(?!\w)|" + re.escape(HOME_DIR)
                      + r"/[^/\s\"']+\.(?:tgz|tar\.gz|tar|json)(?!\w)")
# The same places as paths, to see whether a glob could reach them. The last part may itself be a pattern.
_LOGIN_GLOBS = [f"{HOME_DIR}/.{n}" for n in _LOGIN_NAMES] + [
    f"{HOME_DIR}/.claude.json", f"{HOME_DIR}/.config/gh", f"{REPO_DIR}/.git/config", "/etc/gsbot*"]
_DATA_GLOBS = ["/mnt/HDD/appdata", "/qbittorrent/appdata", f"{REPO_DIR}/scripts/gsbot/*.json"] + [
    f"{HOME_DIR}/*.{x}" for x in ("tgz", "tar.gz", "tar", "json")]
_ENV_NAMES = [n for n in SECRET_NAMES if n.endswith(".env")]
# These never print what is in a file.
METADATA_CMDS = {"ls", "stat", "du", "df", "find", "tree", "readlink", "realpath", "test", "[", "basename", "dirname",
                 "echo", "printf", "tee", "chown", "chmod", "chgrp", "mkdir", "rmdir", "rm", "touch", "cd", "pushd"}
_PROC_ROOT = re.compile(r"/proc/(?:self|thread-self|[\d*?]+)(?:/task/[\d*?]+)?/(root|cwd)(?=/|\s|$)")


def _plain(text: str) -> str:
    """Paths in one spelling: ~ and $HOME written out, no //, /./ or a/.., and /proc/<pid>/root taken off."""
    text = re.sub(r"(?<![\w/.~])(?:~(?:admin)?|\$HOME|\$\{HOME\})(?=/|\s|$)", HOME_DIR, text)
    prev = None
    while text != prev:
        prev = text
        text = re.sub(r"/(?:\.?/)+", "/", text)
        text = _PROC_ROOT.sub(lambda m: "" if m.group(1) == "root" else HOME_DIR, text)
        text = re.sub(r"(?<![^/\s=<])(?!\.\./)[^/\s=<]+/\.\.(?:/|(?=\s|$))", "", text)
        text = re.sub(r"(?<![^\s=<])(?:/\.\.)+(?=/)", "", text)
    return text


def _resolve(word: str, cwd: str = HOME_DIR) -> str:
    w = _plain(word)
    if w.startswith("~"):
        return w                          # someone else's home: on no list
    return "/" + os.path.normpath(_plain(w if w.startswith("/") else f"{cwd}/{w}")).lstrip("/")


def _overlap(a: str, b: str) -> bool:
    """Could two shell patterns (* and ?) name the same file?"""
    if len(a) > 255 or len(b) > 255:
        return True
    row = [True] + [False] * len(b)
    for j, y in enumerate(b, 1):
        row[j] = row[j - 1] and y == "*"
    for x in a:
        new = [row[0] and x == "*"]
        for j, y in enumerate(b, 1):
            new.append((row[j] or new[j - 1]) if "*" in (x, y) else row[j - 1] and (x == y or "?" in (x, y)))
        row = new
    return row[-1]


def _glob(path: str) -> str:
    """[abc] and {a,b} as wider * and ? patterns."""
    prev = None
    while path != prev:
        prev, path = path, re.sub(r"\{[^{}]*\}", "*", path)
    return re.sub(r"\[[^\]/]+\]", "?", path)


def _glob_hits(path: str, targets: list) -> bool:
    """Could this resolved path with wildcards name one of the targets, or something inside it?"""
    path = _glob(path)
    if not GLOB_CHARS & set(path):
        return False
    parts = path.split("/")[1:]
    for t in targets:
        want = t.split("/")[1:]
        inside = len(parts) >= len(want) if not want[-1].startswith("*") else len(parts) == len(want)
        # the shell's * and ? don't match a leading dot
        if inside and all(_overlap(p, w) and not (w[0] == "." and p[:1] in ("*", "?")) for p, w in zip(parts, want)):
            return True
    return False


# ---- commands that read a whole folder --------------------------------------------------------------
# A command that reads everything under a folder reads the login files below it too, so it is blocked on every
# folder above one of these. An unknown command given such a folder counts as reading it; _NO_WALK has the rest.
_LOGIN_PLACES = [f"{HOME_DIR}/{f}" for f in (
    ".config/gh/hosts.yml", ".codex/auth.json", ".claude/.credentials.json", ".ssh/id_ed25519")] + [
    f"{REPO_DIR}/{f}" for f in (
        ".git/config", "scripts/gsbot/.env", "scripts/offsite/offsite.env", "qbittorrent/vpn.env", "cloudflared/tunnel.env",
        "watchsync/watchsync.env", "kagentdb/db.env", "whatsapp-bot/.env", "picc/pihole.env", "config/kometa/config.yml")] + [
    "/mnt/HDD/appdata/sonarr/config/config.xml", "/mnt/Giant/appdata/kagent-db", "/qbittorrent/appdata/qBittorrent/qBittorrent.conf",
    "/etc/gsbot.conf", "/etc/shadow", "/proc/self/environ", "/root/.ssh/id_ed25519", "/home/*/.ssh/id_ed25519"]
# Where the app containers see their own app data.
_CONTAINER_PLACES = ["/config/config.xml", "/etc/pihole/pihole.toml", "/proc/self/environ"]
_CONTAINER_DATA = re.compile(r"(?<![^\s:=\"'])/(?:config|etc/pihole)(?![\w-])")
_GREPS = {"grep", "egrep", "fgrep", "zgrep"}
_SEARCHERS = {"rg", "ag", "ack", "ack-grep", "ugrep", "ug", "rgrep"}      # recursive by themselves
_SEARCH_VALUES = {True: "efmABCdD", False: "efgmtTjABCMErd"}              # short flags with a value: grep's, the others'
_SEARCH_SWITCHES = re.compile(r"--(?:recursive|dereference-recursive|ignore-case|line-number|files-with-matches|with-filename|no-.*"
                              r"|hidden|count|only-matching|word-regexp|line-regexp|invert-match|text|extended-regexp|fixed-strings"
                              r"|perl-regexp|smart-case|follow|heading|files|.*=.*)")
_COPIERS = {"cp", "mv", "ln", "rsync", "scp", "install"}                  # the last word is where it writes
_SHELL_WORDS = {"then", "do", "else", "elif", "if", "while", "until", "!", "{"}
_LIST_READERS = {"cpio", "pax", "parallel", "python", "python3", "perl", "ruby", "node", "php"} | SHELLS   # take file names or code by pipe
_NO_WALK = METADATA_CMDS | {
    "", "awk", "gawk", "mawk", "sed", "jq", "ps", "ss", "lsof", "journalctl", "dmesg", "umount", "mountpoint", "fuser", "systemctl",
    "sync", "fstrim", "kill", "pkill", "killall", "apt", "apt-get", "dpkg", "ip", "vcgencmd", "getfacl", "setfacl", "chattr",
    "lsattr", "smartctl", "for", "case", "export", "set", "local", "declare", "readonly", "read", "unset", "popd", "git", "docker",
    "dig", "host", "nslookup", "getent", "ping", "head", "tail", "cat"}   # the other read-only commands are added after ARG_RULES
_VAR = re.compile(r"\$(?!\{?(?:HOME|USER|PWD|UID|HOSTNAME)\b)[\w{(@*]")


def _mask(text: str) -> str:
    """The command with every $ and backtick the shell takes literally replaced, and `x` written as $(x)."""
    out, quote, i = [], "", 0
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'" and i + 1 < len(text):
            out.append(c + {"$": "\ue000", "`": "\ue001"}.get(text[i + 1], text[i + 1]))
            i += 2
            continue
        if c == "$" and not quote and text[i + 1:i + 2] in ("'", '"'):    # $'\x2d\x72' is -r, $"x" is x
            m = re.match(r"\$'((?:[^'\\]|\\.)*)'", text[i:], re.S)
            if m:
                try:
                    plain = m.group(1).encode("latin-1", "backslashreplace").decode("unicode_escape")
                except UnicodeDecodeError:
                    plain = m.group(1)
                out.append(shlex.quote(plain).replace("$", "\ue000").replace("`", "\ue001"))
            i += m.end() if m else 1
            continue
        if c in "'\"" and quote in ("", c):
            quote = "" if quote else c
        out.append({"$": "\ue000", "`": "\ue001"}.get(c, c) if quote == "'" else c)
        i += 1
    return re.sub(r"`([^`]*)`", r"$(\1)", "".join(out))


def _unmask(text: str) -> str:
    return text.replace("\ue000", "$").replace("\ue001", "`")


def _substitutions(word: str) -> list:
    """What is inside each $(...) of a quoted word; one inside another comes with the outer one."""
    found, at = [], word.find("$(")
    while at >= 0:
        depth, i = 1, at + 2
        while i < len(word) and depth:
            depth += {"(": 1, ")": -1}.get(word[i], 0)
            i += 1
        found.append(word[at + 2:i if depth else i - 1])
        at = word.find("$(", i)
    return found


def _pieces(words: list) -> list:
    """Every part of these words that could be a path: --dir=X, -CX, a:b, {a,b}."""
    out = []
    for w in words:
        if re.search(r"\s", w):
            continue
        if not w.startswith("-"):
            out.append(w)
        elif re.search(r"[~/.$]", w):
            out.append(w[re.search(r"[~/.$]", w).start():])
        out += [p for p in re.split(r"[=@:,{}]", w)[w[:1] == "-":] if p]
    return out


def _holds_login(word: str, bases: list, places: list = _LOGIN_PLACES) -> str | None:
    """The login file below this folder, if there is one. * and a variable in the path can be anything."""
    word = re.sub(r"^(?:\$PWD|\$\{PWD\}|~\+)(?=/|$)", ".", word)
    word = re.sub(r"^~(?!admin(?:/|$))(\w[\w-]*)", lambda m: "/root" if m.group(1) == "root" else "/home/" + m.group(1), word)
    m = re.search(r"\*\*|\$(?!HOME\b|\{HOME\})", word)
    if m:
        if "/" not in word[:m.start()]:
            return None                                   # only a variable: nothing to go by
        word = word[:m.start()].rpartition("/")[0] or "/"
    for base in bases:
        p = re.sub(r"^/proc/(?:\d+|thread-self)(?=/|$)", "/proc/self", _glob(_resolve(word, base)))
        parts = [x for x in p.split("/") if x]
        for place in places:
            above = place.split("/")[1:-1]
            if len(parts) <= len(above) and all(_overlap(a, b) and not (b[0] == "." and a[0] in "*?")
                                                for a, b in zip(parts, above)):
                return place
    return None


def _search_words(name: str, rest: list, piped: bool):
    """The folders grep -r, rg and the like search (they take the current one if none is named); [] if not recursive."""
    is_grep = name in _GREPS
    if is_grep and not any(re.match(r"-[^-]*[rRdD]|--(?:rec|der|dir|dev)", a) for a in rest):
        return []
    words, maybe, pattern, i = [], 0, True, 0
    while i < len(rest):
        a = rest[i]
        i += 1
        if a == "--":
            words += rest[i:]
            break
        if a.startswith("--"):
            pattern = pattern and not a.startswith(("--reg", "--file"))
            maybe += not _SEARCH_SWITCHES.fullmatch(a)    # its value may be the next word
        elif a.startswith("-") and len(a) > 1:
            at = next((j for j, c in enumerate(a) if c in _SEARCH_VALUES[is_grep or name == "rgrep"]), None)
            if at is not None:
                pattern = pattern and a[at] not in "ef"
                i += at == len(a) - 1
        else:
            words.append(a)
    default = len(words) <= pattern + maybe and (is_grep or name == "rgrep" or not piped)
    return words[1 if pattern and not maybe else 0:] + ["."] * default


def _walk_words(name: str, seg: list, rest: list, piped: bool) -> list:
    """The words of this command that name a folder it may read whole."""
    if name in _GREPS or name in _SEARCHERS:
        return _pieces(_search_words(name, rest, piped))
    if name == "find":
        runs = [_real_command(rest[i + 1:])[0] for i, a in enumerate(rest) if a.startswith(("-exec", "-ok"))]
        return _find_paths(rest) if any(r not in METADATA_CMDS for r in runs) else []
    if name == "git":
        if {"--no-index", "--untracked"} & set(rest) or ("add" in rest and any(re.match(r"-\w*f|--force", a) for a in rest)):
            return _pieces(rest) + ["."]
        return []
    if name == "docker":
        out = [m.group(1) for a in rest for m in re.finditer(r"(?:source|src|device)=([^,]*)", a)]
        if {"run", "create"} & set(rest):
            for i, a in enumerate(rest):
                m = re.match(r"(?:-\w*?v|--volume=?)(?!s)(.*)", a)
                if m:
                    out.append((m.group(1) or "".join(rest[i + 1:i + 2])).split(":")[0])
        elif "cp" in rest:
            out += [a for a in rest[rest.index("cp") + 1:] if not a.startswith("-")][:-1]
        elif {"build", "buildx", "import"} & set(rest) and "compose" not in rest:
            out += _pieces(rest)
        return out
    if name in ("tar", "bsdtar") and rest and re.fullmatch(r"-?[a-zA-Z]*[xt][a-zA-Z]*|--extract|--list|--get", rest[0]) \
            and not re.search(r"[cruA]", rest[0].strip("-")[:0 if rest[0].startswith("--") else None]):
        return []                                         # unpacks or lists an archive
    if name in _NO_WALK:
        return []
    before = seg[:len(seg) - len(rest)]                   # D=~ sudo -D ~ NAME: folders can be here too
    if before[-1:] == ["."]:
        before.pop()                                      # ". script", not the folder
    to_flag = r"--target" if name in ("rsync", "scp") else r"-\w*t|--target"        # cp -t DIR: every other word is read
    if name == "mount" or (name in _COPIERS and not any(re.match(to_flag, a) for a in rest)):
        plain = [i for i, a in enumerate(rest) if not a.startswith("-")]
        if name == "mount" and not re.search(r"\br?bind\b", " ".join(rest)):
            return []
        if len(plain) > 1:
            rest = rest[:plain[-1]] + rest[plain[-1] + 1:]
    out = _pieces(before + rest)
    if "http.server" in rest and not any(a.startswith(("-d", "--dir")) for a in rest):
        out.append(".")
    return out


def _find_paths(rest: list) -> list:
    """The folders find looks in: the words before its first test."""
    rest = [a for a in rest if a not in ("-L", "-H", "-P")]
    stop = next((i for i, a in enumerate(rest) if a.startswith(("-", "!", "("))), len(rest))
    return _pieces(rest[:stop]) or ["."]


def _docker_exec(rest: list) -> tuple:
    """docker exec [flags] NAME CMD...: (the words of CMD, the folder it starts in), or (None, "")."""
    i, folder = rest.index("exec") + 1, "/"
    while i < len(rest) and rest[i].startswith("-"):
        flag, eq, value = rest[i].partition("=")
        i += 1
        if not eq and re.fullmatch(r"-\w*[euw]|--(?:env|user|workdir|env-file|detach-keys|index)", flag):
            value, i = "".join(rest[i:i + 1]), i + 1
        if re.fullmatch(r"-\w*w|--workdir", flag):
            folder = value or "/"
    return rest[i + 1:], folder


def _segments(command: str) -> list:
    """The command split at ; | && ( ) and the like: [(what came before it, its words)]. A word that is still masked
    (_mask) has no live $. "$()" stands for a command substitution that ended up in later segments."""
    segs, skip = [["", []]], False
    glued = not re.search(r"\d\s+[<>]", command)
    for t in _tokens(command.replace("\n", " ; ")):
        if skip:
            skip = False                                  # the file a > writes to
        elif t and all(c in "();<>|&" for c in t):
            skip = ">" in t and "(" not in t
            if t[0] in "<>" and glued and segs[-1][1] and segs[-1][1][-1].isdigit():
                segs[-1][1].pop()                         # 2>/dev/null: the 2 belongs to the redirect
            if t.startswith("(") and segs[-1][1] and segs[-1][1][-1].endswith("$") or t.startswith("<("):
                segs[-1][1].append("$()")
            segs.append([t, []])
        else:
            segs[-1][1].append(t)
    return [(sep, words) for sep, words in segs if words]


def _login_file(command: str, start: list | None = None, fed: bool = False, places: list = _LOGIN_PLACES, depth: int = 0) -> str | None:
    """Why this command must not run because it reaches a login file, app data or a backup; None if it doesn't.
    start: the folders it may start in. fed: its output names files for another command."""
    bare = re.sub(r"[\"'\\]", "", command.replace("\\\n", ""))
    for text in (command, bare):
        m = _LOGIN_RE.search(_plain(text))
        if m:
            return f"reaches a login file ({m.group(0)}), which Hermes never reads"
    try:
        segs = _segments(_mask(command.replace("\\\n", "")))
    except ValueError:
        segs = [("", ["?"] + bare.split())]               # can't be split: judged as one unknown command
    runs = []
    for sep, live in segs:
        after = next((i for i, w in enumerate(live) if w not in _SHELL_WORDS), len(live))
        live, keyword = live[after:], after > 0           # then CMD, do CMD
        seg = [_unmask(w) for w in live]
        name, rest = _real_command(seg)
        if name in ("awk", "gawk", "mawk") and re.search(r"system|getline|\|", " ".join(rest)):
            name = "awk program"                          # it can run commands and open files itself
        elif name == "podman":
            name = "docker"
        elif name == "" and any(w.endswith("/") and "=" not in w for w in seg):
            name = "?"                                    # chroot / CMD, or a folder where a command should be
        runs.append((sep, live, seg, name, rest, keyword))
        if name not in _NO_WALK | {"mount"} and (
                any(_VAR.search(w) for w in live) or {"xargs", "parallel"} & {os.path.basename(w) for w in seg}
                or (sep in ("|", "|&") and name in _LIST_READERS)
                or any(re.match(r"-T|-@|--files-from|--files0-from", w) for w in seg)):
            fed = True                                    # what it reads is named by another part of the command
        elif name in ("cat", "head", "tail", "sed", "awk") and (
                any(_VAR.search(w) for w in live) or "xargs" in seg):
            fed = True
    piped = any(os.path.basename(w) == "xargs" for _, seg in segs for w in seg)
    seen = list(start or [HOME_DIR])                      # every folder the command may be in so far
    cwds = list(seen)
    for i, (sep, live, seg, name, rest, keyword) in enumerate(runs):
        if sep not in ("&&", "|", "|&"):
            cwds = list(seen)                             # an earlier cd may have failed
        inside = places
        if name == "docker" and "exec" in rest:
            seg, folder = _docker_exec(rest)
            name, rest = _real_command(seg)
            inside, bases = _CONTAINER_PLACES, [folder]
        else:
            dirs = [rest[j + 1] for j, a in enumerate(rest[:-1]) if a in ("-C", "--directory", "--chdir")]
            bases = cwds + [_resolve(d, b) for d in dirs for b in cwds]
        listing = name in METADATA_CMDS and not piped and not keyword and not any(a.startswith(("-exec", "-ok")) for a in rest)
        if name == "docker" and ("cp" in rest or "--volumes-from" in " ".join(rest)) or inside is _CONTAINER_PLACES:
            if not listing and _CONTAINER_DATA.search(" ".join(seg)) or "cp" in rest and any(a.endswith(":/") for a in rest[:-1]):
                return "reads an app's own data inside its container, which can hold logins"
        words = None if keyword else _file_words(name, rest)
        if words is None:                                 # not a command we know: look at every word
            words = [p for w in seg if not re.search(r"\s", w)
                     for p in [w, w[2:] if re.match(r"-\w", w) else ""] + [w[m.end():] for m in re.finditer(r"[=@:,]", w)]
                     if re.search(r"\w", _glob(p))]
        if not listing and _DATA_RE.search(_plain(" ".join(seg))):
            return "reads app data, a backup or the bot's state, which can hold logins"
        for w in filter(None, words):
            for p in {_resolve(w, b) for b in bases}:
                if not re.match(r"\$(?!HOME\b|\{HOME\})", w):
                    p = re.sub(r"\$(?:\w+|\{[^{}]*\})", "*", p)     # ~/.config/$X/hosts.yml
                if _LOGIN_RE.search(p) or _glob_hits(p, _LOGIN_GLOBS):
                    return f"'{w}' can be a login file, which Hermes never reads"
                if not listing and (_DATA_RE.search(p) or _glob_hits(p, _DATA_GLOBS + _LOGIN_PLACES)):
                    return f"'{w}' can be app data, a backup or the bot's state, which can hold logins"
                base = _glob(os.path.basename(p))
                if GLOB_CHARS & set(base) and "." in base and re.search(r"\w", base) and any(_overlap(base, n) for n in _ENV_NAMES):
                    return f"'{w}' can be an .env file, which Hermes never reads"
        folders = _walk_words(name, seg, rest, sep in ("|", "|&"))
        if not listing:
            folders += [w for w in _pieces(rest) if "**" in w]
        if fed and name in _NO_WALK:                      # find ~ | xargs cat, D=~; tar c $D
            folders = folders + (_find_paths(rest) if name == "find" else _pieces(" ".join(seg if name == "" else rest).split()))
            if name == "ls" and all(a.startswith("-") for a in rest):
                folders.append(".")
        for w in folders:
            hit = _holds_login(w, seen if "OLDPWD" in w or w == "~-" else bases, inside)
            if "OLDPWD" in w or w == "~-":
                hit = next(filter(None, (_holds_login(".", [b], inside) for b in seen)), None)
            if hit:
                return (f"reads everything under '{w}', which holds a login file ({hit}) that Hermes never reads; "
                        "name a folder without one")
        inner = [_unmask(x) for w in live for x in _substitutions(w)]
        if name not in _NO_WALK and name not in _GREPS or name == "" or folders:
            inner += [w for w in seg if re.search(r"\s", w)]        # sh -c '...', eval, python3 -c
        for script in inner:
            if depth == 5:
                return "has commands inside commands too deep to check"
            why = _login_file(script, bases, fed or name not in _NO_WALK, inside, depth + 1)
            if why:
                return why
        if name in ("cd", "pushd", "popd"):
            to = next((a for a in rest if a == "-" or not a.startswith("-")), "-" if name == "popd" else HOME_DIR)
            new = list(seen) if to == "-" else [_resolve(to, b) for b in cwds]
            seen += [d for d in new if d not in seen]
            if len(seen) > 20:
                return "changes folder too many times to check; use full paths"
            sure = sep not in ("||", "|", "|&") and i + 1 < len(runs) and runs[i + 1][0] == "&&"
            cwds = new if sure else list(seen)
    return None


_LOG_ROOTS = ("/var/log", "/opt/logs")
_STATUS_FILES = re.compile(
    r"/proc/(?:loadavg|meminfo|cpuinfo|uptime|version|stat|vmstat|mounts|swaps|partitions|diskstats|mdstat|filesystems"
    r"|interrupts|net/dev|pressure/(?:cpu|io|memory))"
    r"|/sys/class/thermal/thermal_zone[\d*]+/(?:temp|type)"
    r"|/sys/devices/system/cpu/cpu[\d*]+/cpufreq/scaling_(?:cur_freq|min_freq|max_freq|governor)"
    r"|/sys/block/\w+/(?:size|stat|ro|queue/rotational|device/(?:life_time|model|state))"
    r"|/sys/class/net/\w+/(?:operstate|speed|carrier|mtu)")
_REPO_EXTS = (".py", ".sh", ".md", ".yml", ".yaml", ".js", ".ps1", ".html", ".service", ".timer", ".tf")
_REPO_LOCAL_DIRS = {"session", "logs", "node_modules", "venv", "gluetun", "bug_reports", "hermes_jobs", "copilot"}


def _read_ok(word: str) -> bool:
    """May this file be read without the owner's Allow? Logs, a few status files, the repo's own text files."""
    if word == "-":
        return True                                       # stdin
    parts = word.split("/")
    if ".." in parts or any(p.startswith(".") and GLOB_CHARS & set(p) for p in parts):
        return False                                      # may step out of the folder (.* can match ..)
    p = _resolve(word)
    if p == "/dev/null" or _STATUS_FILES.fullmatch(p):
        return True
    if "/proc/" in word:
        return False
    if any(p.startswith(r + "/") for r in _LOG_ROOTS):
        return True
    if re.fullmatch(re.escape(HOME_DIR) + r"/\.ssh/[\w-][\w.-]*\.pub", p):
        return True
    if not p.startswith(REPO_DIR + "/") or GLOB_CHARS & set(p):
        return False
    rel = p[len(REPO_DIR) + 1:].split("/")
    return (rel[0] != "config" and not any(x.startswith((".", "code-sandbox-")) or x in _REPO_LOCAL_DIRS for x in rel)
            and rel[-1].endswith(_REPO_EXTS) and "override" not in rel[-1] and not rel[-1].endswith("-copy.yml"))


# The flags each read-only command may use without approval: (what its other words are, flags without a
# value, flags with one, long flags; "=" at the end: takes a value). Flags that name a file to read
# (date -f, dmesg -F, journalctl --file...) are left out on purpose, so they need approval.
# Words: "files" are read, "names" are only listed, "pattern" is a search word and then files, "any" is no file.
_GREP = ("pattern", "EFGPivwxycLlosqhHnTabUz0123456789", "mABCe",
         "color colour ignore-case invert-match count only-matching no-filename with-filename line-number max-count= "
         "after-context= before-context= context= extended-regexp fixed-strings perl-regexp word-regexp line-regexp "
         "text quiet no-messages regexp= files-with-matches files-without-match")
ARG_RULES = {
    "cat": ("files", "AbeEnstTuv", "", "number show-all"),
    "head": ("files", "qvz0123456789", "nc", "lines= bytes= quiet"),
    "tail": ("files", "qvz0123456789", "nc", "lines= bytes= quiet"),
    "wc": ("files", "clmwL", "", "lines words bytes chars max-line-length"),
    "sort": ("files", "bdfghinMrRVcCmsuz", "kt", "reverse numeric-sort human-numeric-sort version-sort unique key= "
             "field-separator= ignore-case stable"),
    "uniq": ("files", "cdDiuz", "fsw", "count repeated unique ignore-case skip-fields="),
    "cut": ("files", "snz", "dfcb", "delimiter= fields= characters= bytes= only-delimited complement output-delimiter="),
    "column": ("files", "txLe", "socNRHOWT", "table separator= output-separator= columns="),
    "grep": _GREP, "egrep": _GREP, "fgrep": _GREP, "zgrep": _GREP,
    "zcat": ("files", "fv", "", ""),
    "md5sum": ("files", "bctwz", "", "check quiet status tag binary text warn ignore-missing"),
    "sha256sum": ("files", "bctwz", "", "check quiet status tag binary text warn ignore-missing"),
    "diff": ("files", "qsyiwbBNaucpt0123456789", "UCWI", "brief side-by-side unified= context= width= color ignore-all-space"),
    "cmp": ("files", "bls", "ni", "bytes= verbose silent quiet"),
    "file": ("files", "biLhkpN", "", "brief mime mime-type mime-encoding"),
    "ls": ("names", "*", "", "*"), "stat": ("names", "*", "", "*"), "df": ("names", "*", "", "*"),
    "readlink": ("names", "*", "", "*"), "realpath": ("names", "*", "", "*"),
    "test": ("names", "*", "", "*"), "[": ("names", "*", "", "*"),
    "du": ("names", "0abcDhHklLmPsSx", "dBt", "max-depth= human-readable summarize total one-file-system time si bytes all "
           "apparent-size exclude= threshold="),
    "tree": ("names", "adfilpsughDFrtvxnCASNqQJX", "LPI", "du noreport dirsfirst prune filelimit="),
    "findmnt": ("names", "aAbCDdfilnPrRuUvJkms", "toSMOTw", "df target= source= types= output= noheadings json raw pairs "
                "list notruncate options= real pseudo kernel mtab fstab"),
    "lsblk": ("names", "aAbDdfiJlmnOpPrsStzV", "oeIxw", "output= json paths nodeps bytes all fs noheadings list tree"),
    "basename": ("any", "*", "", "*"), "dirname": ("any", "*", "", "*"), "echo": ("any", "*", "", "*"),
    "printf": ("any", "*", "", "*"), "true": ("any", "*", "", "*"), "which": ("any", "*", "", "*"), "type": ("any", "*", "", "*"),
    "tr": ("any", "cCdst", "", "delete squeeze-repeats complement truncate-set1"),
    "pwd": ("any", "LP", "", ""), "free": ("any", "bkmghltwv0123456789", "sc", "human giga mega si total wide seconds= count="),
    "uptime": ("any", "psr", "", "pretty since"), "hostname": ("any", "fsiIAdy", "", "fqdn short all-ip-addresses"),
    "whoami": ("any", "", "", ""), "id": ("any", "ugnGrz", "", "user group groups name real"), "groups": ("any", "", "", ""),
    "uname": ("any", "asnrvmpio", "", "all kernel-release machine"), "nproc": ("any", "", "", "all"),
    "pgrep": ("any", "acfilnovwx", "uUPgGtsd", "list-name list-full full newest oldest count exact"),
    "pstree": ("any", "aAcglnpsStTuUhZ", "HNC", ""),
    "netstat": ("any", "anptulerWsigovxM46", "", "numeric tcp udp listening programs all route interfaces statistics"),
    "lsusb": ("any", "tv", "sd", "tree verbose"), "lscpu": ("any", "aebcpJxy", "", "extended parse json all"),
    "lspci": ("any", "vnktmD", "sd", ""), "vmstat": ("any", "afmnstwdDy", "pS", "active stats disk timestamp wide unit="),
    "iostat": ("any", "cdhkmNtxyz", "pgj", "human pretty dec="),
    "last": ("any", "aFwixR0123456789", "nstp", "limit= since= until= fullnames system"),
    "w": ("any", "hsfiou", "", "no-header short"), "who": ("files", "abdHlmpqrsTtuw", "", "all boot count heading"),
    # -f prints a file's lines and -r a file's date; a word without a + would set the clock (_file_words)
    "date": ("any", "uRI", "d", "date= utc universal iso-8601 rfc-3339 rfc-email"),
    "dmesg": ("any", "HkrTtuxeLPS", "l", "level= facility= human ctime decode kernel userspace color nopager notime "
              "time-format= since= until= reltime raw"),
    "journalctl": ("any", "kraxeqlmN0123456789", "unpogStbF", "no-pager unit= user-unit= since= until= priority= lines= output= "
                   "boot dmesg identifier= grep= reverse list-boots disk-usage no-hostname utc facility= user system catalog "
                   "all quiet full no-full no-tail fields field= output-fields= case-sensitive"),
}
_NO_WALK |= set(ARG_RULES) - _GREPS - {"diff"}
_PS_COL = (r"(?:pid|ppid|user|uid|euser|ruser|group|gid|comm|args|cmd|command|%cpu|%mem|pcpu|pmem|rss|rsz|vsz|size|sz|stat|state|s"
           r"|etime|etimes|time|cputime|start|start_time|lstart|tty|tt|nice|ni|pri|psr|wchan(?::\d+)?|nlwp|lwp|tid|cgroup|unit)")
# Whole ps command lines, not single flags: when ps can't read its flags it tries again with BSD rules, where
# "e" shows every process's environment.
_PS_RE = re.compile(rf"(?: (?:a?u?xa?u?w*f?|axjf|-[Ae][fFLl]?|-[fF]|(?:-[Ae]?|ax)o {_PS_COL}=?(?:,{_PS_COL}=?)*"
                    rf"|(?:-p \d+(?:,\d+)*|-C [\w.-]+|-u [\w-]+)(?: -o {_PS_COL}=?(?:,{_PS_COL}=?)*)?))?"
                    rf"(?: --sort[= ][+-]?{_PS_COL}(?:,[+-]?{_PS_COL})*| --no-headers?| --forest| --cols[= ]\d+)*")
_FIND_TESTS = {"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex", "-iregex", "-regextype", "-type",
               "-xtype", "-size", "-mtime", "-mmin", "-atime", "-amin", "-ctime", "-cmin", "-newer", "-newermt", "-maxdepth",
               "-mindepth", "-print", "-print0", "-printf", "-ls", "-user", "-group", "-uid", "-gid", "-nouser", "-nogroup",
               "-perm", "-empty", "-links", "-inum", "-samefile", "-lname", "-readable", "-writable", "-executable", "-not",
               "-o", "-or", "-a", "-and", "-xdev", "-mount", "-prune", "-depth", "-daystart", "-quit", "-fstype", "-true", "-false"}


def _file_words(cmd: str, args: list):
    """The words of a read-only command that name files, or None if a flag isn't on its list."""
    if cmd == "find":
        paths = []
        args = list(args)
        while args and args[0] in ("-L", "-H", "-P"):
            args.pop(0)
        while args and not args[0].startswith(("-", "!")):
            paths.append(args.pop(0))
        ok = all(not a.startswith("-") or a in _FIND_TESTS or re.fullmatch(r"-\d+\w?", a) for a in args)
        return paths if ok else None
    if cmd == "ps":
        return [] if _PS_RE.fullmatch("".join(" " + a for a in args)) and not any(" " in a for a in args) else None
    if cmd in _NET_WORDS:
        return [] if _NET_WORDS[cmd](args) else None
    if cmd == "ss":             # a name in the filter is looked up; -F and -D take a file
        ok = all(re.fullmatch(r"-[HOnraloemipsbZ046tudwxSM]+|--(?:tcp|udp|listening|numeric|processes|all|summary|no-header|info)"
                              r"|state|exclude|established|listening|time-wait|close-wait|connected|or|and|not"
                              r"|[sd]port|[sd]st|=|==|!=|:\d+|\d+|\d+\.\d+\.\d+\.\d+(?::\d+)?", a) for a in args)
        return [] if ok else None
    if cmd == "lsof":           # -i @name looks the name up
        ok, files, i = True, [], 0
        while i < len(args):
            a = args[i]
            i += 1
            if a in ("-i", "-p", "-u", "-c") and i < len(args) and not args[i].startswith("-"):
                a, i = a + args[i], i + 1
            if a.startswith("-i"):
                ok = ok and bool(re.fullmatch(r"-i[46]?(?:TCP|UDP|tcp|udp)?(?::[\d,-]+)?", a))
            elif a.startswith("-"):
                ok = ok and bool(re.fullmatch(r"-[nPtlUwRa]+|-[puc][\w,.^-]+", a))
            elif a.startswith("+"):
                ok = ok and a in ("+D", "+d", "+L1")
            else:
                files.append(a)
        return files if ok else None
    if cmd not in ARG_RULES:
        return None
    kind, switches, valued, longs = ARG_RULES[cmd]
    longs, words, pattern, i = longs.split(), [], kind == "pattern", 0
    while i < len(args):
        a = args[i]
        i += 1
        takes = False
        if a == "--":
            words += args[i:]
            break
        if a.startswith("--"):
            name, eq, _ = a[2:].partition("=")
            if "*" not in longs and name not in longs and name + "=" not in longs:
                return None
            takes = name + "=" in longs and not eq
            pattern = pattern and name != "regexp"
        elif a.startswith("-") and len(a) > 1:
            for j, c in enumerate(a[1:], 2):
                if c in valued:
                    takes = j == len(a)
                    pattern = pattern and c != "e"
                    break
                if c not in switches and switches != "*":
                    return None
        else:
            words.append(a)
        if takes and i < len(args):
            if args[i].startswith("-") and not re.fullmatch(r"-\d+\w*", args[i]):
                return None                               # is it the value or the next flag? not sure
            i += 1
    if cmd == "date" and any(not w.startswith("+") for w in words):
        return None
    if kind == "any":
        return []
    return words[1:] if pattern else words


def _args_ok(cmd: str, args: list) -> bool:
    """True if every flag is known and every file this command reads is on the short list."""
    words = _file_words(cmd, args)
    if words is None:
        return False
    kind = ARG_RULES[cmd][0] if cmd in ARG_RULES else "names"
    return kind == "names" or all(_read_ok(w) for w in words)


# Commands that send something out: only home names, home addresses and two fixed public resolvers.
_PUBLIC_DNS = {"1.1.1.1", "8.8.8.8"}
_DNS_TYPE = r"(?:A|AAAA|ANY|CNAME|MX|NS|PTR|SOA|SRV|TXT)"


def _at_home(name: str) -> bool:
    return bool(_home_addr(name)) or _on_the_pi(name)


def _dig_ok(args: list) -> bool:
    names = []
    for a in args:
        if a.startswith("@"):
            if not (_at_home(a[1:]) or a[1:] in _PUBLIC_DNS):
                return False
        elif not re.fullmatch(rf"-[46x]|{_DNS_TYPE}|IN|\+(?:short|noall|answer|stats|nostats|tcp|(?:time|tries|timeout)=\d{{1,2}})", a):
            names.append(a)
    return bool(names) and all(_at_home(n) for n in names)


def _lookup_ok(args: list) -> bool:
    """host NAME [SERVER] / nslookup NAME [SERVER]"""
    return len(args) in (1, 2) and _at_home(args[0]) and all(_at_home(a) or a in _PUBLIC_DNS for a in args[1:])


def _getent_ok(args: list) -> bool:
    if not args:
        return False
    if args[0] in ("hosts", "ahosts", "ahostsv4", "ahostsv6"):
        return all(_at_home(a) for a in args[1:])
    return args[0] in ("passwd", "group", "services", "protocols") and not any(a.startswith("-") for a in args)


def _ping_ok(args: list) -> bool:
    """No -p or -s: they choose what the packets carry."""
    m = re.fullmatch(r"(?:-[46nqDO]+ |-[46nqDO]*[cwWi] ?[\d.]+ )*([^\s-]\S*) (?:-[cwWi] ?[\d.]+ |-[nq]+ )*", " ".join(args) + " ")
    return bool(m) and not any(" " in a for a in args) and (_at_home(m.group(1)) or m.group(1) in _PUBLIC_DNS)


_NET_WORDS = {"dig": _dig_ok, "host": _lookup_ok, "nslookup": _lookup_ok, "getent": _getent_ok, "ping": _ping_ok}


_SYSTEM_DIRS = ("/bin", "/usr/bin", "/sbin", "/usr/sbin", "/usr/local/bin")


def _cmd_name(word: str):
    """The command's name: a bare name, or a path in a system bin folder. None for any other path."""
    if "/" not in word:
        return word
    d, name = os.path.split(word)
    return name if d in _SYSTEM_DIRS else None


def _segment_readonly(words: list) -> bool:
    while words and words[0] in ("timeout", "nice"):  # timeout 5 cmd ... -> cmd ...
        words = words[1:]
        while words and (words[0].startswith("-") or words[0].replace(".", "").isdigit()
                         or words[0][:-1].isdigit()):
            words = words[1:]
    if not words:
        return False
    cmd, args = _cmd_name(words[0]), words[1:]
    if cmd is None:
        return False  # /tmp/cat or ./ls is some other program, not the system's cat or ls
    if _writes(cmd, args):
        return False
    if _follows(cmd, args):
        return False  # never ends on its own: it would hold the tool call until the timeout
    if cmd in READONLY_SUB:
        allowed = READONLY_SUB[cmd]
        if cmd == "docker" and args and args[0].startswith("-"):
            return False  # global options (-H, --context, --config) come before the subcommand
        if cmd in ("systemctl", "ip"):
            safe = SYSTEMCTL_FLAGS if cmd == "systemctl" else IP_FLAGS
            # the verb (systemctl) or object (ip) is the first word that isn't a flag
            vi = next((i for i, a in enumerate(args) if not a.startswith("-")), len(args))
            first = args[vi] if vi < len(args) else None
            after = SYSTEMCTL_VALUE_FLAGS if cmd == "systemctl" else set()
            if any(f.startswith("-") and f not in safe and not (k > vi and f in after)
                   and not f.startswith(SYSTEMCTL_FLAG_PREFIXES if cmd == "systemctl" else ())
                   for k, f in enumerate(args)):
                return False
            if first is None:
                return cmd == "systemctl" and "--failed" in args   # bare "systemctl --failed"
        else:
            first = next((a for a in args if not (cmd == "docker" and a.startswith("-"))), None)
        if first is None:
            return False
        if first not in allowed:
            return False
        if cmd == "systemctl" and first == "show":        # Environment= can hold a password
            props = [args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-p", "--property")]
            props += [a.split("=", 1)[1] for a in args if a.startswith("--property=")]
            if not props or any("env" in p.lower() for p in props):
                return False
        if cmd == "apt" and any("/" in a or (a.startswith("-") and a not in (
                "--upgradable", "--installed", "-a", "--all-versions")) for a in args):
            return False                                  # -o can name a program to run
        if cmd == "dpkg" and any("/" in a or a.startswith("-") for a in args[1:]):
            return False
        if cmd == "docker" and "top" in args and "compose" not in args:   # docker top NAME <ps flags>
            rest = args[args.index("top") + 1:]
            if not rest or rest[0].startswith("-") or _file_words("ps", rest[1:]) is None:
                return False
        if cmd == "docker" and "inspect" in args and not _safe_inspect_format(args):
            return False  # a full inspect, or .Config / .Env / {{json .}}, prints the container's env (VPN keys)
        if cmd == "docker" and first in DOCKER_SUB2:
            # the verb must come right after: "compose -p ps exec ..." or "compose -f ps down" would
            # otherwise pass a flag's value off as the verb
            i = args.index(first) + 1
            return i < len(args) and args[i] in DOCKER_SUB2[first]
        if cmd == "docker" and first == "logs" and any(a in ("-f", "--follow") for a in args):
            return False  # never ends
        if cmd == "docker" and first == "stats" and "--no-stream" not in args:
            return False
        if cmd == "ip" and any(a in IP_WRITE_WORDS for a in args):
            return False
        return True
    if cmd in ("grep", "egrep", "fgrep", "zgrep") and any(
            a in ("-r", "-R", "--recursive", "--dereference-recursive") or a.startswith("--directories")
            or a.startswith("--devices")
            or (a.startswith("-") and not a.startswith("--") and any(c in a for c in "rRdD")) for a in args):
        return False  # a recursive grep can walk into the repo's .env files
    if cmd == "rgrep":
        return False
    if cmd == "mount":
        return not args  # bare 'mount' only lists
    return cmd in READONLY_CMDS and _args_ok(cmd, args)


def classify(command: str) -> tuple:
    """Return (kind, why) where kind is 'readonly', 'blocked' or 'needs_approval'."""
    cmd = (command or "").strip()
    if not cmd:
        return "blocked", "empty command"
    if len(cmd) > MAX_COMMAND:
        return "blocked", (f"the command is too long ({len(cmd)} characters, at most {MAX_COMMAND}) for the owner to read "
                           "on the approval card; split it")
    for pat in BLOCKED_PATTERNS:
        if pat.search(cmd):
            return "blocked", f"matches a blocked pattern ({pat.pattern})"
    why = _login_file(cmd)
    if why:
        return "blocked", why
    if "#" in cmd:
        return "needs_approval", "has a '#' (a comment hides what runs)"
    if any(c in cmd for c in ("\n", "\r", "`", "$", "<(", ">(")):
        return "needs_approval", "uses newlines, variables or command substitution"
    try:
        toks = _tokens(cmd)
    except ValueError as e:
        return "needs_approval", f"could not parse ({e})"
    unquoted = " ".join(toks)        # .e''nv and .e\nv are .env once the shell has read them
    for pat in BLOCKED_PATTERNS:
        if pat.search(unquoted):
            return "blocked", f"matches a blocked pattern ({pat.pattern})"
    for i, t in enumerate(toks):
        if _maybe_secret(t):
            return "needs_approval", f"'{t}' could expand to a secret file"
        # {a,b} brace expansion makes names the checks never see (.{e,}nv); a docker --format is fine
        if ("{" in t or "}" in t) and not (_in_docker_inspect(toks, i) and (
                t.startswith("--format=") or (i and toks[i - 1] in ("-f", "--format")))):
            return "needs_approval", f"'{t}' uses braces"
    segments, cur, i = [], [], 0
    while i < len(toks):
        t = toks[i]
        if t.startswith((">", "<")) and cur and cur[-1].isdigit():
            cur.pop()                 # 2>/dev/null: the 2 belongs to the redirect
        if t in SEPARATORS:
            segments.append(cur)
            cur = []
        elif t in (">", ">>", ">|", "&>", "&>>"):
            target = toks[i + 1] if i + 1 < len(toks) else ""
            if target != "/dev/null":
                return "needs_approval", f"writes to a file ({t} {target})"
            i += 1
        elif t in (">&", "<&"):
            target = toks[i + 1] if i + 1 < len(toks) else ""
            if not (target.isdigit() or target == "-"):
                return "needs_approval", f"writes to a file ({t} {target})"
            i += 1  # 2>&1
        elif t == "<":
            target = toks[i + 1] if i + 1 < len(toks) else ""
            if not _read_ok(target):
                return "needs_approval", f"reads '{target}'"
            i += 1
        elif t and all(c in "();<>|&" for c in t):
            return "needs_approval", f"uses '{t}'"   # &, (, ), |&, <<, <<< and anything else unusual
        else:
            cur.append(t)
        i += 1
    segments.append(cur)
    for seg in segments:
        # belt and braces: a wrapper or shell anywhere in front of a blocked name blocks it
        if seg and os.path.basename(seg[0]) in WRAPPERS | SHELLS:
            hit = next((os.path.basename(w) for w in seg if os.path.basename(w) in BLOCKED_CMDS
                        or os.path.basename(w).startswith("mkfs")), None)
            if hit:
                return "blocked", f"'{hit}' is never run by Hermes"
        name, rest = _real_command(seg)
        if name in BLOCKED_CMDS or name.startswith("mkfs"):
            return "blocked", f"'{name}' is never run by Hermes"
        c = next((i for i, a in enumerate(rest) if re.fullmatch(r"-\w*c", a)), None)
        if name in SHELLS and c is not None:      # sh -c '...': judge the script it runs
            inner = rest[c + 1] if c + 1 < len(rest) else ""
            kind, why = classify(inner) if inner else ("needs_approval", "empty sh -c")
            if kind == "blocked":
                return kind, why
    for seg in segments:
        if seg and os.path.basename(seg[0]) == "sudo":
            return "needs_approval", "uses sudo"
        if not _segment_readonly(seg):
            return "needs_approval", (f"'{' '.join(seg)[:60]}' may change the system, read a file outside the logs "
                                      "and the repo, or reach outside the home network")
    return "readonly", "every part is a known read-only command"


def _in_docker_inspect(toks: list, i: int) -> bool:
    """Is toks[i] inside a "docker ... inspect" command (the only place a {{template}} is allowed)?"""
    start = max((j + 1 for j in range(i) if toks[j] in SEPARATORS), default=0)
    seg = toks[start:i]
    return bool(seg) and _cmd_name(seg[0]) == "docker" and "inspect" in seg


def _real_command(seg: list) -> tuple:
    """The command a segment really runs, past wrappers like sudo -u root, env A=1, timeout -s KILL 5,
    nice -n 5 and xargs: (its name, the words after it)."""
    i, words, wrapper = 0, seg, None
    while i < len(words):
        w = words[i]
        base = os.path.basename(w)
        if base in WRAPPERS:
            wrapper = base
            i += 1
        elif "=" in w and not w.startswith("-") and w.split("=")[0].isidentifier():
            i += 1                                          # env A=1 / A=1 cmd
        elif w.startswith("-") and wrapper:
            i += 2 if w in WRAPPER_VALUE_FLAGS.get(wrapper, ()) else 1
        elif re.fullmatch(r"[\d.]+[smhd]?", w) and wrapper:   # timeout 5 / nice 10 / taskset 3
            i += 1
        else:
            break
    if i >= len(words):
        return "", []
    return os.path.basename(words[i]), words[i + 1:]


# request_id -> {host, command, reason, timeout, created}. In memory: a pod restart clears it,
# so keep hermes-ssh at replicas: 1 (02-ssh-mcp.yaml).
PENDING: dict = {}


def _norm(cmd: str) -> str:
    return " ".join((cmd or "").split())


def _expire() -> None:
    now = _gate_time.time()
    for rid in [r for r, p in PENDING.items() if now - p["created"] > PENDING_TTL]:
        PENDING.pop(rid, None)


@mcp.tool()
async def ssh_run(host: str, command: str, reason: str, timeout_seconds: int = 120) -> str:
    """Run a shell command on a server, for a look the fixed checks don't cover or for a fix.

    Read-only commands (ls, df, ps, systemctl status, journalctl, docker ps/logs/inspect, reading a file in
    /var/log, /opt/logs or the repo ~/Drive, ...) run at once. Commands that change something (restart, rm,
    install, sudo, writing a file, ...), read any other file or reach an outside name are
    HELD: you get a request_id, and the command only runs when you call ssh_confirm with that
    request_id, the same host and command and the reason; the owner then taps Allow or Deny. Some commands
    (reboot, mkfs, dd, fsck, rm -rf /, reading .env / config.yml / keys / logins / app data) are always refused.
    Always fill 'reason' with what the command fixes and how to undo it.
    """
    timeout = max(5, min(int(timeout_seconds), 900))
    if host not in load_hosts():
        return await run_on(host, command, timeout)   # the usual "unknown host" error
    kind, why = classify(command)
    if kind == "blocked":
        return (f"BLOCKED: not run. {why}. Tell the owner, and suggest he does it by hand if it is really needed.")
    if kind == "readonly":
        return redact(await run_on(host, command, timeout))
    _expire()
    rid = _gate_secrets.token_hex(3)
    PENDING[rid] = {"host": host, "command": command, "reason": reason,
                    "timeout": timeout, "created": _gate_time.time()}
    return (f"HELD for approval (not run yet): {why}.\n"
            f"request_id: {rid}\nhost: {host}\ncommand: {command}\n"
            f"Next: call ssh_confirm(request_id=\"{rid}\", host=\"{host}\", command=<the same command>, "
            f"reason=<what it fixes and how to undo it>) right away; the owner gets Allow / Deny for it. "
            f"Don't ask him in text first. It expires in {PENDING_TTL // 60} min.")


@mcp.tool()
async def ssh_confirm(request_id: str, host: str, command: str, reason: str = "") -> str:
    """Run a command that ssh_run HELD. The owner must approve every call (Allow / Deny).

    Pass the request_id ssh_run returned, plus the same host and command, so the owner sees exactly what
    will run, and 'reason': what it fixes and how to undo it. Each request_id works once.
    """
    _expire()
    request_id = (request_id or "").strip()
    p = PENDING.get(request_id)
    if not p:
        return ("ERROR: unknown or expired request_id. Call ssh_run again to get a new one. "
                "Do not retry with a made-up id.")
    if host != p["host"] or _norm(command) != _norm(p["command"]):
        return (f"ERROR: host/command don't match request {request_id}. It holds "
                f"host={p['host']} command={p['command']!r}. Call ssh_confirm again with exactly those.")
    PENDING.pop(request_id, None)
    return redact(await run_on(p["host"], p["command"], p["timeout"]))


# ---- shared: run a small Python script on the host (base64, so arguments with spaces/quotes are safe) ----
import base64 as _b64


async def _py_on(host: str, script: str, args: list[str], timeout: int = 60, data: bool = False) -> str:
    """Run a Python script on the host. data=True returns its stdout whole (no clip or redact,
    stderr dropped) for the server to parse; never hand that to the model as is."""
    b = _b64.b64encode(script.encode()).decode()
    cmd = (f"timeout {timeout - 5} python3 -c \"$(echo {b} | base64 -d)\" "
           + " ".join(shlex.quote(a) for a in args))
    raw = await run_on(host, cmd, timeout, full=data)
    if raw.startswith("ERROR:"):
        return raw
    if data:
        m = re.match(r"^\$ .*?\n\[exit (-?\d+)\]\n", raw, re.S)
        body = raw[m.end():] if m else raw
        out, _, err = body.partition("\n[stderr]\n")
        if m and m.group(1) != "0":
            return "ERROR: " + redact((err.strip() or out.strip() or "exit " + m.group(1))[:300])
        return out
    body = _strip_run(raw).replace("\n[stderr]\n", "\n").strip()
    return clip(redact(body)) or "(no output)"


# ---- media_apps: Sonarr / Radarr / qBittorrent APIs, read-only ---------------------------------
# API keys are read from the apps' config.xml ON THE PI and used there; they never leave the Pi
# and never reach the model. qBittorrent is asked from inside gluetun (localhost needs no login).
_ARR_PY = r'''
import json, re, subprocess, sys, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
check, name = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "").strip().lower()
APPS = {"sonarr": (8989, "/mnt/HDD/appdata/sonarr/config/config.xml"),
        "radarr": (7878, "/mnt/HDD/appdata/radarr/config/config.xml")}

def key(app):
    try:
        m = re.search(r"<ApiKey>([^<]+)</ApiKey>", open(APPS[app][1]).read())
        return m.group(1) if m else ""
    except OSError:
        return ""

def api(app, path, **q):
    url = f"http://localhost:{APPS[app][0]}/api/v3/{path}"
    if q:
        url += "?" + urllib.parse.urlencode(q)
    req = urllib.request.Request(url, headers={"X-Api-Key": key(app)})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except Exception as e:
        print(f"{app}: NOT REACHABLE ({type(e).__name__}: {str(e)[:80]})")
        return None

def qbt(path):
    try:
        out = subprocess.run(["docker", "exec", "gluetun", "wget", "-qO-", "-T", "10",
                              "http://localhost:8080/api/v2/" + path],
                             capture_output=True, text=True, timeout=20)
        return json.loads(out.stdout) if out.stdout.strip() else None
    except Exception:
        return None

def gb(n):
    return f"{(n or 0) / 1073741824:.1f} GB"

def when(s):
    # the apps' times are UTC: shown on the Pi's clock
    try:
        t = datetime.strptime((s or "")[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return (s or "")[:16].replace("T", " ")
    return t.astimezone().strftime("%Y-%m-%d %H:%M")

def queue(app, only_problems=False):
    d = api(app, "queue", pageSize=500, includeSeries="true", includeMovie="true", includeEpisode="true")
    if d is None:
        return
    rows = d.get("records", [])
    if name:
        words = re.findall(r"[a-z0-9]+", name)
        def text(r):
            return " ".join([r.get("title") or "", (r.get("series") or {}).get("title") or "",
                             (r.get("movie") or {}).get("title") or ""]).lower()
        rows = [r for r in rows if all(w in text(r) for w in words)]
    if only_problems:
        rows = [r for r in rows if r.get("trackedDownloadStatus") in ("warning", "error")
                or r.get("status") in ("failed", "warning", "stalled") or r.get("errorMessage")]
    what = (f"matching '{name}'" if name else "") + (" with problems" if only_problems else "") or "items"
    print(f"== {app} queue: {len(rows)} {what.strip()} (of {d.get('totalRecords', 0)})")
    if name and not rows:
        print(f"  nothing matching '{name}' is downloading in {app}")
    for r in rows[:15]:
        size, left = r.get("size") or 0, r.get("sizeleft") or 0
        pct = 100 * (size - left) / size if size else 0
        t = r.get("title", "?")[:90]
        print(f"  {t} | {r.get('status')} {pct:.0f}% | left {r.get('timeleft') or '-'} | "
              f"{r.get('trackedDownloadStatus', '')}/{r.get('trackedDownloadState', '')}")
        msgs = [m2 for m in r.get("statusMessages", []) for m2 in m.get("messages", [])]
        if r.get("errorMessage"):
            msgs.insert(0, r["errorMessage"])
        for m in msgs[:2]:
            print(f"      ! {m[:160]}")
    if len(rows) > 15:
        print(f"  (+{len(rows) - 15} more; pass name=\"<title>\" to look for one)")

def health(app):
    d = api(app, "health")
    if d is None:
        return
    print(f"== {app} health: {'OK, no warnings' if not d else str(len(d)) + ' warnings'}")
    for h in d[:10]:
        print(f"  [{h.get('type')}] {h.get('source')}: {h.get('message', '')[:180]}")

if check == "queue":
    queue("sonarr"); queue("radarr")
elif check == "stuck":
    queue("sonarr", True); queue("radarr", True)
    t = qbt("torrents/info?filter=stalled_downloading")
    if t is None:
        print("== qbittorrent: NOT REACHABLE (gluetun or the qBittorrent API is down), so stalled and errored"
              " torrents could NOT be checked. Do not report qBittorrent as healthy.")
        t = []
    else:
        print(f"== qbittorrent: {len(t)} stalled downloads")
    for x in t[:10]:
        print(f"  {x['name'][:90]} | {x['progress']*100:.0f}% | seeds {x.get('num_seeds')} | {x.get('state')}")
    allt = qbt("torrents/info")
    e = [x for x in (allt or []) if x.get("state") in ("error", "missingFiles")]
    if allt is not None:
        print(f"== qbittorrent: {len(e)} torrents in error / missingFiles state")
    for x in e[:10]:
        print(f"  {x['name'][:90]} | {x.get('state')}")
    if any(x.get("state") == "missingFiles" for x in e):
        print("  (missingFiles: the downloaded files were moved or deleted after import. Harmless for media that is"
              " already in the library; such torrents can be removed from qBittorrent without deleting files.)")
elif check == "health":
    health("sonarr"); health("radarr")
elif check == "missing":
    d = api("sonarr", "wanted/missing", pageSize=10, sortKey="airDateUtc", sortDirection="descending",
            includeSeries="true", monitored="true")
    if d is not None:
        print(f"== sonarr: {d.get('totalRecords', 0)} monitored episodes missing (newest 10)")
        for r in d.get("records", []):
            print(f"  {r.get('series', {}).get('title', '?')} S{r.get('seasonNumber', 0):02d}E{r.get('episodeNumber', 0):02d} "
                  f"'{r.get('title', '')[:40]}' aired {when(r.get('airDateUtc'))}")
    d = api("radarr", "wanted/missing", pageSize=10, sortKey="movies.inCinemas", sortDirection="descending", monitored="true")
    if d is not None:
        print(f"== radarr: {d.get('totalRecords', 0)} monitored movies missing (10 shown)")
        for r in d.get("records", []):
            print(f"  {r.get('title')} ({r.get('year')}) available={r.get('isAvailable')}")
elif check == "upcoming":
    now = datetime.now()                          # today on the Pi's clock
    d = api("sonarr", "calendar", start=now.date().isoformat(), end=(now + timedelta(days=7)).date().isoformat(),
            includeSeries="true")
    if d is not None:
        print(f"== sonarr: {len(d)} episodes airing in the next 7 days")
        for r in d[:20]:
            print(f"  {when(r.get('airDateUtc'))}  {r.get('series', {}).get('title', '?')} "
                  f"S{r.get('seasonNumber', 0):02d}E{r.get('episodeNumber', 0):02d}")
    d = api("radarr", "calendar", start=now.date().isoformat(), end=(now + timedelta(days=30)).date().isoformat())
    if d is not None:
        print(f"== radarr: {len(d)} movies releasing in the next 30 days")
        for r in d[:15]:
            dt = r.get("digitalRelease") or r.get("physicalRelease") or r.get("inCinemas")
            print(f"  {(dt or '')[:10]}  {r.get('title')} ({r.get('year')}) have_file={r.get('hasFile')}")
elif check == "history":
    for app in ("sonarr", "radarr"):
        d = api(app, "history", pageSize=12, sortKey="date", sortDirection="descending")
        if d is None:
            continue
        print(f"== {app}: last 12 events")
        for r in d.get("records", []):
            ev = r.get("eventType", "")
            flag = "  <-- FAILED" if "Failed" in ev else ""
            print(f"  {when(r.get('date'))}  {ev:22} {r.get('sourceTitle', '')[:80]}{flag}")
elif check == "torrents":
    i = qbt("transfer/info")
    if i is None:
        print("qbittorrent: NOT REACHABLE through gluetun (is gluetun/qbittorrent running?)")
        sys.exit(0)
    print(f"== qbittorrent: {i.get('connection_status')}, down {i.get('dl_info_speed', 0)/1048576:.1f} MB/s, "
          f"up {i.get('up_info_speed', 0)/1048576:.1f} MB/s, DHT nodes {i.get('dht_nodes')}")
    t = qbt("torrents/info?sort=added_on&reverse=true") or []
    states = {}
    for x in t:
        states[x.get("state")] = states.get(x.get("state"), 0) + 1
    print("  states: " + ", ".join(f"{k} {v}" for k, v in sorted(states.items())))
    todo = [x for x in t if x.get("progress", 1) < 1 and x.get("state") not in ("missingFiles", "error")]
    act = todo[:12]
    print(f"== {len(todo)} downloads not finished (newest 12; error/missingFiles torrents: use check=stuck):")
    for x in act:
        eta = x.get("eta", 0)
        eta_s = "-" if eta >= 8640000 else f"{eta // 3600}h{(eta % 3600) // 60:02d}m"
        print(f"  {x['name'][:80]} | {x['progress']*100:.0f}% of {gb(x.get('size'))} | {x.get('state')} | "
              f"{x.get('dlspeed', 0)/1048576:.1f} MB/s | eta {eta_s} | seeds {x.get('num_seeds')}")
elif check == "find":
    if not name:
        sys.exit("ERROR: name is required for check=find")
    s = api("sonarr", "series")
    if s is not None:
        hits = [x for x in s if name in x.get("title", "").lower()][:5]
        print(f"== sonarr: {len(hits)} shows match '{name}'")
        for x in hits:
            st = x.get("statistics", {})
            print(f"  {x['title']} ({x.get('year')}) monitored={x.get('monitored')} status={x.get('status')} "
                  f"episodes {st.get('episodeFileCount', 0)}/{st.get('episodeCount', 0)} on disk {gb(st.get('sizeOnDisk'))} "
                  f"path {x.get('path')}")
    m = api("radarr", "movie")
    if m is not None:
        hits = [x for x in m if name in x.get("title", "").lower()][:5]
        print(f"== radarr: {len(hits)} movies match '{name}'")
        for x in hits:
            print(f"  {x['title']} ({x.get('year')}) monitored={x.get('monitored')} have_file={x.get('hasFile')} "
                  f"size {gb(x.get('sizeOnDisk'))} path {x.get('path')}")
else:
    sys.exit("ERROR: unknown check")
'''
MEDIA_CHECKS = ("queue", "stuck", "health", "missing", "upcoming", "history", "torrents", "find")


@mcp.tool()
async def media_apps(check: str, name: str = "", host: str = "pi") -> str:
    """Read-only status from Sonarr, Radarr and qBittorrent (their APIs). No approval needed.

    check is one of:
      queue     what Sonarr and Radarr are downloading now, % done, time left, warnings.
                "is X downloading?": pass name="x" to search the whole queue
      stuck     ONLY the problems: queue items with errors/warnings, stalled or errored torrents
      health    Sonarr and Radarr health warnings (indexers, download client, disk, updates)
      missing   monitored episodes and movies that are missing (wanted)
      upcoming  episodes airing in the next 7 days, movies releasing in the next 30
      history   last grabs, imports and FAILED downloads
      torrents  qBittorrent: connection, speeds, torrent states, unfinished torrents with ETA
      find      is a show or movie in Sonarr/Radarr? name required, e.g. name="the bear"
    """
    if check not in MEDIA_CHECKS:
        return f"ERROR: unknown check '{check}'. Use one of: {', '.join(MEDIA_CHECKS)}"
    if check == "find" and (not (name or "").strip() or len(name) > 100):
        return "ERROR: 'name' is required for check=find, e.g. name=\"the bear\""
    return await _py_on(host, _ARR_PY, [check, (name or "").strip()], 60)


# ---- network_check: VPN, DNS, Pi-hole, tunnel, internet, ping, port. Read-only ------------------
_TARGET_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
NET_CHECKS = {
    "vpn": (
        "vpn=$(docker exec gluetun wget -qO- -T 8 http://ipinfo.io/ip 2>/dev/null); "
        "home=$(curl -s -m 8 http://ipinfo.io/ip); "
        "qb=$(docker exec gluetun wget -qO- -T 8 http://localhost:8080/api/v2/transfer/info 2>/dev/null "
        "| sed -n 's/.*\"last_external_address_v4\":\"\\([^\"]*\\)\".*/\\1/p'); "
        "echo \"gluetun container: $(docker inspect --format '{{.State.Status}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}}' gluetun 2>&1)\"; "
        "echo \"VPN public IP (through gluetun): ${vpn:-NONE (VPN down or no internet inside gluetun)}\"; "
        "echo \"home public IP (Pi without VPN): ${home:-unknown}\"; "
        "echo \"qBittorrent sees external IP: ${qb:-unknown}\"; "
        "if [ -n \"$vpn\" ] && [ \"$vpn\" = \"$home\" ]; then echo 'RESULT: LEAK, torrent traffic uses the home IP'; "
        "elif [ -n \"$qb\" ] && [ \"$qb\" = \"$home\" ]; then echo 'RESULT: LEAK, qBittorrent uses the home IP'; "
        "elif [ -z \"$vpn\" ]; then echo 'RESULT: VPN DOWN'; "
        "elif [ -z \"$home\" ] || [ -z \"$qb\" ]; then echo 'RESULT: NOT VERIFIED, the home IP or qBittorrent IP is unknown, so a leak cannot be ruled out'; "
        "elif [ \"$qb\" != \"$vpn\" ]; then echo 'RESULT: CHECK, qBittorrent IP differs from the VPN IP (it may still be updating; run again in a minute)'; "
        "else echo 'RESULT: OK, qBittorrent uses the VPN IP, which differs from the home IP'; fi; echo; "
        "echo '== gluetun log (24 h: IP, health, errors)'; docker logs --since 24h gluetun 2>&1 "
        "| grep -iE 'Public IP address is|unhealthy|healthy|error|restarting|port forward' | tail -n 8"),
    "internet": (
        "for ip in 1.1.1.1 8.8.8.8; do printf 'ping %s: ' $ip; ping -c 3 -W 2 -q $ip 2>&1 | tail -n 2 | tr '\\n' ' '; echo; done; "
        "for u in https://www.google.com https://github.com; do curl -s -o /dev/null -m 10 "
        "-w \"$u -> HTTP %{http_code} in %{time_total}s\\n\" $u || echo \"$u -> FAILED\"; done; "
        "echo; ip route | grep default"),
    "dns": (
        "t={target}; echo \"== resolving $t\"; "
        "printf 'via Pi-hole (127.0.0.1): '; dig +short +time=3 +tries=1 @127.0.0.1 $t 2>&1 | head -n 3 | tr '\\n' ' '; echo; "
        "printf 'via 1.1.1.1 (outside):  '; dig +short +time=3 +tries=1 @1.1.1.1 $t 2>&1 | head -n 3 | tr '\\n' ' '; echo; "
        "printf 'system resolver:        '; getent hosts $t | head -n 2 | tr '\\n' ' '; echo; echo; "
        "echo '(empty or 0.0.0.0 via Pi-hole but OK outside = Pi-hole blocks it; both empty = name or internet problem)'; "
        "docker exec pihole pihole status 2>&1 | head -n 3"),
    "pihole": (
        "docker exec pihole pihole status 2>&1 | head -n 2; echo; "
        "docker exec pihole pihole api stats/summary 2>/dev/null | python3 -c \"import json,sys; d=json.load(sys.stdin); q=d['queries']; "
        "print(f\\\"queries today {q['total']}, blocked {q['blocked']} ({q['percent_blocked']:.1f}%), \\\""
        "f\\\"active clients {d['clients']['active']}, blocklist {d['gravity']['domains_being_blocked']} domains\\\")\" "
        "2>&1 || echo 'stats not available'; echo; "
        "echo '== top blocked domains'; docker exec pihole pihole api 'stats/top_domains?blocked=true&count=8' 2>/dev/null "
        "| python3 -c \"import json,sys; [print(f\\\"  {x['count']:6}  {x['domain']}\\\") for x in json.load(sys.stdin)['domains']]\" 2>&1 | head -n 8"),
    "tunnel": (
        "echo \"cloudflared: $(docker inspect --format '{{.State.Status}} restarts={{.RestartCount}}' cloudflared 2>&1)\"; "
        "st=$(docker inspect --format '{{.State.StartedAt}}' cloudflared 2>/dev/null); echo \"running since $(date -d \"$st\" '+%F %T')\"; "
        "echo \"registered connections since that start: $(docker logs --since \"$st\" cloudflared 2>&1 | grep -c 'Registered tunnel connection') (4 is normal)\"; "
        "echo; echo '== errors since that start'; docker logs --since \"$st\" cloudflared 2>&1 | grep -E ' ERR | WRN ' | tail -n 10; echo '(end)'; "
        "echo; printf 'Jellyfin on the Pi (what the tunnel serves): '; "
        "curl -s -o /dev/null -m 8 -w 'HTTP %{http_code}\\n' http://localhost:8096/health || echo DOWN"),
    "ping": "ping -c 4 -W 2 {target} 2>&1 | tail -n 4",
    "port": "t={target}; h=${t%:*}; p=${t##*:}; if timeout 5 bash -c \"</dev/tcp/$h/$p\" 2>/dev/null; "
            "then echo \"OPEN: $h port $p accepts connections\"; else echo \"CLOSED or unreachable: $h port $p\"; fi",
}


@mcp.tool()
async def network_check(check: str, target: str = "", host: str = "pi") -> str:
    """Read-only network checks run on the Pi. A target outside the home network is HELD: call web_confirm
    with the request_id and url it returns, and the owner taps Allow or Deny. The rest runs at once.

    check is one of:
      vpn       VPN public IP vs home IP (LEAK check), what qBittorrent sees, gluetun health and log
      internet  ping 1.1.1.1 / 8.8.8.8 and HTTPS to google.com / github.com
      dns       resolve target (default google.com) via Pi-hole and via 1.1.1.1: is Pi-hole blocking it?
      pihole    Pi-hole status, queries and % blocked today, top blocked domains
      tunnel    Cloudflare tunnel (Jellyfin from outside): status, connections, errors
      ping      ping target (a hostname or IP, required)
      port      is target "host:port" open? e.g. target="192.168.1.3:8096"
      cert      TLS (HTTPS) certificate of target ("host" or "host:port", default port 443): trusted?
                right name? days until it expires. Ends in a VERDICT line (OK / WARNING / PROBLEM)
    """
    if check != "cert" and check not in NET_CHECKS:
        return f"ERROR: unknown check '{check}'. Use one of: {', '.join(NET_CHECKS)}, cert"
    t = (target or "").strip()
    if check == "dns" and not t:
        return await _net_run("dns", "google.com", host)      # a fixed name, so nothing is given away
    if check in ("dns", "ping"):
        if not _TARGET_RE.match(t) or t.startswith("-"):
            return "ERROR: 'target' must be a hostname or IP, e.g. target=\"google.com\""
        h, port = t, ""
    elif check == "port":
        h, _, port = t.rpartition(":")
        if not (_TARGET_RE.match(h or "") and not h.startswith("-") and port.isdigit() and 0 < int(port) < 65536):
            return "ERROR: 'target' must be host:port, e.g. target=\"192.168.1.3:8096\""
    elif check == "cert":
        if not t:
            return "ERROR: 'target' is required for check=\"cert\", e.g. target=\"jellyfin.example.com\""
        m = re.fullmatch(r"(?:https?://)?([A-Za-z0-9.-]{1,253})(?::(\d{1,5}))?(?:/.*)?", t, re.I)
        if not m or m.group(1).startswith("-"):
            return "ERROR: 'target' must be host or host:port, e.g. target=\"192.168.1.3:8920\""
        h, port = m.group(1), m.group(2) or ""
    else:
        return await _net_run(check, "", host)                # vpn, internet, pihole, tunnel: fixed commands
    addr = _home_addr(h) or (h if _on_the_pi(h) else None)
    where = f"{addr or h}:{port}" if port else (addr or h)
    if not addr:
        return _hold_web("network_check", f"{check}://{where}", check=check, target=where, host=host)
    return await _net_run(check, where, host)


def _on_the_pi(name: str) -> bool:
    """localhost or a loopback address: the Pi itself, for commands that run there."""
    try:
        return _ip.ip_address(name).is_loopback
    except ValueError:
        return name.lower() == "localhost"


async def _net_run(check: str, target: str, host: str) -> str:
    """Run a network check. The target was checked by network_check and, if it is outside, allowed by the owner."""
    if check == "cert":
        return await _py_on(host, _CERT_PY, [target], 40)
    out = await run_on(host, NET_CHECKS[check].replace("{target}", shlex.quote(target)), 60)
    return out if out.startswith("ERROR:") else clip(_strip_run(out).strip())


# ---- stack_info: compose layout (no secrets), image ages, container updates, apt, auto-deploy --------
_COMPOSE_PY = r'''
import json, subprocess, sys
want = sys.argv[1].strip().lower() if len(sys.argv) > 1 else ""
r = subprocess.run(["docker", "compose", "-f", "/home/pi/Drive/docker-compose.yml", "config",
                    "--no-interpolate", "--format", "json"], capture_output=True, text=True, timeout=40)
if r.returncode:
    sys.exit("ERROR: docker compose config failed: " + r.stderr[-300:])
svcs = json.loads(r.stdout)["services"]
if want and want not in svcs:
    sys.exit(f"ERROR: no service '{want}'. Services: {', '.join(sorted(svcs))}")
for n in ([want] if want else sorted(svcs)):
    s = svcs[n]
    line = f"{n}: image {s.get('image')}"
    if s.get("network_mode"):
        line += f", network {s['network_mode']}"
    if s.get("mem_limit"):
        line += f", mem_limit {int(s['mem_limit']) // 1048576}M" if str(s['mem_limit']).isdigit() else f", mem_limit {s['mem_limit']}"
    if s.get("restart"):
        line += f", restart {s['restart']}"
    print(line)
    if not want:
        continue
    for p in s.get("ports", []):
        print(f"  port {p.get('published', '')}->{p.get('target')}/{p.get('protocol', 'tcp')}")
    for v in s.get("volumes", []):
        print(f"  volume {v.get('source')} -> {v.get('target')}{' (ro)' if v.get('read_only') else ''}")
    if s.get("depends_on"):
        print(f"  depends_on {', '.join(s['depends_on'])}")
    if s.get("healthcheck", {}).get("test"):
        print(f"  healthcheck {' '.join(s['healthcheck']['test'])[:150]}")
    env = s.get("environment") or {}
    names = sorted(str(e).split("=", 1)[0] for e in env)       # list form is "KEY=VALUE": keep KEY only
    print(f"  environment: {len(names)} variables (names only): {', '.join(names)[:400]}")
    if s.get("env_file"):
        print(f"  env_file: {len(s['env_file'])} file(s) (contents are secret, never read them)")
if not want:
    print("(add service=<name> for ports, volumes, dependencies; values of env vars are never shown)")
'''
STACK_CHECKS = {
    "images": (
        "docker ps -a --format '{{.Names}}' | sort | while read c; do "
        "img=$(docker inspect --format '{{.Config.Image}}' $c); "
        "made=$(docker image inspect --format '{{.Created}}' $img 2>/dev/null | cut -c1-10); "
        "up=$(date -d \"$(docker inspect --format '{{.State.StartedAt}}' $c)\" '+%F %H:%M'); "
        "echo \"$c  image built ${made:-?}  running since $up  ($img)\"; done"),
    "updates": (
        "echo '== weekly container updates (safe-update.sh), latest lines'; "
        "tail -n 12 /opt/logs/safe-update/updates.log 2>/dev/null || echo '(no update log yet)'; "
        "if docker inspect watchtower >/dev/null 2>&1; then echo; echo '== Watchtower, last 7 days (updates and errors)'; "
        "docker logs --since 168h watchtower 2>&1 | grep -iE 'Found new|Could not|error|fail' "
        "| sed -E 's/^time=\"?([0-9T:-]{16})[^ ]* level=([a-z]+) msg=\"([^\"]*)\"(.*container=([^ ]+))?.*/\\1 \\2 \\3 \\5/' "
        "| tail -n 20; fi; echo '(end)'"),
    "apt": (
        "n=$(apt list --upgradable 2>/dev/null | tail -n +2 | wc -l); echo \"packages with updates: $n\"; "
        "sec=$(apt list --upgradable 2>/dev/null | tail -n +2 | grep -i 'security' | cut -d/ -f1); "
        "echo \"of these from the security repo: $(echo \"$sec\" | grep -c .)\"; "
        "[ -n \"$sec\" ] && echo \"  e.g. $(echo \"$sec\" | head -n 8 | tr '\\n' ' ')\"; "
        "[ -e /var/run/reboot-required ] && echo 'REBOOT REQUIRED (pending; never reboot yourself, tell the owner)' || echo 'no reboot pending'; "
        "echo \"last apt upgrade: $(grep '^Start-Date' /var/log/apt/history.log 2>/dev/null | tail -n 1 | cut -d' ' -f2-)\"; "
        "echo '(installing updates is for the owner to decide: suggest it, never run apt upgrade)'"),
    "deploy": (
        "cd ~/Drive && echo \"Pi checkout: $(git log -1 --format='%h %ad %s' --date=format:'%Y-%m-%d %H:%M' 2>&1)\"; "
        "echo \"local changes: $(git status --porcelain 2>/dev/null | grep -v '^??' | wc -l) files\"; "
        "echo \"behind GitHub main: $(git rev-list --count HEAD..origin/main 2>/dev/null) commits\"; echo; "
        "echo \"== webhook receiver (deploy on merge): $(systemctl is-active pi-github-webhook 2>&1)\"; "
        "t=$(systemctl is-enabled pi-auto-update.timer 2>/dev/null); echo \"old 5-min polling timer: ${t:-removed}\"; echo; "
        "echo '== last deploys (receiver + deploy script output)'; journalctl -u pi-github-webhook -n 200 --no-pager -o short-iso 2>&1 "
        "| grep -v 'systemd\\[' | tail -n 10 | cut -c1-200"),
}


@mcp.tool()
async def stack_info(check: str, service: str = "", host: str = "pi") -> str:
    """Read-only view of the Pi's Docker Compose stack and updates. No approval needed.

    check is one of:
      compose     every service: image, network, memory limit. With service=<name>: also its ports,
                  volumes, dependencies and env var NAMES (values/secrets are never shown)
      images      each container: when its image was built and since when it runs
      updates     which containers the weekly update changed, kept or rolled back
      apt         pending OS package updates, security updates, reboot needed?
      deploy      which commit the Pi runs, local changes, and the auto-update (deploy on merge) log
    """
    if check == "compose":
        s = (service or "").strip()
        if s and not SERVICE_RE.match(s):
            return "ERROR: 'service' must be a compose service name, e.g. sonarr"
        return await _py_on(host, _COMPOSE_PY, [s], 60)
    if check == "watchtower":          # the old name
        check = "updates"
    if check not in STACK_CHECKS:
        return f"ERROR: unknown check '{check}'. Use one of: compose, {', '.join(STACK_CHECKS)}"
    return clip(redact(_strip_run(await run_on(host, STACK_CHECKS[check], 90))))


# ---- security_audit: who logs in, who tries to, what is reachable, how SSH is set up. Read-only ----------
_SSHD_CONF = "cat /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf 2>/dev/null"
SECURITY_CHECKS = {
    "logins": (
        "echo '== successful SSH logins, 7 days (user, from, method)'; "
        "timeout 20 journalctl -u ssh --since -7d --no-pager 2>/dev/null | grep 'Accepted ' "
        "| sed -E 's/.*Accepted ([a-z-]+) for ([^ ]+) from ([^ ]+).*/\\2 from \\3 (\\1)/' | sort | uniq -c | sort -rn | head -n 15; "
        "echo; echo '== last logins (who, from, when)'; last -n 12 -w 2>/dev/null | grep -v '^$' | head -n 13; "
        "echo; echo '== logged in now'; who 2>&1"),
    "failed_logins": (
        "j=$(timeout 20 journalctl -u ssh --since -24h --no-pager 2>/dev/null); "
        "echo \"failed SSH logins, 24 h: $(echo \"$j\" | grep -cE 'Failed password|Invalid user|authentication failure')\"; echo; "
        "echo '== top sources (count, IP)'; echo \"$j\" | grep -E 'Failed password|Invalid user' "
        "| grep -oE 'from [0-9a-fA-F.:]+' | awk '{print $2}' | sort | uniq -c | sort -rn | head -n 10; echo; "
        "echo '== usernames tried'; echo \"$j\" | grep -oE 'Invalid user [^ ]+' | awk '{print $3}' | sort | uniq -c | sort -rn | head -n 10; echo; "
        "echo '== fail2ban bans, 7 days'; grep -hE 'sshd.*\\] (Ban|Unban) ' /var/log/fail2ban.log 2>/dev/null | tail -n 10 || echo 'fail2ban log not readable'; "
        "echo '(LAN addresses 10.x / 192.168.x trying and failing usually means a device with an old password or key)'"),
    "exposed_ports": (
        "echo '== listening on the network (not only localhost)'; "
        "ss -ltnuH 2>/dev/null | awk '$5 !~ /^(127\\.|\\[::1\\]|::1)/ {print $1, $5}' | sort -u -k2 | head -n 40; echo; "
        "echo '== Docker published ports (0.0.0.0 = reachable from the LAN)'; "
        "docker ps --format '{{.Names}}: {{.Ports}}' 2>/dev/null | grep -E '0\\.0\\.0\\.0|:::' | sed -E 's/, \\[::\\][^,]*//g' | head -n 30; echo; "
        "printf 'firewall (ufw): '; systemctl is-active ufw 2>/dev/null; "
        "echo '(only the Cloudflare tunnel should reach the Pi from the internet; the router should forward no ports)'"),
    "ssh_config": (
        f"c=$({_SSHD_CONF}); "
        "for k in Port PermitRootLogin PasswordAuthentication KbdInteractiveAuthentication PubkeyAuthentication MaxAuthTries AllowUsers; do "
        "v=$(echo \"$c\" | grep -iE \"^[[:space:]]*$k[[:space:]]\" | head -n 1 | awk '{print $2}'); echo \"$k = ${v:-(default)}\"; done; echo; "
        "echo '(good: PermitRootLogin no, PasswordAuthentication no once keys work. Defaults: root by key only, passwords allowed)'; "
        "echo; echo \"authorized keys for $(whoami): $(grep -cE '^(ssh|ecdsa|sk-)' ~/.ssh/authorized_keys 2>/dev/null || echo 0)\"; "
        "grep -E '^(ssh|ecdsa|sk-)' ~/.ssh/authorized_keys 2>/dev/null | awk '{print \"  \" $1 \" \" $NF}'"),
    "users": (
        "echo '== accounts that can log in (have a shell)'; awk -F: '$7 !~ /(nologin|false|sync)$/ {print \"  \" $1 \" (uid \" $3 \", home \" $6 \")\"}' /etc/passwd; echo; "
        "echo \"== sudo group: $(getent group sudo | cut -d: -f4)\"; "
        "echo \"== docker group (root-equivalent): $(getent group docker | cut -d: -f4)\"; echo; "
        "echo '== sudoers drop-ins'; ls /etc/sudoers.d 2>/dev/null | grep -v README"),
    "updates": (
        "printf 'unattended-upgrades: '; dpkg -s unattended-upgrades >/dev/null 2>&1 && systemctl is-enabled unattended-upgrades 2>&1 || echo 'NOT INSTALLED'; "
        "grep -h 'Unattended-Upgrade \"' /etc/apt/apt.conf.d/20auto-upgrades 2>/dev/null; "
        "echo \"last unattended run: $(ls -t /var/log/unattended-upgrades/*.log 2>/dev/null | head -n 1 | xargs -r tail -n 1)\"; "
        "sec=$(timeout 20 apt list --upgradable 2>/dev/null | grep -i security | cut -d/ -f1); "
        "echo \"security updates waiting: $(echo \"$sec\" | grep -c .)\"; echo \"$sec\" | head -n 10 | sed 's/^/  /'; "
        "[ -e /var/run/reboot-required ] && echo 'REBOOT REQUIRED (tell the owner; never reboot)'; "
        "echo \"kernel: $(uname -r)\""),
}
SECURITY_CHECKS["overview"] = (
    "echo '##### SSH settings'; " + SECURITY_CHECKS["ssh_config"] + "; echo; "
    "echo '##### failed logins'; " + SECURITY_CHECKS["failed_logins"] + "; echo; "
    "echo '##### what is reachable'; " + SECURITY_CHECKS["exposed_ports"] + "; echo; "
    "echo '##### updates'; " + SECURITY_CHECKS["updates"]
)


@mcp.tool()
async def security_audit(check: str = "overview", host: str = "pi") -> str:
    """Read-only security checks on the Pi. No approval needed. Never shows passwords or keys.

    check is one of:
      overview       ALL-IN-ONE: SSH settings, failed logins, open ports, updates ("is the pi secure?")
      logins         who logged in over SSH (7 days), from where, last logins, who is on now
      failed_logins  failed SSH logins in 24 h, top source IPs, usernames tried, fail2ban bans
      exposed_ports  ports open to the network and Docker ports published on 0.0.0.0, firewall
      ssh_config     PermitRootLogin, PasswordAuthentication, port, authorized keys (names only)
      users          accounts that can log in, sudo and docker group members
      updates        unattended-upgrades on?, security updates waiting, reboot pending, kernel
    Fixes (turning off password login, banning an IP) go through ssh_run, which needs the owner's OK.
    """
    if check not in SECURITY_CHECKS:
        return f"ERROR: unknown check '{check}'. Use one of: {', '.join(SECURITY_CHECKS)}"
    return clip(redact(_strip_run(await run_on(host, SECURITY_CHECKS[check], 90)).strip()))


# ---- long-term memory: short notes Hermes keeps across chats, stored on the Pi --------------------
# ~/.hermes/notes.jsonl on the Pi (outside the repo, so git never sees it), shared by every PC that
# runs Hermes. Notes are redacted before saving; at most 300 notes are kept (oldest dropped).
_NOTES_PY = r'''
import fcntl, json, os, re, sys, tempfile, time
F = os.path.expanduser("~/.hermes/notes.jsonl")
os.makedirs(os.path.dirname(F), exist_ok=True)
_lock = open(F + ".lock", "a")
fcntl.flock(_lock, fcntl.LOCK_EX)   # one reader/writer at a time; released when the script exits
mode = sys.argv[1]
a = sys.argv[2] if len(sys.argv) > 2 else ""
b = sys.argv[3] if len(sys.argv) > 3 else ""

def load():
    try:
        return [json.loads(l) for l in open(F) if l.strip()]
    except FileNotFoundError:
        return []
    except ValueError:
        sys.exit("ERROR: notes file is damaged: " + F)

def save(notes):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(F), prefix=".notes-", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        for n in notes[-300:]:
            f.write(json.dumps(n) + "\n")
    os.replace(tmp, F)

def show(n):
    return f"#{n['id']} [{n['topic']}] {n['date']}: {n['text']}"

notes = load()
if mode == "add":
    text, topic = a, (b or "general")
    for n in notes:
        if n["text"].lower() == text.lower():
            print("already remembered: " + show(n)); sys.exit(0)
    n = {"id": max([x["id"] for x in notes] + [0]) + 1, "date": time.strftime("%Y-%m-%d"), "topic": topic, "text": text}
    notes.append(n); save(notes)
    print("remembered: " + show(n))
elif mode == "find":
    q, topic = a.lower(), b.lower()
    words = [w for w in re.findall(r"[a-z0-9]+", q) if len(w) > 2]
    rows = [n for n in notes if not topic or n["topic"] == topic]
    if words:
        scored = [(sum(w in (n["text"] + " " + n["topic"]).lower() for w in words), n) for n in rows]
        rows = [n for s, n in sorted(scored, key=lambda x: (-x[0], -x[1]["id"])) if s > 0]
    else:
        rows = rows[::-1]
    if not rows:
        print("no notes match" + (f" '{a}'" if a else "") + f" ({len(notes)} notes in total)")
    for n in rows[:8]:
        print(show(n))
    if len(rows) > 8:
        print(f"(+{len(rows) - 8} more; ask with more specific words)")
elif mode == "dump":
    # every note (or one topic's) as JSON, for the server's meaning search
    print(json.dumps([n for n in notes if not b or n["topic"] == b.lower()]))
elif mode == "del":
    keep = [n for n in notes if str(n["id"]) != a]
    if len(keep) == len(notes):
        sys.exit(f"ERROR: no note #{a}")
    save(keep); print(f"forgot note #{a}")
'''
# "my password is hunter2", "the token was abc123": redact() only catches key=value / key: value forms
_SECRET_WORDS = re.compile(
    r"\b(?:password|passwd|passphrase|passcode|pin|token|secret|api[ _-]?key|private[ _-]?key|wifi key)s?"
    r"\s+(?:is|was|are|were|equals|set to|changed to|=|:)\s+\S{3,}", re.I)
NOTE_TOPICS = ("pi", "storage", "media", "network", "vpn", "bot", "hermes", "owner", "incident", "general")

# Meaning search for recall: "downloads are stuck" finds "qbittorrent stalled after gluetun lost the
# VPN" although they share no word. Notes and the question are turned into vectors by a small
# embedding model in Ollama on the PC (the same Ollama the agents use; runs on its CPU, next to the chat
# model) and ranked by cosine similarity, with a small bonus per shared word. Nothing is stored:
# vectors are cached in this process, keyed by the note's text. If Ollama doesn't answer, recall
# falls back to the word match on the Pi. EMBED_MODEL="" turns meaning search off.
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama.ollama.svc.cluster.local:11434").rstrip("/")
EMBED_MODEL = os.environ.get("EMBED_MODEL", "nomic-embed-text").strip()
RECALL_MIN_SCORE = float(os.environ.get("RECALL_MIN_SCORE", "0.55"))
_EMBED_TIMEOUT = 20
_vec_cache: dict[str, list[float]] = {}


def _unit(v: list[float]) -> list[float]:
    n = sum(x * x for x in v) ** 0.5
    return [x / n for x in v] if n else v


def _embed_sync(texts: list[str]) -> list[list[float]]:
    # num_gpu 0: run it on the PC's CPU, so it never takes VRAM from the chat model (qwen3.5:9b at
    # 24k already uses 6.7 GB of the 8 GB GPU). A 137M model embeds a few hundred short notes on CPU in seconds,
    # and each note is embedded once per pod (cached).
    body = _json.dumps({"model": EMBED_MODEL, "input": texts, "keep_alive": "10m",
                        "options": {"num_gpu": 0}}).encode()
    req = _ur.Request(OLLAMA_URL + "/api/embed", data=body, headers={"Content-Type": "application/json"})
    with _ur.urlopen(req, timeout=_EMBED_TIMEOUT) as r:  # in-cluster Ollama only, not a user URL
        vecs = _json.load(r).get("embeddings") or []
    if len(vecs) != len(texts):
        raise ValueError("embedding count mismatch")
    return [_unit(v) for v in vecs]


async def _embed(texts: list[str]) -> list[list[float]]:
    """Unit vectors for texts (cached). nomic-embed-text wants these task prefixes; other models
    just see a few extra words."""
    todo = [t for t in dict.fromkeys(texts) if t not in _vec_cache]
    for i in range(0, len(todo), 64):
        batch = todo[i:i + 64]
        for t, v in zip(batch, await _caio.to_thread(_embed_sync, batch)):
            _vec_cache[t] = v
    if len(_vec_cache) > 2000:   # notes are capped at 300, so this only drops stale entries
        for k in list(_vec_cache)[:-1000]:
            _vec_cache.pop(k, None)
    return [_vec_cache[t] for t in texts]


def _rank_notes(qvec: list[float], query: str, notes: list[dict], vecs: list[list[float]]) -> list[tuple]:
    """[(score, note)] best first, only those above RECALL_MIN_SCORE (or sharing a word)."""
    words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2]
    out = []
    for n, v in zip(notes, vecs):
        hay = (n.get("text", "") + " " + n.get("topic", "")).lower()
        hits = sum(w in hay for w in words)
        score = sum(a * b for a, b in zip(qvec, v)) + 0.03 * hits
        if score >= RECALL_MIN_SCORE or hits:
            out.append((score, n))
    out.sort(key=lambda x: (-x[0], -int(x[1].get("id", 0))))
    return out


async def _recall_by_meaning(host: str, q: str, t: str) -> str | None:
    """recall's answer by meaning, or None to fall back to the word match."""
    raw = await _py_on(host, _NOTES_PY, ["dump", "", t], 30, data=True)
    if raw.startswith("ERROR"):
        return None
    try:
        notes = [n for n in _json.loads(raw) if isinstance(n, dict) and n.get("text")]
    except ValueError:
        return None
    if not notes:
        return None
    try:
        vecs = await _embed(["search_query: " + q] + ["search_document: " + n["text"] for n in notes])
    except Exception:
        return None
    ranked = _rank_notes(vecs[0], q, notes, vecs[1:])
    if not ranked:
        return f"no notes match '{q}' ({len(notes)} notes{' in topic ' + t if t else ''})"
    lines = [f"#{n['id']} [{n.get('topic', '?')}] {n.get('date', '?')}: {n['text']}" for _, n in ranked[:8]]
    if len(ranked) > 8:
        lines.append(f"(+{len(ranked) - 8} more; ask with more specific words)")
    return clip(redact("\n".join(lines)))


@mcp.tool()
async def remember(note: str, topic: str = "general", host: str = "pi") -> str:
    """Save one short fact for later chats (your long-term memory). No approval needed.
    Use it for: a problem you fixed and how ("2026-11-29 sonarr stuck after VPN restart, fixed by
    restarting gluetun then qbittorrent"), something the owner told you he prefers, or a fact about the setup.
    One fact per call, max 300 characters, no passwords or tokens.
    topic: pi, storage, media, network, vpn, bot, hermes, owner, incident or general."""
    text = " ".join((note or "").split())
    topic = (topic or "general").strip().lower()
    if topic not in NOTE_TOPICS:
        topic = "general"
    if len(text) < 10:
        return "ERROR: the note is too short; write one full fact."
    if len(text) > 300:
        return f"ERROR: the note is {len(text)} characters; keep it under 300 (one fact)."
    if redact(text) != text or _SECRET_WORDS.search(text):
        return "ERROR: the note looks like it contains a secret (token/password/key); nothing was saved."
    return await _py_on(host, _NOTES_PY, ["add", text, topic], 30)


@mcp.tool()
async def recall(query: str = "", topic: str = "", host: str = "pi") -> str:
    """Look up your saved notes from earlier chats. No approval needed.
    query: the symptom or subject in plain words (e.g. "downloads stuck", "sonarr vpn"); notes are
    matched by meaning, so they don't need to share a word. Empty = newest notes.
    topic (optional): pi, storage, media, network, vpn, bot, hermes, owner, incident or general."""
    q = " ".join((query or "").split())[:200]
    t = (topic or "").strip().lower()
    if t and t not in NOTE_TOPICS:
        t = ""
    if q and EMBED_MODEL:
        found = await _recall_by_meaning(host, q, t)
        if found is not None:
            return found
    words = await _py_on(host, _NOTES_PY, ["find", q, t], 30)
    if q and EMBED_MODEL and not words.startswith("ERROR"):
        words += "\n(matched by words only: the PC's embedding model didn't answer)"
    return words


@mcp.tool()
async def forget(note_id: int, host: str = "pi") -> str:
    """Delete one saved note by its number (#N from recall), e.g. when it is wrong or outdated.
    Needs the owner's approval."""
    try:
        n = int(note_id)
    except (TypeError, ValueError):
        return "ERROR: note_id must be the number shown by recall, e.g. 3"
    return await _py_on(host, _NOTES_PY, ["del", str(n)], 30)


# ---- Pi IT checks with verdicts: pi_checkup, system_check, log_search ---------------------------
# The scripts live in pi_scripts/ (real files, so they can be tested with `ssh pi python3 - < file`)
# and run on the Pi as the SSH user, without sudo. They print short, already-interpreted results
# (PROBLEM / WARNING / OK, VERDICT lines) so the 8B model only has to pass them on.
_SCRIPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pi_scripts")


def _script(name: str) -> str:
    with open(os.path.join(_SCRIPTS, name), encoding="utf-8") as f:
        return f.read()


_CHECKUP_PY = _script("checkup.py")
_SYSCHECK_PY = _script("system_check.py")
_LOGSEARCH_PY = _script("log_search.py")
_CONTAINER_PY = _script("container_check.py")
_CERT_PY = _script("cert_check.py")
SYSTEM_CHECKS = ("hardware", "processes", "oom", "boots", "time", "timers", "security", "containers", "endpoints")
_LOG_WHERE_RE = re.compile(r"^[A-Za-z0-9@._-]{1,64}$")


@mcp.tool()
async def pi_checkup(host: str = "pi") -> str:
    """Full health check of the Pi in ONE call, with verdicts. Start here for "is the pi ok?",
    "check everything", "anything wrong?" or a vague complaint. No approval needed. About 5-15 seconds.
    Covers temperature, under-voltage/throttling, load, memory, swap, disk space, read-only disks,
    fstab drives and /storage pools, failed systemd units, the bot, every container (stopped,
    unhealthy, restart loop, OOM), compose services without a container, OOM kills and disk errors
    in the kernel log, internet, DNS, VPN, clock sync, pending reboot, auto-deploy, security updates,
    fail2ban and failed SSH logins.
    Output: RESULT line, then PROBLEM / WARNING lines with the exact next tool call, then OK items."""
    return await _py_on(host, _CHECKUP_PY, [], 120)


@mcp.tool()
async def system_check(check: str, host: str = "pi") -> str:
    """Focused read-only check of the Pi, ending in a VERDICT line. No approval needed.

    check is one of:
      hardware    Pi model, temperature, under-voltage/throttling decoded, clocks, firmware, SD card, swap
      processes   load, top CPU and memory processes, zombies, processes stuck on disk, per-container use
      oom         processes killed for lack of memory (7 days), containers near their memory limit
      boots       uptime, reboot history, whether the last shutdown was clean, kernel crashes
      time        clock and NTP sync
      timers      scheduled jobs (auto-update, backups, apt, fstrim): did the last run succeed?
      security    SSH logins and failed logins (from where), fail2ban bans, open ports, security updates
      containers  every container: state, health, uptime, restarts, exit code, OOM; missing compose services
      endpoints   does each web UI answer (Plex, Jellyfin, Sonarr, Radarr, Bazarr, qBittorrent, Jackett, Pi-hole)
    """
    c = (check or "").strip().lower()
    if c not in SYSTEM_CHECKS:
        return f"ERROR: unknown check '{check}'. Use one of: {', '.join(SYSTEM_CHECKS)}"
    return await _py_on(host, _SYSCHECK_PY, [c], 90)


@mcp.tool()
async def log_search(text: str, where: str = "all", hours: int = 24, host: str = "pi") -> str:
    """Search the Pi's logs for a word or phrase (literal, not case-sensitive). No approval needed.
    Use it for "when did X happen?", "any errors about Y?", or to find an error message seen elsewhere.

    text: what to look for, e.g. "error", "timed out", "database is locked" (2-80 characters).
    where: all (journal + every container, default), system (whole journal), kernel, bot (Telegram bot),
           a container name (e.g. sonarr) or a systemd unit (e.g. ssh, fail2ban).
    hours: how far back, 1-168 (default 24).
    """
    t = " ".join((text or "").split())
    if not 2 <= len(t) <= 80:
        return "ERROR: 'text' must be 2-80 characters, e.g. text=\"timed out\""
    w = (where or "all").strip()
    if not _LOG_WHERE_RE.match(w) or w.startswith("-"):
        return "ERROR: 'where' must be all, system, kernel, bot, a container name or a systemd unit"
    try:
        h = max(1, min(int(hours or 24), 168))
    except (TypeError, ValueError):
        return "ERROR: 'hours' must be a whole number from 1 to 168"
    return await _py_on(host, _LOGSEARCH_PY, [t, w, str(h)], 90)


@mcp.tool()
async def container_check(container: str, minutes: int = 30, host: str = "pi") -> str:
    """ONE container in depth, read-only, ending in a verdict on whether a restart would help.
    Use it BEFORE any restart_container, and for "is <container> ok?", "<container> is down / crashing /
    slow / unhealthy", "why is <container> using so much CPU or memory?". No approval needed. About 10 seconds.

    Prints: state, restarts, exit code, OOM, health, CPU/memory limits; the container whose network it uses
    (gluetun) and its state; 3 CPU/memory samples; the busiest processes inside it (and their threads when
    CPU is high); CPU throttling by its limit; the recent logs grouped by repeated error. Then FINDING,
    CAUSE, RESTART (won't help / stopgap only / may help / not needed, and why), next: and VERDICT lines.

    container: the container name, e.g. sonarr. minutes: how far back to read logs (5-1440, default 30).
    """
    if not SERVICE_RE.match(container or ""):
        return "ERROR: 'container' must be a single container name, e.g. sonarr"
    try:
        m = max(5, min(int(minutes or 30), 1440))
    except (TypeError, ValueError):
        return "ERROR: 'minutes' must be a whole number from 5 to 1440"
    return await _py_on(host, _CONTAINER_PY, [container, str(m)], 90)


# ---- playbook: the detailed per-topic steps, read on demand so they stay out of the fixed prompt ----
# Each topic is playbooks/<topic>.md next to this file. Only names found in that folder are served,
# so the topic argument never becomes a path.
_PLAYBOOKS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "playbooks")
_PLAYBOOK_ALIASES = {
    "container": "containers", "docker": "containers", "restart": "containers", "restarts": "containers",
    "pi": "system", "hardware": "system", "pi system": "system",
    "log": "logs",
    "disk": "storage", "disks": "storage", "drive": "storage", "drives": "storage", "space": "storage",
    "ssh access": "ssh",
    "download": "downloads", "media": "downloads", "media apps": "downloads", "torrents": "downloads",
    "vpn": "network", "dns": "network", "pihole": "network", "pi-hole": "network",
    "updates": "stack", "watchtower": "stack", "deploy": "stack",
    "notes": "memory", "recall": "memory", "remember": "memory",
    "delete": "library", "cleanup": "library", "library cleanup": "library",
    "git": "github", "prs": "github",
    "issue": "issues", "file issue": "issues", "filing issues": "issues",
    "browser": "web", "http": "web", "url": "web",
    "improve the code": "improve", "hermes improve": "improve",
}


def _playbook_topics() -> list[str]:
    try:
        return sorted(n[:-3] for n in os.listdir(_PLAYBOOKS) if n.endswith(".md"))
    except OSError:
        return []


@mcp.tool()
def playbook(topic: str) -> str:
    """Your detailed steps for one area: which check to run for which question, how to read its output,
    and the rules for fixing. Call it the first time a conversation touches that area, then follow it.
    topic: containers, system, logs, storage, ssh, downloads, network, stack, memory, library, github,
    web, issues or improve."""
    topics = _playbook_topics()
    t = re.sub(r"\s+", " ", (topic or "").strip().lower().replace("_", " "))
    t = _PLAYBOOK_ALIASES.get(t, t)
    if t not in topics:
        return ("ERROR: no playbook called " + repr(topic) + ". Topics: " + ", ".join(topics)
                + ". Call playbook again with one of these.")
    with open(os.path.join(_PLAYBOOKS, t + ".md"), encoding="utf-8") as fh:
        return fh.read().strip()


# ---- hermes_help: a fixed, accurate guide to what Hermes can do (so the 8B model never improvises it) ----
_HELP = {
    "overview": """I'm Hermes, your IT guy for the Pi. Ask me in plain words; examples:

CHECKS (I just run these, no approval):
- Full checkup: "is the pi ok?", "check everything", "anything wrong?" (one report with verdicts)
- Pi health: "why is it slow?", "is it overheating / under-voltage?", "did it reboot?", "what got OOM killed?"
- Services: "are all containers ok?", "are the web UIs up?", "did the backup / auto-update run?"
- One container: "is sonarr ok?", "why is plex using so much CPU?", "qbittorrent keeps crashing" (I find the cause before any restart)
- Security: "is the pi secure?", "who logged in?", "is someone trying to get in?", "any failed SSH logins?", "which ports are open?"
- Logs: "when did X happen?", "any errors about Y today?"
- Storage: "is a disk getting full?", "a drive is missing", "is a drive dying?", "what takes space in /storage/shows?"
- Downloads: "what's downloading?", "downloads are stuck", "do I have <show>?", "what airs this week?"
- Network: "is the VPN leaking?", "is the internet down?", "is pi-hole blocking <site>?", "jellyfin from outside is broken"
- Stack: "which containers were updated?", "any OS updates?", "did my last merge deploy?", "how is sonarr set up?"
- Library: "what old stuff can I delete?", "find <title>", "what did I delete?"
- GitHub (read-only): "last 5 commits", "open issues?", "open PRs?", "did CI pass?"
- Web: "is the sonarr UI up?", "what does http://192.168.1.3:8096/health return?" (a public page needs your tap)
- Memory: "remember that ...", "what do you remember about <x>?", "have we seen this before?"

CHANGES (you get Allow / Deny buttons first, nothing happens without your tap):
restart a container, run a fix command on the Pi, remove or restore a show/movie,
file a GitHub issue, delete a saved note, send a POST/PUT/DELETE to a URL,
and anything that leaves the home network: opening a public page, an outside API, a DNS or ping check of an outside name.

NEVER: reboot the Pi, edit docker-compose.yml or /etc/fstab, install packages, read secret files
(.env, vpn.env, config.yml, logins like ~/.ssh or ~/.codex, app data), log in to websites, or delete media for good (removed items wait 14 days in trash).

Say "help approvals" for the exact list of what needs your OK, or "help tools" for every tool.""",
    "approvals": """Needs your Allow tap (I ask, you decide):
- restart_container: restart ONE container (e.g. sonarr), after I've checked why it misbehaves
- ssh_confirm: run a fix command on the Pi that ssh_run held; I always say what it fixes and how to undo it
  (ssh_run runs read-only commands like df or docker logs at once, and never runs reboot, mkfs, dd or reads login files;
  a file outside the logs and the repo needs your tap too)
- web_confirm: a request that leaves the home network (web_read, http_request or network_check held it); the full URL is on the card
- browser_navigate: open a page in the headless browser
- remove_media: hide a show/season/movie in trash (kept 14 days, can be restored)
- restore_media: put a removed item back
- file_issue: open a GitHub issue on your-github-user/homelab-as-code (I show you a draft first)
- forget: delete one of my saved notes
- http_send: a POST, PUT, PATCH or DELETE request to a URL or API

No approval needed (read-only, or my own notes): every check (pi_checkup, ssh_diagnose, security_audit, container_check, log_search,
storage_diagnose, media_apps, network_check, stack_info, library), read-only ssh_run
commands (df, ps, journalctl, docker ps/logs, reading a log...), web_read and http_request
(GET / HEAD) on home addresses,
GitHub reading, preview_issue (a draft only), list_hosts, playbook (my own how-to notes), recall, and remember (saving a short note; you
can ask me to forget it).
If you tap Deny, I stop and ask what you'd like instead; I never retry a denied call.""",
    "tools": """My tools:
Read-only checks:
- pi_checkup: the whole Pi in one call, with PROBLEM / WARNING / OK verdicts
- container_check: one container in depth (state, CPU and the process using it, logs) and whether a restart would help
- log_search: find a word in the journal and container logs
- ssh_diagnose: one named check: hardware (temp, power), processes, memory, OOM kills, reboots, clock, timers,
  security, SSH access, services and their logs, a /var/log file, containers, web UIs, disks, the mergerfs pool,
  missing drives, disk errors, SMART, I/O load, SSH access, clock, OOM kills, scheduled jobs, container health, reboots, system disk
- security_audit: SSH logins and failed logins, open ports, SSH settings, users, security updates
- storage_diagnose: mergerfs pool, free space, missing drives, disk errors, SMART, I/O load
- media_apps: Sonarr/Radarr queue, stuck downloads, history, missing, upcoming; qBittorrent status
- network_check: VPN leak check, internet, DNS / Pi-hole, Cloudflare tunnel, ping, open ports, TLS certificates
- stack_info: compose layout (no secrets), image ages, container updates, apt updates, deploy status
- library: old media, find a title, trash
- list_hosts, recent_commits
- web_read: a page as text; http_request: curl a URL or API (GET / HEAD / OPTIONS). Home addresses at once,
  outside ones are held for web_confirm
- GitHub: commits, files, code search, issues, PRs, CI runs (read-only)
- recall / remember: my notes from earlier chats, stored on the Pi
- preview_issue: draft a GitHub issue
- playbook: my own step-by-step notes for each area (containers, storage, network...)
- ssh_run: any read-only command on the Pi; a change is held for ssh_confirm
Need your approval: restart_container, ssh_confirm, web_confirm, browser_navigate, remove_media,
restore_media, file_issue, forget, http_send.""",
}


@mcp.tool()
def hermes_help(topic: str = "overview") -> str:
    """Your own help page: what you (Hermes) can do, your tools, and which actions need the owner's approval.
    Call it when the owner asks "help", "what can you do?", "which tools do you have?" or "what needs my approval?",
    and pass the text on to him as it is. topic: overview (default), approvals or tools."""
    t = (topic or "overview").strip().lower()
    t = {"approval": "approvals", "tool": "tools", "": "overview", "all": "overview", "help": "overview"}.get(t, t)
    return _HELP.get(t, _HELP["overview"])


if __name__ == "__main__":
    # mcp 2.x: host and port go to run(); a non-localhost host keeps DNS rebinding protection off, as in 1.x
    mcp.run(transport="streamable-http", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
