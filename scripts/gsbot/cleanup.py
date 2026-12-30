"""
🧹 Clean-up: duplicate videos, junk files, public torrents on the offsite box, PrivIndex list (/clean)
=================================================================
Runs only when you ask. Every list is shown first; nothing is deleted until you tap Yes.

1. 🔍 Duplicates + junk: one low-priority walk of the library (nice, ionice, file names and sizes
   only, no file is read) on the machine with the drives (here, or MEDIA_HOST over SSH).
   • Duplicates: the same episode (show + SxxEyy) or the same movie (title + year) more than once.
     The biggest copy stays (same size: the one Sonarr/Radarr track, then the newest). The question
     before the delete lists every pair, and 🔁 keeps another copy of one instead. A copy
     Sonarr/Radarr track is deleted through them (they rescan after, and take the kept copy when it
     is in their folder); one still in the Pi's qBittorrent, or a hard link (frees nothing), is only
     listed.
     Files in Extras/Featurettes/… folders, cd1/part2 and different years never count as the same.
   • Junk: samples, .exe/.lnk/.url/.bat/.cmd/.scr, unfinished .!qB parts that no torrent on the Pi
     owns any more (older than 2 days), and empty folders (not a Sonarr/Radarr show or movie folder).
   Plex and Jellyfin rescan after a delete. Broken videos stay with /brokenfiles.
2. ☁️ Public on the offsite box: every torrent the offsite box's qBittorrent shows is public (same check as
   scripts/offsite/offsite_sync.py: not private, real trackers, none PrivIndex/BookIndex),
   marked "on the Pi" or not. Delete all, or only those the Pi has, files included. PrivIndex
   and BookIndex torrents are never listed. Each delete goes to the sync's deletions.log.
3. 🔐 PrivIndex: read-only list of the offsite box's PrivIndex torrents: seeding time (time
   active while downloading), downloaded and uploaded size, ratio.
   Site tags are listed in sections: ☁️ Remote (the offsite box sync's copies on the Pi: renamed on the
   drive, and the sync's record follows under its lock), 🖥 Local (the Pi's qBittorrent: renamed
   through it; left out entirely while it's off), 📚 Library (the rest).
4. 🏷 On import (no tap): right after Sonarr/Radarr import a file (ready_watch reads their history),
   a site tag in its name ("www.UIndex.org - Dune.2021.mkv") is dropped, with the subtitles next to
   it, the same way "Fix names" does it; then Sonarr/Radarr and Plex/Jellyfin look again.
   Off: 🎛 Features → 🏷 Clean names on import (CLEAN_ON_IMPORT=off). Needs Ready-to-watch on.
5. 📂 Split shows: a show in more than one top folder of Shows (a season pack saved as its own
   folder next to "Show (2020)") is one box per folder in Jellyfin. Found by Jellyfin's own ids
   (TVDB/TMDB/IMDb, JELLYFIN_API_KEY) and by name; after Yes each extra folder goes into the show's
   main folder (Sonarr's, else the cleanest name): torrents in the Pi's qBittorrent through it
   (setLocation / renameFolder, they keep seeding), the rest on the drive, never overwriting a name
   already there. The join is remembered (showfolders.py), so new seasons land in the same folder.
6. 🕘 Recent clean-ups: /clean lists the last renames and deletes, on import or by your tap
   (CLEAN_LOG_FILE, default clean_state.json next to the bot, last 100 kept).

Env
  CLEAN_ROOTS      library folders on the media machine (default: BROKEN_ROOTS, /storage/shows,/storage/movies)
  CLEAN_ON_IMPORT  on|off: drop site tags from new Sonarr/Radarr imports (default on)
  CLEAN_LOG_FILE   recent clean-ups (default clean_state.json next to the bot)

Command: /clean (owner). Callback prefix "cln:"
  cln:scan · cln:ask:<dup|junk|tag|join|sba|sbp> · cln:yes:<same> · cln:sb · cln:px · cln:x
  cln:sw:<pair>:<page> (keep another copy of that pair) · cln:pg:<page> (the duplicates question)
"""

from __future__ import annotations

import asyncio
import html
import importlib.util
import json
import os
import re
import shlex
import threading
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

import features

HERE = os.path.dirname(os.path.abspath(__file__))
OFFSITE_DIR = os.path.join(HERE, "..", "offsite")
OWNER_ID = int((os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "0").strip() or "0")
ROOTS = [r.strip().rstrip("/") for r in
         (os.environ.get("CLEAN_ROOTS") or os.environ.get("BROKEN_ROOTS") or "/storage/shows,/storage/movies").split(",")
         if r.strip()]
SHOW_ROOT, MOVIE_ROOT = "/storage/shows", "/storage/movies"
VIDEO_EXTS = (".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".webm", ".mpg", ".mpeg")
JUNK_EXTS = (".exe", ".lnk", ".url", ".bat", ".cmd", ".scr")
EXTRA_DIRS = {"extras", "featurettes", "behind the scenes", "deleted scenes", "trailers", "interviews",
              "scenes", "shorts", "other", "sample", "samples"}
MIN_VIDEO = 50 * 1024 * 1024
SAMPLE_MAX = 400 * 1024 * 1024
PART_AGE = 2 * 86400
SCAN_TIMEOUT = 900
SHOWN = 15
LOG_FILE = os.environ.get("CLEAN_LOG_FILE") or os.path.join(HERE, "clean_state.json")
LOG_KEEP = 100
RECENT_SHOWN = 8
DUP_PAGE = 6      # pairs on one page of the "delete duplicates?" question, each with its 🔁 button

# Runs on the machine with the drives as `python3 - '<json>'`. Standard library only. One JSON line.
SCAN_PY = r'''
import json, os, re, sys, time
a = json.loads(sys.argv[1])
out = {"videos": [], "junk": [], "parts": [], "empty": [], "tagged": [], "tops": {}}
now = time.time()
tag = re.compile(a["tag"]) if a.get("tag") else None
roots = sorted({r.rstrip("/") for r in a["roots"]})
roots = [r for r in roots if not any(r.startswith(o + "/") for o in roots)]   # a root inside another: walked once
seen = set()
for root in roots:
    for d, dirs, files in os.walk(root):
        if d != root and not dirs and not files:
            out["empty"].append(d)
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        if d == root:
            out["tops"][root] = sorted(dirs)
        if tag:
            out["tagged"] += [[os.path.join(d, n), 1] for n in dirs if tag.search(n)]
            out["tagged"] += [[os.path.join(d, n), 0] for n in files if not n.startswith(".") and tag.search(n)]
        for n in files:
            if n.startswith("."):
                continue
            p = os.path.join(d, n)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            low = n.lower()
            if low.endswith(".!qb"):
                if now - st.st_mtime > a["part_age"]:
                    out["parts"].append([p, st.st_size])
            elif low.endswith(tuple(a["junk"])):
                out["junk"].append([p, st.st_size, "junk"])
            elif low.endswith(tuple(a["video"])):
                sample = "sample" in low.replace(".", " ").replace("-", " ").split() or \
                    os.path.basename(d).lower() in ("sample", "samples")
                if sample and st.st_size < a["sample_max"]:
                    out["junk"].append([p, st.st_size, "sample"])
                elif st.st_size >= a["min"]:
                    real = os.path.realpath(p)
                    if real in seen:
                        continue   # the same file reached by a second path: not a copy
                    seen.add(real)
                    out["videos"].append([p, st.st_size, st.st_mtime, st.st_nlink])
print(json.dumps(out))
'''

# Deletes exactly the listed files (and then empty folders). Refuses anything outside the roots,
# hidden, a link, or whose size changed since the list was shown.
DELETE_PY = r'''
import json, os, sys
a = json.loads(sys.argv[1])
roots = [r.rstrip("/") for r in a["roots"]]
keep = set(a.get("keep") or [])
res = {"deleted": [], "failed": []}
def inside(p):
    q = os.path.normpath(p)
    return q == p and any(q.startswith(r + "/") for r in roots) and \
        not any(part.startswith(".") for part in q.split("/")[1:])
def prune(d):
    while inside(d) and d not in keep and not (a.get("keep_top") and os.path.dirname(d) in roots):
        try:
            os.rmdir(d)
        except OSError:
            return
        d = os.path.dirname(d)
for p, size in a["files"]:
    try:
        if not inside(p) or os.path.islink(p) or not os.path.isfile(p):
            raise OSError("not a file in the library")
        if os.path.getsize(p) != size:
            raise OSError("changed since the list was made")
        os.remove(p)
        res["deleted"].append(p)
        prune(os.path.dirname(p))
    except OSError as e:
        res["failed"].append([p, e.strerror or str(e)])
for d in a.get("dirs", []):
    if inside(d) and os.path.isdir(d) and not os.path.islink(d):
        prune(d)
        if os.path.exists(d):
            res["failed"].append([d, "kept"])
        else:
            res["deleted"].append(d)
print(json.dumps(res))
'''

# Renames each [old, new] in place (same folder), in the order given (deepest first). Refuses anything
# outside the roots, hidden, a link, gone, or whose new name is taken.
RENAME_PY = r'''
import json, os, sys
a = json.loads(sys.argv[1])
roots = [r.rstrip("/") for r in a["roots"]]
res = {"done": [], "failed": []}
def inside(p):
    q = os.path.normpath(p)
    return q == p and any(q.startswith(r + "/") for r in roots) and \
        not any(part.startswith(".") for part in q.split("/")[1:])
for old, new in a["pairs"]:
    try:
        if not (inside(old) and inside(new)) or os.path.dirname(old) != os.path.dirname(new):
            raise OSError("not in the library")
        if os.path.islink(old) or not os.path.exists(old):
            raise OSError("gone or a link")
        if os.path.lexists(new):
            raise OSError("that name is taken")
        os.rename(old, new)
        res["done"].append([old, new])
    except OSError as e:
        res["failed"].append([old, e.strerror or str(e)])
print(json.dumps(res))
'''

# Names of the plain files in each listed folder (inside the roots only): {folder: [name]}.
LIST_PY = r'''
import json, os, sys
a = json.loads(sys.argv[1])
roots = [r.rstrip("/") for r in a["roots"]]
res = {}
for d in a["dirs"]:
    q = os.path.normpath(d)
    if q != d or not any(q.startswith(r + "/") for r in roots):
        continue
    try:
        res[d] = sorted(n for n in os.listdir(d) if not n.startswith(".") and os.path.isfile(os.path.join(d, n)))
    except OSError:
        res[d] = []
print(json.dumps(res))
'''


# Moves each [src, dst] (folders) inside the roots: dst missing → src is renamed to it; dst there →
# what's in src goes into it, one name at a time, and a name already in dst stays where it was
# (never overwritten). src is removed once empty. Refuses anything outside the roots, hidden or a link.
MERGE_PY = r'''
import json, os, sys
a = json.loads(sys.argv[1])
roots = [r.rstrip("/") for r in a["roots"]]
res = {"done": [], "failed": [], "kept": []}
def inside(p):
    q = os.path.normpath(p)
    return q == p and any(q.startswith(r + "/") for r in roots) and \
        not any(part.startswith(".") for part in q.split("/")[1:])
def merge(src, dst):
    if os.path.islink(src):
        res["kept"].append([src, "a link"])
        return
    if not os.path.lexists(dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.rename(src, dst)
        return
    if not (os.path.isdir(src) and os.path.isdir(dst)) or os.path.islink(dst):
        res["kept"].append([src, "the same name is already in the show's folder"])
        return
    for n in sorted(os.listdir(src)):
        merge(os.path.join(src, n), os.path.join(dst, n))
    try:
        os.rmdir(src)
    except OSError:
        pass
for src, dst in a["pairs"]:
    try:
        if not (inside(src) and inside(dst)) or dst.startswith(src + "/"):
            raise OSError("not in the library")
        if os.path.islink(src) or not os.path.isdir(src):
            raise OSError("gone or a link")
        merge(src, dst)
        res["done"].append([src, dst])
    except OSError as e:
        res["failed"].append([src, e.strerror or str(e)])
print(json.dumps(res))
'''

# Which of the listed paths exist: {"there": [path]} (inside the roots only).
EXISTS_PY = r'''
import json, os, sys
a = json.loads(sys.argv[1])
roots = [r.rstrip("/") for r in a["roots"]]
print(json.dumps({"there": [p for p in a["paths"] if os.path.normpath(p) == p
                            and any(p.startswith(r + "/") for r in roots) and os.path.lexists(p)]}))
'''


# ---------------------------------------------------------------- pure helpers (tested)
def pl(n: int, word: str, many: str = "") -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


def _shown(name: str) -> str:
    """Name as shown: site tags like "www.UIndex.com - " dropped (the real name stays as it is)."""
    try:
        import renamer
        return renamer.shown_name(name)
    except Exception:  # noqa: BLE001
        return name


def hb(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB", "MB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def dur(sec) -> str:
    sec = int(sec or 0)
    d, h = sec // 86400, (sec % 86400) // 3600
    return f"{d}d {h}h" if d else f"{h}h {(sec % 3600) // 60}m"


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def norm(s: str) -> str:
    s = re.sub(r"[._\-\[\]()]", " ", _shown(s or "").lower()).replace("&", " and ")
    return " ".join(re.sub(r"[^a-z0-9 ]", "", s).split())


EP_RE = re.compile(r"(?i)s(\d{1,2})[ .]?e(\d{1,3})((?:-?e\d{1,3}|-\d{1,3}(?!\d))*)")
X_RE = re.compile(r"(?i)\b(\d{1,2})x(\d{2,3})\b")
YEAR_END = re.compile(r"\s(19|20)\d{2}$")
YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
PART_RE = re.compile(r"(?i)\b(cd|disc|disk|part|pt)[ ._-]?(\d)\b")


def _top(path: str, root: str) -> str:
    return path[len(root):].lstrip("/").split("/", 1)[0]


def _year(text: str) -> str:
    m = YEAR_RE.search(text or "")
    return m.group(1) if m else ""


def episode_key(path: str, root: str = SHOW_ROOT):
    """(show, season, (episodes…), year or "") for an episode file, else None."""
    stem = os.path.splitext(os.path.basename(path))[0]
    m = EP_RE.search(stem)
    if m:
        eps = (int(m.group(2)),) + tuple(int(x) for x in re.findall(r"\d+", m.group(3) or ""))
    else:
        m = X_RE.search(stem)
        if not m:
            return None
        eps = (int(m.group(2)),)
    prefix = stem[:m.start()]
    show = norm(prefix)
    year = _year(prefix)
    if not show:
        folder = _top(path, root)
        show = norm(re.split(r"(?i)[ ._]s\d{1,2}\b|season", folder)[0])
        year = year or _year(folder)
    show = YEAR_END.sub("", show).strip()
    return (show, int(m.group(1)), eps, year) if show else None


def movie_key(path: str, root: str = MOVIE_ROOT):
    """(title, year, part) for a movie file, else None (no year: can't tell two apart)."""
    stem = os.path.splitext(os.path.basename(path))[0]
    for text in (stem, _top(path, root)):
        m = re.search(r"^(.*?)[ ._\-\[(]+((?:19|20)\d{2})(?=[ ._\-\])]|$)", text)
        if m and norm(m.group(1)):
            p = PART_RE.search(stem)
            return (norm(m.group(1)), m.group(2), p.group(2) if p else "")
    return None


def _in_extras(path: str, root: str) -> bool:
    parts = path[len(root):].lower().strip("/").split("/")[:-1]
    return any(p in EXTRA_DIRS for p in parts)


def find_duplicates(videos: list) -> list[list[dict]]:
    """Groups of files that hold the same episode or movie. videos: [path, size, mtime, nlink]."""
    groups: dict = {}
    paths = set()
    for p, size, mtime, nlink in videos:
        if p in paths:
            continue   # listed twice: one file, not two copies
        paths.add(p)
        root = next((r for r in ROOTS if _under(p, r)), "")
        if not root or _in_extras(p, root):
            continue
        if _under(p, MOVIE_ROOT):
            mk = movie_key(p, root)
            k, year = (("movie",) + mk if mk else None), ""
        else:
            ek = episode_key(p, root)
            k, year = (("ep",) + ek[:3], ek[3]) if ek else (None, "")
        if not k:
            continue
        e = {"path": p, "size": int(size), "mtime": float(mtime), "nlink": int(nlink), "year": year}
        groups.setdefault(k, []).append(e)
    out = []
    for files in groups.values():
        years = {f.get("year") for f in files if f.get("year")}
        if len(files) > 1 and len(years) <= 1:
            out.append(files)
    return out


def plan_group(files: list[dict], tracked, arr_dirs=None) -> tuple[dict, list[dict]]:
    """(keeper, extras). tracked(path) -> Sonarr/Radarr info or None.
    The biggest copy stays; at the same size the one Sonarr/Radarr track, then one in a Sonarr/Radarr
    show or movie folder (arr_dirs), then the newest."""
    def home(f):
        return any(_under(f["path"], d) for d in arr_dirs or ())

    for f in files:
        f["arr"] = tracked(f["path"])
    keep = sorted(files, key=lambda f: (f["size"], f["arr"] is not None, home(f), f["mtime"]), reverse=True)[0]
    return keep, [f for f in files if f is not keep]


def switch_keeper(g: dict) -> bool:
    """Keep the next copy of this pair instead (round and round, in the order shown). False when the
    copy kept now has no plan for being an extra (a list not made by library_pass)."""
    if "do" not in g["keep"] or not g["extras"]:
        return False
    files = [g["keep"]] + g["extras"]
    g["keep"], g["extras"] = files[1], files[2:] + [files[0]]
    return True


def extra_action(f: dict, owned) -> str:
    """What happens to one extra copy: arr · file · torrent (listed only) · link (listed only)."""
    if f.get("nlink", 1) > 1:
        return "link"
    if owned(f["path"]):
        return "torrent"
    return "arr" if f.get("arr") else "file"


# ---------------------------------------------------------------- media machine
def _cmd(args: dict) -> str:
    return ("if command -v ionice >/dev/null 2>&1; then I='ionice -c3'; else I=''; fi; "
            f"nice -n 19 $I python3 - {shlex.quote(json.dumps(args))}")


def _media(script: str, args: dict) -> dict:
    import media_host
    rc, out = media_host.run(_cmd(args), timeout=SCAN_TIMEOUT, stdin=script)
    for line in reversed((out or "").strip().splitlines()):
        if line.strip().startswith("{") and rc == 0:
            return json.loads(line)
    raise RuntimeError(f"failed (exit {rc}): {(out or '').strip()[-200:]}")


# Cheap first sieve on the drives; renamer.strip_site_tags decides on the bot's side.
TAG_HINT = (r"(?i)uindex|www\.|https?://|【|\[[^\]]*(?:\.(?:com|org|net|to|mx|am|ag|lt|bz|gg|cc|re|io|st)"
            r"|tgx|eztv|yts|rarbg)[^\]]*\]")


def scan() -> dict:
    return _media(SCAN_PY, {"roots": ROOTS, "video": list(VIDEO_EXTS), "junk": list(JUNK_EXTS),
                            "min": MIN_VIDEO, "sample_max": SAMPLE_MAX, "part_age": PART_AGE, "tag": TAG_HINT})


def delete_files(files: list, dirs: list | None = None, keep=None) -> dict:
    """Deletes files, then folders left empty, never a Sonarr/Radarr show or movie folder
    (keep; None = can't tell, so no top-level folder at all)."""
    return _media(DELETE_PY, {"roots": ROOTS, "files": files, "dirs": dirs or [],
                              "keep": sorted(keep or []), "keep_top": keep is None})


# ---------------------------------------------------------------- one library pass
def _pi_torrents() -> list[dict] | None:
    """The Pi qBittorrent's torrents (Local). None when it isn't answering (often off on purpose,
    qbittorrent=manual in /schedule): then /clean leaves it out, with no Local section."""
    import torrent2 as torrent
    if torrent.offsite_only():
        return []           # no qBittorrent on the Pi at all: nothing of its own to leave alone
    if not torrent.qbit_is_configured():
        return None
    try:
        return torrent._get_qbit().downloads(category="")
    except Exception as e:  # noqa: BLE001
        print(f"[clean] Pi qBittorrent not answering, left out: {e!r}")
        return None


def _offsite_copies() -> list[dict] | None:
    """Remote: the copies the offsite box sync made on the Pi, from its state file ({"hash", "path"}).
    None when the offsite box isn't set up or is switched off: then there's no Remote section."""
    if not features.on("offsite"):
        return None
    try:
        import torrent2 as torrent
        if not os.path.exists(torrent.OFFSITE_SYNC_STATE):
            return None
        return [{"hash": h, "path": (r.get("path") or "").rstrip("/")} for h, r in torrent._synced().items()
                if (r.get("path") or "").strip("/") and not r.get("deleted_on_offsite")]
    except Exception as e:  # noqa: BLE001
        print(f"[clean] offsite box sync state: {e!r}")
        return None


def _arr_folders() -> dict[str, tuple[str, int]] | None:
    """{host path of a Sonarr/Radarr show or movie folder: (app, its id)} (None = can't tell)."""
    import arr_watchlist as arr
    import brokenfiles
    out = {}
    for app, path in (("sonarr", "/api/v3/series"), ("radarr", "/api/v3/movie")):
        if not arr.api_key(app):
            continue
        try:
            for x in brokenfiles._arr_get(app, path) or []:
                p = (x.get("path") or "").rstrip("/")
                host = brokenfiles.arr_to_host(app, p) if p else ""
                if any(_under(host, r) and host != r for r in ROOTS + [SHOW_ROOT, MOVIE_ROOT]):
                    out[host] = (app, x.get("id"))
        except Exception:  # noqa: BLE001
            return None
    return out


def _arr_dirs() -> set[str] | None:
    """Host paths of the folders Sonarr/Radarr own (None = can't tell)."""
    f = _arr_folders()
    return None if f is None else set(f)


def new_name(name: str, is_dir: bool) -> str:
    """The name without site tags ("www.UIndex.com - Dune.2021.mkv" → "Dune.2021.mkv"), or "" to leave it."""
    import renamer
    stem, ext = (name, "") if is_dir else os.path.splitext(name)
    if not (1 < len(ext) <= 5 and ext[1:].isalnum()):
        stem, ext = name, ""
    new = renamer.strip_site_tags(stem).strip(" .") + ext
    ok = new and new != name and not new.startswith(".") and "/" not in new and renamer.strip_site_tags(stem)
    return new if ok else ""


def _owners(path: str, torrents) -> list[dict]:
    """Torrents that could hold this path. A torrent with no content path yet (a magnet still
    fetching its file list) holds no files, and its save folder alone (/shows_downloads) would
    otherwise claim the whole library."""
    import brokenfiles
    return [t for t in brokenfiles.torrent_candidates(path, torrents or []) if t.get("content_path")]


def tag_renames(tagged: list, torrents, arr_dirs, copies=None) -> list[dict]:
    """What to rename and how, deepest first (so a folder goes after what's in it).
    do: "torrent" (Local: through the Pi's qBittorrent, it keeps seeding), "offsite" (Remote: a copy the
    offsite box sync made, renamed on the drive and its record moved with it), "arr" (on the drive, then
    Sonarr/Radarr look at the folder again), "file" (on the drive), "skip" (why in "why").
    torrents None = the Pi's qBittorrent is off: left out. copies None = no offsite box sync."""
    import brokenfiles
    torrents = torrents or []
    out, taken = [], set()
    for path, is_dir in sorted(tagged, key=lambda x: (-x[0].count("/"), x[0])):
        new = new_name(os.path.basename(path), bool(is_dir))
        if not new:
            continue
        item = {"path": path, "new": new, "dir": bool(is_dir), "do": "file"}
        target = os.path.join(os.path.dirname(path), new)
        root = next((r for r in ROOTS if _under(path, r)), "")
        depth1 = "/" not in path[len(root):].strip("/")
        owners = _owners(path, torrents)
        copy = next((c for c in copies or () if _under(path, c["path"])), None)
        if target in taken:
            item.update(do="skip", why="two names would become one")
        elif is_dir and (path in (arr_dirs or set()) or (arr_dirs is None and depth1)):
            item.update(do="skip", why="Sonarr/Radarr's own folder")
        elif is_dir and any(_under(d, path) and d != path for d in (arr_dirs or set())):
            item.update(do="skip", why="holds Sonarr/Radarr folders")
        elif is_dir and any(_under(c["path"], path) and c["path"] != path for c in copies or ()):
            item.update(do="skip", why="holds offsite box copies")
        elif copy and not owners:
            item.update(do="offsite", copy_hash=copy["hash"], copy_top=path == copy["path"])
        elif is_dir and not owners and any(
                _under(brokenfiles.host_path(t.get(k) or "") or "\0", path)
                for t in torrents for k in ("content_path", "save_path")):
            item.update(do="skip", why="holds a torrent's files")
        elif owners:
            cands = []
            for t in owners:
                save = brokenfiles.host_path(t.get("save_path") or "").rstrip("/")
                if save and _under(path, save) and path != save:
                    cands.append({"hash": t.get("hash"), "save": save})
            if cands:
                rel = path[len(cands[0]["save"]) + 1:]
                # The torrent that really lists it is found on Yes (rename_tagged); arr_dir is
                # where a file goes when none does.
                item.update(do="torrent", hash=cands[0]["hash"], old_rel=rel,
                            new_rel=os.path.join(os.path.dirname(rel), new), cands=cands,
                            arr_dir=next((d for d in (arr_dirs or set()) if _under(path, d)), ""))
            else:
                item.update(do="skip", why="a torrent's download folder")
        elif any(_under(path, d) for d in (arr_dirs or set())):
            item.update(do="arr", arr_dir=next(d for d in arr_dirs if _under(path, d)))
        local_why = item.get("why") in ("holds a torrent's files", "a torrent's download folder")
        item["where"] = ("remote" if item["do"] == "offsite" or item.get("why") == "holds offsite box copies"
                         else "local" if owners or local_why else "library")
        taken.add(target)
        out.append(item)
    return out


# ---------------------------------------------------------------- shows split across folders
def jf_host(path: str) -> str:
    """Jellyfin's path → host path: it sees /storage at /media (docker-compose.yml)."""
    p = (path or "").rstrip("/")
    return "/storage" + p[len("/media"):] if p == "/media" or p.startswith("/media/") else p


def _jf_series() -> list[dict] | None:
    """Jellyfin's shows: [{"name", "path" (host), "ids": ["tvdb:123", ...]}]. None = no Jellyfin key,
    or it isn't answering (then folders are matched by name only)."""
    import urllib.request
    import brokenfiles
    if not brokenfiles.JF_KEY:
        return None
    url = (f"{brokenfiles.JF_URL}/Items?IncludeItemTypes=Series&Recursive=true&Fields=Path,ProviderIds"
           "&EnableImages=false&EnableUserData=false")
    req = urllib.request.Request(url, headers={"Authorization": f'MediaBrowser Token="{brokenfiles.JF_KEY}"',
                                               "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read() or b"{}")
    except Exception as e:  # noqa: BLE001
        print(f"[clean] Jellyfin shows: {e!r}")
        return None
    out = []
    for it in data.get("Items") or []:
        ids = [f"{k.lower()}:{v}" for k, v in (it.get("ProviderIds") or {}).items()
               if v and k.lower() in ("tvdb", "tmdb", "imdb", "tvmaze")]
        out.append({"name": it.get("Name") or "", "path": jf_host(it.get("Path") or ""), "ids": ids})
    return out


def pick_main(folders: list[str]) -> str:
    """The folder the others go into: a real show folder (no season in its name), one with a year
    (Sonarr's "Show (2020)") first, then the shortest; with only season packs, a new clean one."""
    import showfolders
    real = [f for f in folders if not showfolders.has_season_marker(f)]
    if real:
        return sorted(real, key=lambda f: (showfolders.show_key(f)[1] is None, len(f), f))[0]
    return showfolders.new_folder_name(folders[0]) or folders[0]


def split_plan(tops: list[str], series, arr_dirs, torrents, copies, root: str = SHOW_ROOT) -> list[dict]:
    """Shows that are in more than one top folder of the Shows library (Jellyfin shows one box per
    top folder), by Jellyfin's own ids (TVDB/TMDB/IMDb) and by name. Each:
    {"title", "folders", "main", "create", "why" (set = left as it is), "moves": [{"path", "dst", "do", ...}]}
    do: "drive" (moved on the drive, into the main folder), "torrent" (through the Pi's qBittorrent, it
    keeps seeding: how "setlocation" for a season pack, "renamefolder" for a show folder), "skip" (why)."""
    import brokenfiles
    import showfolders
    names = set(tops)
    items = showfolders.name_ids(tops)
    titles: dict[str, str] = {}
    for x in series or []:
        p = x.get("path") or ""
        if not _under(p, root) or p.rstrip("/") == root:
            continue
        top = p[len(root) + 1:].split("/")[0]
        if top in names:
            items += [(top, i) for i in x.get("ids") or []]
            titles.setdefault(top, x.get("name") or "")
    wide = [t for t in torrents or [] if t.get("content_path")
            and brokenfiles.host_path(t["content_path"]).rstrip("/") == root]
    out = []
    for g in showfolders.groups(items):
        arr = [f for f in g if f"{root}/{f}" in (arr_dirs or set())]
        title = next((titles[f] for f in g if titles.get(f)), "") or showfolders.new_folder_name(g[0]) or g[0]
        e = {"title": title, "folders": g, "main": "", "create": False, "why": "", "moves": []}
        out.append(e)
        if arr_dirs is None:
            e["why"] = "Sonarr isn't answering, so its own folder can't be told apart"
            continue
        if len(arr) > 1:
            e["why"] = "Sonarr has these as two shows"
            continue
        main = arr[0] if arr else pick_main(g)
        e.update(main=main, create=main not in g)
        for f in g:
            if f == main:
                continue
            path = f"{root}/{f}"
            season = showfolders.has_season_marker(f)
            m = {"path": path, "name": f, "dst": f"{root}/{main}/{f}" if season else f"{root}/{main}", "do": "drive"}
            e["moves"].append(m)
            held = [t for t in torrents or [] if t.get("content_path")
                    and _under(brokenfiles.host_path(t["content_path"]), path)]
            inside = [c for c in copies or () if _under(c["path"], path)]
            if torrents is None and not any(c["path"] == path for c in inside):
                m.update(do="skip", why="the Pi's qBittorrent is off, so it can't tell whether a torrent seeds it")
            elif held:
                t = held[0]
                save = brokenfiles.host_path(t.get("save_path") or "").rstrip("/")
                if len(held) > 1 or inside:
                    m.update(do="skip", why="more than one download in it")
                elif save != root or brokenfiles.host_path(t["content_path"]).rstrip("/") != path:
                    m.update(do="skip", why="a torrent in qBittorrent holds its files")
                else:
                    m.update(do="torrent", hash=t.get("hash"), how="setlocation" if season else "renamefolder",
                             qsave=(t.get("save_path") or "").rstrip("/"))
            else:
                m.update(copies=[[c["hash"], c["path"]] for c in inside], wide=[t.get("hash") for t in wide])
    return out


def joinable(splits: list[dict]) -> list[dict]:
    return [e for e in splits or [] if not e["why"] and any(m["do"] != "skip" for m in e["moves"])]


def move_sync_prefix(moves: list[tuple[str, str, str]], state_file: str | None = None) -> int:
    """Like move_sync_records, for copies inside a moved folder: (hash, old folder, new folder)."""
    import torrent2 as torrent
    state_file = state_file or torrent.OFFSITE_SYNC_STATE
    with open(state_file, encoding="utf-8") as fh:
        st = json.load(fh)
    n = 0
    for h, old, new in moves:
        rec = (st.get("synced") or {}).get(h)
        p = (rec or {}).get("path", "").rstrip("/") if isinstance(rec, dict) else ""
        if p and _under(p, old):
            rec["path"] = new + p[len(old):]
            n += 1
    if n:
        tmp = state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(st, indent=1))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, state_file)
    return n


def join_split(splits: list[dict], root: str = SHOW_ROOT) -> dict:
    """Blocking. Moves each listed folder into its show's main folder, so Jellyfin shows one box per
    show: torrents through qBittorrent (they keep seeding), the rest on the drive (nothing is ever
    overwritten), the offsite box sync told the new paths. Then the names are remembered (new seasons
    go to the same folder) and Plex/Jellyfin look again. {"done": [[old, new]], "failed": [[old, why]]}."""
    import brokenfiles
    import showfolders
    done, failed = [], []
    todo = [(e, m) for e in joinable(splits) for m in e["moves"]]
    failed += [[m["path"], m["why"]] for _e, m in todo if m["do"] == "skip"]
    todo = [(e, m) for e, m in todo if m["do"] != "skip"]
    qb = None
    if any(m["do"] == "torrent" or m.get("wide") for _e, m in todo):
        import torrent2 as torrent
        qb = torrent._get_qbit()
    files_of: dict = {}

    def files(h: str):
        if h not in files_of:
            try:
                files_of[h] = [(f.get("name") or "").lstrip("/") for f in qb.files(h)]
            except Exception as e:  # noqa: BLE001
                print(f"[clean] qBittorrent files {h[:8]}: {e!r}")
                files_of[h] = None
        return files_of[h]

    drive = []
    for e, m in todo:
        if m["do"] == "torrent":
            names = files(m["hash"])
            if names is None:
                failed.append([m["path"], "can't read the torrent's file list"])
                continue
            if not names or not all(n.startswith(m["name"] + "/") for n in names):
                failed.append([m["path"], "the torrent has files outside this folder"])
                continue
            if m["how"] == "setlocation":
                targets = [m["dst"]]
            else:
                targets = [f"{root}/{e['main']}/{n[len(m['name']) + 1:]}" for n in names]
            there = _media(EXISTS_PY, {"roots": [root], "paths": targets})["there"]
            if there:
                failed.append([m["path"], "some episodes are in both folders: delete the extra copies first (duplicates)"])
                continue
            try:
                if m["how"] == "setlocation":
                    qb._call("/api/v2/torrents/setLocation", {"hashes": m["hash"],
                                                              "location": f"{m['qsave']}/{e['main']}"})
                else:
                    qb._call("/api/v2/torrents/renameFolder", {"hash": m["hash"], "oldPath": m["name"],
                                                               "newPath": e["main"]})
                done.append([m["path"], m["dst"]])
            except Exception as ex:  # noqa: BLE001
                failed.append([m["path"], qbit_why(ex)])
        else:
            busy = False
            for h in m.get("wide") or []:
                names = files(h)
                if names is None or any(n.startswith(m["name"] + "/") for n in names):
                    busy = True
            if busy:
                failed.append([m["path"], "a torrent in qBittorrent holds its files"])
                continue
            drive.append(m)
    lock = None
    if any(m.get("copies") for m in drive):
        lock = _sync_lock()
        if lock is None:
            failed += [[m["path"], "the offsite box sync is running right now: try again in a minute"]
                       for m in drive if m.get("copies")]
            drive = [m for m in drive if not m.get("copies")]
    try:
        if drive:
            res = _media(MERGE_PY, {"roots": [root], "pairs": [[m["path"], m["dst"]] for m in drive]})
            done += res["done"]
            failed += res["failed"] + res.get("kept", [])
            moved = {o for o, _n in res["done"]}
            recs = [(h, m["path"], m["dst"]) for m in drive if m["path"] in moved for h, _p in m.get("copies") or []]
            if recs:
                try:
                    move_sync_prefix(recs)
                except (OSError, ValueError) as ex:
                    print(f"[clean] offsite box sync record: {ex!r}")
                    failed += [[m["path"], "moved, but the offsite box sync's record kept the old path"]
                               for m in drive if m["path"] in moved and m.get("copies")]
    finally:
        if lock is not None:
            lock.close()
    moved = {o for o, _n in done}
    aliases = {}
    for e in joinable(splits):
        if any(m["path"] in moved for m in e["moves"]):
            for f in e["folders"] + [e["main"]]:
                k = showfolders.show_key(f)[0]
                if k:
                    aliases[k] = e["main"]
    if aliases:
        try:
            showfolders.save_aliases(aliases)
        except OSError as ex:
            print(f"[clean] show folder names: {ex!r}")
    if done:
        brokenfiles.rescan([n for _o, n in done])
    return {"done": done, "failed": failed}


def library_pass(*, data=None, torrents="pi", tracked=None, arr_dirs="arr", copies="sync", series="jf") -> dict:
    """Blocking. {"dups": [{"keep", "extras"}], "junk": [[path, size, why]], "dirs": [path],
    "tags": [rename items], "seen"}."""
    import brokenfiles
    data = data if data is not None else scan()
    torrents = _pi_torrents() if torrents == "pi" else torrents
    tracked = tracked or brokenfiles.arr_lookup
    arr_dirs = _arr_dirs() if arr_dirs == "arr" else arr_dirs

    def owned(path: str) -> bool:
        return bool(_owners(path, torrents))

    dups = []
    for files in find_duplicates(data.get("videos") or []):
        keep, extras = plan_group(files, tracked, arr_dirs)
        if sum(1 for f in files if f["arr"]) > 1:
            continue      # Sonarr/Radarr track two of them: not the same episode or movie to them
        for f in files:   # the kept one too: what happens to it if you pick another copy to keep
            f["do"] = extra_action(f, owned)
        dups.append({"keep": keep, "extras": extras})
    junk = [list(j) for j in data.get("junk") or []]
    if torrents is not None:
        junk += [[p, s, "part"] for p, s in data.get("parts") or [] if not owned(p[:-4])]
    dirs = []
    for d in data.get("empty") or []:
        root = next((r for r in ROOTS if _under(d, r)), "")
        depth1 = "/" not in d[len(root):].strip("/")
        if arr_dirs is None and depth1:
            continue
        if d not in (arr_dirs or set()):
            dirs.append(d)
    copies = _offsite_copies() if copies == "sync" else copies
    tags = tag_renames(data.get("tagged") or [], torrents, arr_dirs, copies)
    tops = (data.get("tops") or {}).get(SHOW_ROOT)
    splits = []
    if tops:
        series = _jf_series() if series == "jf" else series
        splits = split_plan(tops, series, arr_dirs, torrents, copies)
    return {"dups": dups, "junk": junk, "dirs": dirs, "tags": tags, "seen": len(data.get("videos") or []),
            "local": torrents is not None, "remote": copies is not None, "splits": splits}


def delete_dups(dups: list[dict]) -> dict:
    import brokenfiles
    import arr_watchlist as arr
    files, done, failed = [], [], []
    for g in dups:
        for f in g["extras"]:
            if f["do"] == "file":
                files.append([f["path"], f["size"]])
            elif f["do"] == "arr":
                a = f["arr"]
                kind = "episodefile" if a["app"] == "sonarr" else "moviefile"
                try:
                    arr.call(a["app"], f"/api/v3/{kind}/{a['file_id']}", method="DELETE")
                    done.append(f["path"])
                except Exception as e:  # noqa: BLE001
                    failed.append([f["path"], str(e)[:80]])
    if files:
        res = delete_files(files, keep=_arr_dirs())
        done += res["deleted"]
        failed += res["failed"]
    gone_arr = [g for g in dups if any(f["path"] in done for f in g["extras"] if f["do"] == "arr")]
    folders = (_arr_folders() or {}) if gone_arr else {}
    swaps = {d for g in gone_arr for d in folders if _under(g["keep"]["path"], d)}
    if swaps:      # their copy is gone: they look at the folder again and take the one that stayed
        for d in sorted(swaps):
            app, ident = folders.get(d, (None, None))
            if not ident:
                continue
            body = {"name": "RescanSeries", "seriesId": ident} if app == "sonarr" else \
                {"name": "RescanMovie", "movieId": ident}
            try:
                arr.call(app, "/api/v3/command", method="POST", body=body)
            except Exception as e:  # noqa: BLE001
                print(f"[clean] {app} rescan {d}: {e!r}")
    for g in gone_arr:     # Radarr's copy went and the kept one is in no Radarr folder: point the movie at it
        keep_dir = os.path.dirname(g["keep"]["path"])
        gone = next(f for f in g["extras"] if f["do"] == "arr" and f["path"] in done)
        if gone["arr"].get("app") != "radarr" or any(_under(g["keep"]["path"], d) for d in folders):
            continue
        if not repoint_movie((gone["arr"].get("ids") or [None])[0], keep_dir):
            failed.append([g["keep"]["path"], "kept, but Radarr still points at the old folder: set the movie's "
                                              "path in Radarr to this copy's folder"])
    if done:
        brokenfiles.rescan(done)
    return {"deleted": done, "failed": failed}


def repoint_movie(movie_id, host_dir: str) -> bool:
    """Radarr's movie folder → host_dir (files not moved), then Radarr rescans it and takes the copy there."""
    import arr_watchlist as arr
    import brokenfiles
    hit = brokenfiles.arr_path(host_dir.rstrip("/") + "/x")
    roots = {r.rstrip("/") for r in ROOTS + [SHOW_ROOT, MOVIE_ROOT]}
    if not movie_id or not hit or hit[0] != "radarr" or host_dir.rstrip("/") in roots:
        return False       # a copy loose in the library root has no folder of its own to point at
    try:
        movie = arr.call("radarr", f"/api/v3/movie/{movie_id}")
        movie["path"] = os.path.dirname(hit[1])
        arr.call("radarr", f"/api/v3/movie/{movie_id}?moveFiles=false", method="PUT", body=movie)
        arr.call("radarr", "/api/v3/command", method="POST", body={"name": "RescanMovie", "movieId": movie_id})
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[clean] radarr repoint {movie_id}: {e!r}")
        return False


def delete_junk(junk: list, dirs: list) -> dict:
    import brokenfiles
    res = delete_files([[p, s] for p, s, _why in junk], dirs, keep=_arr_dirs())
    if res["deleted"]:
        brokenfiles.rescan([p for p in res["deleted"] if os.path.splitext(p)[1]])
    return res


def torrent_entry(item: dict, listing) -> tuple[str, str] | str | None:
    """(hash, path inside the torrent) of the torrent whose own file list holds this file or folder;
    None when none does, "?" when a list can't be read. A torrent whose folder only covers the path
    (a season pack saved in the show's folder) doesn't count: qBittorrent can't rename what it doesn't list."""
    for c in item.get("cands") or [{"hash": item.get("hash"), "save": ""}]:
        names = listing(c["hash"])
        if names is None:
            return "?"
        rel = item["path"][len(c["save"]) + 1:] if c.get("save") else item["old_rel"]
        if (any(n.startswith(rel + "/") for n in names) if item["dir"] else rel in names):
            return c["hash"], rel
    return None


def qbit_why(e: Exception) -> str:
    """qBittorrent's own reason for a refused rename (it answers 409 for all of them)."""
    msg = str(e)
    if "already exists" in msg:
        return "that name is taken"
    m = re.search(r"\(HTTP \d+\):\s*(.+)", msg)
    return (m.group(1).strip() if m else msg)[:80] or msg[:80]


def _settle(qb, h: str, names: set, tries: int = 10, pause: float = 0.5) -> None:
    """qBittorrent renames files in the background. A folder rename sent before those land is
    built from the old file names and would put them back, so wait (5 s at most) until the
    torrent's file list shows the new names."""
    for _ in range(tries):
        try:
            have = {(f.get("name") or "").lstrip("/") for f in qb.files(h)}
        except Exception:  # noqa: BLE001
            return
        if names <= have:
            return
        time.sleep(pause)


def rename_tagged(items: list[dict]) -> dict:
    """Blocking. Renames the listed names (torrent ones through qBittorrent), then Sonarr/Radarr
    rescan the folders they track and Plex/Jellyfin look again. {"done": [[old, new]], "failed"}."""
    done, failed, pairs = [], [], []
    todo = [i for i in items if i["do"] != "skip"]
    copies = [i for i in todo if i["do"] == "offsite"]
    tops = [i for i in copies if i.get("copy_top")]
    lock = _sync_lock() if copies else None
    if copies and lock is None:    # a sync is running (or its lock can't be had): leave its copies alone now
        failed += [[i["path"], "the offsite box sync is running right now: try again in a minute"] for i in copies]
        todo = [i for i in todo if i not in copies]
        tops = []
    try:
        return _rename(todo, tops, done, failed, pairs)
    finally:
        if lock is not None:
            lock.close()


def _sync_lock():
    """The offsite box sync's own lock (STATE_DIR/lock), taken without waiting: the open file, or None
    when a sync run holds it."""
    import fcntl
    import torrent2 as torrent
    d = os.path.dirname(torrent.OFFSITE_SYNC_STATE)
    try:
        fh = open(os.path.join(d, "lock"), "w")
    except OSError as e:
        print(f"[clean] offsite box sync lock: {e!r}")
        return None
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:          # BlockingIOError: a sync run holds it
        fh.close()
        return None
    return fh


def move_sync_records(moves: list[tuple[str, str, str]], state_file: str | None = None) -> int:
    """Point the offsite box sync's record of each renamed copy at its new path ((hash, old, new)), so it
    still knows the copy is on the Pi. Call with its lock held. Written the way the sync writes it."""
    import torrent2 as torrent
    state_file = state_file or torrent.OFFSITE_SYNC_STATE
    with open(state_file, encoding="utf-8") as fh:
        st = json.load(fh)
    n = 0
    for h, old, new in moves:
        rec = (st.get("synced") or {}).get(h)
        if isinstance(rec, dict) and (rec.get("path") or "").rstrip("/") == old:
            rec["path"] = new
            n += 1
    if n:
        tmp = state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(st, indent=1))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, state_file)
    return n


def _rename(todo, tops, done, failed, pairs) -> dict:
    import arr_watchlist as arr
    import brokenfiles
    if any(i["do"] == "torrent" for i in todo):
        import torrent2 as torrent
        qb = torrent._get_qbit()
    files_of: dict = {}
    renamed: dict[str, set] = {}        # hash → new file names sent to qBittorrent in this run

    def listing(h: str):
        if h not in files_of:
            try:
                files_of[h] = {(f.get("name") or "").lstrip("/") for f in qb.files(h)}
            except Exception as e:  # noqa: BLE001
                print(f"[clean] qBittorrent files {h[:8]}: {e!r}")
                files_of[h] = None
        return files_of[h]

    for i in todo:
        new = os.path.join(os.path.dirname(i["path"]), i["new"])
        if i["do"] == "torrent":
            found = torrent_entry(i, listing)
            if found == "?":
                failed.append([i["path"], "can't read the torrent's file list"])
                continue
            if found is None:
                if i["dir"]:
                    failed.append([i["path"], "no torrent lists this folder, left as it is"])
                    continue
                i["do"] = "arr" if i.get("arr_dir") else "file"     # no torrent uses it: rename on the drive
                pairs.append([i["path"], new])
                continue
            h, old_rel = found
            new_rel = os.path.join(os.path.dirname(old_rel), i["new"])
            if i["dir"] and renamed.get(h):
                _settle(qb, h, renamed[h])
            api = "renameFolder" if i["dir"] else "renameFile"
            try:
                qb._call(f"/api/v2/torrents/{api}", {"hash": h, "oldPath": old_rel, "newPath": new_rel})
                done.append([i["path"], new])
                if not i["dir"]:
                    renamed.setdefault(h, set()).add(new_rel)
            except Exception as e:  # noqa: BLE001
                failed.append([i["path"], qbit_why(e)])
        else:
            pairs.append([i["path"], new])
    if pairs:
        res = _media(RENAME_PY, {"roots": ROOTS, "pairs": pairs})
        done += res["done"]
        failed += res["failed"]
    moved = {o for o, _n in done}
    if tops:
        new_of = dict(done)
        try:
            move_sync_records([(i["copy_hash"], i["path"], new_of[i["path"]]) for i in tops if i["path"] in new_of])
        except (OSError, ValueError) as e:
            print(f"[clean] offsite box sync record: {e!r}")
            failed += [[new_of[i["path"]], "renamed, but the offsite box sync's record kept the old name"]
                       for i in tops if i["path"] in new_of]
    dirs = {i["arr_dir"] for i in todo if i.get("arr_dir") and i["do"] in ("arr", "torrent") and i["path"] in moved}
    if dirs:
        folders = _arr_folders() or {}
        for d in sorted(dirs):
            app, ident = folders.get(d, (None, None))
            if not ident:
                continue
            body = {"name": "RescanSeries", "seriesId": ident} if app == "sonarr" else \
                {"name": "RescanMovie", "movieId": ident}
            try:
                arr.call(app, "/api/v3/command", method="POST", body=body)
            except Exception as e:  # noqa: BLE001
                print(f"[clean] {app} rescan {d}: {e!r}")
    if done:
        brokenfiles.rescan([n for _o, n in done])
    return {"done": done, "failed": failed}


# ---------------------------------------------------------------- recent clean-ups (log)
_log_lock = threading.Lock()


def load_log() -> list[dict]:
    try:
        with open(LOG_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []


def record(entries: list[dict], now: float | None = None) -> None:
    """Add clean-ups to the log, newest last: {"do": renamed|deleted|left, "name", "new", "why", "how": import|tap}."""
    if not entries:
        return
    now = time.time() if now is None else now
    with _log_lock:
        log = load_log() + [dict(e, t=now) for e in entries]
        try:
            import statefile
            statefile.write_json(LOG_FILE, log[-LOG_KEEP:], indent=1)
        except (OSError, TypeError, ValueError) as e:
            print(f"[clean] can't save {LOG_FILE}: {e!r}")


def _entries(how: str, res: dict, *, renamed: bool = False, names: dict | None = None) -> list[dict]:
    """Log entries for one result of rename_tagged / delete_* ({"done"|"deleted", "failed"})."""
    names = names or {}
    out = []
    if renamed:
        out += [{"do": "renamed", "name": os.path.basename(o), "new": os.path.basename(n), "how": how}
                for o, n in res.get("done") or []]
    else:
        out += [{"do": "deleted", "name": names.get(p) or os.path.basename(str(p)), "how": how}
                for p in res.get("deleted") or []]
    out += [{"do": "left", "name": os.path.basename(str(p)), "why": str(w)[:80], "how": how}
            for p, w in res.get("failed") or []]
    return out


def _ago(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 3600:
        return f"{max(1, sec // 60)} min ago"
    if sec < 86400:
        return f"{sec // 3600} h ago"
    return f"{sec // 86400} d ago"


def recent_text(log: list[dict] | None = None, now: float | None = None) -> str:
    log = load_log() if log is None else log
    now = time.time() if now is None else now
    if not log:
        return "🕘 <b>Recent clean-ups</b>\n<i>None yet.</i>"
    lines = ["🕘 <b>Recent clean-ups</b>"]
    for e in reversed(log[-RECENT_SHOWN:]):
        when = f"{_ago(now - float(e.get('t') or 0))}{' · on import' if e.get('how') == 'import' else ''}"
        name = html.escape(str(e.get("name") or "?")[:60])
        if e.get("do") == "renamed":
            lines.append(f"• ✏️ <b>{html.escape(str(e.get('new') or '?')[:60])}</b>\n"
                         f"   <i>was {name} · {when}</i>")
        elif e.get("do") == "deleted":
            lines.append(f"• 🗑 {name} <i>· {when}</i>")
        else:
            lines.append(f"• ⚠️ {name}\n   <i>left as it is: {html.escape(str(e.get('why') or '')[:80])} · {when}</i>")
    if len(log) > RECENT_SHOWN:
        lines.append(f"<i>… {len(log) - RECENT_SHOWN} older</i>")
    return "\n".join(lines)


# ---------------------------------------------------------------- site tags on new imports
def import_fix_on() -> bool:
    return (os.environ.get("CLEAN_ON_IMPORT") or "on").strip().lower() not in ("off", "0", "false", "no")


def siblings_of(paths: list[str], listing: dict) -> list[str]:
    """Files next to each video whose name starts with the video's name without its extension
    (subtitles, .nfo): renamed with it, so Plex and Jellyfin still pair them."""
    out = []
    for p in paths:
        d, stem = os.path.dirname(p), os.path.splitext(os.path.basename(p))[0]
        for n in listing.get(d) or []:
            q = os.path.join(d, n)
            if q != p and n.startswith(stem) and q not in paths and q not in out:
                out.append(q)
    return out


def fix_imports(items: list[dict], *, torrents="pi", arr_dirs="arr", listing=None, rename=None) -> list[dict]:
    """Blocking. ready_watch's import hook: drops site tags from the names of files Sonarr/Radarr just
    imported (and the subtitles next to them), then Sonarr/Radarr and Plex/Jellyfin look again.
    Returns the items with their new paths. Every rename, and every file left as it is, goes to the log."""
    if not import_fix_on() or not features.on("clean_import"):
        return items
    paths = [it["path"] for it in items
             if any(_under(it["path"], r) for r in ROOTS) and new_name(os.path.basename(it["path"]), False)]
    if not paths:
        return items
    arr_dirs = _arr_dirs() if arr_dirs == "arr" else arr_dirs
    if arr_dirs is None:      # Sonarr/Radarr couldn't be asked: renaming now would lose them the file
        record([{"do": "left", "name": os.path.basename(p), "why": "can't reach Sonarr/Radarr, try 🔍 in /clean",
                 "how": "import"} for p in paths])
        return items
    if listing is None:
        try:
            listing = _media(LIST_PY, {"roots": ROOTS, "dirs": sorted({os.path.dirname(p) for p in paths})})
        except Exception as e:  # noqa: BLE001 — the videos are still renamed, their subtitles not
            print(f"[clean] list next to imports: {e!r}")
            listing = {}
    more = [q for q in siblings_of(paths, listing) if new_name(os.path.basename(q), False)]
    torrents = _pi_torrents() if torrents == "pi" else torrents
    plan = tag_renames([[p, 0] for p in paths + more], torrents, arr_dirs)
    for i in plan:
        if i["do"] == "file":      # outside every Sonarr/Radarr folder: they'd lose the file
            i.update(do="skip", why="not in a Sonarr/Radarr folder")
    res = (rename or rename_tagged)(plan)
    skipped = [[i["path"], i["why"]] for i in plan if i["do"] == "skip"]
    record(_entries("import", {"done": res.get("done") or [], "failed": (res.get("failed") or []) + skipped},
                    renamed=True))
    moved = {o: n for o, n in res.get("done") or []}
    if moved:
        print(f"[clean] dropped site tags from {len(moved)} new import(s)")
    return [dict(it, path=moved[it["path"]]) if it["path"] in moved else it for it in items]


# ---------------------------------------------------------------- offsite box
def _offsite():
    """(offsite_sync module, its Config, logged-in Qbit), or None when the offsite box isn't set up
    or is switched off in 🎛 Features."""
    if not features.on("offsite"):
        return None
    script, env = os.path.join(OFFSITE_DIR, "offsite_sync.py"), os.path.join(OFFSITE_DIR, "offsite.env")
    if not (os.path.exists(script) and os.path.exists(env)):
        return None
    spec = importlib.util.spec_from_file_location("offsite_sync", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cfg = mod.Config(env)
    if cfg.missing():
        return None
    qb = mod.Qbit(cfg)
    qb.login()
    return mod, cfg, qb


def public_list(sb=None) -> list[dict] | None:
    """Blocking. The offsite box's public torrents: {hash, name, size, progress, on_pi}. None = no offsite box."""
    sb = sb or _offsite()
    if not sb:
        return None
    mod, cfg, qb = sb
    st = mod.load_state()
    out = []
    for t in qb.torrents():
        if (t.get("category") or "").lower() in cfg.seed_only:
            continue      # 🌱 Seed only: you sent it there to seed, and the sync keeps it seeding
        if mod.kind(t) or t.get("private") or not mod.surely_public(qb, t):
            continue
        h, size = t["hash"], int(t.get("size") or 0)
        rec = st["synced"].get(h) or {}
        path = rec.get("path") or ""
        want = int(rec.get("wanted") or size)   # less when the sync left files out (samples, .nfo …)
        on_pi = bool(path and os.path.exists(path) and mod.local_size(path) >= want > 0)
        app = cfg.arr.get((t.get("category") or "").lower())
        if not on_pi and rec and app:
            on_pi = mod.arr_imported(cfg, app, h) is True
        out.append({"hash": h, "name": t.get("name") or "?", "size": size,
                    "progress": float(t.get("progress") or 0), "on_pi": on_pi})
    return out


def delete_public(items: list[dict], sb=None) -> dict:
    """Blocking. Deletes the listed torrents and their files on the offsite box, after checking again
    that each is still surely public."""
    sb = sb or _offsite()
    if not sb:
        return {"deleted": [], "failed": [["offsite", "not set up"]]}
    mod, cfg, qb = sb
    now = {t["hash"]: t for t in qb.torrents()}
    done, failed = [], []
    for it in items:
        t = now.get(it["hash"])
        if not t:
            continue
        if (t.get("category") or "").lower() in cfg.seed_only:
            failed.append([it["name"], "seed only now: kept"])
            continue
        if mod.kind(t) or t.get("private") or not mod.surely_public(qb, t):
            failed.append([it["name"], "not surely public any more: kept"])
            continue
        try:
            qb.delete(t["hash"])
        except Exception as e:  # noqa: BLE001
            failed.append([it["name"], str(e)[:80]])
            continue
        mod.deletion_log(f"DELETED {t['hash']} {it['name']!r} (public, /clean)")
        done.append(t["hash"])
    if done:
        try:
            import torrent2
            torrent2._offsite_changed(done)
        except Exception:  # noqa: BLE001
            pass
    return {"deleted": done, "failed": failed}


def px_list(sb=None) -> list[dict] | None:
    sb = sb or _offsite()
    if not sb:
        return None
    mod, _cfg, qb = sb
    rows = [t for t in qb.torrents() if mod.kind(t) == "px"]
    return sorted(rows, key=lambda t: int(t.get("added_on") or 0), reverse=True)


# ---------------------------------------------------------------- Telegram text
def fit(text: str, limit: int = 3900) -> str:
    """Telegram's 4096 limit, cut at a line end (each line closes its own tags)."""
    if len(text) <= limit:
        return text
    return text[:text.rfind("\n", 0, limit)] + "\n…"


def _name(p: str) -> str:
    return html.escape(os.path.basename(p)[:70])


_DO = {"file": "🗑", "arr": "🗑 via Sonarr/Radarr", "torrent": "⏸ in qBittorrent, kept",
       "link": "🔗 hard link, frees nothing, kept"}


def deletable_dups(dups: list[dict]) -> list[dict]:
    return [f for g in dups for f in g["extras"] if f["do"] in ("file", "arr")]


def _where(p: str) -> str:
    """The copy's folder, to tell apart two copies with one file name."""
    d = os.path.basename(os.path.dirname(p))
    return f" · 📁 {html.escape(_shown(d)[:45])}" if d else ""


def _dup_lines(g: dict) -> list[str]:
    files = [g["keep"]] + g["extras"]
    same = len({os.path.basename(f["path"]) for f in files}) < len(files)
    at = (lambda f: _where(f["path"])) if same else (lambda f: "")
    out = [f"• keep <b>{_name(g['keep']['path'])}</b> ({hb(g['keep']['size'])}){at(g['keep'])}"
           + (" · Sonarr/Radarr's copy" if g["keep"].get("arr") else "")]
    out += [f"   {_DO[f['do']]} {_name(f['path'])} ({hb(f['size'])}){at(f)}" for f in g["extras"]]
    return out


def dup_confirm(lib: dict, page: int = 0) -> tuple[str, InlineKeyboardMarkup] | None:
    """The question before duplicates are deleted: every pair, what stays and what goes, and a 🔁
    button per pair to keep another copy instead. None when there are no duplicates."""
    dups = lib.get("dups") or []
    if not dups:
        return None
    pages = (len(dups) + DUP_PAGE - 1) // DUP_PAGE
    page = max(0, min(page, pages - 1))
    start = page * DUP_PAGE
    files = deletable_dups(dups)
    if files:
        lines = [f"Delete these {pl(len(files), 'extra copy', 'extra copies')}? "
                 f"({hb(sum(f['size'] for f in files))})"]
    else:
        lines = ["Nothing would be deleted with these choices: every extra copy is in a torrent or a hard link."]
    lines += ["<i>The biggest copy of each stays. 🔁 keeps another copy of that one instead. "
              "Can't be undone.</i>", ""]
    for n, g in enumerate(dups[start:start + DUP_PAGE], start + 1):
        first, *rest = _dup_lines(g)
        lines += [f"<b>{n}.</b> {first[2:]}", *rest]
    if any(not g["keep"].get("arr") and any(f.get("do") == "arr" for f in g["extras"]) for g in dups):
        lines += ["", "<i>Where Sonarr/Radarr's copy goes, they rescan after and take the kept copy if it "
                      "is in their show or movie folder. Radarr is pointed at the kept movie's own folder when it "
                      "isn't. A Sonarr episode kept outside the show's folder: 🔁 that one.</i>"]
    if pages > 1:
        lines += ["", f"Page {page + 1} of {pages}"]
    rows = [[InlineKeyboardButton(f"🔁 {n}", callback_data=f"cln:sw:{n - 1}:{page}")
             for n in range(start + 1, min(start + DUP_PAGE, len(dups)) + 1)]]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️", callback_data=f"cln:pg:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("▶️", callback_data=f"cln:pg:{page + 1}"))
    if nav:
        rows.append(nav)
    last = [InlineKeyboardButton("✖️ Keep", callback_data="cln:x")]
    if files:
        last.insert(0, InlineKeyboardButton("🗑 Yes, delete", callback_data="cln:yes:dup"))
    rows.append(last)
    return fit("\n".join(lines)), InlineKeyboardMarkup(rows)


def library_text(res: dict) -> str:
    dups, junk, dirs = res["dups"], res["junk"], res["dirs"]
    gone = deletable_dups(dups)
    lines = [f"🧹 <b>Library check</b> · {pl(res['seen'], 'video')} looked at", ""]
    if dups:
        held = sum(f["size"] for g in dups for f in g["extras"] if f["do"] == "torrent")
        lines.append(f"<b>🔁 {len(dups)} duplicate{'s' if len(dups) != 1 else ''}</b> "
                     f"({hb(sum(f['size'] for f in gone))} to free"
                     + (f", {hb(held)} more held by qBittorrent torrents" if held else "") + ")")
        if held and not gone:
            lines.append("<i>The extra copies belong to torrents in qBittorrent, so /clean keeps them. "
                         "Removing a torrent with its files frees its copy.</i>")
        for g in dups[:SHOWN]:
            lines += _dup_lines(g)
        if len(dups) > SHOWN:
            lines.append(f"… and {len(dups) - SHOWN} more")
    else:
        lines.append("✅ No duplicates.")
    lines.append("")
    if junk or dirs:
        why = {"junk": "junk file", "sample": "sample", "part": "unfinished part, no torrent"}
        lines.append(f"<b>🗑 {len(junk)} junk file{'s' if len(junk) != 1 else ''}</b>"
                     + (f" + {len(dirs)} empty folder{'s' if len(dirs) != 1 else ''}" if dirs else ""))
        lines += [f"• {_name(p)} ({why.get(w, w)}, {hb(s)})" for p, s, w in junk[:SHOWN]]
        lines += [f"• 📁 {html.escape(d[-70:])}" for d in dirs[:max(0, SHOWN - len(junk))]]
        if len(junk) + len(dirs) > SHOWN:
            lines.append(f"… and {len(junk) + len(dirs) - SHOWN} more")
    else:
        lines.append("✅ No junk files.")
    lines.append("")
    tags = res.get("tags") or []
    if tags:
        n = len(renamable(tags))
        lines.append(f"<b>🏷 {pl(len(tags), 'name')} with site tags</b>"
                     + (f" ({n} to rename)" if n != len(tags) else ""))
        groups = [(w, head, [i for i in tags if i.get("where", "library") == w]) for w, head in TAG_GROUPS]
        groups = [g for g in groups if g[2]]
        each = max(3, SHOWN // max(1, len(groups)))
        for _w, head, items in groups:
            lines.append(f"{head} · {len(items)}")
            for i in items[:each]:
                lines += _tag_lines(i)
            if len(items) > each:
                lines.append(f"   … and {len(items) - each} more")
    else:
        lines.append("✅ No site tags in names.")
    splits = res.get("splits") or []
    lines.append("")
    if splits:
        lines.append(f"<b>📂 {pl(len(splits), 'show')} in more than one folder</b> "
                     "<i>(Jellyfin shows one box per folder)</i>")
        for e in splits[:SHOWN]:
            lines += split_lines(e)
        if len(splits) > SHOWN:
            lines.append(f"… and {len(splits) - SHOWN} more")
    else:
        lines.append("✅ Every show is in one folder.")
    return "\n".join(lines)


def split_lines(e: dict) -> list[str]:
    head = f"• <b>{html.escape(e['title'][:60])}</b>: {len(e['folders'])} folders"
    if e["why"]:
        return [head + f" <i>(left: {html.escape(e['why'])})</i>"]
    out = [head + f" → 📁 {html.escape(e['main'][:60])}" + (" <i>(new)</i>" if e["create"] else "")]
    for m in e["moves"]:
        how = {"torrent": " <i>(qBittorrent moves it, keeps seeding)</i>",
               "skip": f" <i>(left: {html.escape(m.get('why', ''))})</i>"}.get(m["do"], "")
        out.append(f"   ↳ {html.escape(m['name'][:70])}{how}")
    return out


TAG_GROUPS = (("remote", "☁️ <b>Remote</b>: offsite box copies on the Pi"),
              ("local", "🖥 <b>Local</b>: in the Pi's qBittorrent"),
              ("library", "📚 <b>Library</b>"))


def _mid(name: str, n: int = 64) -> str:
    """The name cut in the middle, so both ends show (where tags and extensions are)."""
    return name if len(name) <= n else name[:n // 2 - 1] + "…" + name[-(n // 2):]


def name_change(old: str, new: str) -> tuple[str, str]:
    """Only the part of the name that changes: (what goes, what comes instead), the shared start and
    end left out. "Show.S01E01-ION10[eztv.io].mp4" → "Show.S01E01-ION10.mp4" gives ("[eztv.io]", "")."""
    p = 0
    while p < min(len(old), len(new)) and old[p] == new[p]:
        p += 1
    q = 0
    while q < min(len(old), len(new)) - p and old[-1 - q] == new[-1 - q]:
        q += 1
    return old[p:len(old) - q], new[p:len(new) - q]


def _tag_lines(i: dict) -> list[str]:
    icon = "📁 " if i["dir"] else ""
    if i["do"] == "skip":
        return [f"• {icon}{html.escape(_mid(os.path.basename(i['path'])))}", f"   ⏭ kept: {html.escape(i['why'])}"]
    gone, came = name_change(os.path.basename(i["path"]), i["new"])
    change = f"<code>{html.escape(gone)}</code>" + (f" → <code>{html.escape(came)}</code>" if came else " → removed")
    how = " <i>(keeps seeding)</i>" if i["do"] == "torrent" else ""
    return [f"• {icon}{html.escape(_mid(i['new'], 56))}", f"   ✂️ {change}{how}"]


def renamable(tags: list[dict]) -> list[dict]:
    return [i for i in tags if i["do"] != "skip"]


def public_text(items: list[dict]) -> str:
    if not items:
        return "☁️ <b>Public on the offsite box</b>\n\n✅ None: only PrivIndex / BookIndex torrents are there."
    pi = [i for i in items if i["on_pi"]]
    lines = [f"☁️ <b>{len(items)} public torrent{'s' if len(items) != 1 else ''} on the offsite box</b> "
             f"({hb(sum(i['size'] for i in items))})",
             f"<i>{len(pi)} are on the Pi already. PrivIndex and BookIndex are never listed.</i>", ""]
    for i in items[:20]:
        state = "✅ on the Pi" if i["on_pi"] else ("⬇️ " + f"{i['progress'] * 100:.0f}%" if i["progress"] < 1
                                                  else "❗ not on the Pi")
        lines.append(f"• {html.escape(_shown(i['name'])[:60])} · {hb(i['size'])} · {state}")
    if len(items) > 20:
        lines.append(f"… and {len(items) - 20} more")
    return "\n".join(lines)


def px_text(rows: list[dict]) -> str:
    if not rows:
        return "🔐 <b>PrivIndex on the offsite box</b>\n\nNone right now."
    up = sum(int(t.get("uploaded") or 0) for t in rows)
    down = sum(int(t.get("downloaded") or 0) for t in rows)
    lines = [f"🔐 <b>PrivIndex on the offsite box</b> · {len(rows)}",
             f"<i>All: ⬇️ {hb(down)} · ⬆️ {hb(up)} · ratio {up / down if down else 0:.2f}. "
             "⏱ = time seeding (time active while it downloads).</i>", ""]
    for t in rows[:25]:
        done = float(t.get("progress") or 0) >= 1
        secs = t.get("seeding_time") if done else t.get("time_active")
        lines.append(f"• <b>{html.escape(_shown(t.get('name') or '?')[:55])}</b>\n"
                     f"   ⏱ {dur(secs)}{'' if done else ' (downloading)'} · ⬇️ {hb(t.get('downloaded'))}"
                     f" · ⬆️ {hb(t.get('uploaded'))} · ratio {float(t.get('ratio') or 0):.2f}")
    if len(rows) > 25:
        lines.append(f"… and {len(rows) - 25} more")
    return "\n".join(lines)


def home_text() -> str:
    try:
        import brokenfiles
        broken = len(brokenfiles.load_state()["files"])
    except Exception:  # noqa: BLE001
        broken = 0
    return ("🧹 <b>Clean-up</b>\n"
            "<i>Duplicate videos, junk files, site tags in names (like www.UIndex.com) and shows split across "
            "folders (more than one box in Jellyfin) in Movies and Shows, "
            "public torrents on the offsite box. You see the list first; nothing changes until you tap Yes. "
            "New Sonarr/Radarr imports lose their site tags on their own.</i>\n\n"
            + (f"🩹 {broken} broken video{'s' if broken != 1 else ''}: /brokenfiles" if broken
               else "🩹 Broken videos: /brokenfiles")
            + "\n\n" + recent_text())


HOME_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("🔍 Duplicates, junk, names, split shows", callback_data="cln:scan")],
    [InlineKeyboardButton("☁️ Public on offsite box", callback_data="cln:sb"),
     InlineKeyboardButton("🔐 PrivIndex", callback_data="cln:px")]])


# ---------------------------------------------------------------- Telegram handlers
def _owner(update: Update) -> bool:
    return not OWNER_ID or bool(update.effective_user and update.effective_user.id == OWNER_ID)


async def clean_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _owner(update):
        return
    await update.effective_message.reply_text(fit(home_text()), parse_mode="HTML", reply_markup=HOME_KB)


def _ask(what: str, data: dict) -> tuple[str, InlineKeyboardMarkup] | None:
    if what == "join":
        ok = joinable((data.get("lib") or {}).get("splits") or [])
        if not ok:
            return None
        n = sum(1 for e in ok for m in e["moves"] if m["do"] != "skip")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("📂 Yes, join", callback_data="cln:yes:join"),
                                    InlineKeyboardButton("✖️ Leave", callback_data="cln:x")]])
        import torrent2
        seeding = ("" if torrent2.offsite_only()
                   else "Torrents in the Pi's qBittorrent are moved by it and keep seeding. ")
        return (f"Move {pl(n, 'folder')} into {pl(len(ok), 'show folder')}, so each show is one box in Jellyfin?\n"
                "<i>Files are moved, never deleted or overwritten; a name already in the show's folder stays "
                f"where it was. {seeding}Jellyfin may "
                "forget what you watched in the moved episodes (Plex keeps it). New seasons go to the same "
                "folder from now on.</i>"), kb
    if what == "tag":
        items = renamable((data.get("lib") or {}).get("tags") or [])
        if not items:
            return None
        n_t = sum(1 for i in items if i["do"] == "torrent")
        n_s = sum(1 for i in items if i["do"] == "offsite")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("✏️ Yes, rename", callback_data="cln:yes:tag"),
                                    InlineKeyboardButton("✖️ Leave", callback_data="cln:x")]])
        return (f"Rename these {pl(len(items), 'file and folder', 'files and folders')} without their site tags?\n"
                "<i>Plex and Jellyfin look at them again after, and Sonarr/Radarr rescan the folders they track."
                + (f" {n_t} {'is' if n_t == 1 else 'are'} in the Pi's torrents: qBittorrent renames those, and they keep seeding."
                   if n_t else "")
                + (f" {n_s} {'is a copy' if n_s == 1 else 'are copies'} from the offsite box: the sync is told the new name."
                   if n_s else "") + "</i>"), kb
    if what == "dup":
        lib = data.get("lib") or {}
        return dup_confirm(lib) if deletable_dups(lib.get("dups") or []) else None
    if what == "junk":
        lib = data.get("lib") or {}
        n, size, how = len(lib.get("junk") or []) + len(lib.get("dirs") or []), \
            sum(s for _p, s, _w in lib.get("junk") or []), "junk files and empty folders"
    else:
        items = [i for i in data.get("sb") or [] if what == "sba" or i["on_pi"]]
        n, size = len(items), sum(i["size"] for i in items)
        away = sum(1 for i in items if not i["on_pi"])
        how = ("public torrents and their files on the offsite box"
               + (f".\n⚠️ {away} of them aren't on the Pi: those files are gone for good" if away else
                  ". The Pi's copies stay"))
    if not n:
        return None
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🗑 Yes, delete", callback_data=f"cln:yes:{what}"),
                                InlineKeyboardButton("✖️ Keep", callback_data="cln:x")]])
    return f"Delete these {n} {how}? ({hb(size)})\n<i>Can't be undone.</i>", kb


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _owner(update):
        await q.answer("Owner only")
        return
    await q.answer()
    data, store = q.data or "", context.chat_data.setdefault("cln", {})
    msg = q.message
    try:
        if data == "cln:x":
            await q.edit_message_text("Left as it is.")
        elif data == "cln:scan":
            await msg.reply_text("🔍 Looking through Movies and Shows (low priority, can take a few minutes)…")
            res = await asyncio.to_thread(library_pass)
            store["lib"] = res
            rows = []
            if deletable_dups(res["dups"]):
                rows.append([InlineKeyboardButton("🗑 Delete duplicates", callback_data="cln:ask:dup")])
            if res["junk"] or res["dirs"]:
                rows.append([InlineKeyboardButton("🗑 Delete junk", callback_data="cln:ask:junk")])
            if renamable(res.get("tags") or []):
                rows.append([InlineKeyboardButton("✏️ Fix names", callback_data="cln:ask:tag")])
            if joinable(res.get("splits") or []):
                rows.append([InlineKeyboardButton("📂 Join split shows", callback_data="cln:ask:join")])
            rows.append([InlineKeyboardButton("🔄 Look again", callback_data="cln:scan")])
            await msg.reply_text(fit(library_text(res)), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
        elif data == "cln:sb":
            items = await asyncio.to_thread(public_list)
            if items is None:
                await msg.reply_text("☁️ The offsite box isn't set up here (scripts/offsite/offsite.env).")
                return
            store["sb"] = items
            rows = []
            if items:
                rows.append([InlineKeyboardButton(f"🗑 Delete all {len(items)}", callback_data="cln:ask:sba")])
                n_pi = sum(1 for i in items if i["on_pi"])
                if 0 < n_pi < len(items):
                    rows.append([InlineKeyboardButton(f"🗑 Only the {n_pi} on the Pi", callback_data="cln:ask:sbp")])
            rows.append([InlineKeyboardButton("🔄 Refresh", callback_data="cln:sb")])
            await msg.reply_text(fit(public_text(items)), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
        elif data == "cln:px":
            rows = await asyncio.to_thread(px_list)
            text = "🔐 The offsite box isn't set up here." if rows is None else px_text(rows)
            await msg.reply_text(fit(text), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔄 Refresh", callback_data="cln:px")]]))
        elif data.startswith(("cln:sw:", "cln:pg:")):
            lib = store.get("lib") or {}
            nums = [int(x) for x in data.split(":")[2:] if x.isdigit()]
            dups = lib.get("dups") or []
            if data.startswith("cln:sw:") and len(nums) == 2 and nums[0] < len(dups):
                switch_keeper(dups[nums[0]])
            ask = dup_confirm(lib, nums[-1] if nums else 0)
            if not ask:
                await q.edit_message_text("That list is gone. Run the check again: /clean")
                return
            await q.edit_message_text(ask[0], parse_mode="HTML", reply_markup=ask[1])
        elif data.startswith("cln:ask:"):
            ask = _ask(data.split(":", 2)[2], store)
            if not ask:
                await msg.reply_text("Nothing to delete in that list now. Run the check again: /clean")
                return
            await msg.reply_text(ask[0], parse_mode="HTML", reply_markup=ask[1])
        elif data == "cln:yes:join":
            lib = store.get("lib") or {}
            if not _ask("join", store):
                await q.edit_message_text("Nothing to join in that list now. Run the check again: /clean")
                return
            await q.edit_message_text("📂 Moving…")
            res = await asyncio.to_thread(join_split, lib["splits"])
            lib["splits"] = []
            await asyncio.to_thread(record, [{"do": "renamed", "name": os.path.basename(o),
                                              "new": n[len(SHOW_ROOT) + 1:], "how": "tap"} for o, n in res["done"]]
                                    + _entries("tap", {"failed": res["failed"]}))
            text = f"✅ Moved {len(res['done'])} into their show's folder."
            text += "".join(f"\n• {html.escape(os.path.basename(o)[:50])} → {html.escape(n[len(SHOW_ROOT) + 1:][:60])}"
                            for o, n in res["done"][:10])
            if res["failed"]:
                text += f"\n⚠️ Left {len(res['failed'])}:\n" + "\n".join(
                    f"• {html.escape(os.path.basename(str(p))[:60])}: {html.escape(str(w))}" for p, w in res["failed"][:10])
            if res["done"]:
                text += "\n<i>Jellyfin is looking again: the extra boxes go once it has.</i>"
            await q.edit_message_text(fit(text), parse_mode="HTML")
        elif data == "cln:yes:tag":
            lib = store.get("lib") or {}
            if not _ask("tag", store):
                await q.edit_message_text("Nothing to rename in that list now. Run the check again: /clean")
                return
            await q.edit_message_text("✏️ Renaming…")
            res = await asyncio.to_thread(rename_tagged, lib["tags"])
            lib["tags"] = []
            await asyncio.to_thread(record, _entries("tap", res, renamed=True))
            text = f"✅ Renamed {len(res['done'])}."
            text += "".join(f"\n• {html.escape(os.path.basename(n)[:60])}" for _o, n in res["done"][:10])
            if res["failed"]:
                text += f"\n⚠️ Left {len(res['failed'])}:\n" + "\n".join(
                    f"• {html.escape(os.path.basename(str(p))[:60])}: {html.escape(str(w))}" for p, w in res["failed"][:10])
            await q.edit_message_text(fit(text), parse_mode="HTML")
        elif data.startswith("cln:yes:"):
            what = data.split(":", 2)[2]
            if not _ask(what, store):
                await q.edit_message_text("Nothing to delete in that list now. Run the check again: /clean")
                return
            await q.edit_message_text("🗑 Deleting…")
            lib = store.get("lib") or {}
            if what == "dup":
                res = await asyncio.to_thread(delete_dups, lib["dups"])
                lib["dups"] = []
            elif what == "junk":
                res = await asyncio.to_thread(delete_junk, lib["junk"], lib["dirs"])
                lib["junk"], lib["dirs"] = [], []
            else:
                items = [i for i in store["sb"] if what == "sba" or i["on_pi"]]
                res = await asyncio.to_thread(delete_public, items)
                store["sb"] = [i for i in store["sb"] if i["hash"] not in res["deleted"]]
            names = {i["hash"]: i["name"] for i in items} if what in ("sba", "sbp") else {}
            await asyncio.to_thread(record, _entries("tap", res, names=names))
            text = f"✅ Deleted {len(res['deleted'])}."
            if res["failed"]:
                text += f"\n⚠️ Kept {len(res['failed'])}:\n" + "\n".join(
                    f"• {html.escape(os.path.basename(str(p))[:60])}: {html.escape(str(w))}" for p, w in res["failed"][:10])
            await q.edit_message_text(text, parse_mode="HTML")
    except Exception as e:  # noqa: BLE001 — drives, SSH or offsite box away
        print(f"[clean] {data}: {e!r}")
        await msg.reply_text(f"⚠️ That didn't work: <code>{html.escape(str(e)[:200])}</code>", parse_mode="HTML")


def register(app) -> None:
    app.add_handler(CommandHandler("clean", clean_cmd))
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^cln:"))
    import ready_watch
    if fix_imports not in ready_watch.import_hooks:
        ready_watch.import_hooks.append(fix_imports)
