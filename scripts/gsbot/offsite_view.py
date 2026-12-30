"""
📤 offsite_view.py — live status of what is being copied from the offsite box  (/uploads)
=================================================================
The offsite box sync (scripts/offsite/offsite_sync.py, within ~15 s of a download finishing) copies finished downloads
to the Pi with rclone (or rsync) into a hidden staging folder, then moves them into the
library. /uploads shows, per FILE:
  • 📤 Copying now: progress bar, GB copied of the file's real size, speed, time left
  • ⏳ Waiting: finished on the offsite box, not copied yet
  • ⬇️ Still downloading on the offsite box, with %
Buttons: 🔄 Refresh · 📡 Live (edits the message every LIVE_EVERY s for LIVE_STEPS rounds).

How progress is measured: rclone pre-sizes a big file and fills it in chunks (multi-thread
streams), so its size on disk lies. "Copied" = bytes really written (allocated blocks),
capped at the file's size. Totals come from the offsite box's qBittorrent (exact), else from
the local size. The torrent list comes from qBittorrent's /sync/maindata on one session kept between
looks: after the first, only what changed (a few hundred bytes), not the full list and a new login. Speed = bytes written since the previous look (kept per file in memory).

Read-only: never starts, stops or moves anything. The transfer is found in /proc (the
rclone/rsync process the sync started); offsite box credentials come from
scripts/offsite/offsite.env through the sync's own Config, never printed.
Callback prefix "ul:".
"""
from __future__ import annotations

import asyncio
import html
import importlib.util
import os
import re
import threading
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
HERE = os.path.dirname(os.path.abspath(__file__))
OFFSITE_DIR = os.path.join(HERE, "..", "offsite")
OFFSITE_ENV = _env("OFFSITE_ENV", os.path.join(OFFSITE_DIR, "offsite.env"))
OFFSITE_CACHE_S = 30           # ask the offsite box's qBittorrent at most this often
LIVE_STEPS, LIVE_EVERY = 20, 6  # 📡 Live: 20 updates, 6 s apart (2 minutes)
MAX_FILES = 12                  # per transfer, in the message

_prev: dict[str, tuple[float, int]] = {}      # local file → (time, bytes written) at the last look
_offsite_cache: dict = {"t": 0.0, "torrents": [], "files": {}, "error": ""}
_info_lock = threading.Lock()   # offsite_info: one look at the offsite box at a time
# one qBittorrent session kept between looks, and its /sync/maindata state (hash → full row)
_session: dict = {"key": None, "sync": None, "cfg": None, "qb": None, "rid": 0, "rows": {}}
_live: set = set()


# =============================================================
# 🔎 what is copying right now (from /proc)
# =============================================================
def parse_transfer(argv: list[str]) -> dict | None:
    """rclone copyto <remote> <local>  /  rsync … <user@host:remote> <local/>  →  {tool, name, local}."""
    if not argv:
        return None
    prog = os.path.basename(argv[0])
    pos = [a for a in argv[1:] if not a.startswith("-")]
    if prog == "rclone" and len(pos) >= 3 and pos[0] in ("copyto", "copy", "sync", "moveto", "move"):
        remote, local = pos[1], pos[2]
        if not local.startswith("/"):
            return None
        rpath = _remote_path(remote)
        name = os.path.basename(rpath.rstrip("/")) or os.path.basename(local.rstrip("/"))
        local = local.rstrip("/")
        return {"tool": "rclone", "name": name, "local": local}
    if prog == "rsync" and len(pos) >= 2 and ":" in pos[-2] and pos[-1].startswith("/"):
        rpath = pos[-2].split(":", 1)[1].rstrip("/")
        name = os.path.basename(rpath)
        return {"tool": "rsync", "name": name, "local": os.path.join(pos[-1].rstrip("/"), name)}
    return None


def _remote_path(remote: str) -> str:
    """The path part of an rclone remote: ":sftp,host=…,key_file='…':/path" or "name:/path". The path
    itself may hold a colon ("Title: Subtitle"), so it starts at the first colon after the remote's name
    and options (outside their quotes), never at the last one."""
    if ":" not in remote:
        return remote
    if not remote.startswith(":"):
        return remote.split(":", 1)[1]
    quote = ""
    for i, ch in enumerate(remote[1:], 1):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == ":":
            return remote[i + 1:]
    return remote


def running_transfers() -> list[dict]:
    out = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                argv = [a.decode(errors="replace") for a in fh.read().split(b"\0") if a]
        except OSError:
            continue
        if not argv or os.path.basename(argv[0]) not in ("rclone", "rsync"):
            continue
        if not any("offsite" in a for a in argv):       # only the offsite box sync's copies
            continue
        t = parse_transfer(argv)
        if t:
            try:
                t["started"] = os.stat(f"/proc/{pid}").st_mtime
            except OSError:
                t["started"] = None
            t["pid"] = int(pid)
            out.append(t)
    return out


def written(path: str) -> tuple[int, int]:
    """(bytes really on disk, file size). rclone pre-sizes big files: blocks are the truth."""
    try:
        st = os.stat(path)
    except OSError:
        return 0, 0
    return min(st.st_blocks * 512, st.st_size), st.st_size


# =============================================================
# 🌱 the offsite box's qBittorrent (exact sizes, waiting / downloading)
# =============================================================
def _sync_module():
    spec = importlib.util.spec_from_file_location("offsite_sync", os.path.join(OFFSITE_DIR, "offsite_sync.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _client():
    """(sync module, Config, Qbit) kept between looks; a new session when offsite.env or the sync's
    code changed (new settings, new login)."""
    try:
        key = (os.path.getmtime(OFFSITE_ENV), os.path.getmtime(os.path.join(OFFSITE_DIR, "offsite_sync.py")))
    except OSError:
        key = None
    if _session["qb"] is None or key != _session["key"]:
        sync = _sync_module()
        cfg = sync.Config(OFFSITE_ENV)
        if not cfg.qbit_url:
            raise RuntimeError("OFFSITE_QBIT_URL isn't set in offsite.env")
        _session.update(key=key, sync=sync, cfg=cfg, qb=sync.Qbit(cfg), rid=0, rows={})
    return _session["sync"], _session["cfg"], _session["qb"]


def _torrents(qb) -> list[dict]:
    """The offsite box's torrents. The first call logs in and gets them all; later calls only what changed
    since (/sync/maindata with the last rid), merged into the rows kept here."""
    if _session["rid"] == 0:
        qb.login()
    data = qb.maindata(_session["rid"])
    rows = {} if data.get("full_update") else _session["rows"]
    for h, row in (data.get("torrents") or {}).items():
        if isinstance(row, dict):
            rows[h] = {**rows.get(h, {}), **row, "hash": h}
    for h in data.get("torrents_removed") or []:
        rows.pop(h, None)
    _session.update(rid=int(data.get("rid") or 0), rows=rows)
    return [dict(t) for t in rows.values()]


def offsite_info(names: list[str]) -> dict:
    """{"torrents": [...], "files": {torrent name: {relative path: size}}, "error": str}. Cached.
    One look at a time: two live views share the session and cache (before, one could break the
    other's update and show "offsite box not reachable" for a while)."""
    with _info_lock:
        return _offsite_info(names)


def _offsite_info(names: list[str]) -> dict:
    now = time.time()
    if now - _offsite_cache["t"] < OFFSITE_CACHE_S and all(n in _offsite_cache["files"] for n in names):
        return _offsite_cache
    try:
        sync, cfg, qb = _client()
        torrents = _torrents(qb)
        files = dict(_offsite_cache["files"]) if now - _offsite_cache["t"] < OFFSITE_CACHE_S else {}
        import json, urllib.parse
        for t in torrents:
            name = os.path.basename((t.get("content_path") or "").rstrip("/")) or t.get("name") or ""
            t["_name"] = name
            if name in names and name not in files:
                fl = json.loads(qb._req("/api/v2/torrents/files?" + urllib.parse.urlencode({"hash": t["hash"]})))
                pick = getattr(sync, "files_to_copy", None)   # a movie or show: what the sync leaves out isn't "to come"
                only = pick(cfg, t, fl) if pick else None
                if only is not None:
                    files[name] = {f["path"]: f["size"] for f in only}
                    continue
                # file names start with the torrent's folder; strip it so they match the local layout
                files[name] = {f["name"].split("/", 1)[1] if "/" in f["name"] else f["name"]: int(f.get("size") or 0)
                               for f in fl if int(f.get("priority", 1)) != 0}
        st = sync.load_state()
        synced = set((st.get("synced") or {}).keys())
        refused = st.get("refused") or {}
        for t in torrents:
            t["_synced"] = t["hash"] in synced or "synced" in sync.tags_of(t)
            # seed-only (e.g. /hunt's px-hunt) or no destination: the sync never copies it, so it isn't "waiting";
            # nor is one it refused (a program in it, no video) while it stays in that category
            no = refused.get(t["hash"])
            t["_no_copy"] = not sync.dest_for(cfg, t) or bool(
                isinstance(no, dict) and no.get("category", "") == (t.get("category") or ""))
        _offsite_cache.update(t=now, torrents=torrents, files=files, error="")
    except Exception as e:  # noqa: BLE001 — the view still shows local progress
        _session.update(qb=None, rid=0, rows={})     # start over with a new login next time
        _offsite_cache.update(t=now, error=f"{type(e).__name__}: {str(e)[:120]}")
    return _offsite_cache


# =============================================================
# 📊 one snapshot
# =============================================================
def snapshot() -> dict:
    """Blocking. Everything the screen needs."""
    now = time.time()
    transfers = running_transfers()
    info = offsite_info([t["name"] for t in transfers])
    for tr in transfers:
        expected = info["files"].get(tr["name"], {})
        local = tr["local"]
        rows = []
        if os.path.isdir(local):
            seen = set()
            for dp, _, fn in os.walk(local):
                for f in fn:
                    p = os.path.join(dp, f)
                    rel = os.path.relpath(p, local)
                    seen.add(rel)
                    rows.append((rel, p))
            for rel in expected:                     # not started yet: no local file
                if rel not in seen:
                    rows.append((rel, None))
        else:                                        # a single-file torrent
            rows.append((os.path.basename(local), local))
        files = []
        for rel, p in rows:
            done, size = written(p) if p else (0, 0)
            total = expected.get(rel) or (expected.get(tr["name"]) if not os.path.isdir(local) else 0) or size
            last = _prev.get(p) if p else None
            rate = (done - last[1]) / (now - last[0]) if last and now > last[0] and done >= last[1] else None
            if p:
                _prev[p] = (now, done)
            files.append({"name": rel, "done": min(done, total) if total else done, "total": total, "rate": rate})
        files.sort(key=lambda f: (f["total"] and f["done"] >= f["total"], f["name"]))
        tr["files"] = files
        tr["done"] = sum(f["done"] for f in files)
        tr["total"] = sum(f["total"] for f in files) or tr["done"]
        rates = [f["rate"] for f in files if f["rate"]]
        tr["rate"] = sum(rates) if rates else None
    copying = {t["name"] for t in transfers}
    waiting, downloading = [], []
    for t in info.get("torrents", []):
        if t.get("_name") in copying or t.get("_synced") or t.get("_no_copy"):
            continue
        if float(t.get("progress") or 0) >= 1:
            waiting.append({"name": t.get("_name") or t.get("name"), "size": int(t.get("size") or 0)})
        else:
            downloading.append({"name": t.get("_name") or t.get("name"), "progress": float(t.get("progress") or 0),
                                "dlspeed": int(t.get("dlspeed") or 0), "eta": int(t.get("eta") or 0)})
    for p in [k for k, v in _prev.items() if now - v[0] > 3600]:
        _prev.pop(p, None)                           # forget files not seen for an hour
    return {"at": now, "transfers": transfers, "waiting": waiting, "downloading": downloading,
            "error": info.get("error", "")}


# =============================================================
# 🖼 rendering
# =============================================================
def _gb(n: float) -> str:
    """Binary units, like qBittorrent shows them (a "58 GB" season is 58 × 1024³ bytes)."""
    if n >= 2**30:
        return f"{n / 2**30:.1f} GB"
    return f"{n / 2**20:.0f} MB" if n >= 2**20 or not n else "<1 MB"   # an .nfo isn't "0 MB"


def _bar(done: float, total: float, width: int = 10) -> str:
    n = max(0, min(width, round(done / total * width))) if total else 0
    return "▰" * n + "▱" * (width - n)


def _dur(s: float) -> str:
    s = int(s)
    return f"{s // 3600} h {s % 3600 // 60} min" if s >= 3600 else (f"{s // 60} min" if s >= 60 else f"{s} s")


_RELEASE_TAG = r"(?i)(?:^|[ ._-])(2160p|1080p|720p|480p|web(?:-?dl|rip)?|bluray|hdtv|x26[45]|h\.?26[45]|hevc)\b"
_VIDEO_EXT = (".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov", ".wmv")


def _shown(name: str) -> str:
    """Name as shown: site tags like "www.UIndex.com - " dropped (the real name stays as it is)."""
    try:
        import renamer
        return renamer.shown_name(name)
    except Exception:  # noqa: BLE001
        return name


def _short(name: str, n: int = 52) -> str:
    """'Show.Name.S01E03.Title.2160p.NF.WEB-DL…mkv' → 'S01E03 · Title' when it's an episode video.
    A release with no episode title ('Show.S04E10.2160p.WEB…') is just 'S04E10'. Extras (.nfo,
    .srt, a sample) keep their real name, so they don't read like a second copy of the episode."""
    base = _shown(os.path.basename(name))
    video = base.lower().endswith(_VIDEO_EXT) and not re.search(r"(?i)\bsample\b", name)
    m = re.search(r"(?i)\bS(\d{1,2})E(\d{1,3})\b[ ._-]*(.*)", os.path.splitext(base)[0])
    if m and video:
        title = re.split(_RELEASE_TAG, m.group(3))[0]
        title = re.sub(r"[._]+", " ", title).strip(" -")
        return f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}" + (f" · {title}" if title else "")
    return base if len(base) <= n else base[: n - 1] + "…"


def render(snap: dict, live_left: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    lines = [f"📤 <b>Offsite box → Pi</b> · {time.strftime('%H:%M:%S', time.localtime(snap['at']))}"]
    trs = snap["transfers"]
    if not trs:
        lines += ["", "😴 Nothing is being copied right now. A copy starts within seconds of a download finishing."]
    if trs:                                          # on top: everything being copied, as one bar
        done, total = sum(t["done"] for t in trs), sum(t["total"] for t in trs)
        rates = [t["rate"] for t in trs if t.get("rate")]
        rate = sum(rates) if rates else None
        pct = done / total * 100 if total else 0
        spd = f" · ⚡ {_gb(rate)}/s" if rate else ""
        left = f" · ⏳ {_dur((total - done) / rate)} left" if rate and total > done else ""
        count = sum(len(t["files"]) for t in trs)
        lines += ["", f"📦 <b>Total</b> · {count} file{'s' if count != 1 else ''}",
                  f"<code>{_bar(done, total, 12)}</code> <b>{pct:.0f}%</b> · {_gb(done)} of {_gb(total)}{spd}{left}"]
    for tr in trs:
        lines.append("")
        if len(tr["files"]) > 1:                     # a folder: its name once, then each file
            pct = tr["done"] / tr["total"] * 100 if tr["total"] else 0
            lines.append(f"📁 <b>{html.escape(_shown(tr['name'])[:70])}</b> · {pct:.0f}% · "
                         f"{_gb(tr['done'])} of {_gb(tr['total'])}")
        files = tr["files"]
        if len(files) == 1:                          # one file: its own name, not just "S04E10"
            labels = [_shown(os.path.basename(files[0]["name"]))[:60]]
        else:
            labels = [_short(f["name"]) for f in files]
        for f, label in zip(files, labels):   # two files with one label: show their real names
            f["_label"] = label if labels.count(label) == 1 else os.path.basename(f["name"])[:60]
        for f in files[:MAX_FILES]:
            if f["total"] and f["done"] >= f["total"]:
                lines.append(f"  ✅ {html.escape(f['_label'])} · {_gb(f['total'])}")
            elif f["done"] == 0:
                lines.append(f"  ⏸ {html.escape(f['_label'])} · waiting · {_gb(f['total'])}")
            else:
                fp = f["done"] / f["total"] * 100 if f["total"] else 0
                r = f" · {_gb(f['rate'])}/s" if f.get("rate") else ""
                lines.append(f"  ⬇️ {html.escape(f['_label'])}\n"
                             f"     <code>{_bar(f['done'], f['total'])}</code> {fp:.0f}% · "
                             f"{_gb(f['done'])} of {_gb(f['total'])}{r}")
        if len(files) > MAX_FILES:
            lines.append(f"  … and {len(files) - MAX_FILES} more file(s)")
        if tr.get("rate") is None and tr["done"] < tr["total"]:
            lines.append("  <i>speed shows from the next 🔄 Refresh</i>")
    if snap["waiting"]:
        lines += ["", f"⏳ <b>Waiting to copy</b> ({len(snap['waiting'])})"]
        lines += [f"  • {html.escape(_shown(w['name'])[:60])} · {_gb(w['size'])}" for w in snap["waiting"][:8]]
    if snap["downloading"]:
        lines += ["", f"⬇️ <b>Still downloading on the offsite box</b> ({len(snap['downloading'])})"]
        for d in snap["downloading"][:8]:
            eta = f" · ⏳ {_dur(d['eta'])}" if 0 < d["eta"] < 8640000 else ""
            lines.append(f"  • {html.escape(_shown(d['name'])[:55])} · {d['progress'] * 100:.0f}%{eta}")
    if snap.get("error"):
        lines += ["", f"<i>⚠️ Offsite box not reachable ({html.escape(snap['error'])}): sizes are the Pi's own.</i>"]
    if live_left:
        lines.append(f"\n📡 <i>live: updates every {LIVE_EVERY} s ({live_left} more)</i>")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Refresh", callback_data="ul:ref"),
                                InlineKeyboardButton("📡 Live 2 min", callback_data="ul:live")]])
    return "\n".join(lines), kb


# =============================================================
# 💬 Telegram
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return not OWNER_ID or (u is not None and u.id == OWNER_ID)


async def _first_snapshot() -> dict:
    """Two looks 2 s apart, so the first message already has speeds."""
    await asyncio.to_thread(snapshot)
    await asyncio.sleep(2)
    return await asyncio.to_thread(snapshot)


async def uploads_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    text, kb = render(await _first_snapshot())
    await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=kb,
                                              disable_web_page_preview=True)


async def _edit(query, text: str, kb) -> bool:
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        return True
    except BadRequest as e:
        return "not modified" in str(e).lower()
    except TelegramError:
        return False


async def _live_loop(query, key) -> None:
    try:
        for left in range(LIVE_STEPS - 1, -1, -1):
            text, kb = render(await asyncio.to_thread(snapshot), live_left=left)
            if not await _edit(query, text, kb):
                break
            if left:
                await asyncio.sleep(LIVE_EVERY)
    finally:
        _live.discard(key)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not _is_owner(update):
        await query.answer("Owner only", show_alert=True)
        return
    action = (query.data or "").split(":", 1)[-1]
    if action == "live":
        key = (query.message.chat.id, query.message.message_id)
        if key in _live:
            await query.answer("Already live")
            return
        await query.answer("Live for 2 minutes")
        _live.add(key)
        context.application.create_task(_live_loop(query, key))
        return
    await query.answer()
    text, kb = render(await asyncio.to_thread(snapshot))
    await _edit(query, text, kb)


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^ul:"))
    app.add_handler(CommandHandler(["uploads", "offsitecopy"], uploads_cmd))
    print(f"✅ /uploads registered  (offsite box → Pi copies, live per file · "
          f"offsite.env {'found' if os.path.exists(OFFSITE_ENV) else 'missing'})")
