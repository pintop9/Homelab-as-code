#!/usr/bin/env python3
"""
offsite_sync.py — pull finished downloads from the offsite box into the Pi's library,
and clean up PrivIndex torrents on the offsite box once they're safe to remove.
=================================================================================
Home is behind CGNAT, so nothing at home can seed. The offsite box downloads
and seeds; the Pi only keeps a copy. Started within seconds of a download finishing by the
offsite-watch service (--watch: asks the offsite box's qBittorrent only what changed, every
OFFSITE_WATCH_SEC = 15 s), with the offsite-sync systemd timer as a fallback every
OFFSITE_WATCH_FALLBACK_MIN = 15 minutes (every OFFSITE_EVERY_MIN = 2 with OFFSITE_WATCH=off).
Install: sudo bash scripts/offsite/install.sh (again after changing those settings).

  0. Only PrivIndex and BookIndex torrents seed: any other finished torrent (public trackers,
     via Sonarr/Radarr or the bot) is stopped, its files kept for the copy (OFFSITE_STOP_PUBLIC=off
     turns this off). A torrent whose tracker isn't known yet, or is marked private, is left alone.
     Seed-only categories (5b) are never stopped: you picked 🌱 Seed only to seed them.
  1. Finished torrents (progress 1) on the offsite box's qBittorrent that aren't
     synced yet (no "synced" tag, not in the state file) are found per category:
     bkx → audiobooks, px-movies → /storage/movies, … (OFFSITE_DEST).
  2. Each is copied over SSH (outbound, so CGNAT doesn't matter; the offsite box provider doesn't count
     SSH/SFTP traffic against the upload quota), with rclone (default: several files and
     several streams per file at once, so all 4 Pi cores encrypt and the NL→home latency
     matters less; bigger SFTP packets, OFFSITE_SFTP_CHUNK, and on a CPU without AES
     instructions, like the Pi 4's, the ChaCha20 cipher first, OFFSITE_SFTP_CIPHERS)
     or rsync (one stream, but resumes a half-copied file). It lands in
     a hidden staging folder first (<dest>/.offsite-incoming, on the same drive; OFFSITE_INCOMING
     sets another parent) and is moved into place only when complete, so Plex/Jellyfin never see half a folder. Safe to rerun: finished files are skipped.
     Only after the copy exits 0 and the size checks out: tag "synced" on the offsite box.
     Sonarr/Radarr grabs (categories tv-sonarr / radarr, OFFSITE_ARR) land in a hidden folder inside
     the library they import into (/storage/shows/.offsite-tv-sonarr, /storage/movies/.offsite-radarr),
     and the app is told to import them now (DownloadedEpisodesScan / DownloadedMoviesScan, move
     mode). Same drive and same container mount, so the import is a rename: no second full copy
     on the Pi, and nothing left behind in the staging folder.
     A show grab that is one whole season lands as <Show>/Season N, not under its release name
     (Jellyfin read "… Season 01 [2020-2021] COMPLETE …" as season 120202021). When that season
     folder is already there, or the grab is one episode or several seasons, the release name stays.
     A release packed as RAR volumes (scene releases: name.rar + .r00 … .r69, the only video a
     sample) is unpacked next to its archive first, with 7z or unrar at low priority, because
     Sonarr/Radarr see only the sample and never import it (2026-12-23: four Yellowstone episodes
     sat unimported). Only when the whole set is on the Pi, which the sync alone knows. The
     archive stays, so the copy's size still matches the torrent's. A failed unpack (damaged, a
     password, no room) removes what it wrote and is reported; OFFSITE_UNPACK=off turns it off.
     The bot's show grabs (OFFSITE_SHOW_FOLDERS, default sb-shows,px-shows) land inside the show's
     own folder (/storage/shows/Fauda (2015)/Fauda.S05.1080p…), the one already there for that show
     or a new clean one, never as a folder of their own at the top: Jellyfin makes one show per top
     folder, so a season pack up there showed as a second box (scripts/gsbot/showfolders.py).
  3. Plex + Jellyfin rescan (keys from the bot's .env), one Telegram message.
  4. Public clean-up: a public torrent (the bot's /dl, its followed shows, Sonarr/Radarr) is deleted
     from the offsite box, files included, once the Pi has it: for the bot's grabs the Pi's copy is there
     and at least as big; for Sonarr/Radarr grabs their history says they imported it. "Public" is
     checked against the torrent's own tracker list each time: not private, at least one real tracker,
     none of them PrivIndex / BookIndex. When in doubt it stays. OFFSITE_PUBLIC_DELETE=on (the
     default) deletes, dry only reports, off keeps them; it never runs with OFFSITE_STOP_PUBLIC=off.
  5. PX clean-up (never BKX: those keep seeding for bonus points). A PX torrent and its
     data are deleted from the offsite box only when ALL hold:
       synced, and the Pi's copy is there and at least as big,
       hit-and-run done: seeding time ≥ OFFSITE_PX_MIN_SEED_DAYS or ratio ≥ OFFSITE_PX_MIN_RATIO,
       and older than OFFSITE_PX_MAX_AGE_DAYS, or the offsite box is ≥ OFFSITE_DISK_FULL_PCT full.
     OFFSITE_DELETE_DRY_RUN=true (the default) only logs and tells you what it would delete.
     Every deletion (and would-be deletion) goes to deletions.log.
  5b. Seed-only categories (OFFSITE_SEED_ONLY, default px-hunt,seed: what the bot sends when you answer
     🌱 Seed only to its "copy to the Pi?" question, px-hunt for 🏹 Hunt grabs) are never copied to the
     Pi: they only seed, for upload. They leave the offsite box by the PX rules above minus the Pi-copy
     part: hit-and-run done, and old enough or the offsite box full (dry run too). Public seed-only
     torrents keep seeding and leave by the same rules; BKX ones are never deleted, as above.
  6. Disk warning: when the offsite box passes OFFSITE_QUOTA_WARN_PCT (default 90) of OFFSITE_QUOTA_GB,
     one Telegram message (again every 24 h while it stays there) with how much of it is already on
     the Pi, and a ✅ once it's back under. Usage is measured at most once an hour. off turns it off.

A destination on the SD card (its drive or mergerfs pool isn't mounted) is never copied to: the torrent
waits and you get the usual problem message (OFFSITE_SD_GUARD=off allows it).

Unreachable offsite box / failed rsync: one Telegram message (again after 6 h), then a ✅
when it works again. Overlapping runs: a lockfile. A torrent removed by hand on the
offsite box: just forgotten. Standard library only.

  python3 offsite_sync.py              one run (what the timer does)
  python3 offsite_sync.py --check      test the qBittorrent login and SSH, change nothing
  python3 offsite_sync.py --status     what's synced, waiting, and what clean-up would do
  python3 offsite_sync.py --dry-run    one run that copies and deletes nothing
  python3 offsite_sync.py --watch      stay running: sync as soon as a download finishes (the service)

Config: scripts/offsite/offsite.env (git-ignored; template offsite.env.example).
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import http.cookiejar
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
BOT_ENV = os.path.join(REPO, "scripts", "gsbot", ".env")
STATE_DIR = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "offsite-sync")
DAY = 86400
# category → where it lands on the Pi. tv-sonarr / radarr: Sonarr and Radarr's grabs, in a hidden
# folder inside the library they import into (same drive and same container mount, so their import
# is a rename, not a second full copy); sb-*: what the bot sends to the offsite box; bkx / px-*: added
# by hand on the offsite box.
DEFAULT_DEST = ("bkx:/mnt/HDD/downloads/audiobooks,px-movies:/storage/movies,px-shows:/storage/shows,"
                "px:/mnt/HDD/downloads/offsite,"
                "tv-sonarr:/storage/shows/.offsite-tv-sonarr,radarr:/storage/movies/.offsite-radarr,"
                "sb-movies:/storage/movies,sb-shows:/storage/shows,"
                "sb-audiobooks:/mnt/HDD/downloads/audiobooks,sb-other:/mnt/HDD/downloads/offsite")
# the Pi's folder → the same folder inside the Sonarr/Radarr containers (docker-compose.yml). Their
# libraries are mounted at /shows and /movies: an import path on that same mount is a plain rename.
DEFAULT_ARR_PATH_MAP = "/storage/shows:/shows,/storage/movies:/movies,/mnt/HDD/downloads:/downloads"
ARR_COMMANDS = {"sonarr": ("Sonarr", "DownloadedEpisodesScan", "http://127.0.0.1:8989"),
                "radarr": ("Radarr", "DownloadedMoviesScan", "http://127.0.0.1:7878")}


# =============================================================
# config
# =============================================================
USAGE_CMD = 'du -sbD "$HOME" 2>/dev/null | cut -f1'
OLD_USAGE_CMD = 'du -sb "$HOME" 2>/dev/null | cut -f1'


def env_value(v: str) -> str:
    """One .env value: "quoted" or 'quoted' (a # inside stays), or bare; a "   # comment" after either is
    dropped. KEY="a b"   # note → a b (before, the quotes stayed when a comment followed)."""
    v = v.strip()
    if len(v) >= 2 and v[0] in "\"'":
        end = v.find(v[0], 1)
        if end > 0 and re.match(r"\s+#", v[end + 1:]):
            return v[1:end]             # "value"   # comment
        if v[-1] == v[0]:
            return v[1:-1]              # the whole value quoted (a quote inside stays, as before)
    return "" if v.startswith("#") else re.split(r"\s+#", v, maxsplit=1)[0].strip()   # "value   # comment"
def read_env(path: str) -> dict:
    out = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = env_value(v)
    except OSError:
        pass
    return out


def _off_or(v: str) -> str:
    """'' for off / none / false / 0 (meaning: leave rclone's own default), else the value."""
    return "" if v.strip().lower() in ("", "off", "none", "false", "no", "0", "default") else v.strip()


class Config:
    def __init__(self, path: str):
        e = {**read_env(path), **{k: v for k, v in os.environ.items() if k.startswith("OFFSITE_")}}
        self.path = path
        g = lambda k, d="": (e.get(k) or d).strip()
        self.bad: list[str] = []      # settings that aren't numbers: their default is used instead

        def num(key: str, default: float) -> float:
            """A number setting. A typo no longer stops the sync (and the watcher with it): the default
            is used, and --check and the log say which setting to fix."""
            raw = g(key)
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError:
                self.bad.append(f"{key}={raw!r} isn't a number: using {default:g}")
                return default
        self.qbit_url = g("OFFSITE_QBIT_URL").rstrip("/")
        self.qbit_user = g("OFFSITE_QBIT_USER")
        self.qbit_pass = g("OFFSITE_QBIT_PASS")
        self.ssh_host = g("OFFSITE_SSH_HOST")
        self.ssh_user = g("OFFSITE_SSH_USER")
        self.ssh_port = g("OFFSITE_SSH_PORT", "22")
        self.ssh_key = os.path.expanduser(g("OFFSITE_SSH_KEY", "~/.ssh/offsite_ed25519"))
        self.dest = {}
        for part in g("OFFSITE_DEST", DEFAULT_DEST).split(","):
            if ":" in part:
                cat, path_ = part.split(":", 1)
                self.dest[cat.strip().lower()] = path_.strip()
        self.default_dest = g("OFFSITE_DEFAULT_DEST")
        # categories that get only video, subtitles and archives (see files_to_copy); "off" = copy everything
        vo = _off_or(g("OFFSITE_VIDEO_ONLY", "sb-movies,sb-shows,sb-small,px-movies,px-shows,tv-sonarr,radarr"))
        self.video_only = {c.strip().lower() for c in vo.split(",") if c.strip() and c.strip().lower() != "off"}
        # categories for what the owner picks by hand: a program (.exe …) is copied like any other file
        po = _off_or(g("OFFSITE_PROGRAMS_OK", "sb-other,px"))
        self.programs_ok = {c.strip().lower() for c in po.split(",") if c.strip() and c.strip().lower() != "off"}
        # categories that only seed on the offsite box and are never copied to the Pi (the bot's Hunt grabs)
        self.seed_only = {c.strip().lower() for c in g("OFFSITE_SEED_ONLY", "px-hunt,seed").split(",")
                          if c.strip() and c.strip().lower() not in ("off", "none")}
        self.transfer = g("OFFSITE_TRANSFER", "rclone").lower()
        self.parallel = g("OFFSITE_PARALLEL", "4")          # rclone: files at once
        self.streams = g("OFFSITE_STREAMS", "4")            # rclone: streams per big file
        # rclone SFTP packet size: rclone's default is the RFC's 32k; OpenSSH takes up to 256k, and
        # bigger packets mean fewer round trips on the long offsite box → home link. off = rclone's default.
        self.sftp_chunk = _off_or(g("OFFSITE_SFTP_CHUNK", "255k"))
        self.sftp_concurrency = _off_or(g("OFFSITE_SFTP_CONCURRENCY"))   # requests in flight per file
        # auto = ChaCha20 first when this CPU has no AES instructions (Pi 4), else rclone's own order
        self.sftp_ciphers = _off_or(g("OFFSITE_SFTP_CIPHERS", "auto"))
        # KiB/s for both tools; rclone also takes a schedule, e.g. "08:00,4M 23:00,off"
        self.bwlimit = g("OFFSITE_BWLIMIT", g("OFFSITE_BWLIMIT_KBPS", "0"))
        self.scan = g("OFFSITE_SCAN", "on").lower() not in ("off", "0", "false", "no")
        self.notify_on = g("OFFSITE_NOTIFY", "on").lower() not in ("off", "0", "false", "no")
        self.dry_delete = g("OFFSITE_DELETE_DRY_RUN", "true").lower() not in ("false", "0", "off", "no")
        self.min_seed_days = num("OFFSITE_PX_MIN_SEED_DAYS", 10.0)
        self.min_ratio = num("OFFSITE_PX_MIN_RATIO", 1.0)
        self.max_age_days = num("OFFSITE_PX_MAX_AGE_DAYS", 30.0)
        self.disk_full_pct = num("OFFSITE_DISK_FULL_PCT", 80.0)
        # Only PrivIndex and BookIndex torrents keep seeding on the offsite box: anything else
        # (public trackers, via Sonarr/Radarr or the bot) is stopped once it has finished downloading.
        self.stop_public = g("OFFSITE_STOP_PUBLIC", "on").lower() not in ("off", "0", "false", "no")
        # ...and once the Pi has it, deleted from the offsite box (on | dry = only report | off)
        pd = g("OFFSITE_PUBLIC_DELETE", "on").lower()
        self.public_delete = ("off" if pd in ("off", "0", "false", "no") or not self.stop_public
                              else "dry" if pd in ("dry", "dry-run", "dry_run", "report") else "on")
        # Where copies wait until complete: <this>/<dest folder's name>. Empty = next to each dest.
        self.incoming = g("OFFSITE_INCOMING").rstrip("/")
        # show grabs land inside the show's own folder, not at the top of the library (off = at the top)
        sf = g("OFFSITE_SHOW_FOLDERS", "sb-shows,px-shows")
        self.show_folders = set() if sf.lower() in ("off", "0", "false", "no") else \
            {c.strip().lower() for c in sf.split(",") if c.strip()}
        # never copy onto the SD card: a library pool or drive that isn't mounted leaves its empty
        # mount folder on /, and a copy there would fill the card and hide behind the pool later
        self.sd_guard = g("OFFSITE_SD_GUARD", "on").lower() not in ("off", "0", "false", "no")
        self.quota_gb = num("OFFSITE_QUOTA_GB", 1000.0)
        if self.quota_gb <= 0:
            self.bad.append(f"OFFSITE_QUOTA_GB={self.quota_gb:g} must be above 0: using 1000")
            self.quota_gb = 1000.0
        # warn on Telegram when the offsite box is this full (% of OFFSITE_QUOTA_GB); off / 0 = never
        qw = g("OFFSITE_QUOTA_WARN_PCT", "90").lower()
        try:
            self.quota_warn_pct = 0.0 if qw in ("off", "false", "no", "") else max(0.0, float(qw))
        except ValueError:
            self.bad.append(f"OFFSITE_QUOTA_WARN_PCT={qw!r} isn't a number: using 90")
            self.quota_warn_pct = 90.0
        # An offsite box whose home is a symlink answered the first default with the link's
        # own size (16 bytes), so the quota warning and the "disk full" clean-up never fired.
        # -D follows it; an offsite.env copied from the old example gets the new default too.
        self.usage_cmd = g("OFFSITE_USAGE_CMD", USAGE_CMD)
        if self.usage_cmd == OLD_USAGE_CMD:
            self.usage_cmd = USAGE_CMD
        self.copy_timeout = int(num("OFFSITE_COPY_TIMEOUT_MIN", 360.0)) * 60
        # Sonarr/Radarr on the Pi send their grabs to the offsite box under these categories; after the
        # copy, the app is told to import it now (instead of waiting and warning "path not found").
        self.arr = {}
        for part in g("OFFSITE_ARR", "tv-sonarr:sonarr,radarr:radarr").split(","):
            if ":" in part:
                cat, app = part.split(":", 1)
                if app.strip().lower() in ARR_COMMANDS:
                    self.arr[cat.strip().lower()] = app.strip().lower()
        self.arr_import = g("OFFSITE_ARR_IMPORT", "on").lower() not in ("off", "0", "false", "no")
        # a grab of theirs that the sync refuses (a program in it, no video): marked as failed there, so the
        # release is blocklisted and they look for another one. Its torrent stays on the offsite box (stopped).
        self.arr_fail_fakes = g("OFFSITE_ARR_FAIL_FAKES", "on").lower() not in ("off", "0", "false", "no")
        # a release packed as RAR volumes is unpacked after the copy, before Sonarr/Radarr look at it
        self.unpack = g("OFFSITE_UNPACK", "on").lower() not in ("off", "0", "false", "no")
        self.unpack_timeout = int(num("OFFSITE_UNPACK_TIMEOUT_MIN", 60.0)) * 60
        # the Pi's folder → the same folder inside the Sonarr/Radarr containers. Pairs you set win;
        # the defaults fill in folders you didn't list. Longest match first.
        pairs: dict[str, str] = {}
        for raw in (g("OFFSITE_ARR_PATH_MAP"), DEFAULT_ARR_PATH_MAP):
            for part in raw.split(","):
                host, sep, inside = part.strip().partition(":")
                host = host.rstrip("/")
                if sep and host and host not in pairs:
                    pairs[host] = inside.rstrip("/")
        self.arr_path_map = sorted(pairs.items(), key=lambda p: -len(p[0]))
        self.arr_appdata = g("OFFSITE_ARR_APPDATA", "/mnt/HDD/appdata")
        # --watch (the offsite-watch service): look every watch_sec, sync when a download finishes
        self.watch = g("OFFSITE_WATCH", "on").lower() not in ("off", "0", "false", "no")
        try:
            self.watch_sec = max(5, int(g("OFFSITE_WATCH_SEC", "15")))
        except ValueError:
            self.bad.append(f"OFFSITE_WATCH_SEC={g('OFFSITE_WATCH_SEC')!r} isn't a whole number: using 15")
            self.watch_sec = 15

    def missing(self) -> list[str]:
        need = {"OFFSITE_QBIT_URL": self.qbit_url, "OFFSITE_QBIT_USER": self.qbit_user,
                "OFFSITE_QBIT_PASS": self.qbit_pass, "OFFSITE_SSH_HOST": self.ssh_host,
                "OFFSITE_SSH_USER": self.ssh_user}
        return [k for k, v in need.items() if not v]


# =============================================================
# small helpers: log, state, Telegram, Plex/Jellyfin
# =============================================================
def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def load_state() -> dict:
    try:
        with open(os.path.join(STATE_DIR, "state.json"), encoding="utf-8") as fh:
            st = json.load(fh)
    except (OSError, ValueError):
        st = {}
    st.setdefault("synced", {})       # hash → {name, category, path, size, at}
    st.setdefault("notified", {})     # hash → "would-delete" already told
    st.setdefault("error", None)      # {sig, at}
    st.setdefault("usage", None)      # {used, at}
    st.setdefault("quota_warn", None) # {at, pct}: last "offsite box nearly full" message
    return st


def save_state(st: dict) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    text = json.dumps(st, indent=1)
    try:
        with open(os.path.join(STATE_DIR, "state.json"), encoding="utf-8") as fh:
            if fh.read() == text:
                return     # nothing changed: a quiet run every few minutes doesn't rewrite the SD card
    except OSError:
        pass
    # write a temp file, flush it to disk, then swap it in atomically: an interrupted run or
    # a power cut (SD card) leaves either the old or the new state.json, never half of one
    tmp = os.path.join(STATE_DIR, "state.json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, os.path.join(STATE_DIR, "state.json"))
    try:
        dfd = os.open(STATE_DIR, os.O_RDONLY)
        try:
            os.fsync(dfd)          # make the rename itself durable
        finally:
            os.close(dfd)
    except OSError:
        pass


def deletion_log(line: str) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(os.path.join(STATE_DIR, "deletions.log"), "a", encoding="utf-8") as fh:
        fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")


def telegram(cfg: Config, text: str) -> None:
    if not cfg.notify_on:
        return
    bot = read_env(BOT_ENV)
    token, chat = bot.get("TELEGRAM_BOT_TOKEN", ""), bot.get("TELEGRAM_ALLOWED_USER_ID", "")
    if not (token and chat):
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text[:4000]}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=15).read()
    except Exception as e:  # never let a Telegram hiccup stop the sync
        log(f"telegram failed: {e}")


def fail_once(cfg: Config, st: dict, what: str) -> None:
    """Same problem → one message, again after 6 h."""
    log(f"✘ {what}")
    sig = hashlib.md5(what.encode()).hexdigest()[:12]
    prev = st.get("error") or {}
    if prev.get("sig") != sig or time.time() - prev.get("at", 0) > 6 * 3600:
        telegram(cfg, f"📦❌ Offsite box sync: {what}")
        st["error"] = {"sig": sig, "at": time.time()}


def recovered(cfg: Config, st: dict) -> None:
    if st.get("error"):
        st["error"] = None
        telegram(cfg, "📦✅ Offsite box sync works again.")


def rescan_libraries() -> list[str]:
    """Ask Plex and Jellyfin to look for new files (same keys the bot uses)."""
    bot, done = read_env(BOT_ENV), []
    plex_url = (bot.get("PLEX_URL") or "http://127.0.0.1:32400").rstrip("/")
    if bot.get("PLEX_TOKEN"):
        try:
            q = urllib.parse.urlencode({"X-Plex-Token": bot["PLEX_TOKEN"]})
            urllib.request.urlopen(f"{plex_url}/library/sections/all/refresh?{q}", timeout=15).read()
            done.append("Plex")
        except Exception as e:
            log(f"Plex scan failed: {e}")
    jf_url = (bot.get("JELLYFIN_URL") or "http://127.0.0.1:8096").rstrip("/")
    if bot.get("JELLYFIN_API_KEY"):
        try:
            req = urllib.request.Request(f"{jf_url}/Library/Refresh", data=b"", method="POST",
                                         headers={"Authorization": f'MediaBrowser Token="{bot["JELLYFIN_API_KEY"]}"'})
            urllib.request.urlopen(req, timeout=15).read()
            done.append("Jellyfin")
        except Exception as e:
            log(f"Jellyfin scan failed: {e}")
    return done


def arr_api_key(cfg: Config, app: str) -> str:
    """The app's API key: the bot's .env (SONARR_API_KEY / RADARR_API_KEY), else its config.xml."""
    key = (read_env(BOT_ENV).get(f"{app.upper()}_API_KEY") or "").strip()
    if key:
        return key
    try:
        with open(os.path.join(cfg.arr_appdata, app, "config", "config.xml"), encoding="utf-8") as fh:
            m = re.search(r"<ApiKey>([^<]+)</ApiKey>", fh.read())
        return m.group(1).strip() if m else ""
    except OSError:
        return ""


def arr_path(cfg: Config, path: str) -> str:
    """The Pi's path as the Sonarr/Radarr container sees it (OFFSITE_ARR_PATH_MAP)."""
    for host, inside in cfg.arr_path_map:
        if path == host or path.startswith(host + "/"):
            return inside + path[len(host):]
    return path


def arr_import(cfg: Config, t: dict, path: str) -> str:
    """Tell Sonarr/Radarr that this grab is on the Pi now, so it imports it at once.
    Returns '' when the torrent isn't theirs, else a short note for the log/Telegram."""
    app = cfg.arr.get((t.get("category") or "").lower())
    if not app or not cfg.arr_import:
        return ""
    label, command, default_url = ARR_COMMANDS[app]
    key = arr_api_key(cfg, app)
    if not key:
        return f"{label}: no API key ({app.upper()}_API_KEY), it imports on its own check"
    url = (read_env(BOT_ENV).get(f"{app.upper()}_URL") or default_url).rstrip("/")
    body = json.dumps({"name": command, "path": arr_path(cfg, path),
                       # Sonarr/Radarr know a qBittorrent download by its hash in capitals
                       "downloadClientId": (t.get("hash") or "").upper(),
                       # the Pi's copy only exists to be imported: the offsite box does the seeding
                       "importMode": "Move"}).encode()
    req = urllib.request.Request(f"{url}/api/v3/command", data=body, method="POST",
                                 headers={"X-Api-Key": key, "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        log(f"{label} import request failed: {e}")
        return f"{label} import request failed, it imports on its own check"
    return f"{label} importing"


# =============================================================
# packed releases
VIDEO_EXT = (".mkv", ".mp4", ".m4v", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".mpg")
SIDE_DIRS = {"sample", "samples", "subs", "subtitles", "proof", "extras", "featurettes"}
PART_VOLUME = re.compile(r"\.part(\d+)\.rar$", re.I)


def first_volume(name: str) -> bool:
    """name.rar (its .r00 … follow) or name.part1.rar / .part01.rar; never .part02.rar and up."""
    if not name.lower().endswith(".rar"):
        return False
    m = PART_VOLUME.search(name)
    return not m or int(m.group(1)) == 1


def packed_sets(path: str) -> list[str]:
    """The first volume of every RAR set that hides a release's video: sets in a folder with no
    video of its own (a sample doesn't count). Sample/, Subs/ and Proof/ are never looked into."""
    out = []
    if not os.path.isdir(path):
        return out
    for root, dirs, files in os.walk(path):
        dirs[:] = sorted(d for d in dirs if d.lower() not in SIDE_DIRS)
        if any(f.lower().endswith(VIDEO_EXT) and "sample" not in f.lower() for f in files):
            continue      # the video is already here (unpacked before, or never packed)
        out += [os.path.join(root, f) for f in sorted(files)
                if first_volume(f)]
    return out


def unpack_cmd(first: str, tool: str) -> list[str]:
    folder = os.path.dirname(first)
    if os.path.basename(tool).startswith("unrar"):
        cmd = [tool, "x", "-o+", "-inul", "-p-", first, folder + os.sep]
    else:   # 7z / 7zz / 7za: quiet, overwrite a leftover from an interrupted run, never ask for a password
        cmd = [tool, "x", "-y", "-bso0", "-bsp0", "-p", f"-o{folder}", first]
    pre = ["nice", "-n", "15"] + (["ionice", "-c3"] if shutil.which("ionice") else [])
    return pre + cmd


def unpack(cfg: Config, path: str) -> tuple[int, list[str]]:
    """Unpack a copied release's RAR sets next to their archives. (sets unpacked, problems).
    Nothing to unpack is (0, []). A set that fails leaves no half-written file behind."""
    if not cfg.unpack:
        return 0, []
    firsts = packed_sets(path)
    if not firsts:
        return 0, []
    tool = next((w for w in map(shutil.which, ("7z", "7zz", "7za", "unrar")) if w), "")   # its full path
    if not tool:
        return 0, ["packed as RAR and no 7z or unrar on the Pi (sudo apt install 7zip): not unpacked"]
    done, problems = 0, []
    for first in firsts:
        folder, name = os.path.dirname(first), os.path.basename(first)
        before = set(os.listdir(folder))
        packed = sum(os.path.getsize(os.path.join(folder, f)) for f in before
                     if re.search(r"\.(rar|r\d\d+)$", f, re.I))
        try:
            free = shutil.disk_usage(folder).free
        except OSError:
            free = packed + 1
        if free < packed + 512 * 1024 * 1024:
            problems.append(f"{name}: no room to unpack ({human(packed)} needed, {human(free)} free)")
            continue
        log(f"unpacking {name!r} ({human(packed)})")
        why = ""
        try:
            p = subprocess.run(unpack_cmd(first, tool), capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=cfg.unpack_timeout)
            if p.returncode != 0:
                why = (p.stderr or p.stdout or "").strip().splitlines()[-1:] or [f"exit {p.returncode}"]
                why = f"{os.path.basename(tool)} failed ({why[0][:120]})"
        except subprocess.TimeoutExpired:
            why = f"{os.path.basename(tool)} took over {cfg.unpack_timeout // 60} min"
        except OSError as e:
            why = f"{os.path.basename(tool)} didn't start ({e})"
        new = sorted(set(os.listdir(folder)) - before)
        if not why and not any(f.lower().endswith(VIDEO_EXT) for f in new):
            why = "no video inside"
        if why:
            for f in new:   # only what this run wrote: never the archive, never the sample
                gone = os.path.join(folder, f)
                try:
                    shutil.rmtree(gone) if os.path.isdir(gone) else os.remove(gone)
                except OSError:
                    pass
            problems.append(f"{name}: not unpacked, {why}")
        else:
            done += 1
    return done, problems


# =============================================================
# offsite box: qBittorrent Web API + SSH
# =============================================================
class QbitError(Exception):
    pass


class Qbit:
    def __init__(self, cfg: Config):
        self.base = cfg.qbit_url
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.user, self.pw = cfg.qbit_user, cfg.qbit_pass

    def _req(self, path: str, form: dict | None = None, timeout: int = 30, _again: bool = True) -> bytes:
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        req = urllib.request.Request(self.base + path, data=data, headers={"Referer": self.base})
        try:
            with self.op.open(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            # 403 = the login expired: qBittorrent drops a session after an hour idle, and one
            # run can copy for longer than that (2026-12-18: 81 GB, then addTags got 403 and the
            # run failed). Log in again once and retry.
            if e.code == 403 and _again and path != "/api/v2/auth/login":
                self.login()
                return self._req(path, form, timeout, _again=False)
            raise QbitError(f"{path}: HTTP {e.code}") from None
        except Exception as e:
            raise QbitError(f"can't reach the offsite box's qBittorrent ({type(e).__name__}: {e})") from None

    def login(self) -> None:
        body = self._req("/api/v2/auth/login", {"username": self.user, "password": self.pw})
        # qBittorrent < 5 answers "Ok."; 5.x answers 204 with no body (a refusal is "Fails.")
        if body.strip() not in (b"Ok.", b""):
            raise QbitError("qBittorrent login refused (OFFSITE_QBIT_USER / OFFSITE_QBIT_PASS?)")

    def torrents(self) -> list[dict]:
        return json.loads(self._req("/api/v2/torrents/info"))

    def maindata(self, rid: int = 0) -> dict:
        """/sync/maindata: with rid=0 every torrent, after that only what changed since that rid
        (a few hundred bytes when nothing did). full_update=true means: start over from this list."""
        return json.loads(self._req(f"/api/v2/sync/maindata?rid={int(rid)}"))

    def add_tag(self, h: str, tag: str) -> None:
        self._req("/api/v2/torrents/addTags", {"hashes": h, "tags": tag})

    def delete(self, h: str) -> None:
        self._req("/api/v2/torrents/delete", {"hashes": h, "deleteFiles": "true"})

    def trackers(self, h: str) -> list[dict]:
        return json.loads(self._req("/api/v2/torrents/trackers?hash=" + urllib.parse.quote(h)))

    def properties(self, h: str) -> dict:
        return json.loads(self._req("/api/v2/torrents/properties?hash=" + urllib.parse.quote(h)))

    def files(self, h: str) -> list[dict]:
        return json.loads(self._req("/api/v2/torrents/files?hash=" + urllib.parse.quote(h)))

    def start(self, hashes: list[str]) -> None:
        """Start (qBittorrent 5) or resume (qBittorrent 4) torrents."""
        form = {"hashes": "|".join(hashes)}
        try:
            self._req("/api/v2/torrents/start", form)
        except QbitError as e:
            if "HTTP 404" not in str(e):
                raise
            self._req("/api/v2/torrents/resume", form)

    def stop(self, hashes: list[str]) -> None:
        """Stop (qBittorrent 5) or pause (qBittorrent 4) torrents; their files stay."""
        form = {"hashes": "|".join(hashes)}
        try:
            self._req("/api/v2/torrents/stop", form)
        except QbitError as e:
            if "HTTP 404" not in str(e):
                raise
            self._req("/api/v2/torrents/pause", form)


def ssh_base(cfg: Config) -> list[str]:
    ctl = os.path.join(os.path.expanduser("~/.ssh"), f"offsite-mux-{cfg.ssh_host}")
    return ["ssh", "-i", cfg.ssh_key, "-p", str(cfg.ssh_port), "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=30",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"ControlPath={ctl}", "-o", "ControlMaster=auto", "-o", "ControlPersist=1000"]


def ssh_run(cfg: Config, command: str, timeout: int = 120) -> tuple[int, str]:
    try:
        p = subprocess.run(ssh_base(cfg) + [f"{cfg.ssh_user}@{cfg.ssh_host}", command],
                           capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, "timed out"


def offsite_used_pct(cfg: Config, st: dict) -> float | None:
    """How full the offsite box is, against our quota (cached 1 h: du on 1 TB takes a while).
    qBittorrent's free_space_on_disk is the whole shared disk, not our 1 TB."""
    u = st.get("usage") or {}
    if u and time.time() - u.get("at", 0) < 3600:
        used = u.get("used")
    else:
        rc, out = ssh_run(cfg, cfg.usage_cmd, timeout=600)
        try:
            used = int(out.split()[0]) if rc == 0 and out else None
        except (ValueError, IndexError):
            used = None
        if used is not None:
            st["usage"] = {"used": used, "at": time.time()}
    if used is None:
        return None
    return used * 100.0 / (cfg.quota_gb * 1e9)


# =============================================================
# the work
# =============================================================
def kind(t: dict) -> str:
    """'bkx', 'px' or '' — by category first, else by tracker URL."""
    cat = (t.get("category") or "").lower()
    if cat == "bkx" or cat.startswith("bkx-"):
        return "bkx"
    if cat == "px" or cat.startswith("px-"):
        return "px"
    tr = (t.get("tracker") or "").lower()
    if "bookindex" in tr:
        return "bkx"
    if "privindex" in tr or "privindex-cdn" in tr:
        return "px"
    return ""


def seed_only(cfg: Config, t: dict) -> bool:
    """A torrent that only seeds on the offsite box (OFFSITE_SEED_ONLY): never copied to the Pi."""
    return (t.get("category") or "").lower() in cfg.seed_only


def dest_for(cfg: Config, t: dict) -> str:
    cat = (t.get("category") or "").lower()
    if cat in cfg.seed_only:
        return ""             # seeds only: no copy, whatever OFFSITE_DEST says (its px: fallback too)
    if cat in cfg.dest:
        return cfg.dest[cat]
    k = kind(t)
    if k and k in cfg.dest:
        return cfg.dest[k]
    return cfg.default_dest


def local_size(path: str) -> int:
    if os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d != ".rsync-partial"]
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def tags_of(t: dict) -> set[str]:
    return {x.strip() for x in (t.get("tags") or "").split(",") if x.strip()}


def rclone_remote(cfg: Config, path: str) -> str:
    """An inline rclone SFTP remote: no rclone config file needed."""
    opts = [f"host={cfg.ssh_host}", f"user={cfg.ssh_user}", f"port={cfg.ssh_port}",
            f"key_file='{cfg.ssh_key}'", "ask_password=false"]
    kh = os.path.expanduser("~/.ssh/known_hosts")
    if os.path.exists(kh):
        opts.append(f"known_hosts_file='{kh}'")      # check the offsite box's host key, like ssh does
    return ":sftp," + ",".join(opts) + ":" + path


# preferred SFTP ciphers on a CPU without AES instructions (Pi 4): ChaCha20 is done fast in software,
# AES isn't. The AES ones stay in the list as fallbacks, so any OpenSSH server still matches one.
CHACHA_FIRST = ("chacha20-poly1305@openssh.com aes128-gcm@openssh.com aes256-gcm@openssh.com "
                "aes128-ctr aes192-ctr aes256-ctr")
_rclone_flags: dict = {}


def rclone_knows(flag: str) -> bool:
    """True when the installed rclone has this flag (from `rclone help flags`, asked once per process).
    An older rclone (Debian's) may lack the SFTP tuning flags: they're then left out, not an error."""
    if "all" not in _rclone_flags:
        try:
            out = subprocess.run(["rclone", "help", "flags"], capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        _rclone_flags["all"] = set(re.findall(r"--[a-z0-9-]+", out or ""))
    return flag in _rclone_flags["all"]


def cpu_has_aes(cpuinfo: str = "/proc/cpuinfo") -> bool:
    """True when the CPU has AES instructions ("aes" in its flags / Features). The Pi 4 has none,
    the Pi 5 has them. Unknown (no /proc/cpuinfo) counts as yes: then nothing is changed."""
    try:
        with open(cpuinfo, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return True
    flags = [l.split(":", 1)[1].split() for l in text.splitlines()
             if ":" in l and l.split(":", 1)[0].strip().lower() in ("features", "flags")]
    return not flags or any("aes" in f for f in flags)


def sftp_flags(cfg: Config) -> list[str]:
    """rclone flags that make SFTP faster on a long link: bigger packets, more of them in flight,
    and a cipher this CPU is quick at. Only what's set, and only flags the installed rclone knows."""
    ciphers = cfg.sftp_ciphers
    if ciphers.lower() == "auto":
        ciphers = "" if cpu_has_aes() else CHACHA_FIRST
    out = []
    for flag, value in (("--sftp-chunk-size", cfg.sftp_chunk), ("--sftp-concurrency", cfg.sftp_concurrency),
                        ("--sftp-ciphers", ciphers), ("--sftp-idle-timeout", "2m")):
        if rclone_knows(flag) and value:
            out.append(f"{flag}={value}")
    return out


def transfer_cmd(cfg: Config, remote: str, target: str, name: str, listing: str = "") -> tuple[str, list[str]]:
    """(tool, command) copying the offsite box's `remote` into the folder `target`; with `listing` (a file with
    one path per line, inside `remote`) only those files."""
    tool = cfg.transfer
    if tool == "rclone" and not shutil.which("rclone"):
        log("rclone isn't installed (sudo apt install rclone): using rsync this time")
        tool = "rsync"
    if tool == "rclone":
        # copyto: a file lands as target/name, a folder's contents go into target/name
        cmd = ["rclone", "copyto", rclone_remote(cfg, remote), os.path.join(target, name),
               f"--transfers={cfg.parallel}", f"--multi-thread-streams={cfg.streams}",
               "--multi-thread-cutoff=32M",   # start multi-threading earlier: NL→home latency means
               "--buffer-size=64M",           # one stream per file is slow even for small files
               "--retries=3", "--low-level-retries=10",
               "--stats=60s", "--log-level=NOTICE"] + sftp_flags(cfg)
        if cfg.bwlimit not in ("", "0"):
            cmd.append(f"--bwlimit={cfg.bwlimit}")
        if listing:
            cmd.append(f"--files-from-raw={listing}")
        return tool, cmd
    cmd = ["rsync", "-a", "--protect-args", "--partial", "--partial-dir=.rsync-partial",
           "-e", " ".join(shlex.quote(x) for x in ssh_base(cfg))]
    if cfg.bwlimit not in ("", "0"):
        cmd.append(f"--bwlimit={cfg.bwlimit}")
    if listing:
        cmd += [f"--files-from={listing}", f"{cfg.ssh_user}@{cfg.ssh_host}:{remote}/", os.path.join(target, name) + "/"]
    else:
        cmd += [f"{cfg.ssh_user}@{cfg.ssh_host}:{remote}", target + "/"]
    return tool, cmd


LEGACY_STAGING = ".offsite-incoming"   # default staging folder, hidden inside the destination


def incoming_dir(cfg: "Config", dest_root: str) -> str:
    """Where a new copy waits until complete. Default: a hidden folder inside the destination,
    <dest>/.offsite-incoming, so it's on the same drive and the finished copy is renamed in at once
    (Plex, Jellyfin and the bot's alerts skip it). OFFSITE_INCOMING=/some/dir stages in
    /some/dir/<dest's name> instead: only point it at the big drive, never the SD card."""
    dest_root = dest_root.rstrip("/")
    if cfg.incoming:
        return os.path.join(cfg.incoming, os.path.basename(dest_root) or "root")
    return os.path.join(dest_root, LEGACY_STAGING)


def on_root_drive(path: str) -> bool:
    """True when `path` (or the nearest folder of it that exists) is on the same drive as /."""
    p = os.path.abspath(path)
    while not os.path.exists(p) and p != os.path.dirname(p):
        p = os.path.dirname(p)
    try:
        return os.stat(p).st_dev == os.stat("/").st_dev
    except OSError:
        return False


_showfolders = None


def showfolders():
    """scripts/gsbot/showfolders.py (standard library only), or None when it can't be loaded."""
    global _showfolders
    if _showfolders is None:
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "showfolders", os.path.join(REPO, "scripts", "gsbot", "showfolders.py"))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _showfolders = mod
        except Exception as e:  # noqa: BLE001 — then copies land at the top, as before
            log(f"showfolders.py: {e!r}: show grabs land at the top of the library")
            _showfolders = False
    return _showfolders or None


def show_folder(cfg: Config, t: dict, dest_root: str, name: str) -> str:
    """The show folder (name only) a show grab goes into inside dest_root, or "" for the top."""
    if (t.get("category") or "").lower() not in cfg.show_folders:
        return ""
    sf = showfolders()
    if sf is None:
        return ""
    try:
        tops = [d for d in os.listdir(dest_root)
                if not d.startswith(".") and os.path.isdir(os.path.join(dest_root, d))]
    except OSError:
        return ""
    sub = sf.folder_for(name, tops, sf.load_aliases())
    return "" if not sub or sub == name or "/" in sub or sub.startswith(".") else sub


def season_folder(t: dict, show_dir: str, name: str) -> str:
    """"Season 3" for a show grab that is one whole season, so it lands as <Show>/Season 3 and not
    under its release name: Jellyfin read "Jujutsu Kaisen - Season 01 [2020-2021] COMPLETE …" as
    season 120202021 (2026-12-22). "" keeps the release name: one episode, several seasons, a single
    file, or a season folder that is already there and isn't this torrent's own copy."""
    sf = showfolders()
    if sf is None or os.path.splitext(name)[1].lower() in VIDEO_EXTS:
        return ""
    number = sf.season_number(name)
    if number is None:
        return ""
    try:
        have = [d for d in os.listdir(show_dir) if os.path.isdir(os.path.join(show_dir, d))]
    except OSError:
        have = []
    there = sf.season_dir(have, number)
    if not there:
        return f"Season {number}"
    # ours from a run that stopped before it was recorded: finish there, don't copy it twice
    return there if os.path.exists(os.path.join(show_dir, there, season_mark(t))) else ""


def season_mark(t: dict) -> str:
    """A hidden empty file in a season folder this sync named: which torrent's copy it is."""
    return f".offsite-{(t.get('hash') or '')[:8]}"


VIDEO_EXTS = (".mkv", ".mp4", ".m4v", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".mpg")


# Files that run on a PC. No movie, show or book needs one, so a torrent that has one is refused whole
# (except in OFFSITE_PROGRAMS_OK, the owner's own picks): on
# 2026-12-25 the bot fetched "Dexter S02E09", which was a 1 GB .exe and a 4-minute clip.
PROGRAM_EXTS = {"exe", "scr", "msi", "bat", "cmd", "lnk", "vbs", "vbe", "wsf", "hta", "ps1", "pif", "cpl", "dll",
                "jar", "apk", "dmg", "pkg", "deb", "rpm"}
COPY_VIDEO_EXTS = {"mkv", "mp4", "avi", "m4v", "mov", "wmv", "ts", "m2ts", "mpg", "mpeg", "webm", "vob", "iso"}
SUB_EXTS = {"srt", "ass", "ssa", "sub", "idx", "sup", "vtt"}
SAMPLE_RX = re.compile(r"(^|[^a-z])sample([^a-z]|$)", re.I)
SAMPLE_MAX = 300_000_000
ARCHIVE_RX = re.compile(r"\.(zip|rar|7z|r\d\d|\d\d\d)$", re.I)


def _ext(name: str) -> str:
    return os.path.splitext(name)[1].lstrip(".").lower()


def refusal(cfg: Config, t: dict, files: list[dict]) -> str:
    """Why this torrent must not be copied to the Pi, or "". Files that weren't downloaded count too: a
    program that qBittorrent skipped (its own file filter) still gives a fake away."""
    names = [f.get("name") or "" for f in files]
    cat = (t.get("category") or "").lower()
    bad = [n for n in names if _ext(n) in PROGRAM_EXTS]
    if bad and (cat not in cfg.programs_ok or cat in cfg.video_only):
        return f"it holds a program ({os.path.basename(bad[0])}), so it's a fake and may be a virus"
    if names and cat in cfg.video_only \
            and not any(_ext(n) in COPY_VIDEO_EXTS or ARCHIVE_RX.search(n) for n in names):
        return "there is no video in it"
    only = files_to_copy(cfg, t, files)
    if only is not None and not any(_ext(f["path"]) in COPY_VIDEO_EXTS or ARCHIVE_RX.search(f["path"]) for f in only):
        return "there is no video in it, only a sample or parts that weren't downloaded"
    return ""


def files_to_copy(cfg: Config, t: dict, files: list[dict]) -> list[dict] | None:
    """For a movie or show: its video, subtitle and archive files, as [{"path" inside the torrent's folder,
    "size"}]. None = copy the torrent as it is (other categories, one single file, nothing to leave out)."""
    if (t.get("category") or "").lower() not in cfg.video_only:
        return None
    root = os.path.basename((t.get("content_path") or "").rstrip("/")) + "/"
    if len(files) < 2 and not any((f.get("name") or "").startswith(root) for f in files):
        return None
    keep = [f for f in files if f.get("priority", 1) != 0
            and (_ext(f["name"]) in COPY_VIDEO_EXTS | SUB_EXTS or ARCHIVE_RX.search(f["name"]))
            and not (SAMPLE_RX.search(f["name"][len(root):] if f["name"].startswith(root) else f["name"])
                     and int(f.get("size") or 0) < SAMPLE_MAX)]
    if len(keep) == len([f for f in files if f.get("priority", 1) != 0]):
        return None
    return [{"path": f["name"][len(root):] if f["name"].startswith(root) else f["name"],
             "size": int(f.get("size") or 0)} for f in keep]


def wanted_size(t: dict) -> int:
    """How much of the torrent the Pi should have: the files copied when some are left out (see files_to_copy)."""
    only = t.get("only")
    return sum(f["size"] for f in only) if only is not None else int(t.get("size") or 0)


def copy_one(cfg: Config, t: dict, dest_root: str, dry: bool) -> tuple[bool, str, str, float]:
    """Copy one torrent's content to the Pi. Returns (ok, local path, message, seconds the copy took)."""
    remote = (t.get("content_path") or "").rstrip("/")
    if not remote:
        return False, "", "no content_path yet (tries again next run)", 0
    name = os.path.basename(remote)
    final = os.path.join(dest_root, name)
    if cfg.sd_guard and on_root_drive(dest_root):
        return False, final, (f"{dest_root} is on the SD card (drive or pool not mounted?): not copied, "
                              "tries again next run (OFFSITE_SD_GUARD=off allows it)"), 0
    if not os.path.exists(final):   # a copy already at the top (started before) is finished where it is
        sub = show_folder(cfg, t, dest_root, name)
        if sub:
            final = os.path.join(dest_root, sub, name)
            season = "" if os.path.exists(final) else season_folder(t, os.path.join(dest_root, sub), name)
            if season:
                final = os.path.join(dest_root, sub, season)
                if os.path.exists(final):   # named and filled by an earlier run that didn't get to record it
                    have = local_size(final)
                    if have >= wanted_size(t):
                        return True, final, f"{human(have)}, already on the Pi", 0
                    final = os.path.join(dest_root, sub, name)
    home = os.path.dirname(final)   # dest_root, or the show's folder inside it
    # new: copy outside the library and move it in when complete; already there: update in place
    target = home if os.path.exists(final) else incoming_dir(cfg, dest_root)
    legacy = os.path.join(dest_root, LEGACY_STAGING)
    if target != home and os.path.exists(os.path.join(legacy, name)):
        target = legacy   # a copy started in the default folder: finish it there
    if t.get("only") is None:
        tool, cmd = transfer_cmd(cfg, remote, target, name)
    else:
        os.makedirs(STATE_DIR, exist_ok=True)
        listing = os.path.join(STATE_DIR, "copy-only.txt")
        with open(listing, "w", encoding="utf-8") as fh:
            fh.write("".join(f["path"] + "\n" for f in t["only"]))
        tool, cmd = transfer_cmd(cfg, remote, target, name, listing)
    if dry:
        return True, final, f"dry run ({tool})", 0
    os.makedirs(target, exist_ok=True)
    log(f"{tool} {name!r} → {target}")
    t0 = time.monotonic()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=cfg.copy_timeout)
    except subprocess.TimeoutExpired:
        return False, final, f"{tool} took over {cfg.copy_timeout // 60} min (continues next run)", 0
    except FileNotFoundError:
        return False, final, f"{tool} isn't installed on the Pi (sudo apt install {tool})", 0
    elapsed = time.monotonic() - t0
    if p.returncode != 0:
        return False, final, f"{tool} exit {p.returncode}: {(p.stderr or p.stdout).strip()[-300:]}", 0
    if target != home:
        src = os.path.join(target, name)
        if os.path.exists(final):   # appeared meanwhile (another tool?): keep both, never overwrite
            final = os.path.join(home, f"{name}.offsite-{t['hash'][:8]}")
        os.makedirs(home, exist_ok=True)
        try:
            os.rename(src, final)
        except OSError as e:
            if e.errno != errno.EXDEV:
                raise
            # staging on another drive than the library: copy it into a hidden folder on the
            # library's drive first (Plex, Jellyfin and the bot's alerts skip it), then rename it in,
            # so nothing ever sees a half-copied folder in the library
            log(f"{name!r}: staging folder is on another drive, copying it into the library")
            hidden = os.path.join(legacy, f"{name}.promote-{t['hash'][:8]}")
            if os.path.lexists(hidden):
                shutil.rmtree(hidden) if os.path.isdir(hidden) else os.remove(hidden)
            os.makedirs(legacy, exist_ok=True)
            shutil.move(src, hidden)
            os.rename(hidden, final)
        if os.path.basename(final) != name and os.path.isdir(final):
            try:   # a season folder named here: mark whose copy it is (see season_folder)
                open(os.path.join(final, season_mark(t)), "a").close()
            except OSError:
                pass
        for empty in (target, legacy):
            try:
                os.rmdir(empty)   # only if empty
            except OSError:
                pass
    want, have = wanted_size(t), local_size(final)
    if have < want:
        return False, final, f"copied, but only {human(have)} of {human(want)} on the Pi", 0
    return True, final, f"{human(have)}, {tool}", elapsed


SEEDING_STATES = {"uploading", "stalledUP", "forcedUP", "queuedUP"}
PRIVATE_HOSTS = ("privindex", "privindex-cdn", "bookindex")


def public_seeding(torrents: list[dict], keep: set | frozenset = frozenset()) -> list[dict]:
    """Finished torrents still seeding that are surely not PrivIndex or BookIndex. When in doubt
    (no tracker known yet, marked private, a private indexer in its magnet), it's left seeding.
    keep: seed-only categories (OFFSITE_SEED_ONLY), which you sent there to seed."""
    out = []
    for t in torrents:
        if (t.get("state") or "") not in SEEDING_STATES or float(t.get("progress") or 0) < 1:
            continue
        if (t.get("category") or "").lower() in keep:
            continue
        if kind(t) or t.get("private") or not (t.get("tracker") or "").strip():
            continue
        magnet = urllib.parse.unquote(t.get("magnet_uri") or "").lower()
        if any(h in magnet for h in PRIVATE_HOSTS):
            continue
        out.append(t)
    return out


def looks_public(t: dict) -> bool:
    """A public torrent by its list row: a known tracker that isn't PrivIndex / BookIndex, not
    marked private, no private indexer in its magnet. Unclear (no working tracker yet, or qBittorrent 4
    with no private field and a private indexer down) → False, so it's treated as private and kept."""
    if kind(t) or t.get("private") or not (t.get("tracker") or "").strip():
        return False
    magnet = urllib.parse.unquote(t.get("magnet_uri") or "").lower()
    return not any(h in magnet for h in PRIVATE_HOSTS)


REAL_TRACKER = re.compile(r"^(https?|udp|wss?)://", re.I)    # not qBittorrent's ** [DHT] ** rows


def surely_public(qb: "Qbit", t: dict) -> bool:
    """True only when the offsite box's qBittorrent shows this torrent is public: not private, at least one
    real tracker, none of them PrivIndex / BookIndex. Anything unclear (an error, no answer,
    no tracker but DHT) → False, so it stays on the offsite box."""
    if kind(t) or t.get("private"):
        return False
    magnet = urllib.parse.unquote(t.get("magnet_uri") or "").lower()
    if any(p in magnet for p in PRIVATE_HOSTS):
        return False
    try:
        urls = [str(r.get("url") or "") for r in qb.trackers(t["hash"])]
        if "private" not in t:      # qBittorrent 4 has no "private" in the list: ask the torrent itself
            if qb.properties(t["hash"]).get("is_private", True) is not False:
                return False
    except (QbitError, ValueError, TypeError, AttributeError):
        return False
    real = [u.lower() for u in urls if REAL_TRACKER.match(u)]
    return bool(real) and not any(p in u for u in real for p in PRIVATE_HOSTS)


def arr_fail(cfg: Config, t: dict) -> str:
    """The sync refused this torrent (refusal): if Sonarr/Radarr grabbed it, mark it as failed there, the way
    their own Activity → Remove → "Blocklist release" does: the release is blocklisted and they search for
    another, and the torrent is left in qBittorrent (removeFromClient=false). Returns '' when it isn't
    theirs or this is off (OFFSITE_ARR_FAIL_FAKES), else a short note for the log/Telegram."""
    app = cfg.arr.get((t.get("category") or "").lower())
    if not app or not cfg.arr_fail_fakes:
        return ""
    label, _cmd, default_url = ARR_COMMANDS[app]
    key = arr_api_key(cfg, app)
    if not key:
        return f"{label}: no API key ({app.upper()}_API_KEY), so it wasn't told; remove it there and search again"
    url = (read_env(BOT_ENV).get(f"{app.upper()}_URL") or default_url).rstrip("/")
    h = (t.get("hash") or "").upper()
    try:
        unknown = "includeUnknownSeriesItems" if app == "sonarr" else "includeUnknownMovieItems"
        req = urllib.request.Request(f"{url}/api/v3/queue?" + urllib.parse.urlencode(
            {"page": 1, "pageSize": 1000, unknown: "true"}), headers={"X-Api-Key": key})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read())
        records = data.get("records") if isinstance(data, dict) else data
        # a season pack is one row per episode, all with the torrent's hash
        ids = [int(x["id"]) for x in records or [] if isinstance(x, dict) and x.get("id") is not None
               and str(x.get("downloadId") or "").upper() == h]
        if not ids:
            return f"{label}: not in its queue any more, so nothing to mark as failed"
        q = urllib.parse.urlencode({"removeFromClient": "false", "blocklist": "true", "skipRedownload": "false"})
        req = urllib.request.Request(f"{url}/api/v3/queue/bulk?{q}", data=json.dumps({"ids": ids}).encode(),
                                     method="DELETE",
                                     headers={"X-Api-Key": key, "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=30).read()
    except Exception as e:
        log(f"{label}: marking {t.get('name')!r} as failed didn't work: {e}")
        return f"{label}: couldn't mark it as failed ({str(e)[:80]}); remove it there and search again"
    log(f"{label}: {t.get('name')!r} marked as failed (blocklisted), it searches for another release")
    return f"{label} blocklisted it and searches for another release"


def arr_imported(cfg: Config, app: str, h: str) -> bool | None:
    """Did Sonarr/Radarr import this download? Their history, by the download's hash. None = can't tell."""
    label, _cmd, default_url = ARR_COMMANDS[app]
    key = arr_api_key(cfg, app)
    if not key:
        return None
    url = (read_env(BOT_ENV).get(f"{app.upper()}_URL") or default_url).rstrip("/")
    q = urllib.parse.urlencode({"downloadId": h.upper(), "pageSize": 50, "page": 1})
    req = urllib.request.Request(f"{url}/api/v3/history?{q}", headers={"X-Api-Key": key})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read())
    except Exception as e:
        log(f"{label} history check failed: {e}")
        return None
    records = data.get("records") if isinstance(data, dict) else data
    return any(str(x.get("eventType") or "") == "downloadFolderImported"
               and str(x.get("downloadId") or h).upper() == h.upper()
               for x in records or [] if isinstance(x, dict))


def public_cleanup_candidates(cfg: Config, st: dict, torrents: list[dict], qb: "Qbit",
                              imported=arr_imported) -> list[tuple[dict, str]]:
    """Public torrents that may be deleted from the offsite box now: copied and checked on the Pi
    (Sonarr/Radarr grabs: imported, by their history), with the reason."""
    out = []
    for t in torrents:
        h = t["hash"]
        rec = st["synced"].get(h)
        if float(t.get("progress") or 0) < 1 or "synced" not in tags_of(t) or not rec:
            continue
        if rec.get("deleted_on_offsite") or kind(t) or t.get("private"):
            continue
        if (t.get("state") or "") in SEEDING_STATES:
            continue          # step 0 stops it first; it goes on a later run
        app = cfg.arr.get((t.get("category") or "").lower())
        if app:
            if imported(cfg, app, h) is not True:
                continue      # not imported yet (or can't tell): the offsite box keeps it
            why = f"public, imported by {ARR_COMMANDS[app][0]}"
        else:
            path = rec.get("path") or ""
            want = int(rec.get("wanted") or t.get("size") or 0)   # less when files were left out
            if not path or not os.path.exists(path) or want <= 0 or local_size(path) < want:
                continue      # the Pi's copy isn't there, or is short
            why = f"public, on the Pi ({human(local_size(path))})"
        if not surely_public(qb, t):
            continue
        out.append((t, why))
    return out


def cleanup_candidates(cfg: Config, st: dict, torrents: list[dict]) -> list[tuple[dict, str]]:
    """PX torrents that may be deleted from the offsite box now, with the reason."""
    out, used_pct = [], None
    now = time.time()
    for t in torrents:
        k = kind(t)
        if k != "px" and not (seed_only(cfg, t) and looks_public(t)):
            continue          # BKX (and anything unknown) is never deleted; public seed-only goes like PX
        h = t["hash"]
        rec = st["synced"].get(h)
        if seed_only(cfg, t):
            if float(t.get("progress") or 0) < 1:
                continue      # still downloading
        elif "synced" not in tags_of(t) or not rec:
            continue
        elif rec.get("arr_import"):
            pass              # Sonarr/Radarr moved it into the library (or it's still waiting here)
        elif not (rec.get("path") or "") or not os.path.exists(rec["path"]) \
                or local_size(rec["path"]) < int(rec.get("wanted") or t.get("size") or 0):
            continue          # the Pi's copy isn't there (or is short): keep seeding
        seed_days = float(t.get("seeding_time") or 0) / DAY
        ratio = float(t.get("ratio") or 0)
        if not (seed_days >= cfg.min_seed_days or ratio >= cfg.min_ratio):
            continue          # hit-and-run not done yet
        age_days = (now - float(t.get("added_on") or now)) / DAY
        why = None
        if age_days >= cfg.max_age_days:
            why = f"{age_days:.0f} days old"
        else:
            if used_pct is None:
                used_pct = offsite_used_pct(cfg, st)
            if used_pct is not None and used_pct >= cfg.disk_full_pct:
                why = f"offsite {used_pct:.0f}% full"
        if why:
            out.append((t, f"seeded {seed_days:.1f} d, ratio {ratio:.2f}, {why}"))
    return out


QUOTA_REMIND = 24 * 3600     # while the offsite box stays nearly full, say it again after this long
QUOTA_CLEAR_GAP = 5.0        # "back under" only this many points below the warning: no flapping


def quota_message(cfg: Config, st: dict, torrents: list[dict], pct: float) -> str:
    """The "offsite box nearly full" text: how full, what's already on the Pi, what would free space."""
    used = (st.get("usage") or {}).get("used") or 0
    lines = [f"💾 Offsite box is {pct:.0f}% full ({used / 1e9:.0f} of {cfg.quota_gb:.0f} GB). "
             "When it's full, downloads there stop."]
    on_pi = [t for t in torrents if t["hash"] in st["synced"]
             and not st["synced"][t["hash"]].get("deleted_on_offsite")]
    if on_pi:
        size = sum(int(t.get("size") or 0) for t in on_pi)
        lines.append(f"{len(on_pi)} torrent(s) there are already on the Pi ({size / 1e9:.0f} GB).")
    if cfg.dry_delete:
        lines.append("PrivIndex clean-up only reports for now: OFFSITE_DELETE_DRY_RUN=false in "
                     "scripts/offsite/offsite.env lets it delete PX torrents that finished seeding.")
    if cfg.public_delete != "on":
        lines.append("Public clean-up is off or dry: OFFSITE_PUBLIC_DELETE=on deletes public downloads "
                     "once the Pi has them.")
    lines.append(f"(Warns at {cfg.quota_warn_pct:.0f}%; OFFSITE_QUOTA_WARN_PCT=off turns this off.)")
    return "\n".join(lines)


def quota_check(cfg: Config, st: dict, torrents: list[dict], dry: bool) -> None:
    """Tell once when the offsite box passes OFFSITE_QUOTA_WARN_PCT of its quota, again every 24 h while
    it stays there, and once when it's back under. Never raises: a failed du just skips this run."""
    if not cfg.quota_warn_pct or not cfg.ssh_host:
        return
    pct = offsite_used_pct(cfg, st)     # cached 1 h, so du runs at most hourly
    if pct is None:
        return
    warned = st.get("quota_warn")
    if pct >= cfg.quota_warn_pct:
        if warned and time.time() - float(warned.get("at") or 0) < QUOTA_REMIND:
            return
        text = quota_message(cfg, st, torrents, pct)
        if dry:
            log(f"[dry run] would warn: {text}")
            return
        log(f"⚠ offsite box {pct:.0f}% full (warns at {cfg.quota_warn_pct:.0f}%)")
        telegram(cfg, text)
        st["quota_warn"] = {"at": time.time(), "pct": round(pct, 1)}
    elif warned and pct < cfg.quota_warn_pct - QUOTA_CLEAR_GAP:
        if dry:
            log(f"[dry run] would say the offsite box is back under ({pct:.0f}%)")
            return
        st["quota_warn"] = None
        telegram(cfg, f"💾✅ Offsite box has room again: {pct:.0f}% of {cfg.quota_gb:.0f} GB used.")


def run(cfg: Config, dry: bool) -> int:
    for line in cfg.bad:
        log(f"⚠ offsite.env: {line}")
    st = load_state()
    qb = Qbit(cfg)
    try:
        qb.login()
        torrents = qb.torrents()
    except QbitError as e:
        fail_once(cfg, st, str(e))
        save_state(st)
        return 1

    present = {t["hash"] for t in torrents}
    # grabbed again after the sync deleted it from the offsite box: forget the old copy so it copies again
    for t in torrents:
        rec = st["synced"].get(t["hash"])
        deleted_at = (rec or {}).get("deleted_on_offsite")
        if isinstance(deleted_at, (int, float)) and float(t.get("added_on") or 0) >= deleted_at:
            log(f"{t.get('name')!r} was grabbed again after it left the offsite box: copies to the Pi again")
            st["synced"].pop(t["hash"])
            st["notified"].pop(t["hash"], None)
    # prune synced entries: gone from offsite box (removed by hand) or deleted long ago (>90 days)
    cutoff = time.time() - 90 * DAY
    for h in [h for h in list(st["synced"]) if h not in present]:
        rec = st["synced"][h]
        deleted_at = rec.get("deleted_on_offsite")
        if not rec.get("deleted_on_offsite"):
            log(f"{rec.get('name')!r} is gone from the offsite box (removed by hand?): forgotten")
            st["synced"].pop(h)
            st["notified"].pop(h, None)
        elif isinstance(deleted_at, (int, float)) and deleted_at < cutoff:
            st["synced"].pop(h)   # deleted >90 days ago: no need to keep it
            st["notified"].pop(h, None)

    # 0) public torrents don't seed on the offsite box: stop them as soon as they've finished
    stopped = public_seeding(torrents, cfg.seed_only) if cfg.stop_public else []
    if stopped and dry:
        for t in stopped:
            log(f"[dry run] would stop seeding {t.get('name')!r} (not PrivIndex / BookIndex)")
    elif stopped:
        try:
            qb.stop([t["hash"] for t in stopped])
            for t in stopped:
                log(f"⏹ stopped seeding {t.get('name')!r} (not PrivIndex / BookIndex)")
        except QbitError as e:
            log(f"couldn't stop {len(stopped)} public torrent(s): {e}")

    # 1–2) copy what's finished and new
    copied, problems, skipped = [], [], 0
    for t in torrents:
        if float(t.get("progress") or 0) < 1 or "synced" in tags_of(t) or t["hash"] in st["synced"]:
            continue
        if seed_only(cfg, t):
            continue          # seeds on the offsite box only (OFFSITE_SEED_ONLY): nothing to copy
        dest = dest_for(cfg, t)
        if not dest:
            skipped += 1
            continue
        no = st.get("refused", {}).get(t["hash"])
        if no and no.get("category", "") == (t.get("category") or ""):
            continue            # looked at again once the owner moves it to another category
        try:
            files = qb.files(t["hash"])
        except QbitError as e:        # never copy what couldn't be looked at
            problems.append(f"{t.get('name')}: can't read its file list ({e}), tries again next run")
            continue
        why = refusal(cfg, t, files)
        if why:
            want = next((c for c in sorted(cfg.programs_ok - cfg.video_only) if dest_for(cfg, {**t, "category": c})), "")
            log(f"🚫 {'[dry run] would refuse' if dry else 'refused'} {t.get('name')!r}: {why}")
            if not dry:
                st.setdefault("refused", {})[t["hash"]] = {"name": t.get("name"), "why": why, "at": time.time(),
                                                            "category": t.get("category") or ""}
                save_state(st)
                try:
                    qb.stop([t["hash"]])
                except QbitError as e:
                    log(f"couldn't stop {t.get('name')!r}: {e}")
                arr = arr_fail(cfg, t)   # only a grab of Sonarr's/Radarr's; '' for anything else
                telegram(cfg, f"🚫 Not copied to the Pi: {t.get('name')}\nWhy: {why}.\n"
                              + (f"{arr}.\nIt's stopped on the offsite box; delete it there." if arr else
                                 "It's stopped on the offsite box; delete it there and look for another release.")
                              + (f"\nSure you want it? Set its category to {want} in qBittorrent." if want else ""))
            continue
        if no and not dry:
            # refused before, moved to another category by the owner and fine now: it was stopped when it
            # was refused, so it seeds again (a PrivIndex torrent that stops early is a hit and run)
            st["refused"].pop(t["hash"], None)
            save_state(st)
            if not (cfg.stop_public and looks_public(t)):
                try:
                    qb.start([t["hash"]])
                    log(f"▶ {t.get('name')!r} seeds again: it was refused before, its new category takes it")
                except QbitError as e:
                    log(f"couldn't start {t.get('name')!r} again: {e}")
        t["only"] = files_to_copy(cfg, t, files)
        try:
            ok, path, msg, duration = copy_one(cfg, t, dest, dry)
        except Exception as e:  # one torrent that can't copy must never stop the others
            ok, path, msg, duration = False, "", f"copy failed ({type(e).__name__}: {e})", 0
        if not ok:
            problems.append(f"{t.get('name')}: {msg}")
            continue
        if dry:
            log(f"[dry run] would copy {t.get('name')!r} → {dest} ({msg})")
            continue
        try:
            qb.add_tag(t["hash"], "synced")
        except QbitError as e:
            problems.append(f"{t.get('name')}: copied, but tagging failed ({e})")
        try:
            n_unpacked, unpack_problems = unpack(cfg, path)
        except Exception as e:  # an unpack that goes wrong must not undo a good copy
            n_unpacked, unpack_problems = 0, [f"unpack failed ({type(e).__name__}: {e})"]
        if n_unpacked:
            msg = f"{msg}, unpacked"
        problems += [f"{t.get('name')}: {p}" for p in unpack_problems]
        imported = arr_import(cfg, t, path)
        if imported:
            msg = f"{msg}, {imported}"
        st["synced"][t["hash"]] = {"name": t.get("name"), "category": t.get("category") or "",
                                   "kind": kind(t), "path": path, "size": int(t.get("size") or 0),
                                   "at": time.time(), "arr_import": imported.endswith("importing"),
                                   "copy_seconds": round(duration, 1)}
        if t["only"] is not None:
            st["synced"][t["hash"]]["wanted"] = wanted_size(t)   # some files were left out
        save_state(st)        # after each one: an interrupted run doesn't redo finished copies
        copied.append((t, path, msg))
        log(f"✔ {t.get('name')!r} → {path} ({msg})")
    if skipped:
        log(f"{skipped} finished torrent(s) have no destination for their category (OFFSITE_DEST): left alone")

    if copied:
        # A Sonarr/Radarr grab isn't in the library until it's imported, so a scan now finds
        # nothing new: the bot scans just its folder once the import is done and sends
        # "Ready to watch" when Plex/Jellyfin list it (scripts/gsbot/ready_watch.py).
        need_scan = [c for c in copied if not c[2].endswith("importing")]
        scanned = rescan_libraries() if cfg.scan and need_scan else []
        lines = [f"• {t.get('name')} → {os.path.dirname(p)} ({m})" for t, p, m in copied[:10]]
        more = f"\n… and {len(copied) - 10} more" if len(copied) > 10 else ""
        tail = f"\n🔄 {' + '.join(scanned)} scanning" if scanned else ""
        if len(need_scan) < len(copied):
            tail += "\n📺 \"Ready to watch\" follows as soon as Plex/Jellyfin list the import"
        telegram(cfg, f"📦 From the offsite box ({len(copied)}):\n" + "\n".join(lines) + more + tail)

    # 4) public clean-up: once the Pi has it, it leaves the offsite box
    if cfg.public_delete != "off":
        gone, would = [], []
        for t, why in public_cleanup_candidates(cfg, st, torrents, qb):
            h, name = t["hash"], t.get("name")
            if dry:
                log(f"[dry run] would delete public {name!r} from the offsite box ({why})")
                continue
            if cfg.public_delete == "dry":
                if st["notified"].get(h) != "would-delete":
                    st["notified"][h] = "would-delete"
                    deletion_log(f"WOULD DELETE {h} {name!r} ({why})")
                    would.append(f"• {name} ({why})")
                continue
            try:
                qb.delete(h)
            except QbitError as e:
                problems.append(f"{name}: delete failed ({e})")
                continue
            deletion_log(f"DELETED {h} {name!r} ({why})")
            st["synced"].setdefault(h, {})["deleted_on_offsite"] = time.time()
            save_state(st)
            gone.append(f"• {name} ({why})")
            log(f"🧹 deleted public {name!r} from the offsite box ({why})")
        if gone:
            telegram(cfg, f"🧹 Public downloads removed from the offsite box, still on the Pi ({len(gone)}):\n"
                          + "\n".join(gone[:10]) + (f"\n… and {len(gone) - 10} more" if len(gone) > 10 else ""))
        if would:
            telegram(cfg, f"🧹 (dry run) Would remove these public downloads from the offsite box ({len(would)}):\n"
                          + "\n".join(would[:10]) + (f"\n… and {len(would) - 10} more" if len(would) > 10 else "")
                          + "\nTurn it on with OFFSITE_PUBLIC_DELETE=on in scripts/offsite/offsite.env.")

    # 5) PX clean-up
    for t, why in cleanup_candidates(cfg, st, torrents):
        h, name = t["hash"], t.get("name")
        if cfg.dry_delete or dry:
            if st["notified"].get(h) != "would-delete":       # once per torrent, not every 10 min
                st["notified"][h] = "would-delete"
                deletion_log(f"WOULD DELETE {h} {name!r} ({why})")
                telegram(cfg, f"🧹 (dry run) Would delete from the offsite box: {name}\n{why}\n"
                              "Turn deletions on with OFFSITE_DELETE_DRY_RUN=false in scripts/offsite/offsite.env.")
            continue
        try:
            qb.delete(h)
        except QbitError as e:
            problems.append(f"{name}: delete failed ({e})")
            continue
        deletion_log(f"DELETED {h} {name!r} ({why})")
        if seed_only(cfg, t):
            telegram(cfg, f"🧹 Deleted from the offsite box (seed-only, done seeding): {name}\n{why}")
            continue
        st["synced"].setdefault(h, {})["deleted_on_offsite"] = time.time()
        telegram(cfg, f"🧹 Deleted from the offsite box (still on the Pi): {name}\n{why}")

    # 6) nearly-full warning
    try:
        quota_check(cfg, st, torrents, dry)
    except Exception as e:   # a warning must never stop the sync
        log(f"quota check failed: {e}")

    if problems:
        fail_once(cfg, st, "\n".join(problems[:5]))
        save_state(st)
        return 1
    recovered(cfg, st)
    save_state(st)
    return 0


def connectivity(cfg: Config) -> list[tuple[bool | None, str, str]]:
    """Checks for --check and the bot's /trtest: [(ok / None = info, what, detail)]."""
    out: list[tuple[bool | None, str, str]] = [(False, "offsite.env", line) for line in getattr(cfg, "bad", [])]
    st = load_state()
    try:
        qb = Qbit(cfg)
        t0 = time.time()
        qb.login()
        ts = qb.torrents()
        done = [t for t in ts if float(t.get("progress") or 0) >= 1]
        waiting = [t for t in done if "synced" not in tags_of(t) and t["hash"] not in st["synced"]
                   and dest_for(cfg, t)]
        out.append((True, "qBittorrent", f"login OK ({time.time() - t0:.1f}s) · {len(ts)} torrent(s), "
                                         f"{len(done)} finished, {len(waiting)} waiting to copy"))
    except QbitError as e:
        out.append((False, "qBittorrent", str(e)))
    t0 = time.time()
    rc, txt = ssh_run(cfg, "echo ok", timeout=30)
    if rc == 0 and txt.endswith("ok"):
        out.append((True, "SSH", f"{cfg.ssh_user}@{cfg.ssh_host}:{cfg.ssh_port} ({time.time() - t0:.1f}s)"))
    else:
        out.append((False, "SSH", (txt[-200:] or f"exit {rc}") + f" (key {cfg.ssh_key})"))
    tool = cfg.transfer if shutil.which(cfg.transfer) else ("rsync" if shutil.which("rsync") else "")
    if tool == cfg.transfer:
        out.append((True, "copy tool", tool))
    elif tool:
        out.append((False, "copy tool", f"{cfg.transfer} isn't installed (sudo apt install {cfg.transfer}): "
                                        f"falls back to {tool}"))
    else:
        out.append((False, "copy tool", "neither rclone nor rsync: sudo apt install rclone"))
    last = max((r.get("at", 0) for r in st["synced"].values()), default=0)
    out.append((None, "last copy", time.strftime("%Y-%m-%d %H:%M", time.localtime(last)) if last else "none yet"))
    if st.get("error"):
        out.append((False, "last run", "failed (see journalctl -u offsite-sync -n 50)"))
    out.append((None, "clean-up", "DRY RUN (only reports)" if cfg.dry_delete else "LIVE (deletes PX torrents)"))
    out.append((None, "public clean-up", {"on": "LIVE (deletes public torrents once the Pi has them)",
                                           "dry": "DRY RUN (only reports)", "off": "off"}[cfg.public_delete]))
    return out


def check(cfg: Config) -> int:
    ok = True
    for good, what, detail in connectivity(cfg):
        print(f"{'✔' if good else ('✘' if good is False else '·')} {what}: {detail}")
        ok = ok and good is not False
    for cat, d in sorted(cfg.dest.items()):
        print(f"  {cat:10} → {d}{'' if os.path.isdir(d) else '   (folder will be created)'}")
    return 0 if ok else 1


def status(cfg: Config) -> int:
    st = load_state()
    try:
        qb = Qbit(cfg)
        qb.login()
        torrents = qb.torrents()
    except QbitError as e:
        print(f"✘ {e}")
        return 1
    waiting = [t for t in torrents if float(t.get("progress") or 0) >= 1 and not seed_only(cfg, t)
               and "synced" not in tags_of(t) and t["hash"] not in st["synced"]]
    seeding_only = sum(1 for t in torrents if seed_only(cfg, t))
    print(f"Offsite box: {len(torrents)} torrent(s); synced to the Pi: {len(st['synced'])}; waiting: {len(waiting)}"
          + (f"; seed-only (not copied): {seeding_only}" if seeding_only else ""))
    for t in waiting[:20]:
        print(f"  ⏳ [{t.get('category') or '-'}] {t.get('name')} → {dest_for(cfg, t) or '(no destination)'}")
    if cfg.public_delete != "off":
        pub = public_cleanup_candidates(cfg, st, torrents, qb)
        print(f"Public clean-up {'(DRY RUN)' if cfg.public_delete == 'dry' else '(LIVE)'}: "
              f"{len(pub)} torrent(s) can leave the offsite box")
        for t, why in pub:
            print(f"  🧹 {t.get('name')}  ({why})")
    cands = cleanup_candidates(cfg, st, torrents)
    print(f"PX clean-up {'(DRY RUN)' if cfg.dry_delete else '(LIVE)'}: {len(cands)} torrent(s) qualify")
    for t, why in cands:
        print(f"  🧹 {t.get('name')}  ({why})")
    pct = offsite_used_pct(cfg, st)
    if pct is not None:
        warn = f"warns at {cfg.quota_warn_pct:.0f}%" if cfg.quota_warn_pct else "warning off"
        print(f"Offsite box usage: {pct:.0f}% of {cfg.quota_gb:.0f} GB ({warn})")
    save_usage(st.get("usage"))
    return 0


def save_usage(usage) -> None:
    """Keep the disk check --status just made, without writing back the rest of the state it read
    minutes ago: a sync that ran meanwhile would lose what it copied. Skipped while a run holds the lock."""
    if not usage:
        return
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(os.path.join(STATE_DIR, "lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        fresh = load_state()
        if (fresh.get("usage") or {}).get("at", 0) < usage.get("at", 0):
            fresh["usage"] = usage
            save_state(fresh)


# =============================================================
# --watch: sync as soon as a download finishes (the offsite-watch service)
# =============================================================
# Home is behind CGNAT, so the offsite box can't call the Pi when a download finishes. Instead the Pi
# keeps one qBittorrent session open and asks /sync/maindata every OFFSITE_WATCH_SEC (15 s): only
# what changed since the last answer, a few hundred bytes while nothing happens. When a torrent
# reaches 100 %, it runs the same sync the timer runs (same lock, so never two at once). The timer
# stays as the fallback and for the clean-ups.
RELOAD = "reload"


class Watcher:
    def __init__(self, path: str, lock_path: str, runner=None):
        self.path, self.lock_path = path, lock_path
        self.runner = runner or (lambda cfg: run(cfg, False))
        self.cfg: Config | None = None
        self.qb: Qbit | None = None
        self.cfg_mtime: float | None = None
        self.code_mtime = self._mtime(os.path.abspath(__file__))
        self.rid = 0
        self.rows: dict[str, dict] = {}
        self.handled: set[str] | None = None   # finished torrents a run already saw (None: no run yet)
        self.down_since = 0.0                  # the offsite box stopped answering at (0: it answers)
        self.errors = 0
        self.lock_busy = False

    @staticmethod
    def _mtime(path: str) -> float | None:
        try:
            return os.path.getmtime(path)
        except OSError:
            return None

    def _load(self) -> None:
        """(Re)read offsite.env when it changed: new settings, new qBittorrent session."""
        m = self._mtime(self.path)
        if self.cfg is None or m != self.cfg_mtime:
            self.cfg, self.cfg_mtime = Config(self.path), m
            self.qb, self.rid, self.rows = Qbit(self.cfg), 0, {}

    def poll(self) -> set[str]:
        """One /sync/maindata call, merged into self.rows. Returns the finished torrents' hashes."""
        if self.rid == 0:
            self.qb.login()
        data = self.qb.maindata(self.rid)
        if data.get("full_update"):
            self.rows = {}
        for h, row in (data.get("torrents") or {}).items():
            if isinstance(row, dict):
                self.rows[h] = {**self.rows.get(h, {}), **row, "hash": h}
        for h in data.get("torrents_removed") or []:
            self.rows.pop(h, None)
        self.rid = int(data.get("rid") or 0)
        return {h for h, t in self.rows.items() if float(t.get("progress") or 0) >= 1}

    def sync_now(self) -> bool:
        """Run the sync under the lock. False when another run (the timer's) holds it."""
        os.makedirs(os.path.dirname(self.lock_path), exist_ok=True)
        with open(self.lock_path, "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            try:
                self.runner(Config(self.path))     # fresh settings for every run
            except Exception as e:                 # a failed run must never stop the watcher
                log(f"watch: the sync failed: {type(e).__name__}: {e}")
            return True

    def step(self) -> float | str:
        """One round. Returns how long to wait before the next, or RELOAD when this file changed
        (a deploy): the service then starts again on the new code."""
        if self._mtime(os.path.abspath(__file__)) != self.code_mtime:
            return RELOAD
        self._load()
        cfg = self.cfg
        if cfg.missing():
            log(f"watch: missing in {self.path}: {', '.join(cfg.missing())}")
            return 300
        if not cfg.watch:
            return 60                              # OFFSITE_WATCH=off: idle, the timer does it all
        try:
            done = self.poll()
        except (QbitError, ValueError) as e:
            # the timer's run tells you on Telegram; here only the log, and wait longer each time
            self.errors += 1
            if not self.down_since:
                self.down_since = time.time()
                log(f"watch: the offsite box doesn't answer ({e}); trying again, the timer keeps running")
            self.rid, self.rows = 0, {}
            return min(300, cfg.watch_sec * 2 ** min(self.errors, 5))
        if self.down_since:
            log(f"watch: the offsite box answers again (after {human_dur(time.time() - self.down_since)})")
            self.down_since, self.errors = 0.0, 0
        new = done - (self.handled or set())
        if new:
            names = [self.rows[h].get("name") or h[:8] for h in sorted(new)][:3]
            if self.handled is not None and not self.lock_busy:
                log(f"watch: finished on the offsite box: {', '.join(map(repr, names))}"
                    + (f" and {len(new) - 3} more" if len(new) > 3 else "") + ": syncing now")
            if self.sync_now():
                self.handled = done                # finished meanwhile: seen on the next round
                self.lock_busy = False
            elif not self.lock_busy:               # the timer's run is copying: once in the log
                self.lock_busy = True
                log("watch: a sync is already running: syncing as soon as it ends")
        if self.handled is not None:
            self.handled &= set(self.rows)         # forget torrents that left the offsite box
        return cfg.watch_sec


def human_dur(s: float) -> str:
    s = int(s)
    return f"{s // 3600} h {s % 3600 // 60} min" if s >= 3600 else (f"{s // 60} min" if s >= 60 else f"{s} s")


def watch(path: str) -> int:
    w = Watcher(path, os.path.join(STATE_DIR, "lock"))
    log(f"watch: started ({path})")
    while True:
        wait = w.step()
        if wait == RELOAD:
            log("watch: offsite_sync.py changed (an update): starting again on the new code")
            os.execv(sys.executable, [sys.executable, os.path.abspath(__file__), "--watch",
                                      "--config", path])
        time.sleep(wait)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--config", default=os.path.join(HERE, "offsite.env"))
    ap.add_argument("--dry-run", action="store_true", help="copy nothing, delete nothing")
    ap.add_argument("--check", action="store_true", help="test qBittorrent login + SSH")
    ap.add_argument("--status", action="store_true", help="what's synced/waiting/would be cleaned")
    ap.add_argument("--watch", action="store_true", help="stay running: sync as soon as a download finishes")
    a = ap.parse_args()
    cfg = Config(a.config)
    if cfg.missing():
        print(f"✘ missing in {a.config}: {', '.join(cfg.missing())} (template: offsite.env.example)")
        return 2
    if a.check:
        return check(cfg)
    if a.status:
        return status(cfg)
    if a.watch:
        return watch(a.config)
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(os.path.join(STATE_DIR, "lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another run is still going: skipped")
            return 0
        return run(cfg, a.dry_run)


if __name__ == "__main__":
    sys.exit(main())
