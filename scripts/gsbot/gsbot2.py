"""
DevOps Telegram Bot — Pi 4 edition
=================================================================
Runs on a Raspberry Pi 4.
Talks to:
  • Telegram (BotFather token)
  • Local Docker (subprocess `docker ...`)
  • Jackett (HTTP, via torrent2)
  • qBittorrent container (HTTP, via torrent2)

All secrets/hosts are configured by environment variables — nothing
sensitive is hardcoded. See the CONFIG section for the list.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timedelta

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

def _reload_dotenv() -> None:
    """Re-read .env into os.environ (overriding what we inherited).

    systemd loads .env only when the service starts. /fix → Restart re-execs
    the process, which keeps the old environment, so changed keys/passwords
    were ignored until a full `systemctl restart`. Must run before the other
    modules are imported, because they read their settings at import time."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                if key.startswith("export "):
                    key = key[len("export "):].strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                if key:
                    os.environ[key] = val
    except OSError:
        pass  # no .env next to the script: keep the inherited environment


_reload_dotenv()

if __name__ == "__main__":
    import rescue
    rescue.guard()       # 🛟 a crash while the bot starts opens rescue mode: /fix still answers

import features
features.apply_env()     # 🎛 /features: switches of the features you turned off, over .env (before the modules read them)

import fixer
fixer.install()          # capture every print for /fix → 📜 Live log
import torrent2 as torrent
import watchlist as watch
import downloads_view as dview
import media_host
import ready_watch
import statefile
import owner_gate

try:
    import alert_log as _alert_log
except Exception:  # noqa: BLE001 — the history is optional, alerts are not
    _alert_log = None


# =============================================================
# 🔑 CONFIG (env vars; safe defaults where possible)
# =============================================================
def _env(name: str, default: str = "") -> str:
    v = os.environ.get(name, default)
    return v.strip() if isinstance(v, str) else v


TOKEN            = _env("TELEGRAM_BOT_TOKEN", "")
ALLOWED_USER_ID  = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")

PLEX_CONTAINER   = _env("PLEX_CONTAINER", "plex")
# Plex up/down: one `docker inspect` per check. 30 s is quick enough for an alert, and the
# autodiag job checks every container each minute too.
PLEX_CHECK_INTERVAL = int(_env("PLEX_CHECK_INTERVAL", "30") or "30")
# Seconds Plex may be down before "🔴 Plex stopped" goes out: a recreate (deploy, update) takes
# seconds, and is reported as "♻️ recreated" instead. 0 = alert at the first check that sees it down.
PLEX_DOWN_GRACE = int(_env("PLEX_DOWN_GRACE", "120") or "120")
CHECK_INTERVAL      = int(_env("ALERT_CHECK_INTERVAL", "60"))
# New-video scan: a `find` over the whole library, which on a mergerfs pool costs real CPU
# (every file is a FUSE call). New videos are only announced after VIDEO_GROUP_QUIET_SECONDS
# (10 min) of quiet anyway, so scanning every 5 minutes instead of every minute changes little.
VIDEO_CHECK_INTERVAL = int(_env("VIDEO_CHECK_INTERVAL", "300") or "300")

# Paths watched
def _split_paths(s: str) -> list[str]:
    return [p.strip() for p in s.split(",") if p.strip()]

VIDEO_PATHS         = _split_paths(_env("VIDEO_PATHS", "/storage/movies,/storage/shows"))
TOP_FOLDERS_PATHS   = _split_paths(_env("TOP_FOLDERS_PATHS", "/,/storage/movies,/storage/shows"))

RECENT_ALERTS_FILE  = _env("RECENT_ALERTS_FILE",  "recent_alerts.json")
SNOOZE_FILE         = _env("SNOOZE_FILE",         "snooze.json")
SUBSCRIBERS_FILE    = _env("SUBSCRIBERS_FILE",    "subscribers.json")
ALERT_STATE_FILE    = _env("ALERT_STATE_FILE",    "alert_state.json")
MOUNT_SNAPSHOT_FILE = _env("MOUNT_SNAPSHOT_FILE", "mount_snapshot.json")
VIDEO_SNAPSHOT_FILE = _env("VIDEO_SNAPSHOT_FILE", "video_snapshot.json")

RECENT_ALERTS_MAX     = 30
MOUNT_ROOTS           = ("/", "/mnt", "/storage")
VIDEO_EXTS            = (".mkv", ".mp4")
VIDEO_SETTLE_SECONDS  = 30
VIDEO_BATCH_THRESHOLD = 5
DISK_THRESHOLDS       = [85, 90, 95]
DISK_EMERGENCY        = 98
# the emergency alert is sent when a disk reaches DISK_EMERGENCY, then again every this many
# hours while it stays there (0 = only once), not every check
DISK_EMERGENCY_REPEAT_HOURS = float(_env("DISK_EMERGENCY_REPEAT_HOURS", "6") or "6")


ALERT_TYPES = {
    "disk_full":      {"label": "💽 Disk almost full",    "default": False},
    "mount_missing":  {"label": "📂 Mount disappears",    "default": False},
    "mount_readonly": {"label": "🔒 Mount went read-only","default": False},
    "plex_down":      {"label": "🔴 Plex stopped",        "default": False},
    "plex_up":        {"label": "🟢 Plex started",        "default": False},
    "new_video":      {"label": "🎬 New video added",     "default": False},
    # Hermes (hermes.py) jumps in and investigates; on by default, needs HERMES_URL
    "hermes_crash":   {"label": "🤖 Hermes: crashes",     "default": True},
    "hermes_storage": {"label": "🤖 Hermes: storage",     "default": True},
    "hermes_load":    {"label": "🤖 Hermes: CPU/RAM/heat","default": True},
    "hermes_stream":  {"label": "🤖 Hermes: streaming/VPN","default": True},
    "hermes_media":   {"label": "🤖 Hermes: media naming", "default": True},
    "hermes_replace": {"label": "🤖 Hermes replaces plain alerts", "default": True},
    "deploy_news": {"label": "🚀 Deploy summary (what's new)", "default": True},
    # availability_alerts.py: a service stops answering / is back (on by default)
    "service_down": {"label": "🚦 Service down / back", "default": True},
    "pc_down":      {"label": "🖥 PC down / back",      "default": True},
}

SAFE_COMMANDS = {
    "disk":          "df -hT | grep -vE '^tmpfs|^devtmpfs|^overlay|^Filesystem'",
    "memory":        "free -b",
    "uptime":        "uptime -p; uptime -s",
    "cpu":           "top -bn1 | head -15",
    "mounts_raw":    "findmnt -rn --output TARGET,SOURCE,FSTYPE,OPTIONS,SIZE,USED,AVAIL,USE%",
    "mount_health":  media_host.wrap("findmnt --verify 2>&1; echo '---READ-ONLY MOUNTS---'; mount | grep -E '\\(ro[, ]' || echo 'None'"),
    "docker_ps_raw": "docker ps -a --format '{{.Names}}|{{.Status}}|{{.Image}}|{{.Ports}}'",
    "docker_restart_plex": f"{media_host.docker_sh(PLEX_CONTAINER)} restart {PLEX_CONTAINER}",
    "logs_plex":     f"{media_host.docker_sh(PLEX_CONTAINER)} logs --tail 50 {PLEX_CONTAINER} 2>&1",
}

LABELS = {
    "disk":          "💽 Disk",
    "memory":        "🧠 Memory",
    "uptime":        "⏱ Uptime",
    "cpu":           "🔥 CPU",
    "mounts":        "📂 Mounts",
    "mount_health":  "🩺 Mount Health",
    "docker_ps":     "🐳 Docker PS",
    "docker_restart_plex": "♻️ Restart Plex",
    "logs_plex":     "📜 Plex Logs",
    "services":      "🚦 Services",
    "top_procs":     "📈 Top Processes",
    "temps":         "🌡 Temperatures",
    "downloads":     "⬇️ Downloads",
    "watchlist":     "🔭 Followed Shows",
    "recent":        "📜 Recent Alerts",
}

DANGEROUS = {"docker_restart_plex"}

FS_ICONS = {
    "ext4": "🟦", "ext3": "🟦", "ext2": "🟦",
    "btrfs": "🟧", "xfs": "🟪", "zfs": "🟫",
    "nfs": "🌐", "nfs4": "🌐", "cifs": "🌐", "smbfs": "🌐",
    "vfat": "💾", "exfat": "💾", "ntfs": "💾",
    "fuse.mergerfs": "🧩", "mergerfs": "🧩",
}

# /help: same sections as /menu (menu.py SECTIONS). Each section's commands sit in an expandable
# quote, so the help opens short and you tap a section to read it. Keep it to one Telegram message.
HELP_TEXT = (
    "❓ <b>Help</b>\n"
    "<i>Every command is also a button: /menu. Tap a section to open it.</i>\n\n"
    "<b>⬇️ Get media</b>\n"
    "<blockquote expandable>"
    "/dl &lt;name&gt; — search and download; for a show, pick a season. 🔐 marks private indexer results\n"
    "/ab &lt;title&gt; — audiobook\n"
    "/magnet &lt;link&gt; — add a magnet (or just paste the link)\n"
    "/discover — new and trending titles you don't have, by genre\n"
    "/tonight — pick a vibe, get well-rated picks\n"
    "/plexwl — your Plex watchlist downloads itself\n"
    "/downloads — Pi and offsite box downloads, Sonarr/Radarr grabs\n"
    "/uploads — what's being copied from the offsite box right now, per file, live\n"
    "/rename — episode naming and auto-rename\n"
    "/trackers — private indexer logins\n"
    "/freeleech [name] — PrivIndex freeleech (downloads don't count against your ratio)\n"
    "/hunt — popular PrivIndex freeleech to seed on the offsite box: free upload for your ratio\n"
    "/ratio — your private indexer ratio: the account's (from the tracker) and the offsite box's share\n"
    "/trtest — check Jackett, qBittorrent and the offsite box"
    "</blockquote>\n"
    "<b>📺 Watch</b>\n"
    "<blockquote expandable>"
    "/watchlist — followed shows · /follow &lt;show&gt; · /unfollow &lt;show&gt; · /checknow\n"
    "/stream — who's watching; downloads slow down meanwhile\n"
    "/mediacheck — Plex or Jellyfin not showing new files?\n"
    "/watchsync — copy watched + resume points between Plex and Jellyfin now\n"
    "/librarysort — puts downloads from outside the bot into Movies/Shows\n"
    "/brokenfiles — videos Plex and Jellyfin can't read\n"
    "/clean — duplicate videos, junk files, public offsite box torrents, PrivIndex stats\n"
    "/avprofile — your TV + sound system · /avsetup — set it up with AI"
    "</blockquote>\n"
    "<b>🛡 VPN &amp; network</b>\n"
    "<blockquote expandable>"
    "/vpn — VPN status, reconnect · /vpn &lt;country&gt; to switch\n"
    "/dns — is Pi-hole answering and blocking?\n"
    "/speedtest — home line and VPN · device: phone/TV · offsite box: number link"
    "</blockquote>\n"
    "<b>🍓 Pi health</b>\n"
    "<blockquote expandable>"
    "/status — the Pi, and is every service it uses up · /docker — every container: log, errors, restart (/logs too) · /diag\n"
    "/services — every service checked now: containers, apps, PC, offsite box, internet\n"
    "/mounts · /temps · /top — typed only: Status already shows the first two\n"
    "/fix — errors, log, update, retry a deploy, restart, rollback · /fix &lt;what broke&gt; files a bug\n"
    "/whatsnew — what the last update brought\n"
    "/updates — safe container updates · /schedule — part-time containers\n"
    "/keys — every key and token, never the values · /apilogs — API calls and errors\n"
    "/ghr — your self-hosted GitHub runners: online, last run, failed step log\n"
    "/uplink — router, internet, tunnel: state now, past incidents\n"
    "/whatsapp — the WhatsApp bot: connected?, restarts, restart, logs\n"
    "/features — switch parts of the bot (offsite box, PrivIndex, Hermes…) and CI settings on or off, pause CI on a machine\n"
    "/steps — sudo steps on the Pi that a merge needs: run each with one tap"
    "</blockquote>\n"
    "<b>🤖 Local AI &amp; Hermes</b>\n"
    "<blockquote expandable>"
    "/ai &lt;question&gt; — free local AI on your PC · status · wake · new · model\n"
    "/hermes &lt;problem&gt; — IT agent on your PC, asks ✅/❌ before any fix\n"
    "/hermes jobs · status · stop · note &lt;text&gt; · improve\n"
    "/pc — PC status, switch OS, restart, shut down\n"
    "/ai or /hermes alone turns on chat mode · /exit leaves it"
    "</blockquote>\n"
    "<b>🟠 Claude &amp; Codex</b>\n"
    "<blockquote expandable>"
    "/claude &lt;task&gt; (/cl) — Claude Code on the Pi · new · stop · status · sessions · log\n"
    "/codex &lt;task&gt; (/co) — OpenAI Codex on the Pi · new · stop · status · log\n"
    "/claude or /co alone turns chat mode on/off\n"
    "/btw &lt;question&gt; — side question while Claude works\n"
    "/usage — Claude + Codex usage and plan limits"
    "</blockquote>\n"
    "<b>🔔 Alerts &amp; help</b>\n"
    "<blockquote expandable>"
    "/alerts — choose alerts, see history · /snooze · /recent\n"
    "/help — this list · /demo — show the bot with made-up data"
    "</blockquote>"
)


# =============================================================
# 🛠 UTILITIES
# =============================================================
CMD_TIMEOUT = int(_env("CMD_TIMEOUT", "30") or "30")


def run_command(cmd: str, timeout: int | None = None) -> str:
    """Run a shell command, with a time limit.

    A missing USB drive or a dead mergerfs pool can make df / findmnt / find hang
    forever. Without a limit that froze the whole bot, exactly when it should be
    telling you a drive is gone. On timeout the command (and everything it
    started) is killed, and the output so far comes back with a [TIMEOUT] note."""
    timeout = timeout or CMD_TIMEOUT
    try:
        p = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, errors="replace", start_new_session=True)
    except Exception as e:
        return f"[ERROR] {e}"
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, 9)
        except Exception:
            pass
        try:   # a process stuck on a dead drive may not even die: don't wait for it
            out, _ = p.communicate(timeout=2)
        except Exception:
            out = ""
        print(f"[cmd] timeout after {timeout}s: {cmd[:120]}")
        return (out or "").rstrip("\n") + f"\n[TIMEOUT] no answer after {timeout}s (a drive not responding?)"
    except Exception as e:
        return f"[ERROR] {e}"
    return (out or "")[:-1] if (out or "").endswith("\n") else (out or "")


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    """Write to a temp file, then swap it in: a power cut mid-write leaves the old file whole
    (a half-written one reads back as empty, e.g. every alert setting gone). Skipped when the
    file already holds exactly this (most alert rounds change nothing: statefile.py)."""
    try:
        statefile.write_json(path, data, indent=2, fsync=True)
    except Exception as e:
        print(f"[save_json] {path}: {e}")


def now_str(): return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
def now_ts():  return int(time.time())


# =============================================================
# 🐞 DEBUG MODE  (toggled by --debug=true on the CLI, or GSBOT_DEBUG env)
# =============================================================
DEBUG: bool = os.environ.get("GSBOT_DEBUG", "").lower() in ("1", "true", "yes", "on")


def dbg(tag: str, msg: str) -> None:
    """Print a debug line if DEBUG is on. Tag groups related messages."""
    if DEBUG:
        ts = datetime.now().strftime("%H:%M:%S")
        print(f"[{ts}] [DBG:{tag}] {msg}", flush=True)


def set_debug(on: bool) -> None:
    """Toggle debug at runtime and propagate to torrent2 via env."""
    global DEBUG
    DEBUG = bool(on)
    os.environ["GSBOT_DEBUG"] = "1" if DEBUG else ""


def is_relevant_mount(target: str) -> bool:
    if target in ("/", "/mnt", "/storage"):
        return True
    return target.startswith("/mnt/") or target.startswith("/storage/")


def human_bytes(n):
    try:
        n = float(n)
    except Exception:
        return str(n)
    for unit in ["B", "K", "M", "G", "T", "P"]:
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}E"


def progress_bar(percent: float, width: int = 12) -> str:
    percent = max(0, min(100, percent))
    filled = int(round(width * percent / 100))
    return "▰" * filled + "▱" * (width - filled)


def usage_emoji(percent: float) -> str:
    if percent >= 90: return "🔴"
    if percent >= 75: return "🟠"
    if percent >= 50: return "🟡"
    return "🟢"


def fmt_duration(seconds: int) -> str:
    if seconds < 60: return f"{seconds}s"
    m, s = divmod(seconds, 60)
    if m < 60: return f"{m}m {s}s"
    h, m = divmod(m, 60)
    if h < 24: return f"{h}h {m}m"
    d, h = divmod(h, 24)
    return f"{d}d {h}h"


# =============================================================
# 📂 MOUNT COLLECTOR — real drives once + each mergerfs path once
#
# The kernel mount table is noisy: a mergerfs pool can be mounted on top
# of itself (stacked), bind-mounted or propagated to other paths, and a
# drive can appear again under several paths via bind mounts. The views
# only want:
#   • 💽 every real drive / partition ONCE (grouped by block device), and
#   • 🧩 every mergerfs pool path ONCE (stacked copies + binds collapsed),
#     with the drives that back it.
# =============================================================
_MOUNT_COLS = "TARGET,SOURCE,FSTYPE,OPTIONS,SIZE,USED,AVAIL,MAJ:MIN"
_POOL_FSTYPES = ("fuse.mergerfs", "mergerfs", "fuse.mergerfs2")
_SKIP_FSTYPES = {"tmpfs", "devtmpfs", "overlay", "squashfs", "proc", "sysfs",
                 "cgroup", "cgroup2", "autofs", "nsfs", "ramfs", "devpts"}
_NET_FSTYPES = {"nfs", "nfs4", "cifs", "smbfs", "smb3", "fuse.sshfs", "fuse.rclone"}


def _findmnt_rows() -> list[dict]:
    raw = run_command(media_host.wrap(f"findmnt -J -l -b -o {_MOUNT_COLS} 2>/dev/null"))
    try:
        return json.loads(raw).get("filesystems", []) or []
    except Exception:
        return []


def _bind_root(source: str) -> str:
    # findmnt shows bind mounts as "/dev/sda1[/sub/dir]"
    m = re.match(r"^(.*?)\[(.*)\]$", source or "")
    return m.group(1) if m else (source or "")


def _bind_sub(source: str) -> str:
    m = re.match(r"^.*?\[(.*)\]$", source or "")
    return m.group(1) if m else ""


def _pool_branches(target: str, source: str) -> list[str]:
    """mergerfs branch list. Uses the mount source when it is the branch list
    ("/mnt/a:/mnt/b"); otherwise (fsname=mergerfs etc.) asks mergerfs itself
    via the user.mergerfs.srcmounts xattr on its control file."""
    if ":" in source or source.startswith("/"):
        return [b for b in source.split(":") if b]
    try:
        raw = os.getxattr(os.path.join(target, ".mergerfs"), "user.mergerfs.srcmounts")
        return [b for b in raw.decode(errors="replace").split(":") if b]
    except Exception:
        return []


def _is_pool(fstype: str) -> bool:
    return fstype in _POOL_FSTYPES or "mergerfs" in fstype


def _path_depth_key(p: str) -> tuple:
    return (p.count("/"), len(p), p)


def collect_mounts() -> list[dict]:
    """One dict per real drive and one per mergerfs path:
    {kind: "drive"|"pool", target, others, source, fstype, ro, size, used,
     avail, pct, stacked, branches, hidden}
      • drive: grouped by block device / network share — the same disk
        bind-mounted elsewhere is listed once, extra paths in `others`.
      • pool:  one per distinct mergerfs mount path; stacked copies on the
        same path collapse into one (`stacked` = how many), and pools that
        are just binds of another pool (same device id) fold into it.
    `hidden` (on the first item) counts the mount-table rows folded away."""
    rows = [r for r in _findmnt_rows()
            if is_relevant_mount(r.get("target") or "")
            and (r.get("fstype") or "") not in _SKIP_FSTYPES]
    total_rows = len(rows)

    # 1) collapse stacked mounts: the last row on a path is the visible one
    by_target: dict[str, dict] = {}
    stack: dict[str, int] = {}
    for r in rows:
        t = r["target"]
        stack[t] = stack.get(t, 0) + 1
        by_target[t] = r

    groups: dict[tuple, dict] = {}
    for t, r in by_target.items():
        src = r.get("source") or ""
        fstype = r.get("fstype") or "?"
        root = _bind_root(src)
        size = int(r.get("size") or 0)
        if _is_pool(fstype):
            kind = "pool"
            # binds of a pool share its device id; stacked/different pools don't
            # (older findmnt without MAJ:MIN → group by branch list + size)
            key = ("pool", r["maj:min"]) if r.get("maj:min") else ("pool", root, size)
        elif root.startswith("/dev/") or fstype in _NET_FSTYPES or ":" in root or root.startswith("//"):
            kind = "drive"
            key = ("drive", root)
        else:
            kind = "drive"
            key = ("other", root, fstype, r.get("maj:min") or "")
        used = int(r.get("used") or 0)
        g = groups.get(key)
        if g is None:
            opts = r.get("options") or ""
            g = groups[key] = {
                "kind": kind, "paths": [], "bind_paths": set(), "source": root,
                "fstype": fstype, "ro": opts == "ro" or opts.startswith("ro,"),
                "size": size, "used": used, "avail": int(r.get("avail") or 0),
                "pct": (used / size * 100) if size else 0.0, "stacked": 1,
                "branches": _pool_branches(t, root) if kind == "pool" else [],
            }
        g["paths"].append(t)
        if _bind_sub(src):
            g["bind_paths"].add(t)
        g["stacked"] = max(g["stacked"], stack[t])

    out = []
    for g in groups.values():
        paths = g.pop("paths")
        binds = g.pop("bind_paths")
        # main path: prefer the real (non-bind) mount, then the shortest path
        paths.sort(key=lambda p: (p in binds, ) + _path_depth_key(p))
        g["target"], g["others"] = paths[0], sorted(paths[1:], key=_path_depth_key)
        out.append(g)

    # Drives that back a pool: note it on both sides.
    drives = [g for g in out if g["kind"] == "drive"]
    for pool in (g for g in out if g["kind"] == "pool"):
        backing = []
        for b in pool["branches"]:
            b_clean = b.rstrip("=").split("=")[0].rstrip("/") or "/"
            best = None
            for d in drives:
                for dp in [d["target"]] + d["others"]:
                    if (b_clean == dp or b_clean.startswith(dp.rstrip("/") + "/")) and \
                            (best is None or len(dp) > len(best[1])):
                        best = (d, dp)
            if best:
                backing.append(best[0]["target"])
                best[0].setdefault("pools", []).append(pool["target"])
        pool["backing"] = list(dict.fromkeys(backing))

    out.sort(key=lambda g: (g["kind"] != "drive", g["target"] != "/", g["target"]))
    if out:
        out[0]["hidden"] = total_rows - len(out)
    return out


def _hb_short(n: int) -> str:
    return human_bytes(n).replace(".0", "")


def _short_dev(src: str) -> str:
    return src.replace("/dev/disk/by-uuid/", "uuid:")[:60]


# =============================================================
# 🎨 PRETTY FORMATTERS — DETAIL VIEWS
# =============================================================
def fmt_mounts() -> str:
    mounts = collect_mounts()
    if not mounts:
        return "📂 <b>Mounts</b>\n\n<i>No matching mounts found.</i>"
    drives = [g for g in mounts if g["kind"] == "drive"]
    pools = [g for g in mounts if g["kind"] == "pool"]

    def usage(g):
        return (f"{usage_emoji(g['pct'])} {progress_bar(g['pct'])} {g['pct']:.0f}%  "
                f"<i>{_hb_short(g['used'])} / {_hb_short(g['size'])} · {_hb_short(g['avail'])} free</i>")

    out = ["📂 <b>Mounts</b>"]
    if drives:
        out.append(f"\n💽 <b>Drives</b> ({len(drives)})")
        for g in drives:
            icon = FS_ICONS.get(g["fstype"], "💽")
            ro = "  🔒 <b>read-only</b>" if g["ro"] else ""
            lines = [f"{icon} <b>{html.escape(g['target'])}</b>  "
                     f"<code>{html.escape(_short_dev(g['source']))}</code> · "
                     f"<code>{html.escape(g['fstype'])}</code>{ro}",
                     f"   {usage(g)}"]
            if g.get("pools"):
                names = ", ".join(p.rsplit("/", 1)[-1] or p for p in dict.fromkeys(g["pools"]))
                lines.append(f"   🧩 part of: {html.escape(names)}")
            if g["others"]:
                lines.append(f"   ↪ also at: <code>{html.escape(', '.join(g['others'][:3]))}</code>"
                             + (f" +{len(g['others']) - 3}" if len(g["others"]) > 3 else ""))
            out.append("\n".join(lines))
    if pools:
        out.append(f"\n🧩 <b>mergerfs pools</b> ({len(pools)})")
        for g in pools:
            ro = "  🔒 <b>read-only</b>" if g["ro"] else ""
            backing = g.get("backing") or []
            if backing:
                src = ", ".join(b.rsplit("/", 1)[-1] for b in backing)
            elif g["branches"]:
                src = ", ".join(g["branches"][:4]) + (" …" if len(g["branches"]) > 4 else "")
            else:
                src = ""
            lines = [f"🧩 <b>{html.escape(g['target'])}</b>{ro}", f"   {usage(g)}"]
            if src:
                lines.append(f"   💽 on: {html.escape(src)}")
            if g["others"]:
                lines.append(f"   ↪ also at: <code>{html.escape(', '.join(g['others'][:3]))}</code>")
            if g["stacked"] > 1:
                lines.append(f"   ⚠️ mounted {g['stacked']}× on this path")
            out.append("\n".join(lines))
    hidden = mounts[0].get("hidden", 0)
    if hidden > 0:
        out.append(f"\n<i>{hidden} duplicate mount-table entr{'y' if hidden == 1 else 'ies'} "
                   "(stacked / bind mounts) folded in.</i>")
    if any(g["stacked"] > 1 for g in pools):
        out.append("<i>💡 A pool mounted N× was started again without unmounting. "
                   "<code>sudo umount</code> the path until it's mounted once, and make "
                   "sure only one fstab/systemd entry mounts it.</i>")
    return "\n".join(out)


def fmt_disk() -> str:
    mounts = collect_mounts()
    if not mounts:
        return "💽 <b>Disk Usage</b>\n\n<i>No matching filesystems.</i>"
    cards = []
    for kind, title in (("drive", "💽 <b>Drives</b>"), ("pool", "🧩 <b>mergerfs pools</b>")):
        part = [g for g in mounts if g["kind"] == kind and g["size"]]
        if not part:
            continue
        cards.append(title)
        for g in part:
            icon = "🧩" if kind == "pool" else FS_ICONS.get(g["fstype"], "💽")
            cards.append(
                f"{icon} <b>{html.escape(g['target'])}</b>  <code>{html.escape(g['fstype'])}</code>\n"
                f"   {usage_emoji(g['pct'])} {progress_bar(g['pct'])} {g['pct']:.0f}%\n"
                f"   {_hb_short(g['used'])} used · {_hb_short(g['avail'])} free · {_hb_short(g['size'])} total"
            )
    return "💽 <b>Disk Usage</b>\n\n" + "\n\n".join(cards)


def fmt_memory() -> str:
    raw = run_command(SAFE_COMMANDS["memory"])
    lines = raw.splitlines()
    out = ["🧠 <b>Memory</b>"]
    for line in lines[1:]:
        cols = line.split()
        if not cols:
            continue
        label = cols[0].rstrip(":")
        if label.lower() not in ("mem", "swap"):
            continue
        try:
            total = int(cols[1]); used = int(cols[2]); free = int(cols[3])
        except (ValueError, IndexError):
            continue
        pct = (used / total * 100) if total else 0
        icon = "🧠" if label.lower() == "mem" else "💱"
        out.append(
            f"{icon} <b>{label}</b>\n"
            f"   {usage_emoji(pct)} {progress_bar(pct)} {pct:.1f}%\n"
            f"   {human_bytes(used)} used · {human_bytes(free)} free · {human_bytes(total)} total"
        )
    return "\n\n".join(out)


def fmt_uptime() -> str:
    raw = run_command(SAFE_COMMANDS["uptime"])
    lines = raw.splitlines()
    pretty = lines[0] if lines else "?"
    since = lines[1] if len(lines) > 1 else "?"
    full = run_command("uptime")
    load = full.split("load average:")[-1].strip() if "load average" in full else "?"
    return (
        f"⏱ <b>Uptime</b>\n\n"
        f"🟢 {html.escape(pretty)}\n"
        f"📅 Since: <code>{html.escape(since)}</code>\n"
        f"📊 Load avg: <code>{html.escape(load)}</code>"
    )


def docker_ps_all(fmt: str) -> str:
    """`docker ps -a --format fmt` on the Pi and, when set, the media PC, as one listing."""
    out = []
    for _label, argv in media_host.hosts():
        out.append(run_command(" ".join(argv) + f" ps -a --format '{fmt}'"))
    return "\n".join(o for o in out if o.strip())


def fmt_docker_ps() -> str:
    raw = docker_ps_all("{{.Names}}|{{.Status}}|{{.Image}}|{{.Ports}}")
    if not raw.strip() or "Cannot connect" in raw:
        return f"🐳 <b>Docker</b>\n\n<i>{html.escape(raw or 'No containers')}</i>"
    rows = []
    for line in raw.splitlines():
        parts = line.split("|")
        if len(parts) < 2:
            continue
        name, status = parts[0], parts[1]
        image = parts[2] if len(parts) > 2 else ""
        emoji = "🟢" if status.lower().startswith("up") else "🔴"
        rows.append(
            f"{emoji} <b>{html.escape(name)}</b>\n"
            f"   ├ {html.escape(status)}\n"
            f"   └ <code>{html.escape(image)}</code>"
        )
    if not rows:
        return "🐳 <b>Docker</b>\n\n<i>No containers</i>"
    return "🐳 <b>Docker Containers</b>\n\n" + "\n\n".join(rows)


def fmt_mount_health() -> str:
    raw = run_command(SAFE_COMMANDS["mount_health"])
    sections = raw.split("---READ-ONLY MOUNTS---")
    verify = sections[0].strip()
    ro = sections[1].strip() if len(sections) > 1 else "None"
    verify_filtered = []
    for line in verify.splitlines():
        if any(p in line for p in MOUNT_ROOTS) or "Success" in line or "warnings" in line.lower():
            verify_filtered.append(line)
    if not verify_filtered:
        verify_filtered = ["✅ No issues reported"]
    return (
        "🩺 <b>Mount Health</b>\n\n"
        "<b>Verification:</b>\n"
        f"<pre>{html.escape(chr(10).join(verify_filtered))}</pre>\n"
        "<b>Read-only mounts:</b>\n"
        f"<pre>{html.escape(ro)}</pre>"
    )


def list_containers() -> list:
    out = []
    for host, argv in media_host.hosts():
        raw = run_command(" ".join(argv) + " ps -a --format '{{.Names}}|{{.Status}}|{{.Image}}|{{.RunningFor}}'")
        host_id = "media" if host == "media PC" else "pi"
        for line in raw.splitlines():
            parts = line.split("|")
            if len(parts) < 2:
                continue
            out.append({
                "name": parts[0],
                "host": host,
                "host_id": host_id,
                "status": parts[1],
                "image": parts[2] if len(parts) > 2 else "",
                "for": parts[3] if len(parts) > 3 else "",
                "up": parts[1].lower().startswith("up"),
            })
    return out


def fmt_services() -> str:
    """/services: is every service the bot uses up right now (availability.py)."""
    import availability
    results, left_out = availability.check_all(list_containers(), media_host.remote())
    return availability.render_full(results, left_out)


def fmt_downloads() -> str:
    """Static (non-live) Running view — the interactive/live views live in
    downloads_view.py."""
    return dview.render_static()


def fmt_top_procs() -> str:
    """Live per-app CPU/RAM in plain words (top_view.py). ps %CPU is an average since
    each process started, so a container that was busy earlier kept looking busy."""
    try:
        import top_view
        return top_view.render()
    except Exception as e:  # noqa: BLE001 — fall back to the old ps view
        print(f"[top] live view failed, using ps: {e!r}")
    cpu_raw = run_command("ps -eo pid,comm,%cpu,%mem --sort=-%cpu | head -n 6")
    mem_raw = run_command("ps -eo pid,comm,%cpu,%mem --sort=-%mem | head -n 6")

    def render_block(title, raw):
        lines = raw.splitlines()[1:]
        rows = []
        for ln in lines:
            cols = ln.split(None, 3)
            if len(cols) < 4: continue
            pid, comm, pcpu, pmem = cols
            rows.append(f"   <code>{pid:>6}</code> <b>{html.escape(comm)[:18]:<18}</b> CPU {pcpu:>5}%  MEM {pmem:>5}%")
        return f"<b>{title}</b>\n" + ("\n".join(rows) if rows else "<i>(no data)</i>")

    return ("📈 <b>Top Processes</b>\n\n"
            + render_block("🔥 By CPU", cpu_raw)
            + "\n\n"
            + render_block("🧠 By Memory", mem_raw))


def fmt_temps() -> str:
    sources = []
    raw = run_command(
        "for z in /sys/class/thermal/thermal_zone*; do "
        "[ -f $z/temp ] && echo \"$(cat $z/type 2>/dev/null):$(cat $z/temp 2>/dev/null)\"; done"
    )
    for line in raw.splitlines():
        if ":" not in line: continue
        try:
            name, milli = line.split(":", 1)
            t = int(milli) / 1000
            sources.append((name.strip() or "thermal", t))
        except Exception:
            pass

    sensors_raw = run_command("which sensors && sensors 2>/dev/null || true")
    if "sensors" in sensors_raw and "Adapter" in sensors_raw:
        for line in sensors_raw.splitlines():
            m = re.search(r"^([\w\d ]+):\s+\+?([\d.]+)°C", line)
            if m:
                sources.append((m.group(1).strip(), float(m.group(2))))

    if not sources:
        return "🌡 <b>Temperatures</b>\n\n<i>No temperature sensors found.</i>"

    rows = []
    for name, t in sources:
        if t >= 80:   icon = "🔴"
        elif t >= 70: icon = "🟠"
        elif t >= 60: icon = "🟡"
        else:         icon = "🟢"
        rows.append(f"{icon} <b>{html.escape(name)}</b>: <code>{t:.1f}°C</code>")
    return "🌡 <b>Temperatures</b>\n\n" + "\n".join(rows)


def fmt_top_folders(path: str) -> str:
    media = path.startswith(("/storage", "/mnt"))   # the media drives; "/" is this Pi
    if not (media_host.isdir(path) if media else os.path.isdir(path)):
        return f"💾 <b>Top folders in {html.escape(path)}</b>\n\n<i>Path not accessible.</i>"
    cmd = f"du -sh {path}/* 2>/dev/null | sort -h | tail -n 15"
    raw = run_command(media_host.wrap(cmd) if media else cmd)
    if not raw.strip():
        return f"💾 <b>Top folders in {html.escape(path)}</b>\n\n<i>(empty or permission denied)</i>"
    rows = []
    for ln in reversed(raw.splitlines()):
        parts = ln.split(None, 1)
        if len(parts) < 2: continue
        size, name = parts
        rows.append(f"📁 <code>{size:>7}</code>  <b>{html.escape(os.path.basename(name))}</b>")
    return f"💾 <b>Top folders in</b> <code>{html.escape(path)}</code>\n\n" + "\n".join(rows)


# =============================================================
# 🎯 COMPACT FORMATTERS — used by /status only
# =============================================================
def fmt_uptime_compact() -> str:
    raw = run_command("uptime -p").strip()
    full = run_command("uptime")
    load = full.split("load average:")[-1].strip() if "load average" in full else "?"
    return f"⏱ <b>Uptime</b> {html.escape(raw)}  ·  📊 load <code>{html.escape(load)}</code>"


def fmt_memory_compact() -> str:
    raw = run_command(SAFE_COMMANDS["memory"])
    for line in raw.splitlines()[1:]:
        cols = line.split()
        if cols and cols[0].rstrip(":").lower() == "mem":
            try:
                total = int(cols[1]); used = int(cols[2])
                pct = (used / total * 100) if total else 0
                return (f"🧠 <b>Memory</b>  {usage_emoji(pct)} {pct:.0f}%  "
                        f"<i>{human_bytes(used)} / {human_bytes(total)}</i>")
            except Exception:
                pass
    return "🧠 <b>Memory</b>: ?"


def fmt_storage_compact() -> str:
    """Compact one-line-per-filesystem storage view for /status."""
    lines = []
    for g in collect_mounts():
        if not g["size"]:
            continue
        icon = "🧩" if g["kind"] == "pool" else FS_ICONS.get(g["fstype"], "📁")
        lines.append(
            f"{icon} <b>{html.escape(g['target'])}</b> "
            f"{usage_emoji(g['pct'])} {g['pct']:.0f}%  "
            f"<i>{_hb_short(g['used'])}/{_hb_short(g['size'])}</i>  <code>{html.escape(g['fstype'])}</code>"
            + ("  🔒 <b>read-only</b>" if g.get("ro") else "")
        )
    if not lines:
        return "💾 <b>Storage</b>\n<i>No mounts found.</i>"
    return "💾 <b>Storage</b>\n" + "\n".join(lines)


def fmt_services_compact() -> str:
    """📡 Status: the count of services up, and one line per one that isn't (availability.py)."""
    import availability
    results, _ = availability.check_all(list_containers(), media_host.remote())
    return availability.render_compact(results)


def fmt_temps_compact() -> str:
    raw = run_command(
        "for z in /sys/class/thermal/thermal_zone*; do "
        "[ -f $z/temp ] && echo \"$(cat $z/type 2>/dev/null):$(cat $z/temp 2>/dev/null)\"; done"
    )
    temps = []
    for line in raw.splitlines():
        if ":" not in line: continue
        try:
            name, milli = line.split(":", 1)
            t = int(milli) / 1000
            temps.append((name.strip() or "thermal", t))
        except Exception:
            pass
    if not temps:
        return ""
    parts = []
    for name, t in temps[:3]:
        if t >= 80:   icon = "🔴"
        elif t >= 70: icon = "🟠"
        elif t >= 60: icon = "🟡"
        else:         icon = "🟢"
        parts.append(f"{icon} {html.escape(name)} <code>{t:.0f}°C</code>")
    return "🌡 <b>Temps</b> " + " · ".join(parts)


FORMATTERS = {
    "disk":         fmt_disk,
    "memory":       fmt_memory,
    "uptime":       fmt_uptime,
    "mounts":       fmt_mounts,
    "mount_health": fmt_mount_health,
    "docker_ps":    fmt_docker_ps,
    "services":     fmt_services,
    "downloads":    fmt_downloads,
    "top_procs":    fmt_top_procs,
    "temps":        fmt_temps,
}
RAW_OUTPUT = {"cpu", "logs_plex", "docker_restart_plex"}


def render(key: str) -> str:
    if key in FORMATTERS:
        return FORMATTERS[key]()
    if key in RAW_OUTPUT:
        out = run_command(SAFE_COMMANDS[key])
        return f"<b>{LABELS.get(key, key)}</b>\n<pre>{html.escape(out[:3500])}</pre>"
    out = run_command(SAFE_COMMANDS.get(key, "echo unknown"))
    return f"<pre>{html.escape(out[:3500])}</pre>"


# =============================================================
# 🔔 SUBSCRIPTIONS / SNOOZE / RECENT
# =============================================================
def get_subs() -> dict:
    return load_json(SUBSCRIBERS_FILE, {})

def save_subs(d):
    save_json(SUBSCRIBERS_FILE, d)

def ensure_user(chat_id) -> dict:
    subs = get_subs()
    key = str(chat_id)
    if key not in subs:
        subs[key] = {a: meta["default"] for a, meta in ALERT_TYPES.items()}
        save_subs(subs)
    else:
        changed = False
        for a, meta in ALERT_TYPES.items():
            if a not in subs[key]:
                subs[key][a] = meta["default"]
                changed = True
        if changed:
            save_subs(subs)
    return subs[key]

def set_alert(chat_id, alert_type, value: bool):
    subs = get_subs()
    key = str(chat_id)
    if key not in subs:
        ensure_user(chat_id)
        subs = get_subs()
    subs[key][alert_type] = bool(value)
    save_subs(subs)

def is_snoozed(chat_id) -> int:
    snoozes = load_json(SNOOZE_FILE, {})
    until = snoozes.get(str(chat_id), 0)
    return max(0, until - now_ts())

def set_snooze(chat_id, seconds: int):
    snoozes = load_json(SNOOZE_FILE, {})
    if seconds <= 0:
        snoozes.pop(str(chat_id), None)
    else:
        snoozes[str(chat_id)] = now_ts() + seconds
    save_json(SNOOZE_FILE, snoozes)

def subscribers_for(alert_type) -> list:
    out = []
    for cid, prefs in get_subs().items():
        if not prefs.get(alert_type, False):
            continue
        if is_snoozed(int(cid)):
            continue
        out.append(int(cid))
    return out

def log_recent_alert(alert_type, summary):
    items = load_json(RECENT_ALERTS_FILE, [])
    items.append({"ts": now_ts(), "type": alert_type, "summary": summary[:200]})
    items = items[-RECENT_ALERTS_MAX:]
    save_json(RECENT_ALERTS_FILE, items)

def fmt_recent_alerts() -> str:
    items = load_json(RECENT_ALERTS_FILE, [])
    if not items:
        return "📜 <b>Recent Alerts</b>\n\n<i>No alerts logged yet.</i>"
    lines = []
    for it in reversed(items[-15:]):
        when = datetime.fromtimestamp(it["ts"]).strftime("%m-%d %H:%M")
        icon = ALERT_TYPES.get(it["type"], {}).get("label", it["type"]).split()[0]
        lines.append(f"{icon} <code>{when}</code>  {html.escape(it['summary'])}")
    return "📜 <b>Recent Alerts</b>\n\n" + "\n".join(lines)


# =============================================================
# 📤 SEND HELPER
# =============================================================
# the tag name, then attributes only after a space: one way to match, so no slow backtracking
_HTML_TAG = re.compile(r"<(/?)([A-Za-z][\w-]*)(?:\s[^<>]*)?>")


def _html_cut(line: str, limit: int) -> int:
    """Where to cut a line longer than limit: not inside a <tag> or an &entity;."""
    cut = limit
    if line.rfind("<", 0, cut) > line.rfind(">", 0, cut):
        cut = line.rfind("<", 0, cut)
    m = re.search(r"&#?\w*$", line[:cut])
    if m:
        cut = m.start()
    return cut or limit


def html_chunks(text: str, limit: int = 3800) -> list:
    """Telegram HTML cut at line ends into parts Telegram accepts (it refuses text over 4096).
    A tag still open at a cut is closed there and opened again at the start of the next part."""
    if len(text) <= limit:
        return [text]
    units = []
    for line in text.split("\n"):
        while len(line) > limit:
            cut = _html_cut(line, limit)
            units.append(line[:cut])
            line = line[cut:]
        units.append(line + "\n")
    units[-1] = units[-1][:-1]
    chunks, cur, opened, has_text = [], "", [], False
    for unit in units:
        shown = _HTML_TAG.sub("", unit).strip()
        if shown and has_text and len(cur) + len(unit) > limit:
            chunks.append(cur.rstrip("\n") + "".join(f"</{name}>" for name, _ in reversed(opened)))
            cur, has_text = "".join(tag for _, tag in opened), False
        cur += unit
        has_text = has_text or bool(shown)
        for m in _HTML_TAG.finditer(unit):
            name = m.group(2).lower()
            if not m.group(1):
                opened.append((name, m.group(0)))
            elif any(n == name for n, _ in opened):
                while opened.pop()[0] != name:
                    pass
    chunks.append(cur)
    return chunks


async def send_html(target, text: str, reply_markup=None):
    chunks = html_chunks(text)
    for i, chunk in enumerate(chunks):
        await target.reply_text(
            chunk,
            parse_mode="HTML",
            reply_markup=reply_markup if i == len(chunks) - 1 else None,
            disable_web_page_preview=True,
        )


async def edit_or_send_html(query, text: str, reply_markup=None):
    """Refresh callback screens in-place when possible.

    If edit fails (stale callback / non-editable message), delete old message
    and send a fresh one so the chat still shows a single active window.
    """
    chunks = html_chunks(text)

    if len(chunks) == 1:
        try:
            await query.edit_message_text(
                chunks[0],
                parse_mode="HTML",
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            return
        except Exception as e:
            if "not modified" in str(e).lower():  # 🔄 Refresh with the same output: nothing to do
                return
            dbg("cb", f"edit_message_text failed, will replace message: {e}")

    try:
        await query.message.delete()
    except Exception:
        pass

    await send_html(query.message, text, reply_markup=reply_markup)

HERMES_KIND_FOR = {"disk_full": "hermes_storage", "mount_missing": "hermes_storage",
                   "mount_readonly": "hermes_storage", "plex_down": "hermes_crash"}


async def broadcast(context, alert_type, html_text, summary=None):
    log_recent_alert(alert_type, summary or html_text[:120])
    if _alert_log:
        _alert_log.note("sub", summary or html_text, alert_type)
    kind = HERMES_KIND_FOR.get(alert_type)
    targets = subscribers_for(alert_type)
    if kind:
        try:
            import hermes
            plain = html.unescape(re.sub(r"<[^>]+>", "", summary or html_text))[:1500]
            key = f"bc:{alert_type}:{plain[:60]}"
            owner_subscribed = hermes.OWNER_ID in targets
            if owner_subscribed and await hermes.take_over(context.application, kind, plain, key, html_text):
                targets = [t for t in targets if t != hermes.OWNER_ID]   # Hermes reports to the owner
            else:
                hermes.notify_problem(context.application, kind, plain, key=key)
        except Exception as e:  # noqa: BLE001
            print(f"[hermes] hook failed: {e}")
    for chat_id in targets:
        try:
            await context.bot.send_message(chat_id, html_text,
                                           parse_mode="HTML",
                                           disable_web_page_preview=True)
        except Exception as e:
            print(f"[ALERT:{alert_type}] failed to {chat_id}: {e}")


# =============================================================
# ⌨️ KEYBOARDS
# =============================================================
def main_menu_keyboard() -> InlineKeyboardMarkup:
    """The home screen: every command as a button (menu.py)."""
    import menu
    return menu.home_keyboard()

def category_keyboard(category: str) -> InlineKeyboardMarkup:
    layouts = {
        "system":  [["disk", "memory"], ["uptime", "cpu"], ["top_procs", "temps"]],
        "storage": [["mounts", "mount_health"], ["disk"], ["__drilldown__"]],
        "docker":  [["docker_ps", "services"], ["downloads", "logs_plex"], ["__containers__"]],
    }
    rows = []
    for r in layouts.get(category, []):
        row = []
        for k in r:
            if k == "__drilldown__":
                row = [InlineKeyboardButton("💾 Drill-down…", callback_data="action:drilldown")]
            elif k == "__containers__":
                row = [InlineKeyboardButton("🔁 Restart container…", callback_data="action:containers")]
            else:
                row.append(InlineKeyboardButton(LABELS[k], callback_data=f"run:{k}"))
        rows.append(row)
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="nav:back"),
                 InlineKeyboardButton("🏠 Menu", callback_data="nav:home")])
    return InlineKeyboardMarkup(rows)

def result_keyboard(command_key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Refresh", callback_data=f"run:{command_key}")],
        [InlineKeyboardButton("⬅️ Back", callback_data="nav:back"),
         InlineKeyboardButton("🏠 Menu", callback_data="nav:home")],
    ])

def confirm_keyboard(callback_value: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Confirm", callback_data=f"confirm:{callback_value}"),
         InlineKeyboardButton("❌ Cancel",  callback_data="nav:back")]
    ])

def alerts_keyboard(chat_id) -> InlineKeyboardMarkup:
    prefs = ensure_user(chat_id)
    rows = []
    for alert_type, meta in ALERT_TYPES.items():
        on = prefs.get(alert_type, False)
        toggle = "✅ ON" if on else "⬜ OFF"
        rows.append([InlineKeyboardButton(
            f"{meta['label']}  —  {toggle}",
            callback_data=f"alert_toggle:{alert_type}")])
    rows.append([InlineKeyboardButton("🔕 All OFF", callback_data="alert_all:off"),
                 InlineKeyboardButton("🔔 All ON",  callback_data="alert_all:on")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="nav:back"),
                 InlineKeyboardButton("🏠 Menu", callback_data="nav:home")])
    return InlineKeyboardMarkup(rows)

def snooze_keyboard(chat_id) -> InlineKeyboardMarkup:
    rem = is_snoozed(chat_id)
    rows = [
        [InlineKeyboardButton("⏸ 30 min", callback_data="snooze:1800"),
         InlineKeyboardButton("⏸ 1 hour", callback_data="snooze:3600")],
        [InlineKeyboardButton("⏸ 4 hours",  callback_data="snooze:14400"),
         InlineKeyboardButton("⏸ Until tomorrow 8am", callback_data="snooze:until_tomorrow")],
    ]
    if rem > 0:
        rows.append([InlineKeyboardButton(f"▶️ Resume now (snoozed {fmt_duration(rem)})",
                                          callback_data="snooze:0")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="nav:back"),
                 InlineKeyboardButton("🏠 Menu", callback_data="nav:home")])
    return InlineKeyboardMarkup(rows)

def drilldown_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(f"📁 {p}", callback_data=f"drilldown:{p}")]
            for p in TOP_FOLDERS_PATHS]
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="nav:back"),
                 InlineKeyboardButton("🏠 Menu", callback_data="nav:home")])
    return InlineKeyboardMarkup(rows)

def containers_keyboard() -> InlineKeyboardMarkup:
    containers = list_containers()
    rows = []
    row = []
    for c in containers:
        icon = "🟢" if c["up"] else "🔴"
        row.append(InlineKeyboardButton(f"{icon} {c['name']}",
                                        callback_data=f"container_restart:{c['host_id']}:{c['name']}"))
        if len(row) == 2:
            rows.append(row); row = []
    if row: rows.append(row)
    if not rows:
        rows.append([InlineKeyboardButton("(no containers)", callback_data="nav:back")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="nav:back"),
                 InlineKeyboardButton("🏠 Menu", callback_data="nav:home")])
    return InlineKeyboardMarkup(rows)

def persistent_keyboard() -> ReplyKeyboardMarkup:
    import menu
    return menu.bottom_keyboard()


# =============================================================
# 🧭 NAV  (proper one-step-back stack)
#
# Every screen we render pushes itself onto the stack. ⬅️ Back pops the
# current top and re-renders whatever is left at the top of the stack.
# `home` is the floor of the stack and is never popped — if Back lands
# on it, we simply render the main menu again.
#
# Stack entries are strings; each is interpreted by render_nav_top().
# Examples:
#   "home"
#   "cat:system" / "cat:storage" / "cat:docker"
#   "run:disk" / "run:mounts" / "run:logs_plex" ...
#   "action:status" / "action:alerts" / "action:snooze"
#   "action:drilldown"  /  "drilldown:/storage/movies"
#   "action:containers"
# =============================================================
def push_nav(context, entry: str) -> None:
    stack = context.user_data.setdefault("nav", ["home"])
    if not stack:
        stack.append("home")
    if stack[-1] != entry:
        stack.append(entry)
    dbg("nav", f"push {entry!r}  stack={stack}")


def pop_nav(context) -> str:
    """Pop the current screen and return the new top (never below 'home')."""
    stack = context.user_data.setdefault("nav", ["home"])
    if len(stack) > 1:
        stack.pop()
    new_top = stack[-1] if stack else "home"
    dbg("nav", f"pop → top={new_top!r}  stack={stack}")
    return new_top


async def render_nav_top(target, context, entry: str, query=None) -> None:
    """Re-render whatever screen is identified by `entry`."""
    chat_id = (target.chat_id if hasattr(target, "chat_id") else target.chat.id)

    async def _send(text: str, kb):
        if query is not None:
            await edit_or_send_html(query, text, reply_markup=kb)
        else:
            await target.reply_text(text, parse_mode="HTML", reply_markup=kb)

    if entry == "home":
        import menu
        await _send(menu.home_text(), menu.home_keyboard(context.user_data))
        return

    if entry.startswith("cat:"):
        cat = entry.split(":", 1)[1]
        titles = {"system": "📊 System", "storage": "💾 Storage", "docker": "🐳 Docker"}
        await _send(f"<b>{titles.get(cat, cat)}</b>", category_keyboard(cat))
        return

    if entry in ("run:downloads", "dv:run") and query is not None:
        await dview.show_running(query, context)
        return

    if entry.startswith("run:"):
        key = entry.split(":", 1)[1]
        text = fmt_recent_alerts() if key == "recent" else await asyncio.to_thread(render, key)
        if query is not None:
            await edit_or_send_html(query, text, reply_markup=result_keyboard(key))
        else:
            await send_html(target, text, reply_markup=result_keyboard(key))
        return

    if entry == "action:status":
        await build_status(target, context, query=query)
        return

    if entry == "action:alerts":
        await show_alerts_screen(target, chat_id, query=query)
        return

    if entry == "action:snooze":
        await show_snooze_screen(target, chat_id, query=query)
        return

    if entry == "action:watchlist":
        await watch.show_list(target=target, query=query)
        return

    if entry == "action:drilldown":
        await _send("💾 <b>Pick a path</b>", drilldown_keyboard())
        return

    if entry == "action:containers":
        await _send("🔁 <b>Pick a container to restart</b>", containers_keyboard())
        return

    if entry.startswith("drilldown:"):
        path = entry.split(":", 1)[1]
        if query is not None:
            await edit_or_send_html(query, await asyncio.to_thread(fmt_top_folders, path),
                                    reply_markup=result_keyboard("services"))
        else:
            await send_html(target, await asyncio.to_thread(fmt_top_folders, path),
                            reply_markup=result_keyboard("services"))
        return

    # Unknown entry — safe fallback to main menu
    await _send("🏠 <b>Menu</b>", main_menu_keyboard())


# =============================================================
# 🚀 COMMAND HANDLERS
# =============================================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["nav"] = ["home"]
    ensure_user(update.effective_chat.id)
    await update.message.reply_text(
        "👋 <b>Welcome to your Pi bot</b>\n\n"
        "Every command is a button in the menu below; the keyboard under the text box has the "
        "most used ones. 🔔 Tap <b>Alerts</b> to choose notifications.",
        parse_mode="HTML",
        reply_markup=persistent_keyboard())
    import menu
    await menu.send_home(update.message, context)

async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import menu
    await menu.send_home(update.message, context)

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    target = update.message or (update.callback_query and update.callback_query.message)
    if target:
        await send_help(target)

# Offsite box only (torrent.offsite_only): the lines of HELP_TEXT that speak of a qBittorrent on the Pi,
# and what stands there instead ("" = the line goes: the command has nothing to work on).
HELP_OFFSITE_ONLY = [
    ("/downloads — Pi and offsite box downloads, Sonarr/Radarr grabs\n",
     "/downloads — offsite box downloads, Sonarr/Radarr grabs\n"),
    ("/rename — episode naming and auto-rename\n", ""),
    ("/trtest — check Jackett, qBittorrent and the offsite box", "/trtest — check Jackett and the offsite box"),
    ("/stream — who's watching; downloads slow down meanwhile\n", "/stream — who's watching Plex and Jellyfin\n"),
    ("/librarysort — puts downloads from outside the bot into Movies/Shows\n", ""),
]


def help_text() -> str:
    text = HELP_TEXT
    if torrent.offsite_only():
        for old, new in HELP_OFFSITE_ONLY:
            text = text.replace(old, new)
    return text


def help_chunks(limit: int = 3800) -> list:
    """The help text cut at line ends into parts Telegram accepts (it refuses text over 4096)."""
    chunks, cur = [], ""
    for line in help_text().split("\n"):
        if cur and len(cur) + len(line) + 1 > limit:
            chunks.append(cur.rstrip("\n"))
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur.rstrip("\n"))
    return chunks

async def send_help(target) -> None:
    chunks = help_chunks()
    for i, chunk in enumerate(chunks):
        last = i == len(chunks) - 1
        await target.reply_text(chunk, parse_mode="HTML",
                                reply_markup=main_menu_keyboard() if last else None)

async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await build_status(update.message, context)

def _status_blocks() -> list:
    return [
        f"📡 <b>SYSTEM SNAPSHOT</b>  <i>{now_str()}</i>",
        fmt_uptime_compact(),
        fmt_memory_compact(),
        fmt_storage_compact(),
        fmt_services_compact(),
    ], fmt_temps_compact()


async def build_status(target, context, query=None):
    # in a thread: a drive that doesn't answer slows this down, but never freezes the bot
    blocks, temps = await asyncio.to_thread(_status_blocks)
    if temps:
        blocks.append(temps)
    text = "\n\n".join(b for b in blocks if b)
    if query is not None:
        await edit_or_send_html(query, text, reply_markup=main_menu_keyboard())
    else:
        await send_html(target, text, reply_markup=main_menu_keyboard())

async def services_cmd(update, context):
    await send_html(update.message, await asyncio.to_thread(fmt_services), reply_markup=result_keyboard("services"))

async def top_cmd(update, context):
    await send_html(update.message, await asyncio.to_thread(fmt_top_procs), reply_markup=result_keyboard("top_procs"))

async def temps_cmd(update, context):
    await send_html(update.message, await asyncio.to_thread(fmt_temps), reply_markup=result_keyboard("temps"))

async def downloads_cmd(update, context):
    await dview.send_downloads(update.message, context)

async def recent_cmd(update, context):
    await send_html(update.message, fmt_recent_alerts(), reply_markup=main_menu_keyboard())

async def mounts_cmd(update, context):
    await send_html(update.message, await asyncio.to_thread(fmt_mounts), reply_markup=result_keyboard("mounts"))

async def alerts_cmd(update, context):
    await show_alerts_screen(update.message, update.effective_chat.id)

async def snooze_cmd(update, context):
    await show_snooze_screen(update.message, update.effective_chat.id)

async def show_alerts_screen(target, chat_id, query=None):
    """The alerts screen lives in alerts_view.py: subscriptions with what they watch and when
    they last fired, the automatic watchers, and the history of every alert."""
    import alerts_view
    await alerts_view.show(target, chat_id, query=query)

async def show_snooze_screen(target, chat_id, query=None):
    rem = is_snoozed(chat_id)
    if rem:
        text = f"⏸ <b>Alerts snoozed</b>\n\nResumes in {fmt_duration(rem)}."
    else:
        text = "⏸ <b>Snooze alerts</b>\n\nMute all notifications for a while."
    if query is not None:
        await edit_or_send_html(query, text, reply_markup=snooze_keyboard(chat_id))
    else:
        await target.reply_text(text, parse_mode="HTML", reply_markup=snooze_keyboard(chat_id))


# =============================================================
# 📊 BACKGROUND CHECK PIECES
# =============================================================
def get_disk_usage_map() -> dict:
    """{target: pct} — one entry per filesystem, so a mergerfs pool seen at
    several paths raises a single disk alert, not one per path."""
    return {g["target"]: int(round(g["pct"])) for g in collect_mounts() if g["size"]}

def get_current_mount_targets() -> list:
    """Distinct relevant mount paths (a path mounted several times counts
    once, so mergerfs stacking/unstacking doesn't raise alerts)."""
    rows = _findmnt_rows()
    if rows:
        return sorted({r.get("target") or "" for r in rows if is_relevant_mount(r.get("target") or "")})
    out = run_command(media_host.wrap("findmnt -rn --output TARGET"))
    return sorted({ln.strip() for ln in out.splitlines()
                   if ln.strip() and is_relevant_mount(ln.strip())})

def get_readonly_mounts() -> list:
    raw = run_command(media_host.wrap("mount | grep -E '\\(ro[, ]' || true"))
    out = []
    for ln in raw.splitlines():
        m = re.search(r" on (\S+) ", ln)
        if m and is_relevant_mount(m.group(1)):
            out.append(m.group(1))
    return sorted(set(out))

def plex_status() -> tuple[bool | None, str]:
    """(running, container id). The id changes when the container is recreated (a deploy that
    changed Plex's definition, safe-update), not when it's only restarted.
    running is None when the check got no answer (the CLI timed out or said nothing)."""
    if not media_host.on_media(PLEX_CONTAINER):
        import autodiag
        st = autodiag.container_state(PLEX_CONTAINER)  # Docker socket, no new process
        if st is not None:
            return st
    raw = run_command(f"{media_host.docker_sh(PLEX_CONTAINER)} inspect -f "
                      f"'{{{{.State.Running}}}} {{{{.Id}}}}' {PLEX_CONTAINER} 2>/dev/null")
    parts = raw.split()
    if not parts or parts[0].lower() not in ("true", "false"):
        return None, ""   # no answer: a timeout, the media PC out of reach, or no such container
    return parts[0].lower() == "true", (parts[1] if len(parts) > 1 else "")


def is_plex_up() -> bool:
    return plex_status()[0] is True

_TRASH_PART = re.compile(r"/\.hermes-trash-\d{8}-")
# Copies still in progress: the offsite box sync copies into .offsite-incoming and moves the folder into
# the library only once the whole torrent is on the Pi (rsync keeps parts in .rsync-partial, rclone
# writes *.partial). Those files are announced from their final place, with their real size.
_COPYING_PART = re.compile(r"/\.?(offsite-incoming|rsync-partial)/|\.partial$")


def scan_videos() -> dict | None:
    """{path: mtime} of settled videos, or None if the scan didn't finish
    (a drive not answering): then nothing is compared or saved this round."""
    paths = " ".join(f"'{p}'" for p in VIDEO_PATHS if media_host.isdir(p))
    if not paths:
        return {}
    expr = " -o ".join(f"-iname '*{ext}'" for ext in VIDEO_EXTS)
    # low priority (as brokenfiles' scan), inside the wrap so it also applies on the media PC
    cmd = ("if command -v ionice >/dev/null 2>&1; then I='ionice -c3'; else I=''; fi; "
           f"nice -n 19 $I find {paths} -type f \\( {expr} \\) -printf '%T@|%p\\n' 2>/dev/null")
    raw = run_command(media_host.wrap(cmd), timeout=max(CMD_TIMEOUT, 120))
    if "[TIMEOUT]" in raw:
        return None
    now = time.time()
    files = {}
    for line in raw.splitlines():
        if "|" not in line:
            continue
        try:
            mtime_str, path = line.split("|", 1)
            mtime = float(mtime_str)
        except ValueError:
            continue
        if now - mtime < VIDEO_SETTLE_SECONDS:
            continue
        if _COPYING_PART.search(path):
            continue
        # Hermes's 14-day trash (/storage/shows/.hermes-trash-YYYYMMDD-Show) counts as the
        # original path, so removing or restoring a title is never "new" (no "Ready to
        # watch", no Plex scan of the trash folder).
        files[_TRASH_PART.sub("/", path)] = mtime
    return files


# =============================================================
# 🚨 ALERT JOBS
# =============================================================
_PLEX_STATE_KEYS = ("plex_up", "plex_id", "plex_down_since", "plex_down_alerted")   # fast_plex_job's part of alert_state.json; the rest is slow_alert_job's


def save_alert_state(state: dict, mine) -> None:
    """Save one job's part of alert_state.json. The two jobs run at the same time and each
    holds its copy for seconds (a video scan: minutes), so writing the whole copy back would
    undo what the other job saved meanwhile (one Plex stop alerted twice, disk alerts again).
    `mine(key)` says which keys this job owns; the others are taken fresh from the file."""
    fresh = load_json(ALERT_STATE_FILE, {})
    if not isinstance(fresh, dict):
        fresh = {}
    merged = {k: v for k, v in fresh.items() if not mine(k)}
    merged.update({k: v for k, v in state.items() if mine(k)})
    save_json(ALERT_STATE_FILE, merged)


async def fast_plex_job(context: ContextTypes.DEFAULT_TYPE):
    try:
        dbg("job", "fast_plex_job tick")
        state = load_json(ALERT_STATE_FILE, {})
        await check_plex(context, state)
        save_alert_state(state, lambda k: k in _PLEX_STATE_KEYS)
    except Exception as e:
        print(f"[FAST_PLEX] error: {e}")

_last_video_scan = 0.0   # check_videos runs every VIDEO_CHECK_INTERVAL, not every alert round


async def slow_alert_job(context: ContextTypes.DEFAULT_TYPE):
    try:
        dbg("job", "slow_alert_job tick — mounts (+ readonly/disks unless Grafana sends them, + videos every VIDEO_CHECK_INTERVAL)")
        state = load_json(ALERT_STATE_FILE, {})
        # each check runs its commands in a thread with a time limit (run_command), so a
        # dead drive can slow one check down but never freezes the bot
        checks = [check_mounts]
        # disk use and read-only drives: Grafana's alert rules send these once its Telegram
        # settings are filled in and it answers (grafana_alerts.py); until then the bot does
        import grafana_alerts
        if not await asyncio.to_thread(grafana_alerts.active):
            checks += [check_readonly, check_disks]
        global _last_video_scan
        if time.time() - _last_video_scan >= VIDEO_CHECK_INTERVAL - 5:
            _last_video_scan = time.time()
            checks.append(check_videos)
        for check in checks:
            try:
                await check(context, state)
            except Exception as e:
                print(f"[ALERT_JOB] {check.__name__}: {e}")
        save_alert_state(state, lambda k: k not in _PLEX_STATE_KEYS)
    except Exception as e:
        print(f"[ALERT_JOB] error: {e}")

async def availability_alert_job(context: ContextTypes.DEFAULT_TYPE):
    """Every AVAIL_ALERT_INTERVAL: the /services checks; a message when something stops
    answering (after AVAIL_ALERT_CONFIRM failed checks in a row) and when it's back
    (availability_alerts.py)."""
    import availability
    import availability_alerts as aa
    try:
        containers = await asyncio.to_thread(list_containers)
        results, _ = await asyncio.to_thread(availability.check_all, containers, media_host.remote())
    except Exception as e:  # noqa: BLE001
        print(f"[AVAIL_ALERT] check failed: {type(e).__name__}: {e}")
        return
    state = aa.load_state()
    events = aa.step(state, aa.watched(results), time.time(), aa.confirm_n())
    aa.queue(state, events)
    if state.get("pending") and aa.telegram_reachable(results):
        on_pi = {c.get("name", "") for c in containers if c.get("host_id", "pi") == "pi"}
        state["pending"] = await send_availability_alerts(context, state["pending"], on_pi)
    aa.save_state(state)


async def send_availability_alerts(context, pending: list, pi_containers: set | None = None) -> list:
    """One message per alert type, with a row of buttons per service still down (log and
    restart for a container, Check again for the rest). Returns the events to try again next
    round: only when no chat got the message because Telegram couldn't be reached or asked to wait
    (flood limit; a chat that got it is never sent it twice). A refused message (blocked bot, bad chat) is not retried."""
    import availability_alerts as aa
    left = []
    for alert_type in (aa.ALERT_TYPE, aa.PC_ALERT_TYPE):
        events = [e for e in pending if aa.alert_type_for(e) == alert_type]
        if not events:
            continue
        text, summary = aa.render(events)
        try:
            kb = aa.keyboard(events, pi_containers or set())
        except Exception as e:  # noqa: BLE001 — the message matters more than its buttons
            print(f"[AVAIL_ALERT] no buttons: {type(e).__name__}: {e}")
            kb = None
        network_failed, delivered = False, False
        for chat_id in subscribers_for(alert_type):
            try:
                await context.bot.send_message(chat_id, text, parse_mode="HTML",
                                               disable_web_page_preview=True, reply_markup=kb)
                delivered = True
            except (BadRequest, Forbidden) as e:  # BadRequest is a NetworkError in PTB: refused, not unreachable
                print(f"[AVAIL_ALERT] failed to {chat_id}: {e}")
            except (NetworkError, RetryAfter) as e:  # incl. TimedOut and the flood limit: try next round
                network_failed = True
                print(f"[AVAIL_ALERT] Telegram not reachable for {chat_id}: {e}")
            except TelegramError as e:
                print(f"[AVAIL_ALERT] failed to {chat_id}: {e}")
        if network_failed and not delivered:
            left += events
            continue
        log_recent_alert(alert_type, summary)
        if _alert_log:
            _alert_log.note("sub", summary, alert_type)
    return left


async def check_mounts(context, state):
    current = await asyncio.to_thread(get_current_mount_targets)
    previous = load_json(MOUNT_SNAPSHOT_FILE, None)
    if previous is None:
        save_json(MOUNT_SNAPSHOT_FILE, current)
        return
    missing = [m for m in previous if m not in current]
    new     = [m for m in current  if m not in previous]
    if missing:
        msg = ("⚠️ <b>MOUNTS DISAPPEARED</b>\n\n" +
               "\n".join(f"• <code>{html.escape(m)}</code>" for m in missing) +
               f"\n\n<i>{now_str()}</i>")
        await broadcast(context, "mount_missing", msg, f"Missing: {', '.join(missing)}")
    if new:
        msg = ("ℹ️ <b>New mounts detected</b>\n\n" +
               "\n".join(f"• <code>{html.escape(m)}</code>" for m in new))
        await broadcast(context, "mount_missing", msg, f"New mounts: {', '.join(new)}")
    save_json(MOUNT_SNAPSHOT_FILE, current)

async def check_readonly(context, state):
    ro_now = set(await asyncio.to_thread(get_readonly_mounts))
    ro_prev = set(state.get("ro_mounts", []))
    new_ro = ro_now - ro_prev
    if new_ro:
        msg = ("🔒 <b>MOUNT WENT READ-ONLY</b>\n\n" +
               "\n".join(f"• <code>{html.escape(m)}</code>" for m in sorted(new_ro)) +
               f"\n\n<i>{now_str()}</i>")
        await broadcast(context, "mount_readonly", msg, f"RO: {', '.join(new_ro)}")
    state["ro_mounts"] = sorted(ro_now)

async def check_disks(context, state):
    disk_state = state.setdefault("disk", {})
    usage = await asyncio.to_thread(get_disk_usage_map)
    for mount, pct in usage.items():
        m_state = disk_state.setdefault(mount, {"breached": []})
        breached = set(m_state.get("breached", []))
        for t in DISK_THRESHOLDS:
            if pct < t and t in breached:
                breached.discard(t)
        for t in DISK_THRESHOLDS:
            if pct >= t and t not in breached:
                breached.add(t)
                emoji = "🟡" if t == 85 else ("🟠" if t == 90 else "🔴")
                msg = (f"{emoji} <b>DISK ALERT — {t}%+ usage</b>\n\n"
                       f"📁 <code>{html.escape(mount)}</code>\n"
                       f"📊 Currently: <b>{pct}%</b>\n"
                       f"{progress_bar(pct)}\n\n<i>{now_str()}</i>")
                await broadcast(context, "disk_full", msg, f"{mount} {pct}% (≥{t}%)")
        if pct >= DISK_EMERGENCY:
            last = m_state.get("emergency_ts") or 0
            repeat = DISK_EMERGENCY_REPEAT_HOURS * 3600
            if not last or (repeat > 0 and now_ts() - last >= repeat):
                m_state["emergency_ts"] = now_ts()
                msg = (f"🚨 <b>EMERGENCY — {mount} at {pct}%</b>\n\n"
                       f"<b>Disk is virtually full.</b>\n"
                       f"{progress_bar(pct)}\n\n<i>{now_str()}</i>")
                await broadcast(context, "disk_full", msg, f"EMERGENCY {mount} {pct}%")
        else:
            m_state.pop("emergency_ts", None)
        m_state["breached"] = sorted(breached)

def _secs(s: float) -> str:
    s = int(s)
    return f"{s}s" if s < 120 else f"{s // 60} min"


async def check_plex(context, state):
    """Plex stopped / started alerts. A stop is alerted only once Plex has been down for
    PLEX_DOWN_GRACE seconds: a deploy that changes Plex's compose definition (or safe-update)
    recreates the container, which takes it down for a few seconds. Back within
    the grace with a new container id → one "♻️ recreated for an update" note; back with the same
    id → it was restarted (crash, restart button, freeze watch) → one "🔄 restarted" alert."""
    up, cid = await asyncio.to_thread(plex_status)
    if up is None:
        # No answer is not "down": skip the round. Only when there's been no answer for the whole
        # grace is Plex counted as down (the container may be gone, which the CLI can't tell apart).
        since = state.setdefault("plex_unknown_since", now_ts())
        if now_ts() - since < PLEX_DOWN_GRACE or state.get("plex_up") is None:
            return
        up, cid = False, ""
    else:
        state.pop("plex_unknown_since", None)
    prev = state.get("plex_up")
    state["plex_up"] = up
    if prev is None:
        if up:
            state["plex_id"] = cid
        return
    now = now_ts()
    if not up:
        if prev:   # just went down: start the grace clock
            state["plex_down_since"] = now
            state["plex_down_alerted"] = False
        since = state.get("plex_down_since")
        if since is None or state.get("plex_down_alerted", True):
            return   # already alerted (or down since before this version: alerted back then)
        if now - since >= PLEX_DOWN_GRACE:
            state["plex_down_alerted"] = True
            took = f" for {_secs(now - since)}" if PLEX_DOWN_GRACE else ""
            msg = (f"🔴 <b>PLEX STOPPED</b>\n\n"
                   f"Container <code>{PLEX_CONTAINER}</code> hasn't been running{took}.\n\n"
                   f"<i>{now_str()}</i>")
            await broadcast(context, "plex_down", msg, "Plex stopped")
        return
    old_id = state.get("plex_id")
    state["plex_id"] = cid
    since = state.pop("plex_down_since", None)
    alerted = state.pop("plex_down_alerted", True)
    if prev:
        return
    if alerted or since is None:
        msg = (f"🟢 <b>PLEX STARTED</b>\n\n"
               f"Container <code>{PLEX_CONTAINER}</code> is up and running.\n\n"
               f"<i>{now_str()}</i>")
        await broadcast(context, "plex_up", msg, "Plex started")
    elif old_id and cid and cid != old_id:
        msg = (f"♻️ <b>PLEX RECREATED</b>\n\n"
               f"Container <code>{PLEX_CONTAINER}</code> was replaced by a new one (an update: "
               f"a deploy that changed its settings, or safe-update) and is running "
               f"again after about {_secs(now - since)}. It may take a few minutes to answer "
               f"while it updates itself.\n\n<i>{now_str()}</i>")
        await broadcast(context, "plex_up", msg, "Plex recreated for an update")
    else:
        msg = (f"🔄 <b>PLEX RESTARTED</b>\n\n"
               f"Container <code>{PLEX_CONTAINER}</code> stopped and came back after about "
               f"{_secs(now - since)} (same container, so not an update: a crash or a restart).\n\n"
               f"<i>{now_str()}</i>")
        await broadcast(context, "plex_down", msg, "Plex restarted")

VIDEO_GROUP_QUIET_SECONDS = int(_env("VIDEO_GROUP_QUIET_SECONDS", "600"))
VIDEO_PENDING_FILE = _env("VIDEO_PENDING_FILE", "video_pending.json")


def _video_group(path: str) -> tuple[str, str]:
    """(group_key, pretty title). Episodes of one show/season share a group:
    /storage/shows/Ted Lasso/Season 3/x.mkv → ('/storage/shows/Ted Lasso', 'Ted Lasso')."""
    for root in VIDEO_PATHS:
        r = root.rstrip("/") + "/"
        if path.startswith(r):
            rel = path[len(r):].split("/")
            # Sonarr stages completed episodes under hidden folders such as
            # .tv-sonarr/<Show>/Season 1. Group by the actual show folder.
            if len(rel) > 2 and rel[0].startswith("."):
                return r + rel[0] + "/" + rel[1], rel[1]
            if len(rel) > 1:
                return r + rel[0], rel[0]
            return path, os.path.splitext(rel[0])[0]
    return os.path.dirname(path), os.path.basename(os.path.dirname(path))


def _active_download_names() -> list[str]:
    """Names of torrents still downloading (so a show isn't announced half-done)."""
    try:
        return [(t.get("name") or "").lower() for t in torrent.qbit_downloads(category="")
                if float(t.get("progress") or 0) < 1]
    except Exception:
        return []


def _norm_words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(w) > 1}


async def ready_watch_job(context: ContextTypes.DEFAULT_TYPE):
    """Every READY_POLL_SECONDS: new Sonarr/Radarr imports → targeted Plex/Jellyfin scan →
    "Ready to watch" once they list the file (ready_watch.py)."""
    try:
        await asyncio.to_thread(ready_watch.poll_arr)
    except Exception as e:  # noqa: BLE001 — files already followed are still checked
        print(f"[ready] history error: {e!r}")
    try:
        for g in await asyncio.to_thread(ready_watch.step):
            msg, summary = ready_watch.message(g, human_bytes, html.escape, now_str())
            await broadcast(context, "new_video", msg, summary)
    except Exception as e:
        print(f"[ready] job error: {e!r}")


def _note_video_scan():
    """Tell /brokenfiles the scan ran: an unchanged list isn't rewritten, so its file time can't."""
    try:
        import brokenfiles
        brokenfiles.note_video_scan()
    except Exception as e:  # noqa: BLE001
        print(f"[videos] brokenfiles note: {e!r}")


async def check_videos(context, state):
    """Announce new videos ONCE per show (or movie) when it's finished:
    files are collected per show folder and reported when nothing new has
    appeared there for VIDEO_GROUP_QUIET_SECONDS and no torrent with a
    matching name is still downloading. A 10-episode season = one message."""
    current = await asyncio.to_thread(scan_videos)
    if current is None:
        print("[videos] scan didn't finish (a drive not answering?): skipped this round")
        return
    previous = load_json(VIDEO_SNAPSHOT_FILE, None)
    if previous is None:
        save_json(VIDEO_SNAPSHOT_FILE, current)
        _note_video_scan()
        return
    # A library folder that suddenly has no videos at all is unmounted, not emptied:
    # keep its old list, or the whole library would be "new" once the drive is back.
    for root in VIDEO_PATHS:
        r = root.rstrip("/") + "/"
        if any(p.startswith(r) for p in previous) and not any(p.startswith(r) for p in current):
            print(f"[videos] {root} looks empty (drive not mounted?): keeping its last list")
            current.update({p: m for p, m in previous.items() if p.startswith(r)})
    pending = load_json(VIDEO_PENDING_FILE, {})
    now = time.time()
    try:
        import renamer as _rn
    except Exception:
        _rn = None
    for p in sorted(set(current) - set(previous)):
        if _rn is not None and not _rn.should_announce(p):
            continue   # just renamed/organized by /rename, not a new download
        if ready_watch.ENABLED and await asyncio.to_thread(ready_watch.is_claimed, p):
            continue   # Sonarr/Radarr's import: ready_watch announces it once Plex/Jellyfin list it
        key, title = _video_group(p)
        g = pending.setdefault(key, {"title": title, "files": [], "last": now})
        if p not in g["files"]:
            g["files"].append(p)
        g["last"] = now
    save_json(VIDEO_SNAPSHOT_FILE, current)
    _note_video_scan()

    ready = [k for k, g in pending.items() if now - g["last"] >= VIDEO_GROUP_QUIET_SECONDS]
    if ready:
        active = await asyncio.to_thread(_active_download_names)
        for k in ready:
            g = pending[k]
            words = _norm_words(g["title"])
            if words and any(words <= _norm_words(n) for n in active):
                continue   # still downloading more of this show — wait
            files = sorted(f for f in g["files"] if os.path.exists(f))
            if not files:   # moved or removed before it was announced (it shows up again where it went)
                pending.pop(k, None)
                continue
            if ready_watch.ENABLED:
                # scan + wait until Plex/Jellyfin list it; ready_watch_job sends "Ready to watch"
                kind = "show" if "/shows" in k else ""
                await asyncio.to_thread(ready_watch.track, [
                    {"path": f, "title": g["title"], "key": k, "kind": kind, "source": "folder scan"}
                    for f in files])
                pending.pop(k, None)
                continue
            is_show = "/shows" in k or len(files) > 1
            icon = "📺" if is_show else "🎬"
            total = 0
            for f in files:
                try:
                    total += os.path.getsize(f)
                except OSError:
                    pass
            eps = []
            for f in files:
                m = torrent._EP_TAG_RE.search(os.path.basename(f))
                if m:
                    eps.append(f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}")
            if len(files) == 1:
                body = f"<b>{html.escape(os.path.basename(files[0]))}</b>"
            elif eps:
                body = (f"<b>{len(files)} episodes</b>: " + html.escape(", ".join(sorted(set(eps))[:20]))
                        + (" …" if len(set(eps)) > 20 else ""))
            else:
                body = f"<b>{len(files)} files</b>"
            msg = (f"{icon} <b>Ready to watch: {html.escape(g['title'])}</b>\n\n{body}\n"
                   f"💾 {human_bytes(total)} · 📁 <code>{html.escape(k)}</code>\n\n<i>{now_str()}</i>")
            await broadcast(context, "new_video", msg, f"Ready: {g['title']} ({len(files)} file(s))")
            pending.pop(k, None)
            try:   # make Plex pick it up (its own watcher misses files on mergerfs)
                import mediamounts as _mm
                if _mm.PLEX_TOKEN:
                    folder = os.path.dirname(k) if k.lower().endswith(VIDEO_EXTS) else k
                    okscan, how = await asyncio.to_thread(_mm.scan_host_path, folder)
                    print(f"[plex] scan {folder}: {'ok' if okscan else 'skipped'} ({how})")
            except Exception as e:
                print(f"[plex] scan after new video failed: {e!r}")
    save_json(VIDEO_PENDING_FILE, pending)


# =============================================================
# 🎛 CALLBACK HANDLER (everything except ^dl: which torrent2 owns)
# =============================================================
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        await query.answer()
    except TelegramError as e:
        # Stale/expired callback query (e.g. bot was restarted since the
        # inline keyboard was sent) — log and keep going; the rest of this
        # handler can still usually re-render/edit the message fine.
        dbg("cb", f"query.answer() failed (stale callback, ignoring): {e}")
    data = query.data or ""
    chat_id = update.effective_chat.id
    dbg("cb", f"data={data!r}  nav={context.user_data.get('nav')}")

    # Leaving the Downloads screen → stop its live updater for this message.
    if not data.startswith("dv:") and query.message is not None:
        dview.stop_live(context, chat_id, query.message.message_id)

    # ⬇️ Downloads (Running / Past views, live streaming)
    if data == "run:downloads" or data.startswith("dv:"):
        push_nav(context, "run:downloads")
        await dview.handle_callback(query, context, "dv:run" if data == "run:downloads" else data)
        return

    # 🏠 Always reset to home
    if data == "nav:home":
        context.user_data["nav"] = ["home"]
        await edit_or_send_html(query, "🏠 <b>Menu</b>",
                                reply_markup=main_menu_keyboard())
        return

    # ⬅️ One step back: pop the current entry, re-render the previous one
    if data == "nav:back":
        prev = pop_nav(context)
        await render_nav_top(query.message, context, prev, query=query)
        return

    # Category screens (System / Storage / Docker)
    if data.startswith("cat:"):
        push_nav(context, data)
        cat = data.split(":", 1)[1]
        titles = {"system": "📊 System", "storage": "💾 Storage", "docker": "🐳 Docker"}
        await edit_or_send_html(query, f"<b>{titles.get(cat, cat)}</b>",
                                reply_markup=category_keyboard(cat))
        return

    # A specific command result (Disk, Memory, Logs, etc.)
    if data.startswith("run:"):
        key = data.split(":", 1)[1]
        if key in DANGEROUS:
            # Confirm dialogs do NOT push nav — cancel returns to current screen.
            await edit_or_send_html(
                query,
                f"⚠️ Confirm execution of <b>{LABELS.get(key, key)}</b>?",
                reply_markup=confirm_keyboard(key),
            )
            return
        # Push this result screen so ⬅️ Back returns to the category/menu above it
        push_nav(context, data)
        if key == "recent":
            await edit_or_send_html(query, fmt_recent_alerts(),
                                    reply_markup=result_keyboard("recent"))
        else:
            await edit_or_send_html(query, await asyncio.to_thread(render, key),
                                    reply_markup=result_keyboard(key))
        return

    # Confirm dialogs (restart Plex / restart any container)
    if data.startswith("confirm:"):
        token = data.split(":", 1)[1]
        if token.startswith("restart_"):
            target = token[len("restart_"):]
            if ":" in target:
                host_id, cname = target.split(":", 1)
                if host_id not in ("pi", "media"):
                    await query.answer("Unknown container host.", show_alert=True)
                    return
                docker = media_host.docker_sh(cname, media=(host_id == "media"))
                label = "media PC" if host_id == "media" else "Pi"
            else:
                cname, label = target, media_host.where(target)
                docker = media_host.docker_sh(cname)
            # cname comes from the button's data, which a client can forge: never shell-unsafe
            if not owner_gate.safe_container_name(cname):
                await query.answer("Bad container name.", show_alert=True)
                return
            dbg("action", f"docker restart {cname} on {label}")
            # in a thread: a restart takes seconds, and the bot must keep answering meanwhile
            out = await asyncio.to_thread(run_command, f"{docker} restart {shlex.quote(cname)}")
            await edit_or_send_html(
                query,
                f"✅ Restarted <b>{html.escape(cname)}</b> on {label}\n<pre>{html.escape(out)}</pre>",
                reply_markup=result_keyboard("services"),
            )
            return
        if token in SAFE_COMMANDS:
            dbg("action", f"safe cmd: {token}")
            out = await asyncio.to_thread(run_command, SAFE_COMMANDS[token])
            await edit_or_send_html(
                query,
                f"✅ Executed <b>{LABELS.get(token, token)}</b>\n<pre>{html.escape(out)}</pre>",
                reply_markup=result_keyboard(token),
            )
        return

    if data.startswith("container_restart:"):
        _, host_id, cname = data.split(":", 2)
        if host_id not in ("pi", "media"):
            await query.answer("Unknown container host.", show_alert=True)
            return
        label = "media PC" if host_id == "media" else "Pi"
        await edit_or_send_html(
            query,
            f"⚠️ Restart <b>{html.escape(cname)}</b> on {label}?",
            reply_markup=confirm_keyboard(f"restart_{host_id}:{cname}"),
        )
        return

    # Action screens — push nav so Back goes one level
    if data == "action:status":
        push_nav(context, "action:status")
        await build_status(query.message, context, query=query)
        return

    if data == "action:help":
        # Help is treated as a peek — doesn't push onto the stack
        await send_help(query.message)   # a new message, so the menu stays where it was
        return

    if data == "action:alerts":
        push_nav(context, "action:alerts")
        await show_alerts_screen(query.message, chat_id, query=query)
        return

    if data == "action:snooze":
        push_nav(context, "action:snooze")
        await show_snooze_screen(query.message, chat_id, query=query)
        return

    if data == "action:drilldown":
        push_nav(context, "action:drilldown")
        await edit_or_send_html(query, "💾 <b>Pick a path</b>",
                                reply_markup=drilldown_keyboard())
        return

    if data == "action:containers":
        push_nav(context, "action:containers")
        await edit_or_send_html(query, "🔁 <b>Pick a container to restart</b>",
                                reply_markup=containers_keyboard())
        return

    if data.startswith("drilldown:"):
        push_nav(context, data)
        path = data.split(":", 1)[1]
        await edit_or_send_html(query, await asyncio.to_thread(fmt_top_folders, path),
                                reply_markup=result_keyboard("services"))
        return

    if data.startswith("snooze:"):
        token = data.split(":", 1)[1]
        if token == "0":
            set_snooze(chat_id, 0)
        elif token == "until_tomorrow":
            tomorrow_8 = datetime.now().replace(hour=8, minute=0, second=0, microsecond=0)
            if datetime.now().hour >= 8:
                tomorrow_8 += timedelta(days=1)
            secs = int((tomorrow_8 - datetime.now()).total_seconds())
            set_snooze(chat_id, secs)
        else:
            try:
                set_snooze(chat_id, int(token))
            except ValueError:
                pass
        await show_snooze_screen(query.message, chat_id, query=query)
        return

    if data.startswith("alert_toggle:"):
        alert_type = data.split(":", 1)[1]
        prefs = ensure_user(chat_id)
        new_val = not prefs.get(alert_type, False)
        set_alert(chat_id, alert_type, new_val)
        try:
            await query.edit_message_reply_markup(reply_markup=alerts_keyboard(chat_id))
        except Exception:
            await show_alerts_screen(query.message, chat_id)
        return

    if data == "alert_all:on":
        for a in ALERT_TYPES:
            set_alert(chat_id, a, True)
        try:
            await query.edit_message_reply_markup(reply_markup=alerts_keyboard(chat_id))
        except Exception:
            await show_alerts_screen(query.message, chat_id)
        return

    if data == "alert_all:off":
        for a in ALERT_TYPES:
            set_alert(chat_id, a, False)
        try:
            await query.edit_message_reply_markup(reply_markup=alerts_keyboard(chat_id))
        except Exception:
            await show_alerts_screen(query.message, chat_id)
        return


# =============================================================
# 💬 TEXT HANDLER
# =============================================================
SHORTCUTS = {
    "📡 status":   "status",
    "📂 mounts":   "mounts",
    "🐳 docker":   "docker_ps",
    "💽 disk":     "disk",
    "🚦 services": "services",
    "⬇️ downloads": "downloads",
    "🔔 alerts":   "alerts",
    "🏠 menu":     "menu",
}

async def handle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = (update.message.text or "").strip()
    dbg("msg", f"from user={user_id}: {text!r}")

    if ALLOWED_USER_ID and user_id != ALLOWED_USER_ID:
        dbg("msg", f"✖ rejected user_id={user_id} (allowed={ALLOWED_USER_ID})")
        return

    low = text.lower()
    if low in SHORTCUTS:
        action = SHORTCUTS[low]
        if action == "menu":
            import menu
            await menu.send_home(update.message, context)
            return
        if action == "status":
            await build_status(update.message, context)
            return
        if action == "alerts":
            await show_alerts_screen(update.message, update.effective_chat.id)
            return
        if action == "downloads":
            await dview.send_downloads(update.message, context)
            return
        await send_html(update.message, await asyncio.to_thread(render, action),
                        reply_markup=result_keyboard(action))
        return

    # No LLM intent classifier anymore — do a simple direct match against
    # known command keys/labels, otherwise point the user to /menu or /help.
    known_keys = set(FORMATTERS.keys()) | RAW_OUTPUT
    key = None
    for k in known_keys:
        if k == low or k.replace("_", " ") == low or LABELS.get(k, "").lower() == low:
            key = k
            break
    if key == "downloads":
        await dview.send_downloads(update.message, context)
        return
    if key:
        if key in DANGEROUS:
            await update.message.reply_text(
                f"⚠️ Confirm execution of <b>{LABELS.get(key, key)}</b>?",
                parse_mode="HTML", reply_markup=confirm_keyboard(key))
        else:
            await send_html(update.message, await asyncio.to_thread(render, key),
                            reply_markup=result_keyboard(key))
        return

    dbg("msg", f"✖ no match for free text: {text!r}")
    await update.message.reply_text(
        "🤔 I didn't recognize that. Try /menu or /help for available commands.",
        parse_mode="HTML",
        reply_markup=main_menu_keyboard())


# =============================================================
# 🚨 GLOBAL ERROR HANDLER
# =============================================================
async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Application-wide fallback for any exception raised inside a handler.

    Without this, python-telegram-bot just logs "No error handlers are
    registered, logging exception." and dumps the raw traceback — the
    update itself is otherwise silently dropped. Common, harmless cases
    this catches:
      - telegram.error.BadRequest: "Query is too old and response timeout
        expired or query id is invalid" — user tapped a stale inline
        keyboard button (e.g. from before a bot restart).
      - Any other unexpected exception from a command/callback/message
        handler that isn't already caught locally.

    We log it and, where possible, let the user know something went
    wrong instead of leaving them with a dead button and no feedback.
    """
    err = context.error
    dbg("error", f"unhandled exception: {err!r}")
    print(f"[ERROR] Unhandled exception while processing update: {err!r}")
    if err is not None and not isinstance(err, TelegramError):
        try:
            await fixer.alert_owner(context, fixer.record_error(update, err))
        except Exception as fe:
            print(f"[fix] could not record error: {fe!r}")

    if isinstance(err, TelegramError):
        # Talking-to-Telegram errors (stale callback query, blocked bot,
        # message-to-edit not found, etc.) — nothing actionable to do
        # beyond logging; trying to message the user back can itself
        # raise the same class of error.
        return

    # For anything else, try to let the affected chat know, best-effort.
    try:
        chat = None
        if isinstance(update, Update):
            if update.effective_chat:
                chat = update.effective_chat
        if chat is not None:
            await context.bot.send_message(
                chat.id,
                "⚠️ Something went wrong handling that — please try again.",
            )
    except Exception as notify_err:
        dbg("error", f"failed to notify chat about error: {notify_err!r}")


# =============================================================
# 🚀 MAIN
# =============================================================
def _parse_cli_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="gsbot2.py",
        description="DevOps Telegram bot for Raspberry Pi 4 media servers.",
    )
    # Accept BOTH `--debug` and `--debug=true/false/1/0/yes/no` styles
    ap.add_argument(
        "--debug",
        nargs="?",
        const="true",          # bare `--debug` → "true"
        default=None,
        metavar="true|false",
        help="Enable verbose debug logging (progress, Jackett URLs, qBit, nav).",
    )
    return ap.parse_args()


def main():
    args = _parse_cli_args()
    if args.debug is not None:
        truthy = str(args.debug).strip().lower() in ("1", "true", "yes", "on", "y")
        set_debug(truthy)

    if not TOKEN:
        raise SystemExit(
            "❌ TELEGRAM_BOT_TOKEN is not set. "
            "Export it before starting: export TELEGRAM_BOT_TOKEN=...")

    print("Starting bot…")
    print(f"   • Debug mode      : {'ON' if DEBUG else 'off'}"
          + ("  (use --debug=false to silence)" if DEBUG else "  (use --debug=true for verbose logs)"))
    print(f"   • Allowed user id : {ALLOWED_USER_ID or '(any)'}")
    print(f"   • Plex container  : {PLEX_CONTAINER}")

    app = build_app()
    import freezeguard
    freezeguard.register(app)     # restarts the bot when its event loop hangs (here, so tgsim never gets it)
    print("Bot is running…")
    # -1: wait for the internet as long as it takes. After a power cut the bot starts before the Pi's own
    # DNS (Pi-hole) does; giving up at once made systemd start it 26 times in two minutes (2026-12-25).
    try:
        app.run_polling(bootstrap_retries=-1)
    finally:
        freezeguard.stop()
    fixer.maybe_reexec()   # /fix → Restart / Update land here


def build_app(bot=None):
    """The bot with every handler and job registered, not started yet.

    main() runs it against Telegram. tgsim.py passes its own `bot` (a DemoAwareBot
    wired to a fake Telegram) to chat with the same handlers offline."""
    # DemoAwareBot holds back the bot's own alerts to a chat while /demo runs there
    # (demo.py). If it can't be built, fall back to the plain bot: Telegram access first.
    if bot is not None:
        app = ApplicationBuilder().bot(bot).build()
    else:
        try:
            import demo
            app = ApplicationBuilder().bot(demo.DemoAwareBot(TOKEN)).build()
        except Exception as e:
            print(f"⚠️ demo bot wrapper failed ({e}); using the plain bot")
            app = ApplicationBuilder().token(TOKEN).build()

    # Global fallback error handler — catches any exception a handler
    # doesn't already deal with locally (see on_error() above) instead of
    # letting python-telegram-bot log "No error handlers are registered".
    app.add_error_handler(on_error)

    # Before anything else: drop every update that isn't from the owner (group -100).
    # Not in a try: the bot must not run without it.
    owner_gate.register(app)

    # IMPORTANT: register the torrent module FIRST so its CallbackQueryHandler
    # with pattern=^dl: takes precedence over the generic on_button below.
    try:
        import demo
        demo.register(app)    # /demo: mock data for showing the bot; gate in group -10 blocks real handlers
    except Exception as e:
        print(f"⚠️ demo mode not loaded: {e}")
    import menu
    menu.register(app)    # /menu home: every command as a button (mn:) + "/" command list
    torrent.register(app)
    import magnet
    magnet.register(app)  # /magnet + pasted magnet links → qBittorrent (mg: callbacks)
    watch.register(app)   # w: callbacks + /follow /watchlist + poll job (before catch-all)
    fixer.register(app)   # /fix + fx: callbacks
    import deploynews
    deploynews.register(app)      # /whatsnew + the "what's new" summary after each auto-update
    import updates_view
    updates_view.register(app)    # /updates + up: callbacks (safe container updates: history, log, images)
    import media_profile
    media_profile.register(app)   # /avprofile + av: callbacks (🎯 My system sort)
    import trackers
    trackers.register(app)        # /trackers + tk: callbacks (private indexer logins)
    import renamer
    renamer.register(app)         # /rename + rn: callbacks (episode naming)
    import mediamounts
    mediamounts.register(app)     # /mediacheck + mm: callbacks (Plex, Jellyfin ↔ mergerfs sync)
    import vpn
    vpn.register(app)             # /vpn: VPN status, change location, reconnect, leak guard (vp:)
    import dnsguard
    dnsguard.register(app)        # /dns + dg: callbacks + guard job (Pi-hole running but not working)
    import streamguard
    streamguard.register(app)     # /stream + sg: callbacks + job (slow qBittorrent while streaming)
    import offsite_view
    offsite_view.register(app)    # /uploads + ul: callbacks (offsite box → Pi copies, live per file)
    import hunt
    hunt.register(app)            # /hunt: PX freeleech worth seeding (its list uses /dl's dl: buttons)
    import ratio
    ratio.register(app)           # /ratio + rto: (private indexer ratio: account + offsite box)
    import scheduler
    scheduler.register(app)       # /schedule + cs: callbacks + job (part-time containers run only in their window)
    import claude_chat
    claude_chat.register(app)     # /claude /cl + cc: callbacks (Claude Code on the Pi)
    import codex_chat
    codex_chat.register(app)      # /codex /co + cx: callbacks (OpenAI Codex on the Pi)
    import ai_usage
    ai_usage.register(app)        # /usage (Claude + Codex)
    import api_log
    api_log.install()             # count every urllib API call (no keys, no query strings)
    api_log.register(app)         # /apilogs + ak: callbacks
    import keys_view
    keys_view.register(app)       # /keys + ky: callbacks (key inventory: names, fingerprints, ages; never values)
    import keys_alert
    keys_alert.register(app)      # daily: a message before a key/token expires or when one stops working
    import checkup
    checkup.register(app)         # daily: what the check-up found that is new (no command: one message a day)
    import alerts_view
    alerts_view.register(app, ensure_user=ensure_user, set_alert=set_alert, is_snoozed=is_snoozed,
                         fmt_duration=fmt_duration, alert_types=ALERT_TYPES,
                         disk_thresholds=DISK_THRESHOLDS, disk_emergency=DISK_EMERGENCY,
                         video_paths=VIDEO_PATHS, check_interval=CHECK_INTERVAL,
                         owner_id=ALLOWED_USER_ID)   # /alerts screen (al:) + alert history
    import autodiag
    autodiag.register(app)        # /diag + ad: callbacks + job (missing drives, stopped containers)
    import freezewatch
    freezewatch.register(app)     # fz: callbacks + job (restarts a running-but-frozen Sonarr/Radarr/Jackett/Jellyfin/Plex once)
    import whatsapp_watch
    whatsapp_watch.register(app)  # /whatsapp + wa: callbacks + job (WhatsApp bot restarted/frozen/stopped → a message; restarts it, capped)
    import logs_view
    logs_view.register(app)       # /docker /logs + dk: callbacks (every container: log, errors, restart)
    import availability_alerts
    availability_alerts.register(app, list_containers=list_containers)   # va: 🔄 Check again under a down alert
    import ai_mode
    ai_mode.register(app)         # sticky /ai + /hermes chat: plain text goes to that AI until /exit (am:)
    import local_ai
    local_ai.register(app)        # /ai (Ollama on the LAN PC, Claude as fallback)
    import hermes
    hermes.register(app)          # /hermes + hm: callbacks (IT agent on the PC, fixes need your tap)
    import backup_check
    backup_check.register(app)    # job: daily tool-call test of the backup Hermes model (off until HERMES_BACKUP_URL)
    import pcpower
    pcpower.register(app)         # /pc + pc: callbacks (which OS the PC runs, reboot into the other)
    import ghrunners
    ghrunners.register(app)       # /ghr + gr: callbacks (self-hosted GitHub runners: online, last job, failed step log)
    import uplink
    uplink.register(app)          # /uplink + upk: callbacks (uplink state, incidents and reports, tunnel self-heal, heartbeat)
    import tunneltrace
    tunneltrace.register(app)     # no command: records where data gets lost when the tunnel's connections die
    features.register(app)        # /features + ft: callbacks (switch bot features and CI settings on/off)
    import rootsteps
    rootsteps.register(app)       # /steps + rs: callbacks + job (sudo steps on the Pi after your tap)
    import ai_torrents
    ai_torrents.register(app)     # 🧠 AI pick on /dl results + download monitor job (at: callbacks)
    import discover
    discover.register(app)        # /discover: genre → acclaimed titles you don't have → 🤖 auto-download
    import tonight
    tonight.register(app)         # /tonight: vibe → TMDb-checked picks → 🤖 auto-download
    import arr_watchlist
    arr_watchlist.register(app)   # /plexwl + aw: callbacks + jobs (Plex watchlist via Radarr/Sonarr)
    import av_interview
    av_interview.register(app)    # /avsetup: AI interview for the 🎯 My system profile (ax: callbacks)
    import speedtest
    speedtest.register(app)       # /speedtest + spd: callbacks (internet, VPN and device speed tests, on demand only)
    import offsite_speed
    offsite_speed.register(app)   # sbs: callbacks (/speedtest offsite: speedtest.net result link that ends in a number)
    import library_sort
    library_sort.register(app)    # /librarysort + ls: callbacks + job (downloads from outside the bot → Movies/Shows)
    import brokenfiles
    brokenfiles.register(app)     # /brokenfiles + bf: callbacks + job (videos with an empty start: .!qB on, re-check, re-download)
    import cleanup
    cleanup.register(app)         # /clean + cln: callbacks (duplicates, junk, public offsite box torrents, PrivIndex list)
    import watchsync_now
    watchsync_now.register(app)   # /watchsync + wsn: callbacks (Plex ⇄ Jellyfin watch progress pass now, on demand only)

    app.add_handler(CommandHandler("start",     start))
    app.add_handler(CommandHandler("menu",      menu_cmd))
    app.add_handler(CommandHandler("help",      help_cmd))
    app.add_handler(CommandHandler("status",    status_cmd))
    app.add_handler(CommandHandler("services",  services_cmd))
    app.add_handler(CommandHandler("top",       top_cmd))
    app.add_handler(CommandHandler("temps",     temps_cmd))
    app.add_handler(CommandHandler("downloads", downloads_cmd))
    app.add_handler(CommandHandler("recent",    recent_cmd))
    app.add_handler(CommandHandler("mounts",    mounts_cmd))
    app.add_handler(CommandHandler("alerts",    alerts_cmd))
    app.add_handler(CommandHandler("snooze",    snooze_cmd))

    # Generic callback handler (does NOT match ^dl:)
    app.add_handler(CallbackQueryHandler(on_button))

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle))

    if app.job_queue:
        app.job_queue.run_repeating(slow_alert_job, interval=CHECK_INTERVAL, first=10)
        app.job_queue.run_repeating(fast_plex_job,  interval=PLEX_CHECK_INTERVAL, first=5)
        if ready_watch.ENABLED:
            app.job_queue.run_repeating(ready_watch_job, interval=ready_watch.POLL_SECONDS, first=20)
        import availability_alerts
        avail_every = availability_alerts.interval_s()
        if avail_every:
            app.job_queue.run_repeating(availability_alert_job, interval=avail_every, first=45,
                                        name="availability_alerts")
            print(f"✅ Down/back-up alerts: every {avail_every}s "
                  f"(after {availability_alerts.confirm_n()} failed checks in a row)")
        if DEBUG:
            async def _heartbeat(_ctx):
                dbg("hb", "alive — bot is polling Telegram")
            app.job_queue.run_repeating(_heartbeat, interval=30, first=15)
        print(f"✅ Slow alert engine : every {CHECK_INTERVAL}s")
        print(f"✅ Fast Plex monitor : every {PLEX_CHECK_INTERVAL}s")
    else:
        print("⚠️ Install: pip install \"python-telegram-bot[job-queue]\"")

    return app


if __name__ == "__main__":
    main()
