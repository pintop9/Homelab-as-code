#!/usr/bin/env python3
"""
seedbox_sync.py — pull finished downloads from the seedbox into the Pi's library,
and clean up PrivTracker torrents on the seedbox once they're safe to remove.
=================================================================================
Home is behind CGNAT, so nothing at home can seed. The seedbox downloads
and seeds; the Pi only keeps a copy. Run every 2 minutes by the seedbox-sync
systemd timer (install: sudo bash scripts/seedbox/install.sh; SEEDBOX_EVERY_MIN changes it).

  0. Only PrivTracker and BookTracker torrents seed: any other finished torrent (public trackers,
     via Sonarr/Radarr or the bot) is stopped, its files kept for the copy (SEEDBOX_STOP_PUBLIC=off
     turns this off). A torrent whose tracker isn't known yet, or is marked private, is left alone.
  1. Finished torrents (progress 1) on the seedbox's qBittorrent that aren't
     synced yet (no "synced" tag, not in the state file) are found per category:
     bkt → audiobooks, pt-movies → /storage/movies, … (SEEDBOX_DEST).
  2. Each is copied over SSH (outbound, so CGNAT doesn't matter; the seedbox provider doesn't count
     SSH/SFTP traffic against the upload quota), with rclone (default: several files and
     several streams per file at once, so all 4 Pi cores encrypt and the NL→home latency
     matters less) or rsync (one stream, but resumes a half-copied file). It lands in
     a hidden staging folder first (<dest>/.seedbox-incoming, on the same drive; SEEDBOX_INCOMING
     sets another parent) and is moved into place only when complete, so Plex/Jellyfin never see half a folder. Safe to rerun: finished files are skipped.
     Only after the copy exits 0 and the size checks out: tag "synced" on the seedbox.
     Sonarr/Radarr grabs (categories tv-sonarr / radarr, SEEDBOX_ARR) land in a hidden folder inside
     the library they import into (/storage/shows/.seedbox-tv-sonarr, /storage/movies/.seedbox-radarr),
     and the app is told to import them now (DownloadedEpisodesScan / DownloadedMoviesScan, move
     mode). Same drive and same container mount, so the import is a rename: no second full copy
     on the Pi, and nothing left behind in the staging folder.
  3. Plex + Jellyfin rescan (keys from the bot's .env), one Telegram message.
  4. Public clean-up: a public torrent (the bot's /dl, its followed shows, Sonarr/Radarr) is deleted
     from the seedbox, files included, once the Pi has it: for the bot's grabs the Pi's copy is there
     and at least as big; for Sonarr/Radarr grabs their history says they imported it. "Public" is
     checked against the torrent's own tracker list each time: not private, at least one real tracker,
     none of them PrivTracker / BookTracker. When in doubt it stays. SEEDBOX_PUBLIC_DELETE=on (the
     default) deletes, dry only reports, off keeps them; it never runs with SEEDBOX_STOP_PUBLIC=off.
  5. PT clean-up (never BKT: those keep seeding for bonus points). A PT torrent and its
     data are deleted from the seedbox only when ALL hold:
       synced, and the Pi's copy is there and at least as big,
       hit-and-run done: seeding time ≥ SEEDBOX_TL_MIN_SEED_DAYS or ratio ≥ SEEDBOX_TL_MIN_RATIO,
       and older than SEEDBOX_TL_MAX_AGE_DAYS, or the seedbox is ≥ SEEDBOX_DISK_FULL_PCT full.
     SEEDBOX_DELETE_DRY_RUN=true (the default) only logs and tells you what it would delete.
     Every deletion (and would-be deletion) goes to deletions.log.
  5b. Seed-only categories (SEEDBOX_SEED_ONLY, default pt-hunt,seed: the bot's 🏹 freeleech Hunt grabs)
     are never copied to the Pi: they only seed, for upload. They leave the seedbox by the PT rules
     above minus the Pi-copy part: hit-and-run done, and old enough or the seedbox full (dry run too).
  6. Disk warning: when the seedbox passes SEEDBOX_QUOTA_WARN_PCT (default 90) of SEEDBOX_QUOTA_GB,
     one Telegram message (again every 24 h while it stays there) with how much of it is already on
     the Pi, and a ✅ once it's back under. Usage is measured at most once an hour. off turns it off.

A destination on the SD card (its drive or mergerfs pool isn't mounted) is never copied to: the torrent
waits and you get the usual problem message (SEEDBOX_SD_GUARD=off allows it).

Unreachable seedbox / failed rsync: one Telegram message (again after 6 h), then a ✅
when it works again. Overlapping runs: a lockfile. A torrent removed by hand on the
seedbox: just forgotten. Standard library only.

  python3 seedbox_sync.py              one run (what the timer does)
  python3 seedbox_sync.py --check      test the qBittorrent login and SSH, change nothing
  python3 seedbox_sync.py --status     what's synced, waiting, and what clean-up would do
  python3 seedbox_sync.py --dry-run    one run that copies and deletes nothing

Config: scripts/seedbox/seedbox.env (git-ignored; template seedbox.env.example).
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
STATE_DIR = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "seedbox-sync")
DAY = 86400
# category → where it lands on the Pi. tv-sonarr / radarr: Sonarr and Radarr's grabs, in a hidden
# folder inside the library they import into (same drive and same container mount, so their import
# is a rename, not a second full copy); sb-*: what the bot sends to the seedbox; bkt / pt-*: added
# by hand on the seedbox.
DEFAULT_DEST = ("bkt:/mnt/HDD/downloads/audiobooks,pt-movies:/storage/movies,pt-shows:/storage/shows,"
                "pt:/mnt/HDD/downloads/seedbox,"
                "tv-sonarr:/storage/shows/.seedbox-tv-sonarr,radarr:/storage/movies/.seedbox-radarr,"
                "sb-movies:/storage/movies,sb-shows:/storage/shows,"
                "sb-audiobooks:/mnt/HDD/downloads/audiobooks,sb-other:/mnt/HDD/downloads/seedbox")
# the Pi's folder → the same folder inside the Sonarr/Radarr containers (docker-compose.yml). Their
# libraries are mounted at /shows and /movies: an import path on that same mount is a plain rename.
DEFAULT_ARR_PATH_MAP = "/storage/shows:/shows,/storage/movies:/movies,/mnt/HDD/downloads:/downloads"
ARR_COMMANDS = {"sonarr": ("Sonarr", "DownloadedEpisodesScan", "http://127.0.0.1:8989"),
                "radarr": ("Radarr", "DownloadedMoviesScan", "http://127.0.0.1:7878")}


# =============================================================
# config
# =============================================================
def read_env(path: str) -> dict:
    out = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                else:
                    v = "" if v.startswith("#") else re.split(r"\s+#", v, maxsplit=1)[0].strip()   # "value   # comment"
                out[k.strip()] = v
    except OSError:
        pass
    return out


class Config:
    def __init__(self, path: str):
        e = {**read_env(path), **{k: v for k, v in os.environ.items() if k.startswith("SEEDBOX_")}}
        self.path = path
        g = lambda k, d="": (e.get(k) or d).strip()
        self.qbit_url = g("SEEDBOX_QBIT_URL").rstrip("/")
        self.qbit_user = g("SEEDBOX_QBIT_USER")
        self.qbit_pass = g("SEEDBOX_QBIT_PASS")
        self.ssh_host = g("SEEDBOX_SSH_HOST")
        self.ssh_user = g("SEEDBOX_SSH_USER")
        self.ssh_port = g("SEEDBOX_SSH_PORT", "22")
        self.ssh_key = os.path.expanduser(g("SEEDBOX_SSH_KEY", "~/.ssh/seedbox_ed25519"))
        self.dest = {}
        for part in g("SEEDBOX_DEST", DEFAULT_DEST).split(","):
            if ":" in part:
                cat, path_ = part.split(":", 1)
                self.dest[cat.strip().lower()] = path_.strip()
        self.default_dest = g("SEEDBOX_DEFAULT_DEST")
        # categories that only seed on the seedbox and are never copied to the Pi (the bot's Hunt grabs)
        self.seed_only = {c.strip().lower() for c in g("SEEDBOX_SEED_ONLY", "pt-hunt,seed").split(",")
                          if c.strip() and c.strip().lower() not in ("off", "none")}
        self.transfer = g("SEEDBOX_TRANSFER", "rclone").lower()
        self.parallel = g("SEEDBOX_PARALLEL", "4")          # rclone: files at once
        self.streams = g("SEEDBOX_STREAMS", "4")            # rclone: streams per big file
        # KiB/s for both tools; rclone also takes a schedule, e.g. "08:00,4M 23:00,off"
        self.bwlimit = g("SEEDBOX_BWLIMIT", g("SEEDBOX_BWLIMIT_KBPS", "0"))
        self.scan = g("SEEDBOX_SCAN", "on").lower() not in ("off", "0", "false", "no")
        self.notify_on = g("SEEDBOX_NOTIFY", "on").lower() not in ("off", "0", "false", "no")
        self.dry_delete = g("SEEDBOX_DELETE_DRY_RUN", "true").lower() not in ("false", "0", "off", "no")
        self.min_seed_days = float(g("SEEDBOX_TL_MIN_SEED_DAYS", "10"))
        self.min_ratio = float(g("SEEDBOX_TL_MIN_RATIO", "1.0"))
        self.max_age_days = float(g("SEEDBOX_TL_MAX_AGE_DAYS", "30"))
        self.disk_full_pct = float(g("SEEDBOX_DISK_FULL_PCT", "80"))
        # Only PrivTracker and BookTracker torrents keep seeding on the seedbox: anything else
        # (public trackers, via Sonarr/Radarr or the bot) is stopped once it has finished downloading.
        self.stop_public = g("SEEDBOX_STOP_PUBLIC", "on").lower() not in ("off", "0", "false", "no")
        # ...and once the Pi has it, deleted from the seedbox (on | dry = only report | off)
        pd = g("SEEDBOX_PUBLIC_DELETE", "on").lower()
        self.public_delete = ("off" if pd in ("off", "0", "false", "no") or not self.stop_public
                              else "dry" if pd in ("dry", "dry-run", "dry_run", "report") else "on")
        # Where copies wait until complete: <this>/<dest folder's name>. Empty = next to each dest.
        self.incoming = g("SEEDBOX_INCOMING").rstrip("/")
        # never copy onto the SD card: a library pool or drive that isn't mounted leaves its empty
        # mount folder on /, and a copy there would fill the card and hide behind the pool later
        self.sd_guard = g("SEEDBOX_SD_GUARD", "on").lower() not in ("off", "0", "false", "no")
        self.quota_gb = float(g("SEEDBOX_QUOTA_GB", "1000"))
        # warn on Telegram when the seedbox is this full (% of SEEDBOX_QUOTA_GB); off / 0 = never
        qw = g("SEEDBOX_QUOTA_WARN_PCT", "90").lower()
        try:
            self.quota_warn_pct = 0.0 if qw in ("off", "false", "no", "") else max(0.0, float(qw))
        except ValueError:
            self.quota_warn_pct = 90.0
        self.usage_cmd = g("SEEDBOX_USAGE_CMD", 'du -sb "$HOME" 2>/dev/null | cut -f1')
        self.copy_timeout = int(g("SEEDBOX_COPY_TIMEOUT_MIN", "360")) * 60
        # Sonarr/Radarr on the Pi send their grabs to the seedbox under these categories; after the
        # copy, the app is told to import it now (instead of waiting and warning "path not found").
        self.arr = {}
        for part in g("SEEDBOX_ARR", "tv-sonarr:sonarr,radarr:radarr").split(","):
            if ":" in part:
                cat, app = part.split(":", 1)
                if app.strip().lower() in ARR_COMMANDS:
                    self.arr[cat.strip().lower()] = app.strip().lower()
        self.arr_import = g("SEEDBOX_ARR_IMPORT", "on").lower() not in ("off", "0", "false", "no")
        # the Pi's folder → the same folder inside the Sonarr/Radarr containers. Pairs you set win;
        # the defaults fill in folders you didn't list. Longest match first.
        pairs: dict[str, str] = {}
        for raw in (g("SEEDBOX_ARR_PATH_MAP"), DEFAULT_ARR_PATH_MAP):
            for part in raw.split(","):
                host, sep, inside = part.strip().partition(":")
                host = host.rstrip("/")
                if sep and host and host not in pairs:
                    pairs[host] = inside.rstrip("/")
        self.arr_path_map = sorted(pairs.items(), key=lambda p: -len(p[0]))
        self.arr_appdata = g("SEEDBOX_ARR_APPDATA", "/mnt/HDD/appdata")

    def missing(self) -> list[str]:
        need = {"SEEDBOX_QBIT_URL": self.qbit_url, "SEEDBOX_QBIT_USER": self.qbit_user,
                "SEEDBOX_QBIT_PASS": self.qbit_pass, "SEEDBOX_SSH_HOST": self.ssh_host,
                "SEEDBOX_SSH_USER": self.ssh_user}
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
    st.setdefault("quota_warn", None) # {at, pct}: last "seedbox nearly full" message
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
        telegram(cfg, f"📦❌ Seedbox sync: {what}")
        st["error"] = {"sig": sig, "at": time.time()}


def recovered(cfg: Config, st: dict) -> None:
    if st.get("error"):
        st["error"] = None
        telegram(cfg, "📦✅ Seedbox sync works again.")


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
    """The Pi's path as the Sonarr/Radarr container sees it (SEEDBOX_ARR_PATH_MAP)."""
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
                       # the Pi's copy only exists to be imported: the seedbox does the seeding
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
# seedbox: qBittorrent Web API + SSH
# =============================================================
class QbitError(Exception):
    pass


class Qbit:
    def __init__(self, cfg: Config):
        self.base = cfg.qbit_url
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.user, self.pw = cfg.qbit_user, cfg.qbit_pass

    def _req(self, path: str, form: dict | None = None, timeout: int = 30) -> bytes:
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        req = urllib.request.Request(self.base + path, data=data, headers={"Referer": self.base})
        try:
            with self.op.open(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            raise QbitError(f"{path}: HTTP {e.code}") from None
        except Exception as e:
            raise QbitError(f"can't reach the seedbox's qBittorrent ({type(e).__name__}: {e})") from None

    def login(self) -> None:
        body = self._req("/api/v2/auth/login", {"username": self.user, "password": self.pw})
        # qBittorrent < 5 answers "Ok."; 5.x answers 204 with no body (a refusal is "Fails.")
        if body.strip() not in (b"Ok.", b""):
            raise QbitError("qBittorrent login refused (SEEDBOX_QBIT_USER / SEEDBOX_QBIT_PASS?)")

    def torrents(self) -> list[dict]:
        return json.loads(self._req("/api/v2/torrents/info"))

    def add_tag(self, h: str, tag: str) -> None:
        self._req("/api/v2/torrents/addTags", {"hashes": h, "tags": tag})

    def delete(self, h: str) -> None:
        self._req("/api/v2/torrents/delete", {"hashes": h, "deleteFiles": "true"})

    def trackers(self, h: str) -> list[dict]:
        return json.loads(self._req("/api/v2/torrents/trackers?hash=" + urllib.parse.quote(h)))

    def properties(self, h: str) -> dict:
        return json.loads(self._req("/api/v2/torrents/properties?hash=" + urllib.parse.quote(h)))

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
    return ["ssh", "-i", cfg.ssh_key, "-p", str(cfg.ssh_port), "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=30", "-o", "StrictHostKeyChecking=accept-new"]


def ssh_run(cfg: Config, command: str, timeout: int = 120) -> tuple[int, str]:
    try:
        p = subprocess.run(ssh_base(cfg) + [f"{cfg.ssh_user}@{cfg.ssh_host}", command],
                           capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, "timed out"


def seedbox_used_pct(cfg: Config, st: dict) -> float | None:
    """How full the seedbox is, against our quota (cached 1 h: du on 1 TB takes a while).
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
    """'bkt', 'pt' or '' — by category first, else by tracker URL."""
    cat = (t.get("category") or "").lower()
    if cat == "bkt" or cat.startswith("bkt-"):
        return "bkt"
    if cat == "pt" or cat.startswith("pt-"):
        return "pt"
    tr = (t.get("tracker") or "").lower()
    if "booktracker" in tr:
        return "bkt"
    if "privtracker" in tr or "privtracker-cdn" in tr:
        return "pt"
    return ""


def seed_only(cfg: Config, t: dict) -> bool:
    """A torrent that only seeds on the seedbox (SEEDBOX_SEED_ONLY): never copied to the Pi."""
    return (t.get("category") or "").lower() in cfg.seed_only


def dest_for(cfg: Config, t: dict) -> str:
    cat = (t.get("category") or "").lower()
    if cat in cfg.seed_only:
        return ""             # seeds only: no copy, whatever SEEDBOX_DEST says (its pt: fallback too)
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
            f"key_file='{cfg.ssh_key}'"]
    kh = os.path.expanduser("~/.ssh/known_hosts")
    if os.path.exists(kh):
        opts.append(f"known_hosts_file='{kh}'")      # check the seedbox's host key, like ssh does
    return ":sftp," + ",".join(opts) + ":" + path


def transfer_cmd(cfg: Config, remote: str, target: str, name: str) -> tuple[str, list[str]]:
    """(tool, command) copying the seedbox's `remote` into the folder `target`."""
    tool = cfg.transfer
    if tool == "rclone" and not shutil.which("rclone"):
        log("rclone isn't installed (sudo apt install rclone): using rsync this time")
        tool = "rsync"
    if tool == "rclone":
        # copyto: a file lands as target/name, a folder's contents go into target/name
        cmd = ["rclone", "copyto", rclone_remote(cfg, remote), os.path.join(target, name),
               f"--transfers={cfg.parallel}", f"--multi-thread-streams={cfg.streams}",
               "--multi-thread-cutoff=64M", "--retries=3", "--low-level-retries=10",
               "--stats=0", "--log-level=NOTICE"]
        if cfg.bwlimit not in ("", "0"):
            cmd.append(f"--bwlimit={cfg.bwlimit}")
        return tool, cmd
    cmd = ["rsync", "-a", "--protect-args", "--partial", "--partial-dir=.rsync-partial",
           "-e", " ".join(shlex.quote(x) for x in ssh_base(cfg))]
    if cfg.bwlimit not in ("", "0"):
        cmd.append(f"--bwlimit={cfg.bwlimit}")
    cmd += [f"{cfg.ssh_user}@{cfg.ssh_host}:{remote}", target + "/"]
    return tool, cmd


LEGACY_STAGING = ".seedbox-incoming"   # default staging folder, hidden inside the destination


def incoming_dir(cfg: "Config", dest_root: str) -> str:
    """Where a new copy waits until complete. Default: a hidden folder inside the destination,
    <dest>/.seedbox-incoming, so it's on the same drive and the finished copy is renamed in at once
    (Plex, Jellyfin and the bot's alerts skip it). SEEDBOX_INCOMING=/some/dir stages in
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


def copy_one(cfg: Config, t: dict, dest_root: str, dry: bool) -> tuple[bool, str, str]:
    """Copy one torrent's content to the Pi. Returns (ok, local path, message)."""
    remote = (t.get("content_path") or "").rstrip("/")
    if not remote:
        return False, "", "no content_path"
    name = os.path.basename(remote)
    final = os.path.join(dest_root, name)
    if cfg.sd_guard and on_root_drive(dest_root):
        return False, final, (f"{dest_root} is on the SD card (drive or pool not mounted?): not copied, "
                              "tries again next run (SEEDBOX_SD_GUARD=off allows it)")
    # new: copy outside the library and move it in when complete; already there: update in place
    target = dest_root if os.path.exists(final) else incoming_dir(cfg, dest_root)
    legacy = os.path.join(dest_root, LEGACY_STAGING)
    if target != dest_root and os.path.exists(os.path.join(legacy, name)):
        target = legacy   # a copy started in the default folder: finish it there
    tool, cmd = transfer_cmd(cfg, remote, target, name)
    if dry:
        return True, final, f"dry run ({tool})"
    os.makedirs(target, exist_ok=True)
    log(f"{tool} {name!r} → {target}")
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=cfg.copy_timeout)
    except subprocess.TimeoutExpired:
        return False, final, f"{tool} took over {cfg.copy_timeout // 60} min (continues next run)"
    except FileNotFoundError:
        return False, final, f"{tool} isn't installed on the Pi (sudo apt install {tool})"
    if p.returncode != 0:
        return False, final, f"{tool} exit {p.returncode}: {(p.stderr or p.stdout).strip()[-300:]}"
    if target != dest_root:
        src = os.path.join(target, name)
        if os.path.exists(final):   # appeared meanwhile (another tool?): keep both, never overwrite
            final = os.path.join(dest_root, f"{name}.seedbox-{t['hash'][:8]}")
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
        for empty in (target, legacy):
            try:
                os.rmdir(empty)   # only if empty
            except OSError:
                pass
    want, have = int(t.get("size") or 0), local_size(final)
    if have < want:
        return False, final, f"copied, but only {human(have)} of {human(want)} on the Pi"
    return True, final, f"{human(have)}, {tool}"


SEEDING_STATES = {"uploading", "stalledUP", "forcedUP", "queuedUP"}
PRIVATE_HOSTS = ("privtracker", "privtracker-cdn", "booktracker")


def public_seeding(torrents: list[dict]) -> list[dict]:
    """Finished torrents still seeding that are surely not PrivTracker or BookTracker. When in doubt
    (no tracker known yet, marked private, a private tracker in its magnet), it's left seeding."""
    out = []
    for t in torrents:
        if (t.get("state") or "") not in SEEDING_STATES or float(t.get("progress") or 0) < 1:
            continue
        if kind(t) or t.get("private") or not (t.get("tracker") or "").strip():
            continue
        magnet = urllib.parse.unquote(t.get("magnet_uri") or "").lower()
        if any(h in magnet for h in PRIVATE_HOSTS):
            continue
        out.append(t)
    return out


REAL_TRACKER = re.compile(r"^(https?|udp|wss?)://", re.I)    # not qBittorrent's ** [DHT] ** rows


def surely_public(qb: "Qbit", t: dict) -> bool:
    """True only when the seedbox's qBittorrent shows this torrent is public: not private, at least one
    real tracker, none of them PrivTracker / BookTracker. Anything unclear (an error, no answer,
    no tracker but DHT) → False, so it stays on the seedbox."""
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
    """Public torrents that may be deleted from the seedbox now: copied and checked on the Pi
    (Sonarr/Radarr grabs: imported, by their history), with the reason."""
    out = []
    for t in torrents:
        h = t["hash"]
        rec = st["synced"].get(h)
        if float(t.get("progress") or 0) < 1 or "synced" not in tags_of(t) or not rec:
            continue
        if rec.get("deleted_on_seedbox") or kind(t) or t.get("private"):
            continue
        if (t.get("state") or "") in SEEDING_STATES:
            continue          # step 0 stops it first; it goes on a later run
        app = cfg.arr.get((t.get("category") or "").lower())
        if app:
            if imported(cfg, app, h) is not True:
                continue      # not imported yet (or can't tell): the seedbox keeps it
            why = f"public, imported by {ARR_COMMANDS[app][0]}"
        else:
            path = rec.get("path") or ""
            want = int(t.get("size") or 0)
            if not path or not os.path.exists(path) or want <= 0 or local_size(path) < want:
                continue      # the Pi's copy isn't there, or is short
            why = f"public, on the Pi ({human(local_size(path))})"
        if not surely_public(qb, t):
            continue
        out.append((t, why))
    return out


def cleanup_candidates(cfg: Config, st: dict, torrents: list[dict]) -> list[tuple[dict, str]]:
    """PT torrents that may be deleted from the seedbox now, with the reason."""
    out, used_pct = [], None
    now = time.time()
    for t in torrents:
        if kind(t) != "pt":
            continue          # BKT (and anything unknown) is never deleted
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
                or local_size(rec["path"]) < int(t.get("size") or 0):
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
                used_pct = seedbox_used_pct(cfg, st)
            if used_pct is not None and used_pct >= cfg.disk_full_pct:
                why = f"seedbox {used_pct:.0f}% full"
        if why:
            out.append((t, f"seeded {seed_days:.1f} d, ratio {ratio:.2f}, {why}"))
    return out


QUOTA_REMIND = 24 * 3600     # while the seedbox stays nearly full, say it again after this long
QUOTA_CLEAR_GAP = 5.0        # "back under" only this many points below the warning: no flapping


def quota_message(cfg: Config, st: dict, torrents: list[dict], pct: float) -> str:
    """The "seedbox nearly full" text: how full, what's already on the Pi, what would free space."""
    used = (st.get("usage") or {}).get("used") or 0
    lines = [f"💾 Seedbox is {pct:.0f}% full ({used / 1e9:.0f} of {cfg.quota_gb:.0f} GB). "
             "When it's full, downloads there stop."]
    on_pi = [t for t in torrents if t["hash"] in st["synced"]
             and not st["synced"][t["hash"]].get("deleted_on_seedbox")]
    if on_pi:
        size = sum(int(t.get("size") or 0) for t in on_pi)
        lines.append(f"{len(on_pi)} torrent(s) there are already on the Pi ({size / 1e9:.0f} GB).")
    if cfg.dry_delete:
        lines.append("PrivTracker clean-up only reports for now: SEEDBOX_DELETE_DRY_RUN=false in "
                     "scripts/seedbox/seedbox.env lets it delete PT torrents that finished seeding.")
    if cfg.public_delete != "on":
        lines.append("Public clean-up is off or dry: SEEDBOX_PUBLIC_DELETE=on deletes public downloads "
                     "once the Pi has them.")
    lines.append(f"(Warns at {cfg.quota_warn_pct:.0f}%; SEEDBOX_QUOTA_WARN_PCT=off turns this off.)")
    return "\n".join(lines)


def quota_check(cfg: Config, st: dict, torrents: list[dict], dry: bool) -> None:
    """Tell once when the seedbox passes SEEDBOX_QUOTA_WARN_PCT of its quota, again every 24 h while
    it stays there, and once when it's back under. Never raises: a failed du just skips this run."""
    if not cfg.quota_warn_pct or not cfg.ssh_host:
        return
    pct = seedbox_used_pct(cfg, st)     # cached 1 h, so du runs at most hourly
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
        log(f"⚠ seedbox {pct:.0f}% full (warns at {cfg.quota_warn_pct:.0f}%)")
        telegram(cfg, text)
        st["quota_warn"] = {"at": time.time(), "pct": round(pct, 1)}
    elif warned and pct < cfg.quota_warn_pct - QUOTA_CLEAR_GAP:
        if dry:
            log(f"[dry run] would say the seedbox is back under ({pct:.0f}%)")
            return
        st["quota_warn"] = None
        telegram(cfg, f"💾✅ Seedbox has room again: {pct:.0f}% of {cfg.quota_gb:.0f} GB used.")


def run(cfg: Config, dry: bool) -> int:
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
    for h in [h for h in st["synced"] if h not in present]:
        if not st["synced"][h].get("deleted_on_seedbox"):
            log(f"{st['synced'][h].get('name')!r} is gone from the seedbox (removed by hand?): forgotten")
        st["synced"].pop(h)
        st["notified"].pop(h, None)

    # 0) public torrents don't seed on the seedbox: stop them as soon as they've finished
    stopped = public_seeding(torrents) if cfg.stop_public else []
    if stopped and dry:
        for t in stopped:
            log(f"[dry run] would stop seeding {t.get('name')!r} (not PrivTracker / BookTracker)")
    elif stopped:
        try:
            qb.stop([t["hash"] for t in stopped])
            for t in stopped:
                log(f"⏹ stopped seeding {t.get('name')!r} (not PrivTracker / BookTracker)")
        except QbitError as e:
            log(f"couldn't stop {len(stopped)} public torrent(s): {e}")

    # 1–2) copy what's finished and new
    copied, problems, skipped = [], [], 0
    for t in torrents:
        if float(t.get("progress") or 0) < 1 or "synced" in tags_of(t) or t["hash"] in st["synced"]:
            continue
        if seed_only(cfg, t):
            continue          # seeds on the seedbox only (SEEDBOX_SEED_ONLY): nothing to copy
        dest = dest_for(cfg, t)
        if not dest:
            skipped += 1
            continue
        ok, path, msg = copy_one(cfg, t, dest, dry)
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
        imported = arr_import(cfg, t, path)
        if imported:
            msg = f"{msg}, {imported}"
        st["synced"][t["hash"]] = {"name": t.get("name"), "category": t.get("category") or "",
                                   "kind": kind(t), "path": path, "size": int(t.get("size") or 0),
                                   "at": time.time(), "arr_import": imported.endswith("importing")}
        save_state(st)        # after each one: an interrupted run doesn't redo finished copies
        copied.append((t, path, msg))
        log(f"✔ {t.get('name')!r} → {path} ({msg})")
    if skipped:
        log(f"{skipped} finished torrent(s) have no destination for their category (SEEDBOX_DEST): left alone")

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
        telegram(cfg, f"📦 From the seedbox ({len(copied)}):\n" + "\n".join(lines) + more + tail)

    # 4) public clean-up: once the Pi has it, it leaves the seedbox
    if cfg.public_delete != "off":
        gone, would = [], []
        for t, why in public_cleanup_candidates(cfg, st, torrents, qb):
            h, name = t["hash"], t.get("name")
            if dry:
                log(f"[dry run] would delete public {name!r} from the seedbox ({why})")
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
            st["synced"].setdefault(h, {})["deleted_on_seedbox"] = time.time()
            save_state(st)
            gone.append(f"• {name} ({why})")
            log(f"🧹 deleted public {name!r} from the seedbox ({why})")
        if gone:
            telegram(cfg, f"🧹 Public downloads removed from the seedbox, still on the Pi ({len(gone)}):\n"
                          + "\n".join(gone[:10]) + (f"\n… and {len(gone) - 10} more" if len(gone) > 10 else ""))
        if would:
            telegram(cfg, f"🧹 (dry run) Would remove these public downloads from the seedbox ({len(would)}):\n"
                          + "\n".join(would[:10]) + (f"\n… and {len(would) - 10} more" if len(would) > 10 else "")
                          + "\nTurn it on with SEEDBOX_PUBLIC_DELETE=on in scripts/seedbox/seedbox.env.")

    # 5) PT clean-up
    for t, why in cleanup_candidates(cfg, st, torrents):
        h, name = t["hash"], t.get("name")
        if cfg.dry_delete or dry:
            if st["notified"].get(h) != "would-delete":       # once per torrent, not every 10 min
                st["notified"][h] = "would-delete"
                deletion_log(f"WOULD DELETE {h} {name!r} ({why})")
                telegram(cfg, f"🧹 (dry run) Would delete from the seedbox: {name}\n{why}\n"
                              "Turn deletions on with SEEDBOX_DELETE_DRY_RUN=false in scripts/seedbox/seedbox.env.")
            continue
        try:
            qb.delete(h)
        except QbitError as e:
            problems.append(f"{name}: delete failed ({e})")
            continue
        deletion_log(f"DELETED {h} {name!r} ({why})")
        if seed_only(cfg, t):
            telegram(cfg, f"🧹 Deleted from the seedbox (seed-only, done seeding): {name}\n{why}")
            continue
        st["synced"].setdefault(h, {})["deleted_on_seedbox"] = time.time()
        telegram(cfg, f"🧹 Deleted from the seedbox (still on the Pi): {name}\n{why}")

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
    out: list[tuple[bool | None, str, str]] = []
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
        out.append((False, "last run", "failed (see journalctl -u seedbox-sync -n 50)"))
    out.append((None, "clean-up", "DRY RUN (only reports)" if cfg.dry_delete else "LIVE (deletes PT torrents)"))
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
    print(f"Seedbox: {len(torrents)} torrent(s); synced to the Pi: {len(st['synced'])}; waiting: {len(waiting)}"
          + (f"; seed-only (not copied): {seeding_only}" if seeding_only else ""))
    for t in waiting[:20]:
        print(f"  ⏳ [{t.get('category') or '-'}] {t.get('name')} → {dest_for(cfg, t) or '(no destination)'}")
    if cfg.public_delete != "off":
        pub = public_cleanup_candidates(cfg, st, torrents, qb)
        print(f"Public clean-up {'(DRY RUN)' if cfg.public_delete == 'dry' else '(LIVE)'}: "
              f"{len(pub)} torrent(s) can leave the seedbox")
        for t, why in pub:
            print(f"  🧹 {t.get('name')}  ({why})")
    cands = cleanup_candidates(cfg, st, torrents)
    print(f"PT clean-up {'(DRY RUN)' if cfg.dry_delete else '(LIVE)'}: {len(cands)} torrent(s) qualify")
    for t, why in cands:
        print(f"  🧹 {t.get('name')}  ({why})")
    pct = seedbox_used_pct(cfg, st)
    if pct is not None:
        warn = f"warns at {cfg.quota_warn_pct:.0f}%" if cfg.quota_warn_pct else "warning off"
        print(f"Seedbox usage: {pct:.0f}% of {cfg.quota_gb:.0f} GB ({warn})")
    save_state(st)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--config", default=os.path.join(HERE, "seedbox.env"))
    ap.add_argument("--dry-run", action="store_true", help="copy nothing, delete nothing")
    ap.add_argument("--check", action="store_true", help="test qBittorrent login + SSH")
    ap.add_argument("--status", action="store_true", help="what's synced/waiting/would be cleaned")
    a = ap.parse_args()
    cfg = Config(a.config)
    if cfg.missing():
        print(f"✘ missing in {a.config}: {', '.join(cfg.missing())} (template: seedbox.env.example)")
        return 2
    if a.check:
        return check(cfg)
    if a.status:
        return status(cfg)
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
