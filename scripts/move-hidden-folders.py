#!/usr/bin/env python3
"""
move-hidden-folders.py — move the hidden working folders out of the libraries, once
==================================================================================
Download folders used to sit inside the libraries as hidden folders
(/storage/shows/.tv-sonarr, /storage/movies/.radarr, …).
Where /storage itself is the big drive, they can live one level up, outside what Plex and
Jellyfin scan:

  /storage/shows/.tv-sonarr           → /storage/tv-sonarr
  /storage/movies/.radarr             → /storage/radarr
  any other /storage/<lib>/.<name>    → /storage/<name>   (/storage/<name>-<lib> if that's taken)

What it does, in order (nothing without --apply):
  1. Refuses when /storage is on the same drive as / (the SD card), unless --force.
  2. Holds the offsite box sync's lock for the whole run, so a sync run in between just skips.
  3. qBittorrent (login from scripts/gsbot/.env): every category, the default save path and the
     "incomplete torrents" folder that point into a hidden folder are pointed at the new one, and
     every torrent saved there is moved with qBittorrent's own "set location", so it keeps seeding.
     It waits until qBittorrent has finished moving.
  4. Whatever is left in the hidden folder (files no torrent uses any more) is moved across; a
     name that already exists at the new place is left where it is and listed.
  5. An emptied hidden folder is removed.

Never touched: Hermes's trash (.hermes-trash-*: restoring puts a show back where it was, and it
is emptied after 14 days anyway) and the offsite box sync's .offsite-* folders (.offsite-incoming, where it
stages on the same drive and finishes a half-done copy, and .offsite-tv-sonarr / .offsite-radarr, where
Sonarr/Radarr import from with a rename). Run it as the user that runs the bot and the offsite box sync (not
root, so the new folders belong to that user and qBittorrent can write into them).

  python3 scripts/move-hidden-folders.py            # show the plan, change nothing
  python3 scripts/move-hidden-folders.py --apply    # do it

Env: LIBRARIES="/storage/shows /storage/movies"   STORAGE=/storage
     QBIT_PATHS="/shows_downloads=/storage/shows,/movies_downloads=/storage/movies,/downloads=/mnt/HDD/downloads"
     (how qBittorrent's container paths map to the Pi's: see docker-compose.yml)
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import http.cookiejar
import json
import os
import shutil
import sys
import time
import urllib.parse
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOT_ENV = os.path.join(REPO, "scripts", "gsbot", ".env")
SYNC_STATE = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
                          "offsite-sync")
SKIP_PREFIXES = (".hermes-trash-", ".offsite-")   # .offsite-incoming, .offsite-tv-sonarr, …
MOVE_WAIT = int(os.environ.get("MOVE_WAIT_MIN", "180")) * 60   # how long to wait for qBittorrent


def env_file(path: str) -> dict:
    out = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.split(" #")[0].strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def path_map() -> list[tuple[str, str]]:
    raw = os.environ.get("QBIT_PATHS", "/shows_downloads=/storage/shows,/movies_downloads=/storage/movies,"
                                       "/downloads=/mnt/HDD/downloads")
    pairs = [tuple(x.split("=", 1)) for x in raw.split(",") if "=" in x]
    return sorted(((a.rstrip("/"), b.rstrip("/")) for a, b in pairs), key=lambda p: -len(p[0]))


def to_host(p: str, pm) -> str:
    p = (p or "").rstrip("/")
    for inside, host in pm:
        if p == inside or p.startswith(inside + "/"):
            return host + p[len(inside):]
    return p


def under(p: str, folder: str) -> bool:
    return p == folder or p.startswith(folder + "/")


def plan(libraries: list[str], storage: str) -> list[tuple[str, str]]:
    """[(hidden folder, new folder)] for every hidden folder at the top of each library."""
    out, taken = [], set()
    for lib in libraries:
        try:
            names = sorted(os.listdir(lib))
        except OSError as e:
            print(f"⚠ can't read {lib}: {e.strerror}")
            continue
        for n in names:
            src = os.path.join(lib, n)
            if not n.startswith(".") or n in (".", "..") or n.startswith(SKIP_PREFIXES):
                continue
            if not os.path.isdir(src) or os.path.islink(src):
                continue
            bare = n.lstrip(".")
            if not bare:
                continue
            dst = os.path.join(storage, bare)
            if dst in taken or os.path.realpath(dst) in [os.path.realpath(x) for x in libraries]:
                dst = os.path.join(storage, f"{bare}-{os.path.basename(lib)}")
            taken.add(dst)
            out.append((src, dst))
    return out


class Qbit:
    def __init__(self, url: str, user: str, pw: str):
        self.url, self.user, self.pw = url.rstrip("/"), user, pw
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, path: str, form: dict | None = None):
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        req = urllib.request.Request(self.url + path, data=data, headers={"Referer": self.url})
        with self.op.open(req, timeout=30) as r:
            body = r.read()
        try:
            return json.loads(body)
        except ValueError:
            return body.decode(errors="replace")

    def login(self) -> None:
        if self.call("/api/v2/auth/login", {"username": self.user, "password": self.pw}) != "Ok.":
            raise SystemExit("✘ qBittorrent login failed (QBIT_USER / QBIT_PASS in scripts/gsbot/.env)")


def qbit_steps(qb: Qbit, moves: list[tuple[str, str]], pm) -> list[tuple[str, tuple]]:
    """[(what, (endpoint, form))] for qBittorrent: categories, preferences, torrents."""
    steps = []

    def new_path(p: str) -> str | None:
        hp = to_host(p, pm)
        for src, dst in moves:
            if under(hp, src):
                return dst + hp[len(src):]   # /storage is the same path inside qBittorrent
        return None

    for name, c in (qb.call("/api/v2/torrents/categories") or {}).items():
        np = new_path(c.get("savePath") or "")
        if np:
            steps.append((f"category {name!r}: {c.get('savePath')} → {np}",
                          ("/api/v2/torrents/editCategory", {"category": name, "savePath": np})))
    prefs = qb.call("/api/v2/app/preferences") or {}
    for key, label in (("save_path", "default save path"), ("temp_path", "incomplete torrents folder")):
        np = new_path(prefs.get(key) or "")
        if np:
            steps.append((f"{label}: {prefs.get(key)} → {np}",
                          ("/api/v2/app/setPreferences", {"json": json.dumps({key: np})})))
    by_path: dict[str, list[dict]] = {}
    for t in qb.call("/api/v2/torrents/info") or []:
        np = new_path(t.get("save_path") or "")
        if np:
            by_path.setdefault(np, []).append(t)
    for np, ts in sorted(by_path.items()):
        names = ", ".join((t.get("name") or "?")[:40] for t in ts[:3]) + (f" +{len(ts) - 3}" if len(ts) > 3 else "")
        steps.append((f"move {len(ts)} torrent(s) to {np}: {names}",
                      ("/api/v2/torrents/setLocation",
                       {"hashes": "|".join(t["hash"] for t in ts), "location": np})))
    return steps


def wait_for_qbit(qb: Qbit) -> bool:
    end = time.time() + MOVE_WAIT
    while time.time() < end:
        moving = [t for t in qb.call("/api/v2/torrents/info") or [] if t.get("state") == "moving"]
        if not moving:
            return True
        print(f"  … qBittorrent is still moving {len(moving)} torrent(s)")
        time.sleep(15)
    return False


def move_leftovers(src: str, dst: str) -> list[str]:
    """Move what's left in src into dst. Returns names left behind (already at dst)."""
    os.makedirs(dst, exist_ok=True)
    kept = []
    for n in sorted(os.listdir(src)):
        a, b = os.path.join(src, n), os.path.join(dst, n)
        if os.path.lexists(b):
            kept.append(n)
            continue
        try:
            os.rename(a, b)
        except OSError as e:
            if e.errno != errno.EXDEV:
                raise
            shutil.move(a, b)   # another drive: copy, then delete
    return kept


SET_LOCATION = "/api/v2/torrents/setLocation"


def apply_qbit_steps(qb, moves: list) -> list:
    """Point qBittorrent at the new folders, from a fresh look (the plan shown may be minutes old):
    categories and default paths first, so new torrents land in the new place, then every torrent
    still under a hidden folder, read again after that, so none added meanwhile is missed."""
    done = []
    for what, (endpoint, form) in qbit_steps(qb, moves, path_map()):
        if endpoint != SET_LOCATION:
            qb.call(endpoint, form)
            print(f"✔ {what}")
            done.append((what, (endpoint, form)))
    for what, (endpoint, form) in qbit_steps(qb, moves, path_map()):
        if endpoint == SET_LOCATION:
            qb.call(endpoint, form)
            print(f"✔ {what}")
            done.append((what, (endpoint, form)))
    return done


def main() -> int:
    ap = argparse.ArgumentParser(description="Move hidden download folders out of the libraries.")
    ap.add_argument("--apply", action="store_true", help="do it (default: only show the plan)")
    ap.add_argument("--force", action="store_true", help="even when /storage is on the SD card")
    a = ap.parse_args()
    storage = os.environ.get("STORAGE", "/storage").rstrip("/")
    libraries = [p.rstrip("/") for p in os.environ.get("LIBRARIES", f"{storage}/shows {storage}/movies").split()]
    if a.apply and os.geteuid() == 0:
        print("✘ run it as your normal user, not with sudo: the new folders must belong to that user.")
        return 2
    if os.stat(storage).st_dev == os.stat("/").st_dev and not a.force:
        print(f"✘ {storage} is on the same drive as / (the SD card?): the folders would fill it. "
              "Nothing was moved. If the libraries are pools on the big drives (like mergerfs at "
              f"{storage}/shows and {storage}/movies), leave the hidden folders where they are: "
              "don't use --force.")
        return 2

    moves = plan(libraries, storage)
    if not moves:
        print("✔ No hidden folders in " + ", ".join(libraries) + ". Nothing to do.")
        return 0
    print("Hidden folders → new place:")
    for src, dst in moves:
        print(f"  {src}  →  {dst}")

    env = env_file(BOT_ENV)
    qb = None
    if env.get("QBIT_USER"):
        qb = Qbit(env.get("QBIT_URL") or "http://127.0.0.1:8080", env["QBIT_USER"], env.get("QBIT_PASS", ""))
        qb.login()
        steps = qbit_steps(qb, moves, path_map())
        print("\nqBittorrent:" if steps else "\nqBittorrent: nothing points into them.")
        for what, _ in steps:
            print(f"  {what}")
    else:
        steps = []
        print(f"\n⚠ no QBIT_USER in {BOT_ENV}: qBittorrent's categories and torrents are NOT updated.")
        if a.apply:
            print("✘ Without the qBittorrent login, moving would break its torrents. Stopped.")
            return 2

    if not a.apply:
        print("\nNothing changed. Run again with --apply to do it.")
        return 0

    os.makedirs(SYNC_STATE, exist_ok=True)
    with open(os.path.join(SYNC_STATE, "lock"), "w") as lock:
        print("\nWaiting for any offsite box sync run to finish…")
        fcntl.flock(lock, fcntl.LOCK_EX)   # sync runs that start meanwhile just skip
        for _src, dst in moves:
            os.makedirs(dst, exist_ok=True)
        steps = apply_qbit_steps(qb, moves)
        if steps and not wait_for_qbit(qb):
            print(f"⚠ qBittorrent is still moving after {MOVE_WAIT // 60} min. Run this again later "
                  "to move what's left; nothing else was touched.")
            return 1
        problems = 0
        for src, dst in moves:
            kept = move_leftovers(src, dst)
            if kept:
                problems += 1
                print(f"⚠ {src}: left {len(kept)} item(s) that already exist in {dst}: {', '.join(kept[:5])}")
                continue
            try:
                os.rmdir(src)
                print(f"✔ {src} moved to {dst}")
            except OSError as e:
                problems += 1
                print(f"⚠ {src}: couldn't remove it ({e.strerror})")
    print("\nDone." if not problems else f"\nDone, with {problems} folder(s) to look at.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
