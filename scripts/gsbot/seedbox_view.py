"""
📤 seedbox_view.py — live status of what is being copied from the seedbox  (/uploads)
=================================================================
The seedbox sync (scripts/seedbox/seedbox_sync.py, every 10 min) copies finished downloads
to the Pi with rclone (or rsync) into a hidden staging folder, then moves them into the
library. /uploads shows, per FILE:
  • 📤 Copying now: progress bar, GB copied of the file's real size, speed, time left
  • ⏳ Waiting: finished on the seedbox, not copied yet
  • ⬇️ Still downloading on the seedbox, with %
Buttons: 🔄 Refresh · 📡 Live (edits the message every LIVE_EVERY s for LIVE_STEPS rounds).

How progress is measured: rclone pre-sizes a big file and fills it in chunks (multi-thread
streams), so its size on disk lies. "Copied" = bytes really written (allocated blocks),
capped at the file's size. Totals come from the seedbox's qBittorrent (exact), else from
the local size. Speed = bytes written since the previous look (kept per file in memory).

Read-only: never starts, stops or moves anything. The transfer is found in /proc (the
rclone/rsync process the sync started); seedbox credentials come from
scripts/seedbox/seedbox.env through the sync's own Config, never printed.
Callback prefix "ul:".
"""
from __future__ import annotations

import asyncio
import html
import importlib.util
import os
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
HERE = os.path.dirname(os.path.abspath(__file__))
SEEDBOX_DIR = os.path.join(HERE, "..", "seedbox")
SEEDBOX_ENV = _env("SEEDBOX_ENV", os.path.join(SEEDBOX_DIR, "seedbox.env"))
SEEDBOX_CACHE_S = 30           # ask the seedbox's qBittorrent at most this often
LIVE_STEPS, LIVE_EVERY = 20, 6  # 📡 Live: 20 updates, 6 s apart (2 minutes)
MAX_FILES = 12                  # per transfer, in the message

_prev: dict[str, tuple[float, int]] = {}      # local file → (time, bytes written) at the last look
_seedbox_cache: dict = {"t": 0.0, "torrents": [], "files": {}, "error": ""}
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
        rpath = remote.rsplit(":", 1)[-1] if ":" in remote else remote
        name = os.path.basename(rpath.rstrip("/")) or os.path.basename(local.rstrip("/"))
        local = local.rstrip("/")
        return {"tool": "rclone", "name": name, "local": local}
    if prog == "rsync" and len(pos) >= 2 and ":" in pos[-2] and pos[-1].startswith("/"):
        rpath = pos[-2].split(":", 1)[1].rstrip("/")
        name = os.path.basename(rpath)
        return {"tool": "rsync", "name": name, "local": os.path.join(pos[-1].rstrip("/"), name)}
    return None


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
        if not any("seedbox" in a for a in argv):       # only the seedbox sync's copies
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
# 🌱 the seedbox's qBittorrent (exact sizes, waiting / downloading)
# =============================================================
def _sync_module():
    spec = importlib.util.spec_from_file_location("seedbox_sync", os.path.join(SEEDBOX_DIR, "seedbox_sync.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def seedbox_info(names: list[str]) -> dict:
    """{"torrents": [...], "files": {torrent name: {relative path: size}}, "error": str}. Cached."""
    now = time.time()
    if now - _seedbox_cache["t"] < SEEDBOX_CACHE_S and all(n in _seedbox_cache["files"] for n in names):
        return _seedbox_cache
    try:
        sync = _sync_module()
        cfg = sync.Config(SEEDBOX_ENV)
        if not cfg.qbit_url:
            raise RuntimeError("SEEDBOX_QBIT_URL isn't set in seedbox.env")
        qb = sync.Qbit(cfg)
        qb.login()
        torrents = qb.torrents()
        files = dict(_seedbox_cache["files"]) if now - _seedbox_cache["t"] < SEEDBOX_CACHE_S else {}
        import json, urllib.parse
        for t in torrents:
            name = os.path.basename((t.get("content_path") or "").rstrip("/")) or t.get("name") or ""
            t["_name"] = name
            if name in names and name not in files:
                fl = json.loads(qb._req("/api/v2/torrents/files?" + urllib.parse.urlencode({"hash": t["hash"]})))
                # file names start with the torrent's folder; strip it so they match the local layout
                files[name] = {f["name"].split("/", 1)[1] if "/" in f["name"] else f["name"]: int(f.get("size") or 0)
                               for f in fl if int(f.get("priority", 1)) != 0}
        st = sync.load_state()
        synced = set((st.get("synced") or {}).keys())
        for t in torrents:
            t["_synced"] = t["hash"] in synced or "synced" in sync.tags_of(t)
        _seedbox_cache.update(t=now, torrents=torrents, files=files, error="")
    except Exception as e:  # noqa: BLE001 — the view still shows local progress
        _seedbox_cache.update(t=now, error=f"{type(e).__name__}: {str(e)[:120]}")
    return _seedbox_cache


# =============================================================
# 📊 one snapshot
# =============================================================
def snapshot() -> dict:
    """Blocking. Everything the screen needs."""
    now = time.time()
    transfers = running_transfers()
    info = seedbox_info([t["name"] for t in transfers])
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
        if t.get("_name") in copying or t.get("_synced"):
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
    lines = [f"📤 <b>Seedbox → Pi</b> · {time.strftime('%H:%M:%S', time.localtime(snap['at']))}"]
    trs = snap["transfers"]
    if not trs:
        lines += ["", "😴 Nothing is being copied right now. The sync checks the seedbox every 10 minutes."]
    for tr in trs:
        pct = tr["done"] / tr["total"] * 100 if tr["total"] else 0
        head = f"\n📤 <b>{html.escape(_shown(tr['name'])[:70])}</b>"
        spd = f" · ⚡ {_gb(tr['rate'])}/s" if tr.get("rate") else ""
        left = (f" · ⏳ {_dur((tr['total'] - tr['done']) / tr['rate'])} left"
                if tr.get("rate") and tr["total"] > tr["done"] else "")
        lines += [head, f"<code>{_bar(tr['done'], tr['total'], 12)}</code> <b>{pct:.0f}%</b> · "
                        f"{_gb(tr['done'])} of {_gb(tr['total'])}{spd}{left}"]
        files = tr["files"]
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
        lines += ["", f"⬇️ <b>Still downloading on the seedbox</b> ({len(snap['downloading'])})"]
        for d in snap["downloading"][:8]:
            eta = f" · ⏳ {_dur(d['eta'])}" if 0 < d["eta"] < 8640000 else ""
            lines.append(f"  • {html.escape(_shown(d['name'])[:55])} · {d['progress'] * 100:.0f}%{eta}")
    if snap.get("error"):
        lines += ["", f"<i>⚠️ Seedbox not reachable ({html.escape(snap['error'])}): sizes are the Pi's own.</i>"]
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
    app.add_handler(CommandHandler(["uploads", "seedboxcopy"], uploads_cmd))
    print(f"✅ /uploads registered  (seedbox → Pi copies, live per file · "
          f"seedbox.env {'found' if os.path.exists(SEEDBOX_ENV) else 'missing'})")
