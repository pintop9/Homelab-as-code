#!/usr/bin/env python3
"""
sd_cleanup.py — free space on the SD card: old logs into one archive, caches that rebuild themselves.

    sudo python3 scripts/sd_cleanup.py --dry-run   # what it would archive and free, changes nothing
    sudo python3 scripts/sd_cleanup.py             # do it (the weekly maintenance runs this, as root)

What it does:
  1. Old logs → archive. In each folder of LOG_ARCHIVE_SOURCES, a log file that was already rotated
     (syslog.1, auth.log.2.gz, qbittorrent.log.bak1, log_20261201.log, Plex Media Server.1.log …)
     and is older than LOG_ARCHIVE_DAYS is gzipped (or moved, when it already is .gz) to
     LOG_ARCHIVE_DIR/<YYYY-MM of the log>/<its path>.<time>.gz, keeping its owner, mode and time.
     Never taken: a live log (no rotation suffix), the newest rotated log of each folder, anything
     changed in the last day, a file a program has open, journal/ and pihole/ folders, databases and
     configs, other drives than the archive's (so the USB drives' logs never land on the SD card).
     The GitHub runners' diagnostic logs (RUNNER_DIAG_DIRS: Runner_*.log, Worker_*.log in _diag/,
     not its subfolders) go the same way, with the same rules.
  2. The apt download cache (apt-get clean): packages already installed, downloaded again if needed.
  3. The systemd journal (the bot's and every service's log) trimmed to JOURNAL_MAX_SIZE.
  4. Leftovers that rebuild themselves (SD_CACHES): pip's download caches (/root/.cache/pip,
     /home/*/.cache/pip) deleted, unless a file there is open or was used in the last hour, and
     crash reports in /var/crash older than 7 days. Only on the SD card's own filesystem, no links.
  5. Archived logs older than LOG_ARCHIVE_KEEP_DAYS deleted (0 = keep forever, the default).
  6. Report only (SD_BIG_FILES): the 3 biggest files on the SD card's filesystem (other drives, /proc,
     /sys, /dev, /run, Docker's data and what the steps above handle are left out). Nothing is deleted.
The last line is a one-line summary (space freed, SD card free before → after, the biggest files)
for the weekly report.

Settings: environment, else /etc/default/pi-weekly-maintenance (the weekly script's settings file,
read only when root owns it and only root can write it):
  SD_CLEANUP=on               off: do nothing
  LOG_ARCHIVE_DAYS=7          rotated logs older than this many days are archived (off: no archiving)
  LOG_ARCHIVE_DIR=/opt/logs/archive
  LOG_ARCHIVE_SOURCES="/var/log /opt/logs /qbittorrent/appdata/qBittorrent/logs"
  RUNNER_DIAG_DIRS="/home/ghrunner/actions-runner/_diag /home/ghgate/actions-runner/_diag"   (off: none)
  LOG_ARCHIVE_KEEP_DAYS=0     delete archived logs older than this many days; 0 = keep forever
  JOURNAL_MAX_SIZE=200M       journalctl --vacuum-size cap (off: leave the journal alone)
  SD_CACHES=on                off: leave pip caches and crash reports alone
  SD_BIG_FILES=on             off: no biggest-files report
Exit code: 0 done · 1 a step failed (the rest still ran) · 2 not root (without --dry-run) or bad setting.
"""
from __future__ import annotations

import argparse
import glob
import gzip
import heapq
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

SETTINGS_FILE = os.environ.get("PI_MAINTENANCE_SETTINGS") or "/etc/default/pi-weekly-maintenance"
DEFAULTS = {
    "SD_CLEANUP": "on",
    "LOG_ARCHIVE_DAYS": "7",
    "LOG_ARCHIVE_DIR": "/opt/logs/archive",
    "LOG_ARCHIVE_SOURCES": "/var/log /opt/logs /qbittorrent/appdata/qBittorrent/logs",
    "LOG_ARCHIVE_KEEP_DAYS": "0",
    "JOURNAL_MAX_SIZE": "200M",
    "RUNNER_DIAG_DIRS": "/home/ghrunner/actions-runner/_diag /home/ghgate/actions-runner/_diag",
    "SD_CACHES": "on",
    "SD_BIG_FILES": "on",
}
DAY = 86400
APT_CACHE = "/var/cache/apt"
SD_ROOT = "/"                                            # the SD card's filesystem
PIP_CACHES = ("/root/.cache/pip", "/home/*/.cache/pip")  # glob patterns
CRASH_DIR = "/var/crash"
CRASH_DAYS = 7
# left out of the biggest-files report: not files, or handled elsewhere (Docker by the weekly script's step 4)
BIG_FILES_SKIP = ("/proc", "/sys", "/dev", "/run", "/var/log/journal", "/var/lib/docker", "/var/lib/containerd")
# folders never entered: the journal (journalctl's own job) and Pi-hole's data
SKIP_DIRS = {"journal", "pihole"}
# a rotated log: a number, a date, .bak/.old after the name, or already gzipped
ROTATED = re.compile(r"""(
      \.\d+(\.(gz|xz|bz2))?$                              # syslog.1  auth.log.2.gz  wtmp.1
    | \.\d+\.(log|txt)$                                   # Plex Media Server.1.log  sonarr.0.txt
    | [-_.]\d{4}-?\d{2}-?\d{2}(\.(log|txt))?(\.gz)?$      # syslog-20261201.gz  log_20261201.log
    | \.(log|txt)\.(bak\d*|old)$                          # qbittorrent.log.bak1
    | \.(log|txt)\.gz$                                    # weekly-maintenance-x.log.gz
)""", re.X)
NOT_A_LOG = re.compile(r"\.(db|sqlite\d?|json|xml|conf|ya?ml|ini|cfg|pid|lock)([.-]|$)", re.I)


def trusted(uid: int, mode: int) -> bool:
    """The settings run as root: only a file root owns and only root can write."""
    return uid == 0 and not mode & (stat.S_IWGRP | stat.S_IWOTH)


def parse_settings(lines) -> dict:
    """This script's KEY=value lines of a shell settings file (quotes and a trailing # note dropped)."""
    out = {}
    for line in lines:
        m = re.match(r"^\s*(?:export\s+)?([A-Z_]+)=(.*)$", line)
        if m and m.group(1) in DEFAULTS:
            out[m.group(1)] = m.group(2).split(" #")[0].strip().strip("\"'")
    return out


def read_settings(env, path) -> dict:
    """DEFAULTS, then the root-only settings file, then the environment."""
    out = dict(DEFAULTS)
    try:
        st = os.stat(path)
        if trusted(st.st_uid, st.st_mode):
            out.update(parse_settings(Path(path).read_text(encoding="utf-8", errors="replace").splitlines()))
    except OSError:
        pass
    out.update({k: env[k] for k in DEFAULTS if env.get(k)})
    return out


def is_rotated_log(name: str) -> bool:
    return bool(ROTATED.search(name)) and not NOT_A_LOG.search(name)


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def parse_size(text: str) -> int | None:
    """'200M', '1.1G', '512K', '300' (bytes) → bytes; journalctl's units are 1024-based."""
    m = re.fullmatch(r"\s*([\d.]+)\s*([BKMGT]?)i?B?\s*", text or "", re.I)
    if not m:
        return None
    return int(float(m.group(1)) * 1024 ** "BKMGT".index((m.group(2) or "B").upper()))


def device_of(path: Path) -> int:
    """st_dev of path, or of its nearest existing parent (the archive may not exist yet)."""
    for p in [path, *path.parents]:
        try:
            return os.stat(p).st_dev
        except OSError:
            continue
    return -1


def open_files() -> set:
    """(dev, inode) of every file a process has open: those are still being written."""
    seen = set()
    for fd in Path("/proc").glob("[0-9]*/fd/*"):
        try:
            st = os.stat(fd)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            seen.add((st.st_dev, st.st_ino))
    return seen


def is_diag_log(name: str) -> bool:
    """A GitHub runner's diagnostic log: Runner_20261201-120000-utc.log, Worker_….log."""
    return name.endswith(".log") and not NOT_A_LOG.search(name)


def select(sources, archive_dir, days: int, now: float, in_use=frozenset(), is_log=is_rotated_log,
           recurse=True):
    """→ (picked [(path, lstat)], skipped [(path, reason)]). Reads only."""
    archive_dir = Path(os.path.abspath(archive_dir))
    archive_dev = device_of(archive_dir)
    picked, skipped = [], []
    for src in sources:
        src = Path(src)
        if str(src) == "/" or str(src).startswith("/storage"):
            skipped.append((src, "not a log folder"))
            continue
        try:
            st = os.lstat(src)
        except OSError:
            continue                                     # not on this machine
        if not stat.S_ISDIR(st.st_mode):
            continue
        if st.st_dev != archive_dev:
            skipped.append((src, "on another drive than the archive"))
            continue
        for top, dirs, files in os.walk(src):
            here = Path(top)
            keep = []
            for d in dirs:
                p = here / d
                try:
                    if d in SKIP_DIRS or p == archive_dir or os.lstat(p).st_dev != st.st_dev:
                        continue
                except OSError:
                    continue
                keep.append(d)
            dirs[:] = keep if recurse else []
            found = []
            for name in files:
                if not is_log(name):
                    continue
                try:
                    fst = os.lstat(here / name)
                except OSError:
                    continue
                if stat.S_ISREG(fst.st_mode):
                    found.append((here / name, fst))
            if not found:
                continue
            newest = max(found, key=lambda f: f[1].st_mtime)[0]
            for path, fst in found:
                if fst.st_mtime > now - max(days, 1) * DAY:
                    continue                             # not old enough (and never within a day)
                if path == newest:
                    skipped.append((path, "newest log in its folder"))
                elif (fst.st_dev, fst.st_ino) in in_use:
                    skipped.append((path, "a program still has it open"))
                else:
                    picked.append((path, fst))
    return picked, skipped


def archive_path(archive_dir, path: Path, mtime: float) -> Path:
    """<archive>/<YYYY-MM>/<path without the leading />.<YYYYmmdd-HHMMSS>.gz, never an existing one."""
    t = time.localtime(mtime)
    base = path.name[:-3] if path.name.endswith(".gz") else path.name
    folder = Path(archive_dir) / time.strftime("%Y-%m", t) / path.parent.relative_to(path.anchor)
    stem = f"{base}.{time.strftime('%Y%m%d-%H%M%S', t)}"
    dest, n = folder / f"{stem}.gz", 1
    while dest.exists():
        dest, n = folder / f"{stem}-{n}.gz", n + 1
    return dest


def archive_one(path: Path, fst: os.stat_result, dest: Path) -> int:
    """Gzip (or move, when already .gz) path to dest; → bytes freed. The source goes only once the
    copy is complete and the source didn't change meanwhile."""
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
    if path.name.endswith(".gz"):
        os.rename(path, dest)                            # same drive: a rename, frees nothing
        return 0
    part = dest.with_name(dest.name + ".part")
    try:
        with open(path, "rb") as fin, open(part, "xb") as raw, gzip.GzipFile(
                filename=path.name, mode="wb", fileobj=raw, mtime=int(fst.st_mtime)) as fout:
            shutil.copyfileobj(fin, fout, 1 << 20)
        now = os.lstat(path)
        if (now.st_size, now.st_mtime) != (fst.st_size, fst.st_mtime):
            raise OSError("changed while it was compressed")
        os.chmod(part, stat.S_IMODE(fst.st_mode))
        try:
            os.chown(part, fst.st_uid, fst.st_gid)
        except PermissionError:
            pass
        os.utime(part, (fst.st_atime, fst.st_mtime))
        os.rename(part, dest)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    os.unlink(path)
    return fst.st_size - os.stat(dest).st_size


def expired_archives(archive_dir, keep_days: int, now: float):
    """Archived logs older than keep_days (by the log's own time); none when keep_days is 0."""
    if keep_days <= 0 or not Path(archive_dir).is_dir():
        return []
    out = []
    for top, _dirs, files in os.walk(archive_dir):
        for name in files:
            p = Path(top) / name
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and name.endswith(".gz") and st.st_mtime < now - keep_days * DAY:
                out.append((p, st.st_size))
    return out


def remove_empty_dirs(root) -> None:
    for top, _dirs, _files in sorted(os.walk(root), key=lambda w: -len(w[0])):
        if Path(top) != Path(root):
            try:
                os.rmdir(top)
            except OSError:
                pass


def apt_cache_size(root=APT_CACHE) -> int:
    total = 0
    paths = list(Path(root, "archives").rglob("*.deb")) + list(Path(root).glob("*.bin"))
    for p in paths:
        try:
            total += os.lstat(p).st_size
        except OSError:
            pass
    return total


def journal_usage(run=subprocess.run) -> int | None:
    """'Archived and active journals take up 1.1G in the file system.' → bytes."""
    try:
        out = run(["journalctl", "--disk-usage"], capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"take up ([\d.]+\s*[BKMGT]?)", out or "")
    return parse_size(m.group(1)) if m else None


def on_sd(path, sd_dev: int) -> bool:
    """A real folder (no link anywhere in its path) on the SD card's own filesystem."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return (stat.S_ISDIR(st.st_mode) and st.st_dev == sd_dev
            and os.path.realpath(path) == os.path.abspath(path))


def pip_caches(sd_dev: int, now: float, in_use=frozenset()):
    """→ (deletable [(folder, bytes)], skipped [(folder, reason)]) for the PIP_CACHES folders. Reads only."""
    picked, skipped = [], []
    for folder in sorted({p for pattern in PIP_CACHES for p in glob.glob(pattern)}):
        if not on_sd(folder, sd_dev):
            skipped.append((Path(folder), "a link, or not on the SD card"))
            continue
        size, busy = 0, ""
        for top, _dirs, files in os.walk(folder):
            for name in files:
                try:
                    st = os.lstat(os.path.join(top, name))
                except OSError:
                    continue
                size += st.st_size
                if (st.st_dev, st.st_ino) in in_use:
                    busy = "a program has a file there open"
                elif st.st_mtime > now - 3600 and not busy:
                    busy = "used in the last hour"
        if busy:
            skipped.append((Path(folder), busy))
        elif size:
            picked.append((Path(folder), size))
    return picked, skipped


def old_crash_reports(sd_dev: int, now: float, in_use=frozenset()):
    """Files right in CRASH_DIR older than CRASH_DAYS, not open → [(path, bytes)]. Reads only."""
    if not on_sd(CRASH_DIR, sd_dev):
        return []
    out = []
    try:
        entries = list(os.scandir(CRASH_DIR))
    except OSError:
        return []
    for entry in entries:
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if (stat.S_ISREG(st.st_mode) and st.st_dev == sd_dev and st.st_mtime < now - CRASH_DAYS * DAY
                and (st.st_dev, st.st_ino) not in in_use):
            out.append((Path(entry.path), st.st_size))
    return sorted(out)


def biggest_files(root, skip=(), n: int = 3):
    """The n biggest files under root on root's own filesystem, biggest first → [(bytes, path)].
    Never enters another filesystem (drives, /proc …), a link or a folder in skip. Reads only."""
    root = os.path.abspath(root)
    try:
        root_dev = os.lstat(root).st_dev
    except OSError:
        return []
    skip = {os.path.abspath(p) for p in skip}
    heap, stack = [], [root]
    while stack:
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue
        for entry in entries:
            try:
                st = os.lstat(entry.path)
            except OSError:
                continue
            if st.st_dev != root_dev:
                continue
            if stat.S_ISDIR(st.st_mode):
                if entry.path not in skip:
                    stack.append(entry.path)
            elif stat.S_ISREG(st.st_mode):
                item = (st.st_size, entry.path)
                if len(heap) < n:
                    heapq.heappush(heap, item)
                elif item > heap[0]:
                    heapq.heapreplace(heap, item)
    return sorted(heap, reverse=True)


def short_path(path: str, limit: int = 40) -> str:
    """A long path as …/<last two parts>, for the one-line summary."""
    parts = Path(path).parts
    return path if len(path) <= limit or len(parts) <= 3 else "…/" + "/".join(parts[-2:])


def sd_free(path="/") -> int:
    s = os.statvfs(path)
    return s.f_bavail * s.f_frsize


def as_days(value: str, name: str) -> int:
    if value.strip().lower() in ("off", "no", "false"):
        return 0
    if not value.strip().isdigit():
        raise ValueError(f"{name}={value!r}: a whole number of days")
    return int(value)


def archive_all(picked, archive_dir, dry: bool):
    """Archive each picked log (or, in a dry run, say so) → (count, bytes freed, failures)."""
    moved = freed = failed = 0
    for path, fst in picked:
        dest = archive_path(archive_dir, path, fst.st_mtime)
        if dry:
            print(f"  would archive {path} ({human(fst.st_size)}) → {dest}")
            freed += 0 if path.name.endswith(".gz") else fst.st_size * 9 // 10   # logs gzip ~10:1
            moved += 1
            continue
        try:
            freed += archive_one(path, fst, dest)
            moved += 1
        except OSError as e:
            failed += 1
            print(f"  ✘ {path}: {e}")
    return moved, freed, failed


def is_off(value: str) -> bool:
    return value.strip().lower() in ("off", "no", "false", "0")


def main(argv=None, run=subprocess.run, now=None) -> int:
    ap = argparse.ArgumentParser(description="Free space on the SD card: old logs archived, caches cleared.")
    ap.add_argument("--dry-run", action="store_true", help="show what it would do, change nothing")
    args = ap.parse_args(argv)
    dry = args.dry_run
    cfg = read_settings(os.environ, SETTINGS_FILE)
    if cfg["SD_CLEANUP"].lower() in ("off", "no", "false", "0"):
        print("SD card clean-up: off (SD_CLEANUP=off)")
        return 0
    try:
        days = as_days(cfg["LOG_ARCHIVE_DAYS"], "LOG_ARCHIVE_DAYS")
        keep = as_days(cfg["LOG_ARCHIVE_KEEP_DAYS"], "LOG_ARCHIVE_KEEP_DAYS")
    except ValueError as e:
        print(f"✘ {e}")
        return 2
    cap_text = cfg["JOURNAL_MAX_SIZE"].strip()
    cap = None if cap_text.lower() in ("off", "no", "false", "0") else parse_size(cap_text)
    if cap is None and cap_text.lower() not in ("off", "no", "false", "0"):
        print(f"✘ JOURNAL_MAX_SIZE={cap_text!r}: a size like 200M or 1G, or off")
        return 2
    root = os.geteuid() == 0
    if not dry and not root:
        print("Run it with sudo (or --dry-run to only look): sudo python3 scripts/sd_cleanup.py")
        return 2
    now = time.time() if now is None else now
    archive_dir = Path(cfg["LOG_ARCHIVE_DIR"])
    would = "would " if dry else ""
    failed = 0
    free_before = sd_free()
    freed = {"logs": 0, "runner logs": 0, "journal": 0, "apt": 0, "caches": 0, "old archives": 0}
    in_use = open_files()
    sd_dev = device_of(Path(SD_ROOT))
    if dry:
        print("Dry run: nothing is changed." + ("" if root else " Not root: some folders can't be read."))

    # 1) old logs → archive
    if days:
        picked, skipped = select(cfg["LOG_ARCHIVE_SOURCES"].split(), archive_dir, days, now, in_use)
        moved, freed["logs"], bad = archive_all(picked, archive_dir, dry)
        failed += bad
        for path, why in skipped:
            if dry or why.startswith("on another drive"):
                print(f"  skipped {path}: {why}")
        print(f"Logs: {'would archive' if dry else 'archived'} {moved} rotated log(s) older than {days} days"
              f" into {archive_dir}")
    else:
        print("Logs: archiving off (LOG_ARCHIVE_DAYS=off)")

    # 1b) the GitHub runners' diagnostic logs (_diag/*.log), same archive and rules
    diag_dirs = [] if is_off(cfg["RUNNER_DIAG_DIRS"]) else cfg["RUNNER_DIAG_DIRS"].split()
    if days and diag_dirs:
        picked, skipped = select(diag_dirs, archive_dir, days, now, in_use, is_log=is_diag_log, recurse=False)
        moved, freed["runner logs"], bad = archive_all(picked, archive_dir, dry)
        failed += bad
        for path, why in skipped:
            if dry or why.startswith("on another drive"):
                print(f"  skipped {path}: {why}")
        print(f"Runner logs: {'would archive' if dry else 'archived'} {moved} diagnostic log(s) older than"
              f" {days} days")

    # 2) apt's download cache
    if shutil.which("apt-get"):
        before = apt_cache_size()
        if dry:
            freed["apt"] = before
        elif run(["apt-get", "clean"], capture_output=True, text=True).returncode == 0:
            freed["apt"] = max(0, before - apt_cache_size())
        else:
            failed += 1
            print("  ✘ apt-get clean failed")
        print(f"apt cache: {would}free {human(freed['apt'])}" if dry else f"apt cache: freed {human(freed['apt'])}")

    # 3) the journal, down to its cap (only archived journal files go; the active one stays)
    if cap is not None and shutil.which("journalctl"):
        before = journal_usage(run)
        if dry:
            freed["journal"] = max(0, (before or 0) - cap)
        elif run(["journalctl", f"--vacuum-size={cap}"], capture_output=True, text=True).returncode == 0:
            after = journal_usage(run)
            freed["journal"] = max(0, (before or 0) - (after or 0)) if before is not None else 0
        else:
            failed += 1
            print("  ✘ journalctl --vacuum-size failed")
        size = human(before) if before is not None else "?"
        print(f"Journal: {size}, cap {human(cap)}: {'would free up to' if dry else 'freed'} {human(freed['journal'])}")

    # 3b) leftovers that rebuild themselves: pip download caches, old crash reports
    if is_off(cfg["SD_CACHES"]):
        print("Caches: off (SD_CACHES=off)")
    else:
        caches, skipped = pip_caches(sd_dev, now, in_use)
        crashes = old_crash_reports(sd_dev, now, in_use)
        for path, why in skipped:
            print(f"  skipped {path}: {why}")
        found = [(p, n, "pip download cache") for p, n in caches]
        found += [(p, n, f"crash report older than {CRASH_DAYS} days") for p, n in crashes]
        for path, size, what in found:
            if dry:
                print(f"  would delete {path} ({human(size)}, {what})")
                freed["caches"] += size
                continue
            try:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
                freed["caches"] += size
            except OSError as e:
                failed += 1
                print(f"  ✘ {path}: {e}")
        print(f"Caches: {would}delete {len(caches)} pip cache(s) and {len(crashes)} old crash report(s)"
              f" ({human(freed['caches'])})")

    # 4) archived logs past their keep time
    old = expired_archives(archive_dir, keep, now)
    for path, size in old:
        if dry:
            print(f"  would delete {path} (archived log older than {keep} days)")
            freed["old archives"] += size
            continue
        try:
            path.unlink()
            freed["old archives"] += size
        except OSError as e:
            failed += 1
            print(f"  ✘ {path}: {e}")
    if old and not dry:
        remove_empty_dirs(archive_dir)
    if keep:
        print(f"Archive: {would}delete {len(old)} archived log(s) older than {keep} days")

    # 5) report only: what else is big on the SD card
    biggest = []
    if not is_off(cfg["SD_BIG_FILES"]):
        handled = [*BIG_FILES_SKIP, str(archive_dir), APT_CACHE, CRASH_DIR,
                   *[p for pattern in PIP_CACHES for p in glob.glob(pattern)]]
        biggest = biggest_files(SD_ROOT, handled)
        print("Biggest files on the SD card (report only, nothing deleted): "
              + (", ".join(f"{path} {human(size)}" for size, path in biggest) or "none found"))
    big = "; biggest: " + ", ".join(f"{short_path(path)} {human(size)}" for size, path in biggest) if biggest else ""

    total = sum(freed.values())
    parts = ", ".join(f"{k} {human(v)}" for k, v in freed.items() if v)
    if dry:
        print(f"SD card (dry run): would free about {human(total)}" + (f" ({parts})" if parts else "")
              + f"; {human(free_before)} free now" + big)
    else:
        print(f"SD card: freed {human(total)}" + (f" ({parts})" if parts else "")
              + f"; free {human(free_before)} → {human(sd_free())}" + big)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
