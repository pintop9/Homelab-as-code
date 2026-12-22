"""
ready_watch.py: "📺 Ready to watch" only once Plex / Jellyfin really list the new video (no Telegram code here)

Flow, close to real time:
  1. Sonarr / Radarr import a download (seedbox sync, qBittorrent, by hand). The bot reads their
     history every READY_ARR_POLL_SECONDS (default 60 s): each "downloadFolderImported" record names the
     file it just put in the library. No webhook to set up, nothing to open in a firewall.
     Videos that show up in the library without Sonarr/Radarr still come from the bot's folder scan
     (check_videos in gsbot2), which hands them over here.
  2. At once: Plex scans just that folder (its own watcher misses files on mergerfs) and Jellyfin is
     told about that path.
  3. Every poll the bot asks Plex and Jellyfin for their newest episodes/movies. When every server
     that is set up (PLEX_TOKEN, JELLYFIN_API_KEY) lists the file, the message goes out, with ✅ per
     server and how long after the import it was. Still missing after READY_RESCAN_SECONDS: one more
     scan (Plex: the show folder; Jellyfin: whole-library refresh). Still missing after
     READY_MAX_WAIT_SECONDS: the message goes out anyway and says which server doesn't list it.
  4. Episodes of one show imported close together (READY_GROUP_SECONDS) are one message.

Settings (bot .env, all optional):
  READY_WATCH=on|off              off = the old behaviour (folder scan only, no Plex/Jellyfin check)
  READY_POLL_SECONDS=20           how often files waiting for Plex/Jellyfin are checked (no files: nothing to do)
  READY_ARR_POLL_SECONDS=60       how often Sonarr/Radarr history is read (each read is a database query there)
  READY_GROUP_SECONDS=45
  READY_RESCAN_SECONDS=120
  READY_MAX_WAIT_SECONDS=900
  READY_SERVERS=auto              auto = every server with a key; or plex / jellyfin / plex,jellyfin / none
  JELLYFIN_URL, JELLYFIN_API_KEY, JELLYFIN_CONTAINER (default jellyfin)
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


ENABLED = _env("READY_WATCH", "on").lower() not in ("off", "0", "false", "no")
POLL_SECONDS = _int("READY_POLL_SECONDS", 20)
ARR_POLL_SECONDS = _int("READY_ARR_POLL_SECONDS", 60)
GROUP_SECONDS = _int("READY_GROUP_SECONDS", 45)
RESCAN_SECONDS = _int("READY_RESCAN_SECONDS", 120)
MAX_WAIT_SECONDS = _int("READY_MAX_WAIT_SECONDS", 900)
SERVERS = _env("READY_SERVERS", "auto").lower()
STATE_FILE = _env("READY_STATE_FILE", "ready_watch_state.json")
JELLYFIN_URL = _env("JELLYFIN_URL", "http://127.0.0.1:8096").rstrip("/")
JELLYFIN_API_KEY = _env("JELLYFIN_API_KEY")
JELLYFIN_CONTAINER = _env("JELLYFIN_CONTAINER", "jellyfin")
DONE_KEEP_SECONDS = 3 * 86400

# Where Sonarr/Radarr's library folders are on the host when `docker inspect` can't say
# (container down, or on the media PC without docker access): container path → host path.
DEFAULT_ARR_MAP = {"sonarr": [("/shows", "/storage/shows"), ("/storage", "/storage")],
                   "radarr": [("/movies", "/storage/movies"), ("/storage", "/storage")]}
ARR_LABEL = {"sonarr": "Sonarr", "radarr": "Radarr"}
_EP = re.compile(r"[Ss](\d{1,2})[ ._-]?[Ee](\d{1,3})")

_lock = threading.RLock()
_state: dict | None = None
_arr_polled = 0.0   # monotonic time of the last Sonarr/Radarr history read


# =============================================================
# state (one small JSON file next to the bot's other state)
# =============================================================
def _blank() -> dict:
    return {"arr_last": {}, "items": {}, "done": {}}


def state() -> dict:
    global _state
    with _lock:
        if _state is None:
            try:
                with open(STATE_FILE, encoding="utf-8") as f:
                    _state = json.load(f)
            except (OSError, ValueError):
                _state = _blank()
            for k, v in _blank().items():
                _state.setdefault(k, v)
        return _state


def _save() -> None:
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_state, f, indent=1)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        print(f"[ready] can't save {STATE_FILE}: {e}")


def reset_for_tests(st: dict | None = None) -> None:
    global _state, _arr_polled
    _state = st if st is not None else _blank()
    _arr_polled = 0.0


def servers() -> list[str]:
    import mediamounts
    have = {"plex": bool(mediamounts.PLEX_TOKEN), "jellyfin": bool(JELLYFIN_API_KEY)}
    if SERVERS in ("none", "off", ""):
        return []
    if SERVERS == "auto":
        return [s for s in ("plex", "jellyfin") if have[s]]
    return [s for s in ("plex", "jellyfin") if s in SERVERS and have[s]]


def is_claimed(path: str) -> bool:
    """True when this file is (or was) already handled here, so the folder scan leaves it alone."""
    st = state()
    with _lock:
        return path in st["items"] or path in st["done"]


# =============================================================
# 1) Sonarr / Radarr imports
# =============================================================
def _unmap(app: str, ctr_path: str) -> str:
    """Host path for a path inside the Sonarr/Radarr container (longest bind mount wins)."""
    pairs: list[tuple[str, str]] = []
    try:
        import mediamounts
        running, mounts, _ = mediamounts.inspect(app)
        pairs = [((m.get("Destination") or "").rstrip("/"), (m.get("Source") or "").rstrip("/"))
                 for m in mounts if m.get("Destination") and m.get("Source")]
    except Exception:
        pairs = []
    pairs = pairs or DEFAULT_ARR_MAP.get(app, [])
    best = None
    for inside, host in pairs:
        if ctr_path == inside or ctr_path.startswith(inside + "/"):
            if best is None or len(inside) > len(best[0]):
                best = (inside, host)
    return best[1] + ctr_path[len(best[0]):] if best else ctr_path


def _title(app: str, rec: dict, host_path: str) -> str:
    if app == "sonarr":
        t = (rec.get("series") or {}).get("title")
    else:
        m = rec.get("movie") or {}
        t = m.get("title") and (f"{m['title']} ({m['year']})" if m.get("year") else m["title"])
    return t or os.path.basename(os.path.dirname(host_path)) or os.path.basename(host_path)


def _group_key(app: str, host_path: str) -> str:
    """Show folder for an episode (…/Show/Season 1/x.mkv → …/Show), movie folder for a movie."""
    d = os.path.dirname(host_path)
    if app == "sonarr" and re.match(r"(?i)^(season \d+|specials)$", os.path.basename(d)):
        d = os.path.dirname(d)
    return d


def imports_from_history(app: str, records: list[dict], last_id: int) -> tuple[list[dict], int]:
    """Pure: the new imports in a page of history records, and the highest id seen."""
    out, top = [], last_id
    for rec in records:
        rid = int(rec.get("id") or 0)
        top = max(top, rid)
        if rid <= last_id or rec.get("eventType") != "downloadFolderImported":
            continue
        data = rec.get("data") or {}
        ctr = data.get("importedPath") or ""
        if not ctr:
            continue
        host = _unmap(app, ctr)
        out.append({"path": host, "title": _title(app, rec, host), "key": _group_key(app, host),
                    "size": int(data.get("size") or 0), "source": ARR_LABEL[app],
                    "kind": "show" if app == "sonarr" else "movie"})
    return out, top


def poll_arr(force: bool = False) -> int:
    """Blocking. Track every new Sonarr/Radarr import. Returns how many were new.
    Reads their history at most every ARR_POLL_SECONDS (the job itself runs every POLL_SECONDS)."""
    global _arr_polled
    import arr_watchlist
    now = time.monotonic()
    # 1 s slack: the job ticks every POLL_SECONDS, and a tick a hair early mustn't skip a whole round
    if not force and _arr_polled and now - _arr_polled < ARR_POLL_SECONDS - 1:
        return 0
    _arr_polled = now
    st, n = state(), 0
    for app in ("sonarr", "radarr"):
        if not arr_watchlist.api_key(app):
            continue
        inc = "includeSeries=true" if app == "sonarr" else "includeMovie=true"
        try:
            page = arr_watchlist.call(app, f"/api/v3/history?page=1&pageSize=50&sortKey=date"
                                           f"&sortDirection=descending&{inc}", timeout=15) or {}
        except Exception as e:
            print(f"[ready] {app} history: {e}")
            continue
        records = page.get("records") if isinstance(page, dict) else page
        with _lock:
            last = st["arr_last"].get(app)
            if last is None:   # first run: start from now, don't announce the past
                st["arr_last"][app] = max([int(r.get("id") or 0) for r in records or []] or [0])
                _save()
                continue
            new, top = imports_from_history(app, records or [], int(last))
            added = track(new, save=False)
            if top != int(last) or added:   # nothing new: leave the state file alone
                st["arr_last"][app] = top
                n += added
                _save()
    return n


def track(items: list[dict], save: bool = True) -> int:
    """Start following these files (dicts with path, title, key, optional size/source/kind)."""
    st, n, now = state(), 0, time.time()
    with _lock:
        for it in items:
            p = it["path"]
            if p in st["items"] or p in st["done"]:
                continue
            size = int(it.get("size") or 0)
            if not size:
                try:
                    size = os.path.getsize(p)
                except OSError:
                    size = 0
            st["items"][p] = {"title": it.get("title") or os.path.basename(p), "key": it.get("key") or os.path.dirname(p),
                              "size": size, "source": it.get("source") or "", "kind": it.get("kind") or "",
                              "added": now, "scanned": 0, "rescanned": 0, "seen": {}}
            n += 1
        if n and save:
            _save()
    return n


# =============================================================
# 2) scans
# =============================================================
def _jf_req(path: str, body: dict | None = None, method: str = "GET", timeout: int = 15):
    req = urllib.request.Request(JELLYFIN_URL + path, method=method,
                                 data=None if body is None and method == "GET" else json.dumps(body or {}).encode(),
                                 headers={"Authorization": f'MediaBrowser Token="{JELLYFIN_API_KEY}"', "Content-Type": "application/json",
                                          "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw.strip() else None


def _jf_path(host_path: str) -> str:
    try:
        import mediamounts
        running, mounts, _ = mediamounts.inspect(JELLYFIN_CONTAINER)
        if running:
            dest, _ = mediamounts.map_path(host_path, mounts)
            if dest:
                return dest
    except Exception:
        pass
    for host, inside in (("/storage/shows", "/media/shows"), ("/storage/movies", "/media/movies")):
        if host_path == host or host_path.startswith(host + "/"):
            return inside + host_path[len(host):]
    return host_path


def scan(server: str, folder: str, full: bool = False) -> str:
    """Blocking. Ask one server to look at this folder now. Returns a short note for the log."""
    try:
        if server == "plex":
            import mediamounts
            ok, how = mediamounts.scan_host_path(folder)
            return f"plex {'ok' if ok else 'skipped'} ({how})"
        if full:
            _jf_req("/Library/Refresh", method="POST")
            return "jellyfin full refresh"
        _jf_req("/Library/Media/Updated", {"Updates": [{"Path": _jf_path(folder), "UpdateType": "Created"}]},
                method="POST")
        return f"jellyfin told about {_jf_path(folder)}"
    except Exception as e:
        return f"{server} scan failed: {type(e).__name__}: {str(e)[:100]}"


# =============================================================
# 3) is it listed yet?
# =============================================================
def plex_names() -> set[str] | None:
    """Blocking. File names of the newest episodes/movies in every Plex library (None = unreachable)."""
    import mediamounts
    try:
        names = set()
        for sec in mediamounts._plex_sections():
            typ = {"show": 4, "movie": 1}.get(sec.get("type") or "")
            if not typ:
                continue
            q = urllib.parse.urlencode({"type": typ, "sort": "addedAt:desc", "X-Plex-Container-Start": 0,
                                        "X-Plex-Container-Size": 100, "X-Plex-Token": mediamounts.PLEX_TOKEN})
            with urllib.request.urlopen(f"{mediamounts.PLEX_URL}/library/sections/{sec['key']}/all?{q}",
                                        timeout=15) as r:
                root = ET.fromstring(r.read())
            names |= {os.path.basename(p.get("file") or "") for p in root.iter("Part")} - {""}
        return names
    except Exception as e:
        print(f"[ready] plex list: {type(e).__name__}: {e}")
        return None


def jellyfin_names() -> set[str] | None:
    try:
        q = urllib.parse.urlencode({"Recursive": "true", "IncludeItemTypes": "Episode,Movie",
                                    "SortBy": "DateCreated", "SortOrder": "Descending",
                                    "Limit": 100, "Fields": "Path"})
        js = _jf_req(f"/Items?{q}") or {}
        return {os.path.basename(i.get("Path") or "") for i in js.get("Items") or []} - {""}
    except Exception as e:
        print(f"[ready] jellyfin list: {type(e).__name__}: {e}")
        return None


LISTERS = {"plex": plex_names, "jellyfin": jellyfin_names}


# =============================================================
# 4) one round: scan new ones, check, hand back the groups that are ready
# =============================================================
def step(now: float | None = None) -> list[dict]:
    """Blocking. Returns groups to announce: {title, key, files[], size, seen{server: bool}, waited, kind}."""
    now = now or time.time()
    st = state()
    with _lock:
        items = st["items"]
        for p, t in [(p, t) for p, t in st["done"].items() if now - t > DONE_KEEP_SECONDS]:
            st["done"].pop(p, None)
        if not items:
            return []
        srv = servers()

        # scans: one per folder per round, right away for new files
        fresh = sorted({os.path.dirname(p) for p, it in items.items() if not it["scanned"]})
        for folder in fresh:
            for s in srv:
                print(f"[ready] {scan(s, folder)}")
        for it in items.values():
            it["scanned"] = it["scanned"] or now

        waiting = [s for s in srv if any(not it["seen"].get(s) for it in items.values())]
        listed = {s: LISTERS[s]() for s in waiting}
        for p, it in items.items():
            name = os.path.basename(p)
            for s in waiting:
                if listed[s] is not None and name in listed[s] and not it["seen"].get(s):
                    it["seen"][s] = now

        late = {}
        for p, it in items.items():
            if not it["rescanned"] and now - it["scanned"] >= RESCAN_SECONDS:
                it["rescanned"] = now
                for s in srv:
                    if not it["seen"].get(s):
                        late.setdefault(s, set()).add(it["key"])
        for s, keys in late.items():
            if s == "jellyfin":
                print(f"[ready] {scan(s, '', full=True)}")
            else:
                for k in sorted(keys):
                    print(f"[ready] rescan {scan(s, k)}")

        groups: dict[str, list[str]] = {}
        for p, it in items.items():
            groups.setdefault(it["key"], []).append(p)
        out = []
        for key, paths in groups.items():
            its = [items[p] for p in paths]
            all_seen = all(all(it["seen"].get(s) for s in srv) for it in its)
            first = min(it["added"] for it in its)
            settled = now - max(it["added"] for it in its) >= GROUP_SECONDS
            if not ((all_seen and settled) or now - first >= MAX_WAIT_SECONDS):
                continue
            ready_at = max([max(it["seen"].values()) for it in its if it["seen"]] or [now])
            out.append({"title": its[0]["title"], "key": key, "files": sorted(paths),
                        "size": sum(int(it.get("size") or 0) for it in its),
                        "seen": {s: all(it["seen"].get(s) for it in its) for s in srv},
                        "waited": max(0, ready_at - first), "kind": its[0].get("kind") or "",
                        "source": its[0].get("source") or ""})
            for p in paths:
                items.pop(p, None)
                st["done"][p] = now
        _save()
        return out


def _ago(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60}m {sec % 60:02d}s" if sec >= 60 else f"{sec}s"


def message(g: dict, human_bytes, esc, stamp: str) -> tuple[str, str]:
    """(html, summary) for one ready group."""
    files = g["files"]
    is_show = g.get("kind") == "show" or "/shows" in g["key"] or len(files) > 1
    icon = "📺" if is_show else "🎬"
    eps = sorted({f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}"
                  for f in files for m in [_EP.search(os.path.basename(f))] if m})
    if len(files) == 1:
        body = f"<b>{esc(os.path.basename(files[0]))}</b>"
    elif eps:
        body = f"<b>{len(files)} episodes</b>: " + esc(", ".join(eps[:20])) + (" …" if len(eps) > 20 else "")
    else:
        body = f"<b>{len(files)} files</b>"
    names = {"plex": "Plex", "jellyfin": "Jellyfin"}
    marks = " · ".join(f"{'✅' if ok else '⚠️'} {names[s]}" for s, ok in g["seen"].items())
    missing = [names[s] for s, ok in g["seen"].items() if not ok]
    line = ""
    if marks:
        line = f"\n{marks} · ⏱ {_ago(g['waited'])} after import"
    if missing:
        line += (f"\n<i>{' and '.join(missing)} didn't list it within {MAX_WAIT_SECONDS // 60} min "
                 f"(/plexcheck checks the mounts).</i>")
    msg = (f"{icon} <b>Ready to watch: {esc(g['title'])}</b>\n\n{body}\n"
           f"💾 {human_bytes(g['size'])} · 📁 <code>{esc(g['key'])}</code>{line}\n\n<i>{stamp}</i>")
    return msg, f"Ready: {g['title']} ({len(files)} file(s))"
