"""
🧩 Plex / Jellyfin / qBittorrent ↔ mergerfs mount check  (/mediacheck, /plexcheck still works)
=================================================================
Why Plex "doesn't see" files that are on /storage/shows even after a refresh:
a Docker bind mount is a snapshot of what was mounted at that path when the
container STARTED (default propagation = rprivate):

  • container started before the mergerfs pool was mounted (boot race)
      → it sees the empty folder underneath the pool; anything qBittorrent
        writes then lands on the SD card, hidden under the pool on the host
  • mergerfs remounted / restarted while the container was running
      → it keeps the old, dead copy of the pool
  • pool mounted without allow_other
      → only root can read it; Plex (uid 1000) sees an empty/denied folder

This module compares, for every pool path, the filesystem the HOST sees with
the one each container sees (device id via `stat`), checks it can be read as
the media user, and offers a one-tap restart of the affected container (which
re-binds the current pool) plus a Plex library scan. A background job alerts
the owner when a container falls out of sync.

Permanent fix (see README): bind the PARENT folder with rslave propagation,
e.g. `/storage:/media:rslave` for Plex, and make Docker wait for the pools at
boot (pi/scripts/fix-plex-mergerfs.sh).

Env
  PLEX_CONTAINER=plex  JELLYFIN_CONTAINER=jellyfin  QBIT_CONTAINER=qbittorrent
  MEDIA_CHECK_CONTAINERS   default "<plex>,<jellyfin>,<qbit>" (one that isn't installed shows as "not found")
  MEDIA_PATHS              host paths to check (default: every mergerfs mount + VIDEO_PATHS)
  MEDIA_CHECK_UID          user the read test runs as (default PUID or 1000)
  MEDIA_CHECK_INTERVAL     seconds between background checks (600, 0 = off)
  PLEX_URL=http://127.0.0.1:32400  PLEX_TOKEN   (for 🔄 Scan libraries)
  JELLYFIN_URL=http://127.0.0.1:8096  JELLYFIN_API_KEY   (the same button scans Jellyfin too)

Callback prefix "mm:"  mm:chk · mm:one:<container> · mm:r:<container> (confirm) · mm:R:<container> · mm:scan
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import shlex
import subprocess
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

try:
    import alert_log as _alert_log
except Exception:  # noqa: BLE001 — the history is optional, alerts are not
    _alert_log = None


try:
    import hermes as _hermes      # lets Hermes jump in on this module's alerts (/alerts → 🤖 Hermes …)
except Exception:  # noqa: BLE001
    _hermes = None


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
PLEX_CONTAINER = _env("PLEX_CONTAINER", "plex")
JELLYFIN_CONTAINER = _env("JELLYFIN_CONTAINER", "jellyfin")
QBIT_CONTAINER = _env("QBIT_CONTAINER", "qbittorrent")
CONTAINERS = [c.strip() for c in _env("MEDIA_CHECK_CONTAINERS",
                                      f"{PLEX_CONTAINER},{JELLYFIN_CONTAINER},{QBIT_CONTAINER}").split(",")
              if c.strip()]
PLAYERS = (PLEX_CONTAINER, JELLYFIN_CONTAINER)
MEDIA_UID = _env("MEDIA_CHECK_UID", _env("PUID", "1000")) or "1000"
INTERVAL = int(_env("MEDIA_CHECK_INTERVAL", "600") or "0")
PLEX_URL = _env("PLEX_URL", "http://127.0.0.1:32400").rstrip("/")
PLEX_TOKEN = _env("PLEX_TOKEN", "")
JELLYFIN_URL = (_env("JELLYFIN_URL", "") or "http://127.0.0.1:8096").rstrip("/")
JELLYFIN_KEY = _env("JELLYFIN_API_KEY", "")
DOCKER = _env("DOCKER_BIN", "docker")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _split(v: str) -> list[str]:
    return [p.strip().rstrip("/") or "/" for p in re.split(r"[,:;]", v) if p.strip()]


# =============================================================
# host side
# =============================================================
def _run(args: list[str], timeout: int = 25) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except FileNotFoundError:
        return 127, f"{args[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    except Exception as e:
        return 1, f"{type(e).__name__}: {e}"


def _dk(c: str) -> list[str]:
    """docker on the machine running container c (the media PC when MEDIA_HOST is set)."""
    import media_host
    return media_host.docker_argv(c) if DOCKER == "docker" else [DOCKER]


def _host(args: list[str], timeout: int = 25) -> tuple[int, str]:
    """A host-side command where the media drives are."""
    import media_host
    if not media_host.remote():
        return _run(args, timeout)
    rc, out = media_host.run(shlex.join(args), timeout)
    return rc, out.strip()


def _findmnt(args: list[str]) -> list[dict]:
    rc, out = _host(["findmnt", "-J", "-l", "-o", "TARGET,SOURCE,FSTYPE,OPTIONS"] + args)
    if rc != 0:
        return []
    try:
        return json.loads(out).get("filesystems", []) or []
    except Exception:
        return []


def _is_pool_fs(fstype: str) -> bool:
    return "mergerfs" in (fstype or "")


def host_paths() -> list[dict]:
    """[{path, fstype, options, mounted}] — what to check on the host."""
    rows = _findmnt([])
    by_target = {}
    for r in rows:  # last row on a path is the visible one (stacked mounts)
        by_target[r.get("target")] = r
    pools = sorted(t for t, r in by_target.items() if _is_pool_fs(r.get("fstype") or ""))
    wanted = _split(_env("MEDIA_PATHS", "")) or \
        list(dict.fromkeys(pools + [p for p in _split(_env("VIDEO_PATHS", "/storage/movies,/storage/shows"))
                                    if _isdir(p)]))
    out = []
    for p in wanted:
        r = by_target.get(p)
        if r is None:
            hit = _findmnt(["-T", p])
            r = hit[-1] if hit else {}
        out.append({"path": p, "fstype": r.get("fstype") or "?", "options": r.get("options") or "",
                    "mounted": r.get("target") == p, "pool": _is_pool_fs(r.get("fstype") or "")})
    return out


def _isdir(path: str) -> bool:
    import media_host
    return media_host.isdir(path)


def _host_dev(path: str) -> int | None:
    import media_host
    if media_host.remote():
        rc, out = _host(["stat", "-c", "%d", path], 15)
        return int(out) if rc == 0 and out.isdigit() else None
    try:
        return os.stat(path).st_dev
    except OSError:
        return None


def _count(path: str) -> int | None:
    import media_host
    if media_host.remote():
        rc, out = _host(["sh", "-c", f"ls -A {shlex.quote(path)} | wc -l"], 20)
        return int(out) if rc == 0 and out.isdigit() else None
    try:
        return len(os.listdir(path))
    except OSError:
        return None


# =============================================================
# container side
# =============================================================
def inspect(c: str) -> tuple[bool | None, list[dict], str]:
    """(running, bind mounts, error). running=None → container not found."""
    rc, out = _run(_dk(c) + ["inspect", "-f", "{{.State.Running}}|{{json .Mounts}}", c])
    if rc != 0:
        return None, [], out[:160]
    state, _, js = out.partition("|")
    try:
        mounts = json.loads(js) or []
    except Exception:
        mounts = []
    return state.strip().lower() == "true", [m for m in mounts if m.get("Type", "bind") == "bind"], ""


def map_path(host_path: str, mounts: list[dict]) -> tuple[str | None, dict | None]:
    """Container path for a host path (longest matching bind Source)."""
    best = None
    for m in mounts:
        src = (m.get("Source") or "").rstrip("/") or "/"
        if host_path == src or host_path.startswith(src.rstrip("/") + "/"):
            if best is None or len(src) > len(best[0]):
                best = (src, m)
    if not best:
        return None, None
    src, m = best
    dest = (m.get("Destination") or "").rstrip("/") + host_path[len(src):]
    return dest or "/", m


def _ctr_dev(c: str, path: str) -> tuple[int | None, str]:
    rc, out = _run(_dk(c) + ["exec", c, "stat", "-c", "%d", path])
    if rc == 0 and out.strip().splitlines() and out.strip().splitlines()[-1].isdigit():
        return int(out.strip().splitlines()[-1]), ""
    return None, out[:160] or f"exit {rc}"


def _ctr_list(c: str, path: str) -> tuple[int | None, str]:
    rc, out = _run(_dk(c) + ["exec", "-u", MEDIA_UID, c, "ls", "-A", path])
    if rc == 0:
        return len([l for l in out.splitlines() if l.strip()]), ""
    return None, out[:160] or f"exit {rc}"


def _risky(m: dict, host_path: str) -> str:
    """Why this bind can go out of sync later ('' = fine)."""
    prop = (m.get("Propagation") or "rprivate").lower()
    src = (m.get("Source") or "").rstrip("/")
    if src == host_path.rstrip("/"):
        return "binds the pool folder itself — goes stale whenever mergerfs is remounted"
    if prop not in ("rslave", "slave", "rshared", "shared"):
        return f"propagation is {prop} — a pool mounted after the container starts stays invisible"
    return ""


def check_all(only: str | None = None) -> dict:
    """Blocking. Full report: {"host": [...], "containers": [...], "problems": [...]}.
    only: one container's name, to look at that one alone (/mediacheck plex, the 📺 buttons)."""
    hosts = host_paths()
    pools_exist = any(h["pool"] for h in hosts)
    problems: list[dict] = []
    for h in hosts:
        h["dev"] = _host_dev(h["path"])
        h["under_dev"] = _host_dev(os.path.dirname(h["path"]) or "/")  # fs the pool sits on
        h["count"] = _count(h["path"])
        if pools_exist and not h["pool"]:
            problems.append({"container": "", "path": h["path"], "kind": "host_unmounted",
                             "text": f"{h['path']} is not a mergerfs mount right now ({h['fstype']}) — "
                                     "files saved there go to the disk underneath, not the pool"})
        elif h["pool"] and h["fstype"].startswith("fuse") and "allow_other" not in h["options"].split(","):
            problems.append({"container": "", "path": h["path"], "kind": "no_allow_other",
                             "text": f"{h['path']} is mounted without allow_other — only root can read it, "
                                     "Plex (uid 1000) sees nothing. Add allow_other to its mergerfs options."})
    ctrs = []
    for c in _containers():
        if only and c != only:
            continue
        running, mounts, err = inspect(c)
        entry = {"name": c, "running": running, "error": err, "paths": []}
        ctrs.append(entry)
        if running is None:
            continue
        if not running:
            continue  # shown as ⏸ — not a sync problem (gsbot2 already alerts when Plex stops)
        for h in hosts:
            dest, m = map_path(h["path"], mounts)
            if not dest:
                continue
            p = {"host": h["path"], "dest": dest, "status": "ok", "detail": "", "count": None,
                 "risk": _risky(m, h["path"])}
            entry["paths"].append(p)
            cdev, cerr = _ctr_dev(c, dest)
            if cdev is None and "is not running" in cerr.lower():
                # stopped (or replaced by a deploy) between the inspect above and this read: that is
                # "not running", not "can't see the pool". On 2026-12-23 it sent a false storage alarm.
                entry["running"], entry["paths"] = False, []
                problems[:] = [x for x in problems if x["container"] != c]
                break
            if cdev is None:
                p["status"] = "dead" if "not connected" in cerr.lower() else "error"
                p["detail"] = ("the pool it had died (mergerfs restarted)" if p["status"] == "dead"
                               else f"can't read it: {cerr}")
            elif h["dev"] is not None and cdev != h["dev"]:
                p["status"] = "mismatch"
                p["detail"] = ("sees the empty folder under the pool (it started before the pool was mounted)"
                               if h["pool"] and cdev == h["under_dev"]
                               else "sees an old copy of the pool (mergerfs was remounted after it started)"
                               if h["pool"] else "sees a different filesystem than the host")
            else:
                n, lerr = _ctr_list(c, dest)
                p["count"] = n
                if n is None and "is not running" in lerr.lower():
                    entry["running"], entry["paths"] = False, []
                    problems[:] = [x for x in problems if x["container"] != c]
                    break
                if n is None:
                    p["status"] = "unreadable"
                    p["detail"] = f"user {MEDIA_UID} can't read it: {lerr}"
            if p["status"] != "ok":
                problems.append({"container": c, "path": h["path"], "kind": p["status"],
                                 "text": f"{c}: {dest} {p['detail']}"})
    return {"host": hosts, "containers": ctrs, "problems": problems, "ts": time.time(), "only": only or ""}


def _offsite_only() -> bool:
    try:
        import torrent2
        return torrent2.offsite_only()
    except Exception:  # noqa: BLE001
        return False


def _containers() -> list[str]:
    """The containers compared with the host. Offsite box only: not the Pi's qBittorrent, which saves
    nothing here any more."""
    return [c for c in CONTAINERS if c != QBIT_CONTAINER or not _offsite_only()]


def restart(c: str) -> tuple[bool, str]:
    if c not in CONTAINERS or not _SAFE_NAME.match(c):
        return False, "unknown container"
    rc, out = _run(_dk(c) + ["restart", c], timeout=180)
    return rc == 0, out[:200]


# =============================================================
# Plex library scan
# =============================================================
def plex_scan() -> tuple[bool, str]:
    if not PLEX_TOKEN:
        return False, "set PLEX_TOKEN to let the bot start a scan"
    q = urllib.parse.urlencode({"X-Plex-Token": PLEX_TOKEN})
    try:
        with urllib.request.urlopen(f"{PLEX_URL}/library/sections?{q}", timeout=15) as r:
            root = ET.fromstring(r.read())
        names = []
        for d in root.iter("Directory"):
            key = d.get("key")
            if not key or d.get("type") not in ("show", "movie", "artist"):
                continue
            with urllib.request.urlopen(f"{PLEX_URL}/library/sections/{key}/refresh?{q}", timeout=15):
                names.append(d.get("title") or key)
        return True, ", ".join(names) or "no libraries"
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"


def jellyfin_scan() -> tuple[bool, str]:
    """Ask Jellyfin to look at its libraries again (the same call the other rescans use)."""
    if not JELLYFIN_KEY:
        return False, "set JELLYFIN_API_KEY to let the bot start a scan"
    req = urllib.request.Request(f"{JELLYFIN_URL}/Library/Refresh", data=b"", method="POST",
                                 headers={"Authorization": f'MediaBrowser Token="{JELLYFIN_KEY}"'})
    try:
        urllib.request.urlopen(req, timeout=15).read()
        return True, "all libraries"
    except Exception as e:  # noqa: BLE001
        return False, str(e)[:120]


def scan_note(apps=("plex", "jellyfin")) -> str:
    """Start a scan in each app the bot has a key for; the HTML line(s) to show for it."""
    out = []
    for app, on, fn in (("Plex", PLEX_TOKEN, plex_scan), ("Jellyfin", JELLYFIN_KEY, jellyfin_scan)):
        if not on or app.lower() not in apps:
            continue
        ok, msg = fn()
        out.append(f"🔄 {app} scan started: {html.escape(msg)}" if ok else f"❌ {app} scan: {html.escape(msg)}")
    return "\n".join(out)


def _plex_sections() -> list[dict]:
    q = urllib.parse.urlencode({"X-Plex-Token": PLEX_TOKEN})
    with urllib.request.urlopen(f"{PLEX_URL}/library/sections?{q}", timeout=15) as r:
        root = ET.fromstring(r.read())
    out = []
    for d in root.iter("Directory"):
        out.append({"key": d.get("key"), "title": d.get("title") or "", "type": d.get("type"),
                    "paths": [l.get("path") for l in d.iter("Location") if l.get("path")]})
    return out


def scan_host_path(host_path: str) -> tuple[bool, str]:
    """Blocking. Ask Plex to scan just this folder (host path → path inside the
    Plex container → the library that contains it). Plex's own change
    detection doesn't fire reliably on mergerfs (FUSE), so the bot nudges it
    whenever new videos show up."""
    if not PLEX_TOKEN:
        return False, "no PLEX_TOKEN"
    running, mounts, err = inspect(PLEX_CONTAINER)
    dest = None
    if running:
        dest, _ = map_path(host_path.rstrip("/"), mounts)
    dest = dest or host_path
    try:
        sections = _plex_sections()
    except Exception as e:
        return False, f"Plex unreachable: {type(e).__name__}: {str(e)[:100]}"
    best = None
    for sec in sections:
        for lp in sec["paths"]:
            lp = lp.rstrip("/")
            if dest == lp or dest.startswith(lp + "/"):
                if best is None or len(lp) > len(best[1]):
                    best = (sec, lp)
    if not best:
        return False, f"no Plex library contains {dest}"
    sec = best[0]
    q = urllib.parse.urlencode({"X-Plex-Token": PLEX_TOKEN, "path": dest})
    try:
        with urllib.request.urlopen(f"{PLEX_URL}/library/sections/{sec['key']}/refresh?{q}", timeout=15):
            pass
    except Exception as e:
        return False, f"scan failed: {type(e).__name__}: {str(e)[:100]}"
    return True, f"{sec['title']}: {dest}"


# =============================================================
# rendering
# =============================================================
_ICON = {"ok": "✅", "mismatch": "❌", "dead": "💀", "unreadable": "🔒", "error": "⚠️"}


TITLE = "🧩 <b>Media ↔ storage check</b>"
CAN_SCAN = bool(PLEX_TOKEN or JELLYFIN_KEY)


def render(rep: dict, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    only = rep.get("only") or ""
    lines = [TITLE + (f" · only <b>{html.escape(only)}</b>" if only else ""), ""]
    lines.append("<b>Host</b>")
    for h in rep["host"]:
        kind = "🧩 mergerfs" if h["pool"] else html.escape(h["fstype"])
        ao = (" · allow_other ✅" if "allow_other" in h["options"].split(",") else " · allow_other ❌") \
            if h["pool"] and h["fstype"].startswith("fuse") else ""
        cnt = f" · {h['count']} item(s)" if h["count"] is not None else ""
        lines.append(f"  <code>{html.escape(h['path'])}</code> — {kind}{ao}{cnt}")
    bad_ctrs = sorted({p["container"] for p in rep["problems"] if p["container"]})
    for c in rep["containers"]:
        lines += ["", f"<b>{'📺' if c['name'] in PLAYERS else '📦'} {html.escape(c['name'])}</b>"]
        if c["running"] is None:
            lines.append(f"  ➖ not found ({html.escape(c['error'] or 'no such container')})")
            continue
        if not c["running"]:
            lines.append("  ⏸ not running")
            continue
        if not c["paths"]:
            lines.append("  ➖ doesn't mount any of these paths")
        for p in c["paths"]:
            host_n = next((h["count"] for h in rep["host"] if h["path"] == p["host"]), None)
            if p["status"] == "ok":
                cnt = f" ({p['count']} item(s))" if p["count"] is not None else ""
                lines.append(f"  ✅ <code>{html.escape(p['dest'])}</code> = host pool{cnt}")
            else:
                lines.append(f"  {_ICON.get(p['status'], '⚠️')} <code>{html.escape(p['dest'])}</code> — "
                             f"{html.escape(p['detail'])}"
                             + (f" · host has {host_n} item(s)" if host_n is not None else ""))
            if p["risk"]:
                lines.append(f"     <i>⚠️ {html.escape(p['risk'])}</i>")
    host_probs = [p for p in rep["problems"] if not p["container"]]
    if host_probs:
        lines += ["", "<b>Host problems</b>"] + [f"  ⚠️ {html.escape(p['text'])}" for p in host_probs]
    lines.append("")
    checked = [c for c in rep["containers"] if c["running"]]
    if not rep["problems"] and not checked:
        lines.append("⚠️ <b>Nothing to compare:</b> none of the containers is running (or Docker didn't answer).")
    elif not rep["problems"]:
        lines.append("✅ <b>Everything sees the same files as the host.</b>"
                     + (" If Plex or Jellyfin still misses something, tap 🔄 Scan libraries." if CAN_SCAN else ""))
    else:
        if bad_ctrs:
            lines.append("🔧 <b>Fix now:</b> restart " + ", ".join(f"<b>{html.escape(c)}</b>" for c in bad_ctrs)
                         + " — it re-attaches the current pool. Then scan the libraries.")
        if any(p["container"] == QBIT_CONTAINER and p["kind"] == "mismatch" for p in rep["problems"]):
            lines.append("<i>Downloads qBittorrent saved while out of sync are on the disk underneath the pool "
                         "(hidden on the host) — see README → Plex + mergerfs to recover them.</i>")
    if any(p["risk"] for c in rep["containers"] for p in c["paths"]):
        lines.append("🛡 <i>Permanent fix: bind the parent folder with rslave "
                     "(<code>/storage:/media:rslave</code>) and run pi/scripts/fix-plex-mergerfs.sh "
                     "so Docker waits for the pools at boot.</i>")
    if note:
        lines += ["", note]
    rows = [[InlineKeyboardButton(f"🔁 Restart {c}", callback_data=f"mm:r:{c}")] for c in bad_ctrs]
    # one container alone: quicker to read when only Plex, or only Jellyfin, is the question
    ones = [InlineKeyboardButton(f"{'📺' if c in PLAYERS else '📦'} Only {c}", callback_data=f"mm:one:{c}")
            for c in _containers() if c != only and len(f"mm:one:{c}") <= 64]
    if len(_containers()) > 1 and ones:
        rows.append(ones[:3])
    rows.append(([InlineKeyboardButton("🔄 Scan libraries", callback_data="mm:scan")] if CAN_SCAN else [])
                + [InlineKeyboardButton("🔍 Check all" if only else "🔍 Check again", callback_data="mm:chk")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


# =============================================================
# Telegram
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return not OWNER_ID or (u is not None and u.id == OWNER_ID)


async def _edit(query, text: str, kb) -> None:
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            await query.message.reply_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramError as e:
        print(f"[mediacheck] edit failed: {e}")


def _and(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1] if names else "the containers"


def pick_container(arg: str) -> str | None:
    """/mediacheck jellyfin → "jellyfin". "" = all of them; None = a name that isn't one of them."""
    arg = arg.strip().lower()
    if not arg or arg in ("all", "both"):
        return ""
    return next((c for c in _containers() if c.lower() == arg), None)


async def plexcheck_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    only = pick_container(" ".join(context.args or []))
    if only is None:
        await update.message.reply_text(
            "🧩 <code>/mediacheck</code> checks " + ", ".join(html.escape(c) for c in _containers())
            + ". For one of them: <code>/mediacheck " + html.escape(_containers()[0] if _containers() else "plex")
            + "</code>.", parse_mode="HTML")
        return
    msg = await update.message.reply_text(
        f"🧩 Checking what {html.escape(only)} sees…" if only
        else "🧩 Checking what " + _and([c.capitalize() if c in PLAYERS else c for c in _containers()]) + " see…")
    rep = await asyncio.to_thread(check_all, only or None)
    text, kb = render(rep)
    try:
        await msg.edit_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except TelegramError:
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=kb)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    try:
        await query.answer()
    except TelegramError:
        pass
    if not _is_owner(update):
        return
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else "chk"
    arg = parts[2] if len(parts) > 2 else ""
    note = ""
    if action == "r" and arg in CONTAINERS:
        warn = (" Downloads pause for a few seconds and resume by themselves." if arg == QBIT_CONTAINER
                else " Anyone watching gets cut off for ~30 s.")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"🔁 Yes, restart {arg}", callback_data=f"mm:R:{arg}"),
                                    InlineKeyboardButton("↩️ No", callback_data="mm:chk")]])
        await _edit(query, f"🔁 Restart <b>{html.escape(arg)}</b>?\n\nIt re-attaches the current "
                           f"/storage pools.{warn}", kb)
        return
    if action == "R" and arg in CONTAINERS:
        await _edit(query, f"⏳ Restarting <b>{html.escape(arg)}</b>…", None)
        ok, out = await asyncio.to_thread(restart, arg)
        print(f"[mediacheck] restart {arg}: {'ok' if ok else out}")
        if ok:
            await asyncio.sleep(8)
            note = f"🔁 Restarted <b>{html.escape(arg)}</b>."
            if arg in PLAYERS and CAN_SCAN:      # the app that just came back looks at its libraries again
                await asyncio.sleep(20)
                scan = await asyncio.to_thread(scan_note, ("plex",) if arg == PLEX_CONTAINER else ("jellyfin",))
                note += f"\n{scan}" if scan.startswith("🔄") else ""
        else:
            note = f"❌ Restart failed: <code>{html.escape(out)}</code>"
    elif action == "scan":
        note = await asyncio.to_thread(scan_note)
    only = arg if action == "one" and arg in _containers() else None
    rep = await asyncio.to_thread(check_all, only)
    if not only:      # a look at one container must not change what the background check compares with
        context.application.bot_data["mm_sig"] = _signature(rep)
    text, kb = render(rep, note)
    await _edit(query, text, kb)


def _signature(rep: dict) -> str:
    return "|".join(sorted(f"{p['container']}:{p['path']}:{p['kind']}" for p in rep["problems"]))


async def watch_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Alert the owner once when a container falls out of sync (and when it's fixed)."""
    if not OWNER_ID:
        return
    try:
        rep = await asyncio.to_thread(check_all)
    except Exception as e:
        print(f"[mediacheck] background check failed: {e!r}")
        return
    sig = _signature(rep)
    last = context.application.bot_data.get("mm_sig")
    context.application.bot_data["mm_sig"] = sig
    if sig == last or (last is None and not sig):
        return
    if sig:
        text, kb = render(rep)
        who = sorted({p["container"] for p in rep["problems"] if p["container"]})
        text = text.replace(TITLE, f"🚨 <b>{html.escape(', '.join(who) or 'The host')} can't see part of /storage</b>", 1)
    elif last:
        text, kb = "✅ <b>Media ↔ storage back in sync</b> — every container sees the pools again.", None
    else:
        return
    if _alert_log:
        _alert_log.note('plexcheck', text)
    facts = "A media container can't see part of /storage (mediacheck):\n" + html.unescape(re.sub(r"<[^>]+>", "", text))[:1500]
    if sig and _hermes and await _hermes.take_over(context.application, "hermes_storage", facts,
                                                   "plexcheck", text, kb):
        return
    try:
        await context.bot.send_message(OWNER_ID, text, parse_mode="HTML", reply_markup=kb,
                                       disable_web_page_preview=True)
    except TelegramError as e:
        print(f"[mediacheck] alert failed: {e}")
    if sig and _hermes:
        _hermes.notify_problem(context.application, "hermes_storage", facts, key="plexcheck")


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^mm:"))
    app.add_handler(CommandHandler(["mediacheck", "plexcheck"], plexcheck_cmd))   # /plexcheck: the old name
    if app.job_queue and INTERVAL > 0:
        app.job_queue.run_repeating(watch_job, interval=INTERVAL, first=60, name="plexcheck")
    print(f"✅ Media/storage check registered  (/mediacheck · containers={','.join(CONTAINERS)} · "
          f"every {INTERVAL}s · scan={'on' if CAN_SCAN else 'needs PLEX_TOKEN or JELLYFIN_API_KEY'})")
