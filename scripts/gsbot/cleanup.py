"""
🧹 Clean-up: duplicate videos, junk files, public torrents on the seedbox, PrivTracker list (/clean)
=================================================================
Runs only when you ask. Every list is shown first; nothing is deleted until you tap Yes.

1. 🔍 Duplicates + junk: one low-priority walk of the library (nice, ionice, file names and sizes
   only, no file is read) on the machine with the drives (here, or MEDIA_HOST over SSH).
   • Duplicates: the same episode (show + SxxEyy) or the same movie (title + year) more than once.
     The copy Sonarr/Radarr tracks stays, else the biggest. A copy Sonarr/Radarr tracks is deleted
     through them; one still in the Pi's qBittorrent, or a hard link (frees nothing), is only listed.
     Files in Extras/Featurettes/… folders, cd1/part2 and different years never count as the same.
   • Junk: samples, .exe/.lnk/.url/.bat/.cmd/.scr, unfinished .!qB parts that no torrent on the Pi
     owns any more (older than 2 days), and empty folders (not a Sonarr/Radarr show or movie folder).
   Plex and Jellyfin rescan after a delete. Broken videos stay with /brokenfiles.
2. ☁️ Public on the seedbox: every torrent the seedbox's qBittorrent shows is public (same check as
   scripts/seedbox/seedbox_sync.py: not private, real trackers, none PrivTracker/BookTracker),
   marked "on the Pi" or not. Delete all, or only those the Pi has, files included. PrivTracker
   and BookTracker torrents are never listed. Each delete goes to the sync's deletions.log.
3. 🔐 PrivTracker: read-only list of the seedbox's PrivTracker torrents: seeding time (time
   active while downloading), downloaded and uploaded size, ratio.

Env
  CLEAN_ROOTS    library folders on the media machine (default: BROKEN_ROOTS, /storage/shows,/storage/movies)

Command: /clean (owner). Callback prefix "cln:"
  cln:scan · cln:ask:<dup|junk|sba|sbp> · cln:yes:<same> · cln:sb · cln:pt · cln:x
"""

from __future__ import annotations

import asyncio
import html
import importlib.util
import json
import os
import re
import shlex
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

import features

HERE = os.path.dirname(os.path.abspath(__file__))
SEEDBOX_DIR = os.path.join(HERE, "..", "seedbox")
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

# Runs on the machine with the drives as `python3 - '<json>'`. Standard library only. One JSON line.
SCAN_PY = r'''
import json, os, re, sys, time
a = json.loads(sys.argv[1])
out = {"videos": [], "junk": [], "parts": [], "empty": [], "tagged": []}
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


def plan_group(files: list[dict], tracked) -> tuple[dict, list[dict]]:
    """(keeper, extras). tracked(path) -> Sonarr/Radarr info or None."""
    for f in files:
        f["arr"] = tracked(f["path"])
    keep = sorted(files, key=lambda f: (f["arr"] is not None, f["size"], f["mtime"]), reverse=True)[0]
    return keep, [f for f in files if f is not keep]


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
    import torrent2 as torrent
    if not torrent.qbit_is_configured():
        return []
    try:
        return torrent._get_qbit().downloads(category="")
    except Exception as e:  # noqa: BLE001 — can't tell who owns what: .!qB parts stay
        print(f"[clean] qBittorrent list: {e!r}")
        return None


def _arr_folders() -> dict[str, tuple[str, int]] | None:
    """{host path of a Sonarr/Radarr show or movie folder: (app, its id)} (None = can't tell)."""
    import arr_watchlist as arr
    import brokenfiles
    out = {}
    for app, path, root, inner in (("sonarr", "/api/v3/series", SHOW_ROOT, "/shows"),
                                   ("radarr", "/api/v3/movie", MOVIE_ROOT, "/movies")):
        if not arr.api_key(app):
            continue
        try:
            for x in brokenfiles._arr_get(app, path) or []:
                p = (x.get("path") or "").rstrip("/")
                if _under(p, inner):
                    out[root + p[len(inner):]] = (app, x.get("id"))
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


def tag_renames(tagged: list, torrents, arr_dirs) -> list[dict]:
    """What to rename and how, deepest first (so a folder goes after what's in it).
    do: "torrent" (through qBittorrent, it keeps seeding), "arr" (on the drive, then Sonarr/Radarr
    look at the folder again), "file" (on the drive), "skip" (why in "why")."""
    import brokenfiles
    out, taken = [], set()
    for path, is_dir in sorted(tagged, key=lambda x: (-x[0].count("/"), x[0])):
        new = new_name(os.path.basename(path), bool(is_dir))
        if not new:
            continue
        item = {"path": path, "new": new, "dir": bool(is_dir), "do": "file"}
        target = os.path.join(os.path.dirname(path), new)
        root = next((r for r in ROOTS if _under(path, r)), "")
        depth1 = "/" not in path[len(root):].strip("/")
        owners = brokenfiles.torrent_candidates(path, torrents or [])
        if target in taken:
            item.update(do="skip", why="two names would become one")
        elif is_dir and (path in (arr_dirs or set()) or (arr_dirs is None and depth1)):
            item.update(do="skip", why="Sonarr/Radarr's own folder")
        elif torrents is None:
            item.update(do="skip", why="can't reach qBittorrent to check if a torrent uses it")
        elif is_dir and any(_under(d, path) and d != path for d in (arr_dirs or set())):
            item.update(do="skip", why="holds Sonarr/Radarr folders")
        elif is_dir and not owners and any(
                _under(brokenfiles.host_path(t.get(k) or "") or "\0", path)
                for t in torrents for k in ("content_path", "save_path")):
            item.update(do="skip", why="holds a torrent's files")
        elif owners:
            t = owners[0]
            save = brokenfiles.host_path(t.get("save_path") or "").rstrip("/")
            if save and _under(path, save) and path != save:
                rel = path[len(save) + 1:]
                item.update(do="torrent", hash=t.get("hash"), old_rel=rel,
                            new_rel=os.path.join(os.path.dirname(rel), new))
            else:
                item.update(do="skip", why="a torrent's download folder")
        elif any(_under(path, d) for d in (arr_dirs or set())):
            item.update(do="arr", arr_dir=next(d for d in arr_dirs if _under(path, d)))
        taken.add(target)
        out.append(item)
    return out


def library_pass(*, data=None, torrents="pi", tracked=None, arr_dirs="arr") -> dict:
    """Blocking. {"dups": [{"keep", "extras"}], "junk": [[path, size, why]], "dirs": [path],
    "tags": [rename items], "seen"}."""
    import brokenfiles
    data = data if data is not None else scan()
    torrents = _pi_torrents() if torrents == "pi" else torrents
    tracked = tracked or brokenfiles.arr_lookup
    arr_dirs = _arr_dirs() if arr_dirs == "arr" else arr_dirs

    def owned(path: str) -> bool:
        return bool(brokenfiles.torrent_candidates(path, torrents or []))

    dups = []
    for files in find_duplicates(data.get("videos") or []):
        keep, extras = plan_group(files, tracked)
        if any(f["arr"] for f in extras):
            continue      # Sonarr/Radarr track two of them: not the same episode or movie to them
        for f in extras:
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
    tags = tag_renames(data.get("tagged") or [], torrents, arr_dirs)
    return {"dups": dups, "junk": junk, "dirs": dirs, "tags": tags, "seen": len(data.get("videos") or [])}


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
    if done:
        brokenfiles.rescan(done)
    return {"deleted": done, "failed": failed}


def delete_junk(junk: list, dirs: list) -> dict:
    import brokenfiles
    res = delete_files([[p, s] for p, s, _why in junk], dirs, keep=_arr_dirs())
    if res["deleted"]:
        brokenfiles.rescan([p for p in res["deleted"] if os.path.splitext(p)[1]])
    return res


def rename_tagged(items: list[dict]) -> dict:
    """Blocking. Renames the listed names (torrent ones through qBittorrent), then Sonarr/Radarr
    rescan the folders they track and Plex/Jellyfin look again. {"done": [[old, new]], "failed"}."""
    import arr_watchlist as arr
    import brokenfiles
    done, failed, pairs = [], [], []
    todo = [i for i in items if i["do"] != "skip"]
    if any(i["do"] == "torrent" for i in todo):
        import torrent2 as torrent
        qb = torrent._get_qbit()
    for i in todo:
        new = os.path.join(os.path.dirname(i["path"]), i["new"])
        if i["do"] == "torrent":
            api = "renameFolder" if i["dir"] else "renameFile"
            try:
                qb._call(f"/api/v2/torrents/{api}", {"hash": i["hash"], "oldPath": i["old_rel"],
                                                       "newPath": i["new_rel"]})
                done.append([i["path"], new])
            except Exception as e:  # noqa: BLE001
                failed.append([i["path"], "that name is taken" if "409" in str(e) else str(e)[:80]])
        else:
            pairs.append([i["path"], new])
    if pairs:
        res = _media(RENAME_PY, {"roots": ROOTS, "pairs": pairs})
        done += res["done"]
        failed += res["failed"]
    moved = {o for o, _n in done}
    dirs = {i["arr_dir"] for i in todo if i["do"] == "arr" and i["path"] in moved}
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


# ---------------------------------------------------------------- seedbox
def _seedbox():
    """(seedbox_sync module, its Config, logged-in Qbit), or None when the seedbox isn't set up
    or is switched off in 🎛 Features."""
    if not features.on("seedbox"):
        return None
    script, env = os.path.join(SEEDBOX_DIR, "seedbox_sync.py"), os.path.join(SEEDBOX_DIR, "seedbox.env")
    if not (os.path.exists(script) and os.path.exists(env)):
        return None
    spec = importlib.util.spec_from_file_location("seedbox_sync", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cfg = mod.Config(env)
    if cfg.missing():
        return None
    qb = mod.Qbit(cfg)
    qb.login()
    return mod, cfg, qb


def public_list(sb=None) -> list[dict] | None:
    """Blocking. The seedbox's public torrents: {hash, name, size, progress, on_pi}. None = no seedbox."""
    sb = sb or _seedbox()
    if not sb:
        return None
    mod, cfg, qb = sb
    st = mod.load_state()
    out = []
    for t in qb.torrents():
        if mod.kind(t) or t.get("private") or not mod.surely_public(qb, t):
            continue
        h, size = t["hash"], int(t.get("size") or 0)
        rec = st["synced"].get(h) or {}
        path = rec.get("path") or ""
        on_pi = bool(path and os.path.exists(path) and mod.local_size(path) >= size > 0)
        app = cfg.arr.get((t.get("category") or "").lower())
        if not on_pi and rec and app:
            on_pi = mod.arr_imported(cfg, app, h) is True
        out.append({"hash": h, "name": t.get("name") or "?", "size": size,
                    "progress": float(t.get("progress") or 0), "on_pi": on_pi})
    return out


def delete_public(items: list[dict], sb=None) -> dict:
    """Blocking. Deletes the listed torrents and their files on the seedbox, after checking again
    that each is still surely public."""
    sb = sb or _seedbox()
    if not sb:
        return {"deleted": [], "failed": [["seedbox", "not set up"]]}
    mod, _cfg, qb = sb
    now = {t["hash"]: t for t in qb.torrents()}
    done, failed = [], []
    for it in items:
        t = now.get(it["hash"])
        if not t:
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
            torrent2._seedbox_changed(done)
        except Exception:  # noqa: BLE001
            pass
    return {"deleted": done, "failed": failed}


def tl_list(sb=None) -> list[dict] | None:
    sb = sb or _seedbox()
    if not sb:
        return None
    mod, _cfg, qb = sb
    rows = [t for t in qb.torrents() if mod.kind(t) == "pt"]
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
    out = [f"• keep <b>{_name(g['keep']['path'])}</b> ({hb(g['keep']['size'])}){at(g['keep'])}"]
    out += [f"   {_DO[f['do']]} {_name(f['path'])} ({hb(f['size'])}){at(f)}" for f in g["extras"]]
    return out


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
        how = {"torrent": " <i>(in a torrent, keeps seeding)</i>", "arr": "", "file": ""}
        n = len(renamable(tags))
        lines.append(f"<b>🏷 {pl(len(tags), 'name')} with site tags</b>"
                     + (f" ({n} to rename)" if n != len(tags) else ""))
        for i in tags[:SHOWN]:
            old = html.escape(os.path.basename(i["path"])[:60])
            icon = "📁 " if i["dir"] else ""
            if i["do"] == "skip":
                lines.append(f"• {icon}{old}\n   ⏭ kept: {html.escape(i['why'])}")
            else:
                lines.append(f"• {icon}{old}\n   → <b>{html.escape(i['new'][:60])}</b>{how[i['do']]}")
        if len(tags) > SHOWN:
            lines.append(f"… and {len(tags) - SHOWN} more")
    else:
        lines.append("✅ No site tags in names.")
    return "\n".join(lines)


def renamable(tags: list[dict]) -> list[dict]:
    return [i for i in tags if i["do"] != "skip"]


def public_text(items: list[dict]) -> str:
    if not items:
        return "☁️ <b>Public on the seedbox</b>\n\n✅ None: only PrivTracker / BookTracker torrents are there."
    pi = [i for i in items if i["on_pi"]]
    lines = [f"☁️ <b>{len(items)} public torrent{'s' if len(items) != 1 else ''} on the seedbox</b> "
             f"({hb(sum(i['size'] for i in items))})",
             f"<i>{len(pi)} are on the Pi already. PrivTracker and BookTracker are never listed.</i>", ""]
    for i in items[:20]:
        state = "✅ on the Pi" if i["on_pi"] else ("⬇️ " + f"{i['progress'] * 100:.0f}%" if i["progress"] < 1
                                                  else "❗ not on the Pi")
        lines.append(f"• {html.escape(_shown(i['name'])[:60])} · {hb(i['size'])} · {state}")
    if len(items) > 20:
        lines.append(f"… and {len(items) - 20} more")
    return "\n".join(lines)


def tl_text(rows: list[dict]) -> str:
    if not rows:
        return "🔐 <b>PrivTracker on the seedbox</b>\n\nNone right now."
    up = sum(int(t.get("uploaded") or 0) for t in rows)
    down = sum(int(t.get("downloaded") or 0) for t in rows)
    lines = [f"🔐 <b>PrivTracker on the seedbox</b> · {len(rows)}",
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
            "<i>Duplicate videos, junk files and site tags in names (like www.UIndex.com) in Movies and Shows, "
            "public torrents on the seedbox. You see the list first; nothing changes until you tap Yes.</i>\n\n"
            + (f"🩹 {broken} broken video{'s' if broken != 1 else ''}: /brokenfiles" if broken
               else "🩹 Broken videos: /brokenfiles"))


HOME_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("🔍 Duplicates, junk, site tags", callback_data="cln:scan")],
    [InlineKeyboardButton("☁️ Public on seedbox", callback_data="cln:sb"),
     InlineKeyboardButton("🔐 PrivTracker", callback_data="cln:pt")]])


# ---------------------------------------------------------------- Telegram handlers
def _owner(update: Update) -> bool:
    return not OWNER_ID or bool(update.effective_user and update.effective_user.id == OWNER_ID)


async def clean_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _owner(update):
        return
    await update.effective_message.reply_text(home_text(), parse_mode="HTML", reply_markup=HOME_KB)


def _ask(what: str, data: dict) -> tuple[str, InlineKeyboardMarkup] | None:
    if what == "tag":
        items = renamable((data.get("lib") or {}).get("tags") or [])
        if not items:
            return None
        n_t = sum(1 for i in items if i["do"] == "torrent")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("✏️ Yes, rename", callback_data="cln:yes:tag"),
                                    InlineKeyboardButton("✖️ Leave", callback_data="cln:x")]])
        return (f"Rename these {pl(len(items), 'file and folder', 'files and folders')} without their site tags?\n"
                "<i>Plex and Jellyfin look at them again after, and Sonarr/Radarr rescan the folders they track."
                + (f" {n_t} {'is' if n_t == 1 else 'are'} in torrents: qBittorrent renames those, and they keep seeding."
                   if n_t else "") + "</i>"), kb
    if what == "dup":
        files = deletable_dups(data.get("lib", {}).get("dups") or [])
        n, size, how = len(files), sum(f["size"] for f in files), "extra copies (the kept copy of each stays)"
    elif what == "junk":
        lib = data.get("lib") or {}
        n, size, how = len(lib.get("junk") or []) + len(lib.get("dirs") or []), \
            sum(s for _p, s, _w in lib.get("junk") or []), "junk files and empty folders"
    else:
        items = [i for i in data.get("sb") or [] if what == "sba" or i["on_pi"]]
        n, size = len(items), sum(i["size"] for i in items)
        away = sum(1 for i in items if not i["on_pi"])
        how = ("public torrents and their files on the seedbox"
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
            rows.append([InlineKeyboardButton("🔄 Look again", callback_data="cln:scan")])
            await msg.reply_text(fit(library_text(res)), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
        elif data == "cln:sb":
            items = await asyncio.to_thread(public_list)
            if items is None:
                await msg.reply_text("☁️ The seedbox isn't set up here (scripts/seedbox/seedbox.env).")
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
        elif data == "cln:pt":
            rows = await asyncio.to_thread(tl_list)
            text = "🔐 The seedbox isn't set up here." if rows is None else tl_text(rows)
            await msg.reply_text(fit(text), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔄 Refresh", callback_data="cln:pt")]]))
        elif data.startswith("cln:ask:"):
            ask = _ask(data.split(":", 2)[2], store)
            if not ask:
                await msg.reply_text("Nothing to delete in that list now. Run the check again: /clean")
                return
            await msg.reply_text(ask[0], parse_mode="HTML", reply_markup=ask[1])
        elif data == "cln:yes:tag":
            lib = store.get("lib") or {}
            if not _ask("tag", store):
                await q.edit_message_text("Nothing to rename in that list now. Run the check again: /clean")
                return
            await q.edit_message_text("✏️ Renaming…")
            res = await asyncio.to_thread(rename_tagged, lib["tags"])
            lib["tags"] = []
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
            text = f"✅ Deleted {len(res['deleted'])}."
            if res["failed"]:
                text += f"\n⚠️ Kept {len(res['failed'])}:\n" + "\n".join(
                    f"• {html.escape(os.path.basename(str(p))[:60])}: {html.escape(str(w))}" for p, w in res["failed"][:10])
            await q.edit_message_text(text, parse_mode="HTML")
    except Exception as e:  # noqa: BLE001 — drives, SSH or seedbox away
        print(f"[clean] {data}: {e!r}")
        await msg.reply_text(f"⚠️ That didn't work: <code>{html.escape(str(e)[:200])}</code>", parse_mode="HTML")


def register(app) -> None:
    app.add_handler(CommandHandler("clean", clean_cmd))
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^cln:"))
