"""
🩹 Broken files: videos in the library that start with empty data, found and fixed
=================================================================
Plex and Jellyfin fail on a video whose first bytes are all zeros (Jellyfin:
"0x00 at pos 0 … EBML header parsing failed"). On this server that happens
when a download sits in Movies/Shows before it's finished: the bot saves
straight into the library, and /librarysort moves outside downloads there
while they download. qBittorrent makes each file at full size first and
fills it piece by piece, so until its first piece arrives the file is empty
data with a video name, and Plex/Jellyfin try to read it.

1. Prevent: the bot keeps qBittorrent's "Append .!qB extension to incomplete
   files" on (BROKEN_QBIT_EXT=1). Unfinished files are then called
   name.mkv.!qB, which Plex and Jellyfin skip; qBittorrent renames each one
   when it's complete. It applies to downloads already running too.
2. Find: every BROKEN_CHECK_INTERVAL seconds, one low-priority pass (nice,
   ionice) reads the first 16 KiB of each video in BROKEN_ROOTS that is new or
   changed since the last pass. It takes those from the 5-minute new-video
   scan's list (gsbot2 → video_snapshot.json), so it doesn't walk the library.
   All zeros = broken. Files already known broken are read again every pass,
   so a fixed one drops off the list. Hidden folders (.offsite-incoming,
   .hermes-trash-…) are skipped. If that list is missing or old (the video
   scan is off or failing), the pass only re-reads the known broken files.
   The whole library (walk BROKEN_ROOTS, read every video) is checked only
   when you tap 🔍 Check the whole library, or every BROKEN_FULL_SCAN_HOURS.
3. Heal, per broken file:
   • its torrent is still downloading that file → nothing to do, it fills in;
   • its torrent says the file is complete → qBittorrent re-checks the torrent
     (torrents/recheck, then start): the check finds the empty pieces and
     downloads them again. Nothing is deleted. Once per torrent per 12 h.
   • not in qBittorrent, but Sonarr or Radarr has it → a button: delete that
     one file in Sonarr/Radarr and search again. It asks first.
   • anything else → listed in /brokenfiles with where it is.
   Once a broken file reads fine again, Jellyfin is asked to rescan (and Plex
   that folder). The owner gets one message when new broken files turn up.

Light on CPU: no directory walk on its own, 16 KiB read per new or broken file,
one qBittorrent list call; files calls only for torrents that hold a broken file.

Env
  BROKEN_CHECK            1 (default) / 0 = off
  BROKEN_CHECK_INTERVAL   seconds between passes (1800)
  BROKEN_ROOTS            library folders on the media machine (/storage/shows,/storage/movies)
  BROKEN_QBIT_EXT         1 (default) = keep qBittorrent's .!qB extension for unfinished files on
  BROKEN_AUTO_RECHECK     1 (default) = re-check finished torrents with broken files by itself
  BROKEN_FULL_SCAN_HOURS  0 (default) = whole library only when you tap it; N = also every N hours
  VIDEO_CHECK_INTERVAL, VIDEO_SNAPSHOT_FILE   the new-video scan's (read, not changed)

Command: /brokenfiles (owner). Callback prefix "bf:"
  bf:run (whole library) · bf:rd:<key> (ask) · bf:rdy:<key> (delete in Sonarr/Radarr + search) · bf:x
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import os
import shlex
import time
import urllib.request

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

import torrent2 as torrent


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)) or default)
    except ValueError:
        return default


def _on(name: str, default: str = "1") -> bool:
    return _env(name, default).lower() not in ("0", "false", "no", "off")


ENABLED = _on("BROKEN_CHECK")
INTERVAL = max(300, _int("BROKEN_CHECK_INTERVAL", 1800))
ROOTS = [r.strip().rstrip("/") for r in _env("BROKEN_ROOTS", "/storage/shows,/storage/movies").split(",")
         if r.strip()]
KEEP_EXT = _on("BROKEN_QBIT_EXT")
AUTO_RECHECK = _on("BROKEN_AUTO_RECHECK")
OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
JF_URL = (_env("JELLYFIN_URL", "") or "http://127.0.0.1:8096").rstrip("/")
JF_KEY = _env("JELLYFIN_API_KEY", "")
FULL_SCAN_HOURS = max(0, _int("BROKEN_FULL_SCAN_HOURS", 0))
_HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(_HERE, "brokenfiles_state.json")
# gsbot2's new-video scan writes {path: mtime} here every VIDEO_CHECK_INTERVAL (relative = the bot's folder,
# its working directory as a service)
VIDEO_CHECK_INTERVAL = max(60, _int("VIDEO_CHECK_INTERVAL", 300))
SNAPSHOT_FILE = os.path.join(_HERE, _env("VIDEO_SNAPSHOT_FILE", "video_snapshot.json") or "video_snapshot.json")
SNAPSHOT_STALE = 3 * max(300, VIDEO_CHECK_INTERVAL)
SNAPSHOT_MARGIN = 300                 # files settle 30 s before the scan lists them, and its find takes a while

VIDEO_EXTS = (".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".webm", ".mpg", ".mpeg")
HEAD_BYTES = 16 * 1024
MIN_BYTES = 50 * 1024 * 1024          # samples and trailers don't count
RECHECK_EVERY = 12 * 3600
SCAN_TIMEOUT = 900
_NOT_DONE = {"metaDL", "forcedMetaDL", "checkingDL", "checkingUP", "checkingResumeData", "moving", "allocating"}

# Runs on the machine with the drives (here, or MEDIA_HOST over SSH) as `python3 - '<json>'`.
# Standard library only. Prints one JSON line.
SCAN_PY = r'''
import json, os, sys
a = json.loads(sys.argv[1])
a.setdefault("paths", globals().get("PATHS", []))
exts = tuple(a["exts"])
out = {"broken": [], "ok": [], "gone": [], "seen": 0}

def empty_head(p):
    try:
        with open(p, "rb") as f:
            b = f.read(a["head"])
    except OSError:
        return None
    return len(b) > 0 and b.count(0) == len(b)

known = set(a["recheck"])
for root in a["roots"]:
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        for n in files:
            if n.startswith(".") or not n.lower().endswith(exts):
                continue
            p = os.path.join(d, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            if st.st_size < a["min"] or p in known:
                continue
            known.add(p)
            out["seen"] += 1
            if st.st_mtime < a["since"]:
                continue
            if empty_head(p):
                out["broken"].append([p, st.st_size])
for p in a["paths"]:        # listed by the bot (new videos): same rules, no walk
    if p in known or not p.lower().endswith(exts):
        continue
    try:
        st = os.stat(p)
    except OSError:
        continue
    if st.st_size < a["min"]:
        continue
    known.add(p)
    out["seen"] += 1
    if st.st_mtime < a["since"]:
        continue
    if empty_head(p):
        out["broken"].append([p, st.st_size])
for p in a["recheck"]:
    if not os.path.isfile(p):
        out["gone"].append(p)
        continue
    r = empty_head(p)
    if r:
        out["broken"].append([p, os.path.getsize(p)])
    elif r is False:
        out["ok"].append(p)
print(json.dumps(out))
'''


# ---------------------------------------------------------------- pure helpers (tested)
def key_of(path: str) -> str:
    return hashlib.sha1(path.encode("utf-8", "surrogateescape")).hexdigest()[:12]


def _under(path: str, root: str) -> bool:
    path, root = path.rstrip("/"), root.rstrip("/")
    return path == root or path.startswith(root + "/")


def host_path(qbit_path: str) -> str:
    """qBittorrent's path → host path (/shows_downloads → /storage/shows, …)."""
    import library_sort
    return library_sort._host(qbit_path or "")


def scan_args(roots: list[str], since: float, recheck: list[str], paths: list[str] = ()) -> dict:
    return {"roots": roots, "paths": sorted(paths), "since": since, "recheck": sorted(recheck),
            "exts": list(VIDEO_EXTS), "head": HEAD_BYTES, "min": MIN_BYTES}


def new_paths(snapshot: dict, roots: list[str], since: float) -> list[str]:
    """Videos from the new-video scan's list under `roots`, changed at or after `since`; hidden
    files and folders below a root are left out, as in the folder walk."""
    out = []
    for p, mtime in snapshot.items():
        root = next((r for r in roots if _under(p, r) and p.rstrip("/") != r.rstrip("/")), None)
        if root is None or not p.lower().endswith(VIDEO_EXTS):
            continue
        if any(x.startswith(".") for x in p[len(root.rstrip("/")) + 1:].split("/")):
            continue
        try:
            if float(mtime) >= since:
                out.append(p)
        except (TypeError, ValueError):
            continue
    return sorted(out)


# When this bot last ran the 5-minute new-video scan (gsbot2.check_videos → note_video_scan).
# The list is saved only when it changes (statefile.write_json), so on a quiet library the
# file's own time says when it last changed, not when the scan last ran.
_SCAN_AT = 0.0


def note_video_scan(when: float | None = None) -> None:
    """The new-video scan just finished and its list (saved or unchanged) is current."""
    global _SCAN_AT
    _SCAN_AT = time.time() if when is None else float(when)


def read_snapshot(now: float) -> tuple[dict | None, float, str]:
    """(the new-video scan's {path: mtime}, when it was written, "") or (None, …, why it can't be used)."""
    name = os.path.basename(SNAPSHOT_FILE)
    try:
        when = max(os.path.getmtime(SNAPSHOT_FILE), _SCAN_AT)
        with open(SNAPSHOT_FILE) as f:
            data = json.load(f)
    except FileNotFoundError:
        return None, 0.0, f"the new-video scan's list ({name}) is missing"
    except (OSError, ValueError) as e:
        return None, 0.0, f"the new-video scan's list ({name}) can't be read ({e.__class__.__name__})"
    if not isinstance(data, dict):
        return None, 0.0, f"the new-video scan's list ({name}) can't be read"
    if now - when > SNAPSHOT_STALE:
        return None, when, (f"the new-video scan's list ({name}) is {int(now - when) // 60} min old "
                            "(the 5-minute video scan isn't running?)")
    return data, when, ""


def scan_command(args: dict) -> str:
    return ("if command -v ionice >/dev/null 2>&1; then I='ionice -c3'; else I=''; fi; "
            f"nice -n 19 $I python3 - {shlex.quote(json.dumps(args))}")


def parse_scan(out: str) -> dict:
    """The last JSON line of the scanner's output."""
    for line in reversed((out or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            data = json.loads(line)
            for k in ("broken", "ok", "gone"):
                data.setdefault(k, [])
            return data
    raise ValueError(f"no result from the library scan: {(out or '').strip()[-200:]}")


def torrent_candidates(path: str, torrents: list[dict]) -> list[dict]:
    """Torrents whose files could hold this host path (cheap: no files call)."""
    out = []
    for t in torrents:
        content = host_path(t.get("content_path") or "")
        save = host_path(t.get("save_path") or "")
        if content and (_under(path, content)):
            out.append(t)
        elif save and _under(path, save) and not content:
            out.append(t)
    return out


def match_file(path: str, t: dict, files: list[dict]) -> dict | None:
    save = host_path(t.get("save_path") or "").rstrip("/")
    for f in files:
        name = (f.get("name") or "").lstrip("/")
        if name and f"{save}/{name}" == path:
            return f
    return None


def verdict(t: dict | None, f: dict | None) -> str:
    """What to do about one broken file, from its torrent and file entry in qBittorrent.
    downloading · skipped · recheck · busy · outside (not in qBittorrent)
    (check_round adds: parked, the Pi's qBittorrent is off on purpose, so nobody can tell)"""
    if t is None or f is None:
        return "outside"
    if int(f.get("priority", 1) or 0) == 0:
        return "skipped"
    if (t.get("state") or "") in _NOT_DONE:
        return "busy"
    if float(f.get("progress") or 0) < 1:
        return "downloading"
    return "recheck"


def arr_path(host: str) -> tuple[str, str] | None:
    """(app, path inside Sonarr/Radarr) for a library file (compose binds /storage/shows → /shows,
    /storage/movies → /movies)."""
    for app, root, inner in (("sonarr", "/storage/shows", "/shows"), ("radarr", "/storage/movies", "/movies")):
        if _under(host, root):
            return app, inner + host[len(root):]
    return None


def label(path: str) -> str:
    """Short name for a message: the file name without the extension."""
    return os.path.splitext(os.path.basename(path))[0]


# ---------------------------------------------------------------- qBittorrent
def ensure_incomplete_ext(qb) -> bool:
    """Turn on "Append .!qB extension to incomplete files". True if it was off and is on now."""
    _, body = qb._call("/api/v2/app/preferences")
    prefs = json.loads(body.decode("utf-8", errors="replace") or "{}")
    if prefs.get("incomplete_files_ext"):
        return False
    qb._call("/api/v2/app/setPreferences", {"json": json.dumps({"incomplete_files_ext": True})})
    print("[brokenfiles] qBittorrent: turned on the .!qB extension for unfinished files")
    return True


def recheck(qb, h: str) -> None:
    """Re-check a torrent's data and let it download what's missing (qBit 4 and 5)."""
    qb._call("/api/v2/torrents/recheck", {"hashes": h})
    for path in ("/api/v2/torrents/start", "/api/v2/torrents/resume"):
        try:
            qb._call(path, {"hashes": h})
        except Exception:  # noqa: BLE001 — the other name exists on this version
            pass


# ---------------------------------------------------------------- Sonarr / Radarr
_ARR_CACHE: dict[tuple[str, str], tuple[float, object]] = {}


def _arr_get(app: str, path: str):
    """GET with a 2-minute memory, so 20 broken episodes of one show cost a few calls."""
    import arr_watchlist as arr
    hit = _ARR_CACHE.get((app, path))
    if hit and time.time() - hit[0] < 120:
        return hit[1]
    data = arr.call(app, path)
    _ARR_CACHE[(app, path)] = (time.time(), data)
    return data


_ARR_MOUNTS: dict[str, tuple[float, list]] = {}


def arr_to_host(app: str, ctr_path: str) -> str:
    """Host path for a path Sonarr/Radarr report. Their library can be /shows (/storage/shows) or, through
    their /storage bind, /storage/shows itself: both are the same host folder. The bind mounts are read
    from `docker inspect` once in 5 minutes (ready_watch's map when that fails or none matches)."""
    import ready_watch
    hit = _ARR_MOUNTS.get(app)
    if not hit or time.time() - hit[0] > 300:
        try:
            import mediamounts
            _running, mounts, _err = mediamounts.inspect(app)
            pairs = [((m.get("Destination") or "").rstrip("/"), (m.get("Source") or "").rstrip("/"))
                     for m in mounts if m.get("Destination") and m.get("Source")]
        except Exception:  # noqa: BLE001
            pairs = []
        hit = (time.time(), pairs)
        _ARR_MOUNTS[app] = hit
    return ready_watch.map_path(app, ctr_path, hit[1])


def arr_lookup(host: str) -> dict | None:
    """{"app", "file_id", "ids", "title"} when Sonarr/Radarr manages this file, else None.
    Compares host paths, so a show Sonarr keeps under /storage/shows counts like one under /shows."""
    import arr_watchlist as arr
    hit = arr_path(host)
    if not hit:
        return None
    app, _inner = hit
    if not arr.api_key(app):
        return None
    if app == "sonarr":
        for s in _arr_get(app, "/api/v3/series") or []:
            if not s.get("path") or not _under(host, arr_to_host(app, s["path"].rstrip("/"))):
                continue
            for ef in _arr_get(app, f"/api/v3/episodefile?seriesId={s['id']}") or []:
                if ef.get("path") and arr_to_host(app, ef["path"]) == host:
                    eps = arr.call(app, f"/api/v3/episode?seriesId={s['id']}&episodeFileId={ef['id']}") or []
                    return {"app": app, "file_id": ef["id"], "ids": [e["id"] for e in eps],
                            "title": s.get("title") or ""}
        return None
    for m in _arr_get(app, "/api/v3/movie") or []:
        mf = m.get("movieFile") or {}
        if mf.get("path") and arr_to_host(app, mf["path"]) == host:
            return {"app": app, "file_id": mf["id"], "ids": [m["id"]], "title": m.get("title") or "",
                    "folder": arr_to_host(app, (m.get("path") or "").rstrip("/"))}
    return None


def arr_redownload(info: dict) -> str:
    """Delete the broken file in Sonarr/Radarr and search for it again."""
    import arr_watchlist as arr
    app = info["app"]
    if app == "sonarr":
        arr.call(app, f"/api/v3/episodefile/{info['file_id']}", method="DELETE")
        arr.call(app, "/api/v3/command", method="POST", body={"name": "EpisodeSearch", "episodeIds": info["ids"]})
    else:
        arr.call(app, f"/api/v3/moviefile/{info['file_id']}", method="DELETE")
        arr.call(app, "/api/v3/command", method="POST", body={"name": "MoviesSearch", "movieIds": info["ids"]})
    return "Sonarr" if app == "sonarr" else "Radarr"


# ---------------------------------------------------------------- state
def load_state() -> dict:
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
        if isinstance(st, dict):
            st.setdefault("files", {})
            st.setdefault("rechecked", {})
            return st
    except (OSError, ValueError):
        pass
    return {"files": {}, "rechecked": {}, "since": 0}


def save_state(st: dict) -> None:
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------- one pass
def _run_scan(args: dict) -> dict:
    import media_host
    # the path list can be long (first pass, a backlog): it goes in on stdin, not the command line
    paths = list(args.get("paths") or [])
    small = {k: v for k, v in args.items() if k != "paths"}
    rc, out = media_host.run(scan_command(small), timeout=SCAN_TIMEOUT,
                             stdin=f"PATHS = {json.dumps(paths)}\n" + SCAN_PY)
    if rc != 0:
        raise RuntimeError(f"library scan failed (exit {rc}): {out.strip()[-200:]}")
    return parse_scan(out)


def full_walk_due(st: dict, now: float | None = None) -> bool:
    """BROKEN_FULL_SCAN_HOURS is set and the whole library wasn't checked that long."""
    now = time.time() if now is None else now
    return FULL_SCAN_HOURS > 0 and now - float(st.get("full_at") or 0) >= FULL_SCAN_HOURS * 3600


def check_round(*, scan=None, qb=None, lookup=None, state: dict | None = None, now: float | None = None,
                full: bool = False, snapshot=None) -> dict:
    """Blocking. One pass. full=True walks BROKEN_ROOTS and reads every video; otherwise only the
    videos the new-video scan lists as new since the last pass (none if its list is missing or old).
    Returns {"new": [entry], "healed": [path], "rechecked": [name], "ext_turned_on": bool,
    "errors": [str], "seen": int, "skipped": why no new videos were read, or ""}."""
    scan = scan or _run_scan
    snapshot = snapshot or read_snapshot
    lookup = lookup or arr_lookup
    now = time.time() if now is None else now
    st = state if state is not None else load_state()
    files = st.setdefault("files", {})
    rechecked = st.setdefault("rechecked", {})
    res = {"new": [], "healed": [], "rechecked": [], "ext_turned_on": False, "errors": [], "seen": 0,
           "skipped": ""}

    parked = torrent.pi_qbit_parked()     # off on purpose (/schedule): not asked, and nothing to conclude from it
    if parked:
        qb = None
    elif qb is None and torrent.qbit_is_configured():
        qb = torrent._get_qbit()
    if qb is not None and KEEP_EXT:
        try:
            res["ext_turned_on"] = ensure_incomplete_ext(qb)
        except Exception as e:  # noqa: BLE001
            res["errors"].append(f"qBittorrent preferences: {e}")

    started = now
    since = float(st.get("since") or 0)
    known = [e["path"] for e in files.values()]
    if full:
        args = scan_args(ROOTS, 0.0, known)
        next_since = started - 60     # files written during the pass are read again next time
    else:
        snap, snap_time, why = snapshot(now)
        if snap is None:
            print(f"[brokenfiles] {why}: only re-reading the known broken files this pass")
            res["skipped"] = why
            args = scan_args([], since, known)
            next_since = since        # once the list is back, new videos are read from the same point
        else:
            args = scan_args([], since, known, new_paths(snap, ROOTS, since))
            next_since = snap_time - SNAPSHOT_MARGIN
    data = scan(args)
    res["seen"] = int(data.get("seen") or 0)

    for p in data["ok"] + data["gone"]:
        e = files.pop(key_of(p), None)
        if e and p in data["ok"]:
            res["healed"].append(p)

    broken = [(p, int(size)) for p, size in data["broken"]]
    torrents: list[dict] = []
    if broken and qb is not None:
        try:
            torrents = qb.downloads(category="")
        except Exception as e:  # noqa: BLE001
            res["errors"].append(f"qBittorrent list: {e}")
    files_cache: dict[str, list[dict]] = {}

    for p, size in broken:
        k = key_of(p)
        entry = files.get(k) or {"path": p, "found": now, "notified": False}
        entry["size"] = size
        t = f = None
        for cand in torrent_candidates(p, torrents):
            h = cand.get("hash") or ""
            if h not in files_cache:
                try:
                    files_cache[h] = qb.files(h)
                except Exception as e:  # noqa: BLE001
                    res["errors"].append(f"{cand.get('name')}: {e}")
                    files_cache[h] = []
            f = match_file(p, cand, files_cache[h])
            if f is not None:
                t = cand
                break
        v = "parked" if parked else verdict(t, f)
        entry.update(verdict=v, torrent=(t or {}).get("hash", ""), torrent_name=(t or {}).get("name", ""))
        if v == "recheck" and AUTO_RECHECK:
            h = t["hash"]
            last = rechecked.get(h)
            if last is None or now - float(last) >= RECHECK_EVERY:
                try:
                    recheck(qb, h)
                    rechecked[h] = now
                    res["rechecked"].append(t.get("name") or h)
                    print(f"[brokenfiles] re-check {t.get('name')!r} (empty data at the start of {p!r})")
                except Exception as e:  # noqa: BLE001
                    res["errors"].append(f"{t.get('name')}: re-check failed: {e}")
        if v in ("outside", "parked") and "arr" not in entry:
            try:
                entry["arr"] = lookup(p)
            except Exception as e:  # noqa: BLE001 — Sonarr/Radarr down: ask again next pass
                res["errors"].append(f"Sonarr/Radarr lookup: {e}")
        told = entry.get("notified") or (parked and entry.get("told_parked"))
        if not told and v != "downloading":
            res["new"].append(entry)
        files[k] = entry

    st["since"] = next_since
    st["last_pass"] = started
    st["skipped"] = res["skipped"]
    if full:
        st["full_at"] = started
    st["rechecked"] = {h: ts for h, ts in rechecked.items() if now - ts < 7 * 86400}
    if res["healed"]:
        rescan(res["healed"])
    if state is None:
        save_state(st)
    return res


def rescan(paths: list[str]) -> None:
    """Fixed files: Jellyfin looks at its libraries again, Plex at each folder."""
    if JF_KEY:
        try:
            req = urllib.request.Request(f"{JF_URL}/Library/Refresh", data=b"", method="POST",
                                         headers={"Authorization": f'MediaBrowser Token="{JF_KEY}"'})
            urllib.request.urlopen(req, timeout=15).read()
        except Exception as e:  # noqa: BLE001
            print(f"[brokenfiles] Jellyfin refresh failed: {e!r}")
    try:
        import mediamounts
        if mediamounts.PLEX_TOKEN:
            for folder in sorted({os.path.dirname(p) for p in paths})[:10]:
                mediamounts.scan_host_path(folder)
    except Exception as e:  # noqa: BLE001
        print(f"[brokenfiles] Plex scan failed: {e!r}")


# ---------------------------------------------------------------- Telegram
_WHAT = {
    "recheck": "🔁 qBittorrent is re-checking it and downloads the empty parts again (nothing deleted)",
    "busy": "⏳ qBittorrent is busy with this torrent (checking or moving); looked at again next pass",
    "downloading": "⬇️ still downloading; it fills in by itself",
    "parked": "⏸ the Pi's qBittorrent is off: looked at again once it's on",
    "skipped": "⏭ set to \"don't download\" in qBittorrent",
}


def _line(e: dict) -> str:
    v = e.get("verdict") or "outside"
    if v == "recheck" and not AUTO_RECHECK:
        what = "🔁 its torrent says it's complete: re-check it in qBittorrent (BROKEN_AUTO_RECHECK=0)"
    elif v == "outside":
        a = e.get("arr")
        what = (f"🗑 {'Sonarr' if a['app'] == 'sonarr' else 'Radarr'} can delete it and download it again"
                if a else "❓ not in Sonarr or Radarr (copied in by hand or from the offsite box?)" if torrent.offsite_only()
                else "❓ not in qBittorrent, Sonarr or Radarr (copied in by hand or from the offsite box?)")
    else:
        what = _WHAT.get(v, v)
    return f"• <b>{html.escape(label(e['path'])[:70])}</b>\n   {what}"


def _arr_buttons(entries: list[dict]) -> list[list[InlineKeyboardButton]]:
    rows = []
    for e in entries:
        if e.get("verdict") in ("outside", "parked") and e.get("arr") and len(rows) < 8:
            rows.append([InlineKeyboardButton(f"🗑 Re-download {label(e['path'])[:40]}",
                                              callback_data=f"bf:rd:{key_of(e['path'])}")])
    return rows


EXT_NOTE = ("⚙️ I turned on qBittorrent's \"Append .!qB to incomplete files\", so downloads that "
            "aren't finished no longer show up broken in Plex and Jellyfin.")


def report(res: dict) -> tuple[str, InlineKeyboardMarkup | None]:
    new = res["new"]
    lines = []
    if new:
        n = len(new)
        lines += [f"🩹 <b>{n} video{'s' if n != 1 else ''} start{'s' if n == 1 else ''} with empty data</b>",
                  "<i>Plex and Jellyfin can't play these. What happens to each:</i>", ""]
        lines += [_line(e) for e in new[:15]]
        if n > 15:
            lines.append(f"… and {n - 15} more in /brokenfiles")
    if res.get("ext_turned_on"):
        lines += ["", EXT_NOTE] if lines else [EXT_NOTE]
    rows = _arr_buttons(new)
    return "\n".join(lines), (InlineKeyboardMarkup(rows) if rows else None)


def status_text(st: dict | None = None) -> str:
    st = st or load_state()
    entries = sorted(st["files"].values(), key=lambda e: e.get("path") or "")
    since = float(st.get("since") or 0)
    last = float(st.get("last_pass") or 0) or (since + 60 if since else 0)
    full_at = float(st.get("full_at") or 0)
    lines = ["🩹 <b>Broken files</b>",
             f"{'🟢 on' if ENABLED else '⚪ off (BROKEN_CHECK=0)'} · every {INTERVAL // 60} min"
             + (f" · last pass {_when(last)}" if last else ""),
             "<i>Videos whose first bytes are empty, which Plex and Jellyfin can't read."
             + (" Unfinished downloads are kept as .!qB files so they don't show up." if KEEP_EXT else "")
             + "</i>",
             "New downloads are checked automatically (from the 5-minute new-video scan). "
             f"Whole library last checked: {_when(full_at) if full_at else 'never'}"
             + (f" (and every {FULL_SCAN_HOURS} h)" if FULL_SCAN_HOURS else " (only when you tap it)") + "."]
    if st.get("skipped"):
        lines.append(f"⚠️ Last pass read no new videos: {html.escape(st['skipped'], quote=False)}.")
    lines.append("")
    if not entries:
        lines.append("✅ None found." if last else "No pass yet. Tap 🔍 Check the whole library.")
    else:
        lines += [_line(e) for e in entries[:20]]
        if len(entries) > 20:
            lines.append(f"… and {len(entries) - 20} more")
    return "\n".join(lines)


def _when(ts: float) -> str:
    return time.strftime("%d %b %H:%M", time.localtime(ts))


def _kb(st: dict | None = None) -> InlineKeyboardMarkup:
    st = st or load_state()
    rows = _arr_buttons(list(st["files"].values()))
    rows.append([InlineKeyboardButton("🔍 Check the whole library", callback_data="bf:run")])
    return InlineKeyboardMarkup(rows)


def _owner(update: Update) -> bool:
    return not OWNER_ID or bool(update.effective_user and update.effective_user.id == OWNER_ID)


async def _job(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        res = await asyncio.to_thread(check_round, full=full_walk_due(load_state()))
    except Exception as e:  # noqa: BLE001 — drives or SSH away: next pass
        print(f"[brokenfiles] pass failed: {e!r}")
        return
    for err in res["errors"]:
        print(f"[brokenfiles] {err}")
    if (res["new"] or res["ext_turned_on"]) and OWNER_ID:
        text, kb = report(res)
        try:
            await context.bot.send_message(OWNER_ID, text, parse_mode="HTML", reply_markup=kb)
        except TelegramError as e:
            print(f"[brokenfiles] message failed: {e}")
            return
        mark_notified(res["new"])


def mark_notified(entries: list[dict]) -> None:
    st = load_state()
    for e in entries:
        k = key_of(e["path"])
        if k in st["files"]:
            # told while qBittorrent was off = not the whole story: told again once it's back
            st["files"][k]["told_parked" if e.get("verdict") == "parked" else "notified"] = True
    save_state(st)


async def brokenfiles_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _owner(update):
        return
    st = load_state()
    await update.effective_message.reply_text(status_text(st), parse_mode="HTML", reply_markup=_kb(st))


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _owner(update):
        await q.answer("Owner only")
        return
    await q.answer()
    data = q.data or ""
    if data == "bf:x":
        await q.edit_message_text("Left as it is.")
        return
    if data == "bf:run":
        await q.message.reply_text("🔍 Checking the whole library: the start of every video is read, "
                                   "which can take a few minutes…")
        try:
            res = await asyncio.to_thread(check_round, full=True)
        except Exception as e:  # noqa: BLE001
            await q.message.reply_text(f"⚠️ The check failed: <code>{html.escape(str(e)[:200])}</code>",
                                       parse_mode="HTML")
            return
        mark_notified(res["new"])      # shown here, so the next pass doesn't send them again
        st = load_state()
        await q.message.reply_text(status_text(st), parse_mode="HTML", reply_markup=_kb(st))
        return
    if data.startswith(("bf:rd:", "bf:rdy:")):
        k = data.split(":", 2)[2]
        e = load_state()["files"].get(k)
        if not e or not e.get("arr"):
            await q.message.reply_text("That file isn't on the broken list any more.")
            return
        a, name = e["arr"], html.escape(label(e["path"]))
        app = "Sonarr" if a["app"] == "sonarr" else "Radarr"
        if data.startswith("bf:rd:"):
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🗑 Yes, delete it and search again", callback_data=f"bf:rdy:{k}")],
                                       [InlineKeyboardButton("✖️ Keep it", callback_data="bf:x")]])
            await q.message.reply_text(
                f"Delete <b>{name}</b> in {app} and have {app} download it again?\n"
                f"<i>The file on disk is removed (to {app}'s recycle bin if you set one). "
                f"It's unreadable anyway: its first bytes are empty.</i>", parse_mode="HTML", reply_markup=kb)
            return
        try:
            await asyncio.to_thread(arr_redownload, a)
        except Exception as ex:  # noqa: BLE001
            await q.edit_message_text(f"⚠️ {app} said no: <code>{html.escape(str(ex)[:200])}</code>", parse_mode="HTML")
            return
        st = load_state()
        st["files"].pop(k, None)
        save_state(st)
        await q.edit_message_text(f"✅ Deleted <b>{name}</b> in {app}; it's searching for it again.", parse_mode="HTML")


async def _ext_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Soon after start (before /librarysort's first move): the .!qB extension is on."""
    if not torrent.qbit_is_configured() or torrent.pi_qbit_parked():
        return            # not set up, or off on purpose (/schedule): a pass after it's back does this
    try:
        turned_on = await asyncio.to_thread(ensure_incomplete_ext, torrent._get_qbit())
    except Exception as e:  # noqa: BLE001 — qBittorrent not up yet: the next pass tries again
        print(f"[brokenfiles] qBittorrent preferences: {e!r}")
        return
    if turned_on and OWNER_ID:
        try:
            await context.bot.send_message(OWNER_ID, EXT_NOTE)
        except TelegramError as e:
            print(f"[brokenfiles] message failed: {e}")


def register(app) -> None:
    app.add_handler(CommandHandler("brokenfiles", brokenfiles_cmd))
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^bf:"))
    if KEEP_EXT and app.job_queue:
        app.job_queue.run_once(_ext_job, when=20, name="brokenfiles_ext")
    if ENABLED and app.job_queue:
        app.job_queue.run_repeating(_job, interval=INTERVAL, first=180, name="brokenfiles")
    print(f"✅ Broken files registered  (/brokenfiles · {'every ' + str(INTERVAL) + 's' if ENABLED else 'off'})")
