"""Storage in depth: every drive and mergerfs pool, drive health (SMART), the biggest files and
folders, and a few safe clean-ups.

Like everything else in picc, each read is one shell string through the Runner. Scans of big drives
run with `nice`/`ionice` so Plex and the downloads don't stutter while you look.
"""
from __future__ import annotations

import json
import re
import shlex
import time
from dataclasses import dataclass, field

from .model import BAD, IDLE, OK, WARN

SEP = "@@PICC@@"

# Filesystems that aren't storage you care about
_SKIP_FS = {"tmpfs", "devtmpfs", "overlay", "squashfs", "efivarfs", "proc", "sysfs", "cgroup2", "nsfs",
            "autofs", "devpts", "mqueue", "debugfs", "tracefs", "securityfs", "pstore", "bpf", "configfs",
            "fusectl", "hugetlbfs", "ramfs", "binfmt_misc", "rpc_pipefs", "fuse.gvfsd-fuse", "fuse.portal"}

# Never offer to delete files here: the system, app data and this repo
PROTECTED = ("/etc/", "/usr/", "/bin/", "/sbin/", "/lib", "/boot/", "/var/lib/", "/opt/", "/root/",
             "/mnt/HDD/appdata/", "/proc/", "/sys/", "/dev/", "/run/")


def can_delete(path: str, mounts: list[str] | tuple[str, ...] = ()) -> str:
    """'' if picc may offer to delete this path, else why not."""
    p = path.rstrip("/") or "/"
    if p.count("/") < 3:
        return "it's too close to the top of the disk"
    for prot in PROTECTED:
        if (p + "/").startswith(prot) or prot.startswith(p + "/"):
            return "it's part of the system or app data"
    for m in mounts:
        m = m.rstrip("/") or "/"
        if m != "/" and (p == m or m.startswith(p + "/")):
            return f"{m} is a drive or pool, not a folder on one"
    return ""


@dataclass
class Drive:
    mount: str
    device: str = ""
    fstype: str = ""
    size: int = 0              # bytes
    used: int = 0
    avail: int = 0
    inodes_pct: int = 0
    model: str = ""
    tran: str = ""             # usb / sata / nvme / mmc
    rota: bool = False         # spinning disk
    label: str = ""
    branches: list[str] = field(default_factory=list)   # mergerfs: the folders it pools
    disk: str = ""             # the whole disk (/dev/sda) for SMART

    @property
    def key(self) -> str:
        return "drive:" + self.mount

    @property
    def pool(self) -> bool:
        return self.fstype.startswith("fuse.mergerfs") or bool(self.branches)

    @property
    def percent(self) -> float:
        total = self.used + self.avail
        return 100.0 * self.used / total if total else 0.0

    @property
    def level(self) -> str:
        p = max(self.percent, float(self.inodes_pct))
        return BAD if p >= 90 else WARN if p >= 80 else OK

    @property
    def what(self) -> str:
        if self.pool:
            n = len(self.branches)
            return f"pool of {n} folder{'s' if n != 1 else ''} (mergerfs)" if n else "pool (mergerfs)"
        if self.device.startswith("/dev/mmcblk") or self.tran == "mmc":
            return "SD card"
        kind = "HDD" if self.rota else "SSD" if self.device.startswith("/dev/") else self.fstype
        tran = {"usb": "USB ", "nvme": "NVMe ", "sata": ""}.get(self.tran, "")
        name = f"{tran}{kind}"
        return f"{name} · {self.model}" if self.model else name


@dataclass
class BigItem:
    path: str
    size: int                  # bytes
    mtime: float = 0.0
    is_dir: bool = False

    @property
    def key(self) -> str:
        return ("dir:" if self.is_dir else "file:") + self.path

    @property
    def name(self) -> str:
        return self.path.rstrip("/").rsplit("/", 1)[-1] or "/"

    @property
    def deletable(self) -> bool:
        return not can_delete(self.path)


@dataclass
class Smart:
    ok: bool | None = None     # overall self-assessment
    temp_c: int | None = None
    hours: int | None = None
    reallocated: int = 0
    pending: int = 0
    uncorrectable: int = 0
    model: str = ""
    error: str = ""

    @property
    def level(self) -> str:
        if self.error or self.ok is None:
            return IDLE
        if not self.ok or self.pending or self.uncorrectable:
            return BAD
        return WARN if self.reallocated else OK

    def summary(self) -> str:
        if self.error:
            return self.error
        lines = [{True: "Health check: PASSED", False: "Health check: FAILED, back it up now",
                  None: "Health check: no answer"}[self.ok]]
        if self.temp_c is not None:
            lines.append(f"Temperature: {self.temp_c} °C")
        if self.hours is not None:
            lines.append(f"Powered on: {self.hours:,} h (about {self.hours / 24 / 365:.1f} years)")
        bad = [(self.reallocated, "reallocated sectors (worn spots it moved away from)"),
               (self.pending, "sectors waiting to be reallocated (it struggles to read them)"),
               (self.uncorrectable, "sectors it couldn't read at all")]
        for n, what in bad:
            if n:
                lines.append(f"⚠ {n:,} {what}")
        if self.ok and not any(n for n, _ in bad):
            lines.append("No bad sectors.")
        return "\n".join(lines)


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB", "MB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# ── reading drives ──────────────────────────────────────────────────────────

DRIVES_SCRIPT = (
    "lsblk -J -b -o NAME,PATH,SIZE,TYPE,FSTYPE,MOUNTPOINT,MODEL,TRAN,ROTA,LABEL,PKNAME 2>/dev/null; "
    f"echo '{SEP}'; df -P -B1 2>/dev/null; "
    f"echo '{SEP}'; df -P -i 2>/dev/null; "
    f"echo '{SEP}'; cat /proc/mounts"
)


def _df(text: str) -> dict[str, list[str]]:
    out = {}
    for line in text.strip().splitlines()[1:]:
        f = line.split()
        if len(f) >= 6:
            out[" ".join(f[5:])] = f[:5]
    return out


def _flatten(devs, parent=None, out=None):
    out = [] if out is None else out
    for d in devs or []:
        d = dict(d)
        d["_disk"] = parent or d
        out.append(d)
        _flatten(d.get("children"), parent or d, out)
    return out


def parse_drives(text: str) -> list[Drive]:
    parts = text.split(SEP)
    parts += [""] * (4 - len(parts))
    try:
        blk = _flatten(json.loads(parts[0] or "{}").get("blockdevices"))
    except ValueError:
        blk = []
    by_path = {b.get("path"): b for b in blk}
    df, dfi = _df(parts[1]), _df(parts[2])
    drives, seen = [], set()
    for line in parts[3].splitlines():
        f = line.split()
        if len(f) < 3:
            continue
        src, mnt, fstype = f[0], f[1].replace("\\040", " "), f[2]
        if fstype in _SKIP_FS or mnt in seen or mnt not in df:
            continue
        if mnt.startswith(("/boot/firmware", "/snap", "/var/lib/docker", "/run", "/sys", "/proc", "/dev")):
            continue
        if fstype.startswith("fuse.") and "mergerfs" not in fstype:
            continue
        if not src.startswith("/dev/") and "mergerfs" not in fstype:
            continue
        seen.add(mnt)
        size, used, avail = (int(x) if x.isdigit() else 0 for x in df[mnt][1:4])
        ipct = dfi.get(mnt, ["", "", "", "", "-"])[4].rstrip("%")
        d = Drive(mount=mnt, device=src, fstype=fstype, size=size, used=used, avail=avail,
                  inodes_pct=int(ipct) if ipct.isdigit() else 0)
        b = by_path.get(src)
        if b:
            disk = b["_disk"]
            d.model = (disk.get("model") or "").strip()
            d.tran = disk.get("tran") or ""
            d.rota = str(disk.get("rota")) in ("1", "True", "true")
            d.label = b.get("label") or ""
            d.disk = disk.get("path") or ""
        if "mergerfs" in fstype:
            d.branches = [x.split("=")[0] for x in src.split(":") if x and x != "mergerfs"]
            d.device = "mergerfs"
        drives.append(d)
    # the same partition mounted twice (bind mounts): keep the shortest path
    best: dict[str, Drive] = {}
    for d in drives:
        k = d.device if d.device.startswith("/dev/") else d.mount
        if k not in best or len(d.mount) < len(best[k].mount):
            best[k] = d
    drives = list(best.values())
    drives.sort(key=lambda d: (d.mount != "/", not d.pool, d.mount))
    return drives


def parse_smart(text: str) -> Smart:
    try:
        j = json.loads(text)
    except ValueError:
        low = text.lower()
        if "not found" in low or "command not found" in low:
            return Smart(error="Drive health needs smartmontools: sudo apt install smartmontools")
        if "password" in low or "sudo" in low:
            return Smart(error=SMART_FIX)
        return Smart(error="This drive doesn't report its health.")
    s = Smart()
    st = j.get("smart_status")
    s.ok = st.get("passed") if isinstance(st, dict) else None
    s.model = j.get("model_name", "") or j.get("model_family", "")
    s.temp_c = (j.get("temperature") or {}).get("current")
    s.hours = (j.get("power_on_time") or {}).get("hours")
    for a in (j.get("ata_smart_attributes") or {}).get("table", []):
        raw = (a.get("raw") or {}).get("value", 0) or 0
        if a.get("id") == 5:
            s.reallocated = raw
        elif a.get("id") == 197:
            s.pending = raw
        elif a.get("id") == 198:
            s.uncorrectable = raw
    nv = j.get("nvme_smart_health_information_log")
    if nv:
        s.temp_c = s.temp_c or nv.get("temperature")
        s.hours = s.hours or nv.get("power_on_hours")
    if s.ok is None and not s.hours and not s.temp_c:
        msgs = [m.get("string", "") for m in (j.get("smartctl") or {}).get("messages", [])]
        s.error = (msgs[0] if msgs else "This drive doesn't report its health") + \
            " (USB enclosures often hide it)."
    return s


def parse_big(text: str, is_dir: bool) -> list[BigItem]:
    """find: '<bytes>\\t<mtime>\\t<path>'; du -k: '<kb>\\t<path>'."""
    out = []
    for line in text.splitlines():
        f = line.split("\t")
        try:
            if is_dir and len(f) >= 2:
                out.append(BigItem(f[-1], int(f[0]) * 1024, is_dir=True))
            elif not is_dir and len(f) >= 3:
                out.append(BigItem(f[2], int(f[0]), float(f[1] or 0)))
        except ValueError:
            continue
    out.sort(key=lambda b: -b.size)
    return out


def parse_cleanup(text: str) -> dict[str, int]:
    """Sizes (bytes) of what the clean-ups would free."""
    parts = (text.split(SEP) + ["", "", ""])[:3]
    sizes = {"docker": 0, "journal": 0, "apt": 0}
    for line in parts[0].splitlines():
        try:
            j = json.loads(line)
        except ValueError:
            continue
        if j.get("Type") == "Images":
            sizes["docker"] = _parse_size(j.get("Reclaimable", "0").split(" ")[0])
    for tok in parts[1].split():
        if tok[:1].isdigit():
            sizes["journal"] = _parse_size(tok)
            break
    first = parts[2].strip().split()
    if first and first[0].isdigit():
        sizes["apt"] = int(first[0]) * 1024
    return sizes


def _parse_size(s: str) -> int:
    s = s.strip().upper().rstrip("B").rstrip("I")
    mult = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}
    try:
        if s and s[-1] in mult:
            return int(float(s[:-1]) * mult[s[-1]])
        return int(float(s or 0))
    except ValueError:
        return 0


# ── the live source ─────────────────────────────────────────────────────────

def big_files_cmd(path: str, n: int = 50, min_mb: int = 100) -> str:
    return (f"nice -n 19 ionice -c3 find {shlex.quote(path)} -xdev -type f -size +{min_mb}M "
            f"-printf '%s\\t%T@\\t%p\\n' 2>/dev/null | sort -t\"$(printf '\\t')\" -k1,1nr | head -n {n}")


def big_dirs_cmd(path: str, n: int = 50, depth: int = 2) -> str:
    return (f"nice -n 19 ionice -c3 du -x -k -d {depth} {shlex.quote(path)} 2>/dev/null "
            f"| sort -k1,1nr | head -n {n}")


def list_dir_cmd(path: str) -> str:
    """One line per entry: type (d/f/l…), bytes, mtime, path. Fast: no sizes of folders yet."""
    return (f"find {shlex.quote(path)} -mindepth 1 -maxdepth 1 -printf '%y\\t%s\\t%T@\\t%p\\n' 2>/dev/null "
            f"| head -n 5000")


def parse_list(text: str) -> list[BigItem]:
    out = []
    for line in text.splitlines():
        f = line.split("\t", 3)
        if len(f) < 4:
            continue
        try:
            out.append(BigItem(f[3], int(f[1]), float(f[2] or 0), is_dir=f[0] == "d"))
        except ValueError:
            continue
    out.sort(key=lambda b: (not b.is_dir, b.name.lower()))
    return out


def dir_sizes_cmd(path: str) -> str:
    return f"nice -n 19 ionice -c3 du -x -k -d 1 {shlex.quote(path)} 2>/dev/null"


def parse_sizes(text: str) -> dict[str, int]:
    out = {}
    for line in text.splitlines():
        kb, _, p = line.partition("\t")
        if kb.isdigit():
            out[p] = int(kb) * 1024
    return out


CLEANUP_SCRIPT = ("docker system df --format '{{json .}}' 2>/dev/null; "
                  f"echo '{SEP}'; journalctl --disk-usage 2>/dev/null; "
                  f"echo '{SEP}'; du -sk /var/cache/apt/archives 2>/dev/null")


# Drive health without full sudo: `picc/install.sh --smart` adds a sudoers rule for exactly these
# commands on exactly these disk names. Keep both in step with the rule there (a test compares them).
SMARTCTL = "/usr/sbin/smartctl"
SMART_ARGS = ("-j -H -A -i", "-j -d sat -H -A -i")     # USB enclosures often only answer with -d sat
_RULE_DISK = re.compile(r"/dev/(sd[a-z]|nvme[0-9]n[0-9])")
SMART_FIX = "Drive health needs root. Run once on the Pi: picc/install.sh --smart"


def smart_cmds(disk: str, full_sudo: bool) -> list[str]:
    """The commands to try for one disk, in order."""
    if full_sudo:
        pre = "sudo -n smartctl"
    elif _RULE_DISK.fullmatch(disk):
        pre = f"sudo -n {SMARTCTL}"      # full path: sudo then never depends on the PATH (SSH has a short one)
    else:
        pre = "smartctl"                 # a disk the rule doesn't cover (the SD card): try as we are
    return [f"{pre} {args} {shlex.quote(disk)} 2>&1" for args in SMART_ARGS]


class StorageSource:
    def __init__(self, runner, sudo: bool | None = None):
        self.runner = runner
        self._sudo = sudo          # root or full passwordless sudo; None = find out on first use

    @property
    def sudo(self) -> bool:
        if self._sudo is None:
            self._sudo = self.runner.run("[ \"$(id -u)\" = 0 ] || sudo -n true 2>/dev/null", timeout=5).rc == 0
        return self._sudo

    def drives(self) -> tuple[str, list[Drive]]:
        r = self.runner.run(DRIVES_SCRIPT, timeout=20)
        if r.rc != 0 and not r.out:
            return f"Couldn't read the drives: {(r.err or '').strip()[:200]}", []
        return "", parse_drives(r.out)

    def smart(self, disk: str) -> Smart:
        if not disk:
            return Smart(error="Not a physical drive.")
        # smartctl's exit code is a bit mask (non-zero even when it answered), so judge by the output.
        out = ""
        for cmd in smart_cmds(disk, self.sudo):
            out = self.runner.run(cmd, timeout=20).out
            if '"smart_status"' in out or '"power_on_time"' in out:
                break
            if "password is required" in out:        # no sudoers rule yet: the second try can't work either
                return Smart(error=SMART_FIX)
        if not self.sudo and "permission denied" in out.lower():
            return Smart(error="Drive health needs root, and picc's rule doesn't cover this drive.")
        return parse_smart(out)

    def details(self, d: Drive) -> str:
        lines = [f"{d.mount}   {d.what}",
                 f"Used {human(d.used)} of {human(d.used + d.avail)} ({d.percent:.0f}%), {human(d.avail)} free"
                 + (f" · inodes {d.inodes_pct}% used" if d.inodes_pct else ""),
                 f"Device: {d.device}   Filesystem: {d.fstype}" + (f"   Label: {d.label}" if d.label else "")]
        if d.pool:
            lines.append("Pools these folders together (new files go to the one with most free space):")
            if d.branches:
                r = self.runner.run("df -P -B1 " + " ".join(shlex.quote(b) for b in d.branches) + " 2>/dev/null",
                                    timeout=10)
                rows = _df(r.out)
                for b in d.branches:
                    v = rows.get(b)
                    if v and v[1].isdigit():
                        used, avail = int(v[2]), int(v[3])
                        pct = 100 * used / (used + avail) if used + avail else 0
                        lines.append(f"  {b}: {pct:.0f}% used, {human(avail)} free")
                    else:
                        lines.append(f"  {b}: ✖ not mounted or not readable")
        elif d.disk:
            lines += ["", "Drive health (SMART):", self.smart(d.disk).summary()]
        lines += ["", "f biggest files here · d biggest folders here"]
        return "\n".join(lines)

    def big_files(self, path: str) -> tuple[str, list[BigItem]]:
        r = self.runner.run(big_files_cmd(path), timeout=600)
        if r.rc == 124:
            return "The scan took over 10 minutes and was stopped: try a smaller folder.", []
        return "", parse_big(r.out, False)

    def big_dirs(self, path: str) -> tuple[str, list[BigItem]]:
        r = self.runner.run(big_dirs_cmd(path), timeout=600)
        if r.rc == 124:
            return "The scan took over 10 minutes and was stopped: try a smaller folder.", []
        return "", parse_big(r.out, True)

    def cleanup_sizes(self) -> dict[str, int]:
        return parse_cleanup(self.runner.run(CLEANUP_SCRIPT, timeout=30).out)

    def list_dir(self, path: str) -> tuple[str, list[BigItem]]:
        r = self.runner.run(list_dir_cmd(path), timeout=30)
        if r.rc not in (0, 1) and not r.out:
            return f"Couldn't open {path}: {(r.err or '').strip()[:150]}", []
        return "", parse_list(r.out)

    def dir_sizes(self, path: str) -> dict[str, int]:
        return parse_sizes(self.runner.run(dir_sizes_cmd(path), timeout=600).out)


class DemoStorage:
    def __init__(self):
        G, T = 1024 ** 3, 1024 ** 4
        self._drives = [
            Drive("/", "/dev/mmcblk0p2", "ext4", 58 * G, 18 * G, 37 * G, 12, tran="mmc"),
            Drive("/mnt/HDD", "/dev/sda1", "ext4", int(1.8 * T), int(1.6 * T), int(0.17 * T), 3,
                  model="WD Elements 25A3", tran="usb", rota=True, label="HDD", disk="/dev/sda"),
            Drive("/mnt/disk1", "/dev/sdb1", "ext4", 4 * T, int(3.3 * T), int(0.6 * T), 1,
                  model="Seagate Expansion", tran="usb", rota=True, disk="/dev/sdb"),
            Drive("/mnt/disk2", "/dev/sdc1", "ext4", int(3.6 * T), int(1.9 * T), int(1.5 * T), 1,
                  model="Toshiba Canvio", tran="usb", rota=True, disk="/dev/sdc"),
            Drive("/storage/movies", "mergerfs", "fuse.mergerfs", int(7.6 * T), int(5.2 * T), int(2.1 * T),
                  branches=["/mnt/disk1/movies", "/mnt/disk2/movies"]),
        ]
        self.deleted: list[str] = []

    def drives(self):
        return "", [d for d in self._drives]

    def details(self, d: Drive) -> str:
        if d.pool:
            return (f"{d.mount}   {d.what}\nUsed {human(d.used)} of {human(d.size)} ({d.percent:.0f}%)\n"
                    "Pools these folders together:\n  /mnt/disk1/movies: 85% used, 600.0 GB free\n"
                    "  /mnt/disk2/movies: 56% used, 1.5 TB free")
        s = Smart(ok=True, temp_c=38, hours=21_400, reallocated=8 if d.disk == "/dev/sdb" else 0)
        return (f"{d.mount}   {d.what}\nUsed {human(d.used)} of {human(d.used + d.avail)} ({d.percent:.0f}%)\n\n"
                f"Drive health (SMART):\n{s.summary() if d.disk else 'Not a physical drive.'}")

    def big_files(self, path: str):
        G = 1024 ** 3
        now = time.time()
        items = [BigItem(f"{path.rstrip('/')}/movies/Some Movie (2019)/Some.Movie.2019.2160p.mkv", int(58 * G), now - 90 * 86400),
                 BigItem(f"{path.rstrip('/')}/downloads/complete/Big.Show.S01.1080p/E01.mkv", int(7.2 * G), now - 3 * 86400),
                 BigItem(f"{path.rstrip('/')}/backups/pi-image-2026-01.img", int(31 * G), now - 300 * 86400),
                 BigItem("/mnt/HDD/appdata/plex/Library/com.plexapp.plugins.library.db", int(2.1 * G), now)]
        return "", [i for i in items if i.path not in self.deleted]

    def big_dirs(self, path: str):
        G = 1024 ** 3
        p = path.rstrip("/")
        return "", [BigItem(p or "/", 1600 * G, is_dir=True), BigItem(f"{p}/movies", 900 * G, is_dir=True),
                    BigItem(f"{p}/downloads", 420 * G, is_dir=True), BigItem(f"{p}/backups", 180 * G, is_dir=True)]

    def list_dir(self, path: str):
        G = 1024 ** 3
        now = time.time()
        p = path.rstrip("/")
        tree = {
            "/": ["mnt/", "storage/"], "/mnt": ["HDD/", "disk1/", "disk2/"], "/storage": ["movies/", "shows/"],
            "/mnt/HDD": ["appdata/", "downloads/", "backups/"],
            "/mnt/HDD/downloads": ["complete/", "incomplete/", "Old.Show.S01.720p/", "sample.mkv"],
            "/mnt/HDD/downloads/complete": ["Big.Show.S01.1080p/", "Some.Movie.2019.mkv", "Another.Movie.mkv"],
            "/mnt/HDD/backups": ["pi-image-2026-01.img", "pi-image-2026-06.img"],
        }
        out = []
        for i, name in enumerate(tree.get(p or "/", ["empty-folder/"])):
            full = f"{p}/{name.rstrip('/')}"
            if full in self.deleted:
                continue
            out.append(BigItem(full, 4096 if name.endswith("/") else int((i + 1) * 3.5 * G), now - i * 86400 * 9,
                               is_dir=name.endswith("/")))
        out.sort(key=lambda b: (not b.is_dir, b.name.lower()))
        return "", out

    def forget(self, paths) -> None:
        self.deleted += list(paths)

    def dir_sizes(self, path: str):
        _, items = self.list_dir(path)
        return {i.path: (i.size if not i.is_dir else (len(i.path) * 7 % 50 + 1) * 1024 ** 3) for i in items}

    def cleanup_sizes(self):
        return {"docker": 3 * 1024 ** 3, "journal": 410 * 1024 ** 2, "apt": 160 * 1024 ** 2}
