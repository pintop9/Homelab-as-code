"""hermes-ssh: MCP server that lets the Hermes IT agent reach servers over SSH.
kagent 1.0 sandboxes can't carry SSH, so SSH happens in this normal pod.
Only inventory hosts are reachable; host keys are verified; read-only tools run fixed
commands; ssh_run runs read-only commands at once, holds the rest for ssh_confirm (bound with
requireApproval: true) and refuses a few (reboot, mkfs, dd, reading secret files).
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

SERVICE_RE = re.compile(r"^[A-Za-z0-9@._-]{1,128}$")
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
    "docker_stats": "docker stats --no-stream --format 'table {{.Name}}\\t{{.CPUPerc}}\\t{{.MemUsage}}' 2>&1",
    "container_logs": "docker logs --tail 80 {container} 2>&1",
    "container_inspect": "docker inspect --format 'status={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} restarts={{.RestartCount}} started={{.State.StartedAt}} error={{.State.Error}}' {container} 2>&1",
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


def _web_ok(host: str) -> str | None:
    """None if the host may be fetched, else the reason."""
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


def _fetch(url: str, max_bytes: int = 2_000_000) -> tuple[str, str]:
    opener = _ur.build_opener(_NoRedirect)
    for _ in range(5):
        u = _up.urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("only http(s) URLs")
        why = _web_ok(u.hostname)
        if why:
            raise ValueError(why)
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

    find: optional words to look for; then only the matching passages are returned.
    max_chars: cap on the text returned (default 6000, max 12000).
    JavaScript apps (e.g. Jellyfin, Sonarr UIs) show little text here: use browser_navigate + browser_find.
    """
    max_chars = max(500, min(int(max_chars or 6000), 12000))
    try:
        final, page = _fetch(url)
    except Exception as e:  # noqa: BLE001
        return f"ERROR: could not read {url}: {type(e).__name__}: {e}"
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
          max_chars: int = 3000, follow_redirects: bool = True) -> str:
    """The one place both HTTP tools go through. Never raises: errors come back as text."""
    import time as _time
    method = (method or "GET").strip().upper()
    timeout = max(1, min(int(timeout or 15), 60))
    max_chars = max(200, min(int(max_chars or 3000), 12000))
    try:
        hdrs = _http_headers(headers)
    except (ValueError, TypeError) as e:
        return f"ERROR: {e}"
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
        u = _up.urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            return f"ERROR: only http(s) URLs with a host (got {redact(url)[:200]})"
        why = _web_ok(u.hostname)
        if why:
            return f"ERROR: {why}"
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
    Internal cluster/loopback addresses are blocked; the home LAN (192.168.1.x) is allowed.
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
    return _http(m, url, headers, body, timeout, max_chars, follow_redirects=False)


# ---- GitHub issues: the model fills short fields, the server writes the body -----------------
import datetime as _dt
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
    now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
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
               "storage_access", "usb_errors", "docker_stats", "container_inspect", "inodes"}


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
        f"docker inspect --format '{{{{.State.Status}}}} (started {{{{.State.StartedAt}}}})' {name}",
        120,
    )
    return out


# ---- ssh_run approval gate ---------------------------------------------------------------------
import secrets as _gate_secrets
import time as _gate_time

# Sorts a free-form command into readonly (runs at once), needs_approval (held until ssh_confirm,
# which the owner approves) or blocked (never runs). Anything not proven read-only needs approval.
# Keep the lists small and obvious; tests/test_gate.py has the cases.
PENDING_TTL = int(os.environ.get("PENDING_TTL_SECONDS", "900"))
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
SECRET_NAMES = (".env", "vpn.env", "tunnel.env", "watchsync.env", "seedbox.env", "config.yml", "shadow",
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
    return cmd in READONLY_CMDS


def classify(command: str) -> tuple:
    """Return (kind, why) where kind is 'readonly', 'blocked' or 'needs_approval'."""
    cmd = (command or "").strip()
    if not cmd:
        return "blocked", "empty command"
    for pat in BLOCKED_PATTERNS:
        if pat.search(cmd):
            return "blocked", f"matches a blocked pattern ({pat.pattern})"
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
            i += 1  # reading a file is fine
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
        if name in SHELLS and "-c" in rest:       # sh -c '...': judge the script it runs
            inner = rest[rest.index("-c") + 1] if rest.index("-c") + 1 < len(rest) else ""
            kind, why = classify(inner) if inner else ("needs_approval", "empty sh -c")
            if kind == "blocked":
                return kind, why
    for seg in segments:
        if seg and os.path.basename(seg[0]) == "sudo":
            return "needs_approval", "uses sudo"
        if not _segment_readonly(seg):
            return "needs_approval", f"'{' '.join(seg)[:60]}' may change the system"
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

    Read-only commands (cat, ls, df, ps, systemctl status, journalctl, docker ps/logs/inspect, ...)
    run at once. Commands that change something (restart, rm, install, sudo, writing a file, ...) are
    HELD: you get a request_id, and the command only runs when you call ssh_confirm with that
    request_id, the same host and command and the reason; the owner then taps Allow or Deny. Some commands
    (reboot, mkfs, dd, fsck, rm -rf /, reading .env / vpn.env / config.yml / keys) are always refused.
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
    return (s or "")[:16].replace("T", " ")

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
    now = datetime.now(timezone.utc)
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
            print(f"  {when(dt)[:10]}  {r.get('title')} ({r.get('year')}) have_file={r.get('hasFile')}")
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
        "echo \"cloudflared: $(docker inspect --format '{{.State.Status}} since {{.State.StartedAt}} restarts={{.RestartCount}}' cloudflared 2>&1)\"; "
        "st=$(docker inspect --format '{{.State.StartedAt}}' cloudflared 2>/dev/null); "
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
    """Read-only network checks run on the Pi. No approval needed.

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
    if check == "cert":
        t = (target or "").strip()
        if not t:
            return "ERROR: 'target' is required for check=\"cert\", e.g. target=\"jellyfin.example.com\""
        return await _py_on(host, _CERT_PY, [t], 40)
    if check not in NET_CHECKS:
        return f"ERROR: unknown check '{check}'. Use one of: {', '.join(NET_CHECKS)}, cert"
    cmd = NET_CHECKS[check]
    t = (target or "").strip()
    if check == "dns":
        t = t or "google.com"
    if check in ("dns", "ping"):
        if not _TARGET_RE.match(t) or t.startswith("-"):
            return "ERROR: 'target' must be a hostname or IP, e.g. target=\"google.com\""
    if check == "port":
        h, _, p = t.rpartition(":")
        if not (_TARGET_RE.match(h or "") and not h.startswith("-") and p.isdigit() and 0 < int(p) < 65536):
            return "ERROR: 'target' must be host:port, e.g. target=\"192.168.1.3:8096\""
    out = await run_on(host, cmd.replace("{target}", shlex.quote(t)), 60)
    return out if out.startswith("ERROR:") else clip(_strip_run(out).strip())


# ---- stack_info: compose layout (no secrets), image ages, Watchtower updates, apt, auto-deploy --------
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
        "up=$(docker inspect --format '{{.State.StartedAt}}' $c | cut -c1-16 | tr T ' '); "
        "echo \"$c  image built ${made:-?}  running since $up  ($img)\"; done"),
    "watchtower": (
        "echo '== Watchtower, last 7 days (updates and errors)'; "
        "docker logs --since 168h watchtower 2>&1 | grep -iE 'Found new|Could not|error|fail' "
        "| sed -E 's/^time=\"?([0-9T:-]{16})[^ ]* level=([a-z]+) msg=\"([^\"]*)\"(.*container=([^ ]+))?.*/\\1 \\2 \\3 \\5/' "
        "| tail -n 20; echo '(end)'"),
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
      watchtower  what Watchtower auto-updated in the last 7 days, and failed pulls
      apt         pending OS package updates, security updates, reboot needed?
      deploy      which commit the Pi runs, local changes, and the auto-update (deploy on merge) log
    """
    if check == "compose":
        s = (service or "").strip()
        if s and not SERVICE_RE.match(s):
            return "ERROR: 'service' must be a compose service name, e.g. sonarr"
        return await _py_on(host, _COMPOSE_PY, [s], 60)
    if check not in STACK_CHECKS:
        return f"ERROR: unknown check '{check}'. Use one of: compose, {', '.join(STACK_CHECKS)}"
    return clip(redact(_strip_run(await run_on(host, STACK_CHECKS[check], 90))))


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
    # num_gpu 0: run it on the PC's CPU, so it never takes VRAM from the chat model (qwen3:8b at 16k
    # already fills the 8 GB GPU). A 137M model embeds a few hundred short notes on CPU in seconds,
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
    in the kernel log, internet, DNS, VPN, clock sync, pending reboot and auto-deploy.
    Output: RESULT line, then PROBLEM / WARNING lines with the exact next tool call, then OK items."""
    return await _py_on(host, _CHECKUP_PY, [], 90)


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
- Security: "who logged in?", "any failed SSH logins?", "which ports are open?"
- Logs: "when did X happen?", "any errors about Y today?"
- Storage: "is a disk getting full?", "a drive is missing", "is a drive dying?", "what takes space in /storage/shows?"
- Downloads: "what's downloading?", "downloads are stuck", "do I have <show>?", "what airs this week?"
- Network: "is the VPN leaking?", "is the internet down?", "is pi-hole blocking <site>?", "jellyfin from outside is broken"
- Stack: "what did watchtower update?", "any OS updates?", "did my last merge deploy?", "how is sonarr set up?"
- Library: "what old stuff can I delete?", "find <title>", "what did I delete?"
- GitHub (read-only): "last 5 commits", "open issues?", "open PRs?", "did CI pass?"
- Web: "is the sonarr UI up?", "read <url>", "what does <api url> return?", "is <url> up?"
- Memory: "remember that ...", "what do you remember about <x>?", "have we seen this before?"

CHANGES (you get Allow / Deny buttons first, nothing happens without your tap):
restart a container, run a fix command on the Pi, remove or restore a show/movie,
file a GitHub issue, delete a saved note, send a POST/PUT/DELETE to a URL.

NEVER: reboot the Pi, edit docker-compose.yml or /etc/fstab, install packages, read secret files
(.env, vpn.env, config.yml), log in to websites, or delete media for good (removed items wait 14 days in trash).

Say "help approvals" for the exact list of what needs your OK, or "help tools" for every tool.""",
    "approvals": """Needs your Allow tap (I ask, you decide):
- restart_container: restart ONE container (e.g. sonarr), after I've checked why it misbehaves
- ssh_confirm: run a fix command on the Pi that ssh_run held; I always say what it fixes and how to undo it
  (ssh_run runs read-only commands like df or cat at once, and never runs reboot, mkfs, dd or reads secret files)
- remove_media: hide a show/season/movie in trash (kept 14 days, can be restored)
- restore_media: put a removed item back
- file_issue: open a GitHub issue on your-github-user/homelab-as-code (I show you a draft first)
- forget: delete one of my saved notes
- http_send: a POST, PUT, PATCH or DELETE request to a URL or API

No approval needed (read-only, or my own notes): every check (pi_checkup, ssh_diagnose, container_check, log_search,
media_apps, network_check, stack_info, library), read-only ssh_run
commands (df, cat, ps, journalctl, docker ps/logs...), web_read, http_request
(GET / HEAD a URL or API) and browsing a page,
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
  missing drives, disk errors, SMART, I/O load
- media_apps: Sonarr/Radarr queue, stuck downloads, history, missing, upcoming; qBittorrent status
- network_check: VPN leak check, internet, DNS / Pi-hole, Cloudflare tunnel, ping, open ports, TLS certificates
- stack_info: compose layout (no secrets), image ages, Watchtower updates, apt updates, deploy status
- library: old media, find a title, trash
- list_hosts, recent_commits
- web_read, browser_navigate / browser_find (open pages, check web UIs are up)
- http_request: curl a URL or API (GET / HEAD / OPTIONS): status, timing, headers, body
- GitHub: commits, files, code search, issues, PRs, CI runs (read-only)
- recall / remember: my notes from earlier chats, stored on the Pi
- preview_issue: draft a GitHub issue
- playbook: my own step-by-step notes for each area (containers, storage, network...)
- ssh_run: any read-only command on the Pi; a change is held for ssh_confirm
Need your approval: restart_container, ssh_confirm, remove_media, restore_media, file_issue, forget,
http_send.""",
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
