"""
📂 Library sort: downloads that didn't come from the bot land where Plex and Jellyfin look
=================================================================
The bot saves its own torrents straight into the library (QBIT_MOVIES_PATH /
QBIT_SHOWS_PATH → /storage/movies, /storage/shows). A torrent added any other
way (qBittorrent's web UI, a .torrent file, another app) goes to qBittorrent's
default folder, /downloads = /mnt/HDD/downloads on the Pi. Plex and Jellyfin
don't mount that folder, so those videos never show up and can't be played.

Every LIBRARY_SORT_INTERVAL seconds this job asks qBittorrent for its torrents
(one API call) and, for each one that

  • holds a video (the biggest file ≥ LIBRARY_SORT_MIN_MB, in VIDEO_EXTS),
  • is saved outside the library and outside LIBRARY_SORT_KEEP_PATHS,
  • wasn't added by the bot, isn't Sonarr's/Radarr's (they import their own),
    and isn't tagged LIBRARY_SORT_SKIP_TAG,

asks qBittorrent to move it (setLocation, so it keeps seeding) into Movies or
Shows, guessed from the name (S01E02 / "Season 1" = show). It acts once per
torrent: one moved back by hand stays where it is. Moves start as soon as the
file list is known, so what is still downloading goes straight to the pool and
nothing big is copied later. That's safe because the bot keeps qBittorrent's
.!qB extension for unfinished files on (brokenfiles.py, BROKEN_QBIT_EXT=1), so
Plex and Jellyfin don't see a half-downloaded file. With BROKEN_QBIT_EXT=0 a
torrent is moved only once it's complete. Once a moved torrent is complete, the bot asks
Plex to scan its folder. The owner gets one message per round with a button to
switch Movies ↔ Shows if the guess was wrong.

Light on CPU: one torrents/info call per round, a files call only for new
candidates, no disk scans. At most LIBRARY_SORT_MAX moves per round.

Env
  LIBRARY_SORT                  1 (default) / 0 = off
  LIBRARY_SORT_INTERVAL         seconds between rounds (600)
  LIBRARY_SORT_MIN_MB           smallest video that counts (50)
  LIBRARY_SORT_MAX              moves per round (5)
  LIBRARY_SORT_SKIP_CATEGORIES  qBittorrent categories left alone
                                (radarr,tv-sonarr,sonarr,lidarr,readarr,whisparr)
  LIBRARY_SORT_KEEP_PATHS       save paths left alone, comma separated (/storage)
  LIBRARY_SORT_SKIP_TAG         tag a torrent with this to leave it alone (no-library)

Command: /librarysort (owner) shows what it did and can run a round now.
Callback prefix "ls:"  ls:run · ls:sw:<h16>
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import shutil
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

import statefile
import torrent2 as torrent


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)) or default)
    except ValueError:
        return default


def _csv(value: str) -> list[str]:
    return [p.strip() for p in (value or "").split(",") if p.strip()]


ENABLED = _env("LIBRARY_SORT", "1") not in ("0", "false", "no", "off")
INTERVAL = max(60, _int("LIBRARY_SORT_INTERVAL", 600))
MIN_BYTES = max(0, _int("LIBRARY_SORT_MIN_MB", 50)) * 1024 * 1024
MAX_PER_ROUND = max(1, _int("LIBRARY_SORT_MAX", 5))
SKIP_CATEGORIES = {c.casefold() for c in _csv(
    _env("LIBRARY_SORT_SKIP_CATEGORIES", "radarr,tv-sonarr,sonarr,lidarr,readarr,whisparr"))}
KEEP_PATHS = _csv(_env("LIBRARY_SORT_KEEP_PATHS", "/storage"))
SKIP_TAG = _env("LIBRARY_SORT_SKIP_TAG", "no-library")
# Without the .!qB extension an unfinished file in the library is a full-size file that is
# still empty in places, and Plex/Jellyfin fail on it ("EBML header parsing failed").
WAIT_FOR_COMPLETE = _env("BROKEN_QBIT_EXT", "1") in ("0", "false", "no", "off")
OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
QBIT_CONTAINER = _env("QBIT_CONTAINER", "qbittorrent")
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "library_sort_state.json")

VIDEO_EXTS = (".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".webm", ".mpg", ".mpeg")
# No file list yet, or qBittorrent is busy with the files: try again next round.
_NOT_READY = {"metaDL", "forcedMetaDL", "checkingDL", "checkingUP", "checkingResumeData",
              "moving", "missingFiles", "error", "allocating"}
_SEASON_RE = re.compile(r"\bs\d{1,2}(?!\d)|\bseason[ ._-]*\d|\bcomplete[ ._-]*series\b", re.I)
_KEEP_HANDLED = 500
_FREE_MARGIN = 2 * 1024 ** 3


# ---------------------------------------------------------------- pure logic (tested)
def _norm(p: str) -> str:
    return (p or "").rstrip("/") or "/"


def _under(path: str, root: str) -> bool:
    path, root = _norm(path), _norm(root)
    return root == "/" or path == root or path.startswith(root + "/")


def library_roots() -> list[str]:
    roots = [torrent.QBIT_MOVIES_PATH, torrent.QBIT_SHOWS_PATH,
             getattr(torrent, "QBIT_AUDIOBOOKS_PATH", "")] + KEEP_PATHS
    return [r for r in roots if r]


def in_library(save_path: str) -> bool:
    return any(_under(save_path, r) for r in library_roots())


def _tags(t: dict) -> set[str]:
    return {x.strip() for x in (t.get("tags") or "").split(",") if x.strip()}


def is_bot(t: dict) -> bool:
    cat = (t.get("category") or "").strip()
    if torrent.QBIT_CATEGORY and cat == torrent.QBIT_CATEGORY:
        return True
    return bool(torrent.QBIT_TAG) and torrent.QBIT_TAG in _tags(t)


def skip_reason(t: dict, handled: dict) -> str:
    """'' when the torrent may be moved, else why not (cheap: no file list needed)."""
    if t.get("hash") in handled:
        return "already handled"
    if is_bot(t):
        return "added by the bot"
    cat = (t.get("category") or "").strip()
    if cat.casefold() in SKIP_CATEGORIES:
        return f"category {cat} (Sonarr/Radarr import it)"
    if SKIP_TAG and SKIP_TAG in _tags(t):
        return f"tagged {SKIP_TAG}"
    if in_library(t.get("save_path") or ""):
        return "already in the library"
    if (t.get("state") or "") in _NOT_READY:
        return "not ready"
    if WAIT_FOR_COMPLETE and float(t.get("progress") or 0) < 1:
        return "still downloading"
    return ""


def videos(files: list[dict]) -> list[dict]:
    """Video files big enough to count (samples and trailers left out)."""
    return [f for f in files
            if (f.get("name") or "").lower().endswith(VIDEO_EXTS) and int(f.get("size") or 0) >= MIN_BYTES]


def kind_of(name: str, vids: list[dict]) -> str:
    """'show' or 'movie', guessed from the torrent and file names."""
    if torrent._EP_TAG_RE.search(name or "") or _SEASON_RE.search(name or ""):
        return "show"
    tagged = [f for f in vids if torrent._EP_TAG_RE.search(os.path.basename(f.get("name") or ""))]
    return "show" if len(tagged) >= 2 or (vids and len(tagged) == len(vids)) else "movie"


def target_for(kind: str) -> str:
    return torrent.QBIT_SHOWS_PATH if kind == "show" else torrent.QBIT_MOVIES_PATH


def _host(qbit_path: str) -> str:
    """Host path of a qBittorrent path. The library links /movies_downloads and
    /shows_downloads point into /storage (qbittorrent/custom-cont-init.d), and
    /storage is bound at the same path; other paths are returned as they are."""
    p = _norm(qbit_path)
    for link, pool in ((torrent.QBIT_MOVIES_PATH, "/storage/movies"),
                       (torrent.QBIT_SHOWS_PATH, "/storage/shows")):
        if _under(p, link):
            return pool + p[len(_norm(link)):]
    return p


def room_for(t: dict, target: str) -> bool:
    """Enough free space at the target (only checked where the bot sees the drives)."""
    import media_host
    if media_host.on_media(QBIT_CONTAINER):
        return True
    host = _host(target)
    if not os.path.isdir(host):
        return True
    try:
        need = int(t.get("size") or t.get("total_size") or 0)
        return shutil.disk_usage(host).free >= need + _FREE_MARGIN
    except OSError:
        return True


# ---------------------------------------------------------------- state
def load_state() -> dict:
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
        if isinstance(st, dict):
            st.setdefault("handled", {})
            return st
    except (OSError, ValueError):
        pass
    return {"handled": {}}


def save_state(st: dict) -> None:
    handled = st.get("handled") or {}
    if len(handled) > _KEEP_HANDLED:
        keep = sorted(handled.items(), key=lambda kv: kv[1].get("at", 0))[-_KEEP_HANDLED:]
        st["handled"] = dict(keep)
    statefile.write_json(STATE_FILE, st, indent=1)   # only when it changed


# ---------------------------------------------------------------- one round
def sort_round(qb=None, state: dict | None = None) -> dict:
    """Blocking. Move new candidates, scan finished moves. Returns
    {"moved": [entry], "scanned": [name], "skipped": [(name, why)], "errors": [str]}."""
    qb = qb or torrent._get_qbit()
    st = state if state is not None else load_state()
    handled = st.setdefault("handled", {})
    out = {"moved": [], "scanned": [], "skipped": [], "errors": []}
    torrents = qb.downloads(category="")
    by_hash = {t.get("hash"): t for t in torrents}

    for t in torrents:
        if len(out["moved"]) >= MAX_PER_ROUND:
            break
        why = skip_reason(t, handled)
        if why:
            continue
        h, name = t.get("hash"), t.get("name") or "?"
        try:
            vids = videos(qb.files(h))
        except Exception as e:  # noqa: BLE001
            out["errors"].append(f"{name}: {e}")
            continue
        if not vids:
            handled[h] = {"name": name, "at": time.time(), "action": "no video"}
            continue
        kind = kind_of(name, vids)
        target = target_for(kind)
        old_path = t.get("save_path") or ""
        if not room_for(t, target):
            out["skipped"].append((name, "not enough free space in the library"))
            continue
        try:
            qb.set_location([h], target)
        except Exception as e:  # noqa: BLE001
            out["errors"].append(f"{name}: {e}")
            continue
        entry = {"name": name, "at": time.time(), "action": "moved", "kind": kind,
                 "from": old_path, "to": target, "scanned": False}
        handled[h] = entry
        out["moved"].append(dict(entry, hash=h))
        print(f"[library-sort] {name!r}: {old_path} → {target} ({kind})")

    # Moved and finished: have Plex look at the folder once. Torrents moved in this
    # round wait for the next one (the list above was read before the move).
    just_moved = {m["hash"] for m in out["moved"]}
    for h, e in handled.items():
        if e.get("action") != "moved" or e.get("scanned") or h in just_moved:
            continue
        t = by_hash.get(h)
        if t is None:
            e["scanned"] = True          # removed from qBittorrent meanwhile
            continue
        if float(t.get("progress") or 0) < 1 or (t.get("state") or "") in _NOT_READY \
                or not _under(t.get("save_path") or "", e.get("to") or ""):
            continue
        content = t.get("content_path") or ""
        if not _under(content, e.get("to") or ""):
            continue
        folder = _host(content)
        if folder.lower().endswith(VIDEO_EXTS):
            folder = os.path.dirname(folder)
        e["scanned"] = True
        try:
            import mediamounts
            if mediamounts.PLEX_TOKEN:
                ok, how = mediamounts.scan_host_path(folder)
                print(f"[library-sort] plex scan {folder}: {'ok' if ok else 'skipped'} ({how})")
            out["scanned"].append(e.get("name") or "?")
        except Exception as ex:  # noqa: BLE001
            print(f"[library-sort] plex scan failed: {ex!r}")
    if state is None:
        save_state(st)
    return out


def switch(h16: str, qb=None) -> tuple[bool, str]:
    """Blocking. Move a sorted torrent to the other library (Movies ↔ Shows)."""
    st = load_state()
    hits = [(h, e) for h, e in st["handled"].items() if h.startswith(h16) and e.get("action") == "moved"]
    if not hits:
        return False, "That download isn't in my list any more."
    h, e = hits[0]
    kind = "movie" if e.get("kind") == "show" else "show"
    target = target_for(kind)
    (qb or torrent._get_qbit()).set_location([h], target)
    e.update(kind=kind, to=target, scanned=False, at=time.time())
    save_state(st)
    return True, f"Moved <b>{html.escape(e.get('name') or '?')}</b> to {_label(kind)}."


# ---------------------------------------------------------------- Telegram
def _label(kind: str) -> str:
    return "📺 Shows" if kind == "show" else "🎬 Movies"


def report(res: dict) -> tuple[str, InlineKeyboardMarkup | None]:
    lines = ["📂 <b>Moved into your library</b>",
             "<i>These came from outside the bot and sat where Plex and Jellyfin can't see them.</i>", ""]
    rows = []
    for i, m in enumerate(res["moved"], 1):
        lines.append(f"<b>{i}.</b> {_label(m['kind'])}: {html.escape(m['name'][:70])}")
        other = "movie" if m["kind"] == "show" else "show"
        rows.append([InlineKeyboardButton(f"#{i} is a {'show' if other == 'show' else 'movie'} → {_label(other)}",
                                          callback_data=f"ls:sw:{m['hash'][:16]}")])
    for name, why in res["skipped"][:5]:
        lines.append(f"⚠️ {html.escape(name[:60])}: {html.escape(why)}")
    lines += ["", "<i>Plex picks them up when they finish. Tag a torrent "
                  f"<code>{html.escape(SKIP_TAG)}</code> in qBittorrent to keep it out.</i>"]
    return "\n".join(lines), (InlineKeyboardMarkup(rows) if rows else None)


async def _job(context: ContextTypes.DEFAULT_TYPE) -> None:
    if not torrent.qbit_is_configured() or torrent.pi_qbit_parked():
        return            # not set up, or off on purpose (/schedule): no torrents to sort
    try:
        res = await asyncio.to_thread(sort_round)
    except Exception as e:  # noqa: BLE001 — qBittorrent down: try next round
        print(f"[library-sort] round failed: {e!r}")
        return
    for err in res["errors"]:
        print(f"[library-sort] {err}")
    if (res["moved"] or res["skipped"]) and OWNER_ID:
        text, kb = report(res)
        try:
            await context.bot.send_message(OWNER_ID, text, parse_mode="HTML", reply_markup=kb)
        except TelegramError as e:
            print(f"[library-sort] message failed: {e}")


# Offsite box only: nothing lands in a default folder on the Pi, so there is nothing to sort.
OFFSITE_ONLY_TEXT = ("📂 <b>Library sort</b>\n\nNot needed with the offsite box: its sync puts each download "
                     "into Movies or Shows by its category.")


def status_text() -> str:
    st = load_state()
    moved = sorted((e for e in st["handled"].values() if e.get("action") == "moved"),
                   key=lambda e: -e.get("at", 0))[:8]
    lines = ["📂 <b>Library sort</b>",
             f"{'🟢 on' if ENABLED else '⚪ off (LIBRARY_SORT=0)'} · every {INTERVAL // 60} min",
             "<i>Videos added outside the bot are moved from qBittorrent's default folder "
             "into Movies or Shows, so Plex and Jellyfin can play them.</i>", ""]
    if moved:
        lines.append("<b>Last moved</b>")
        lines += [f"• {_label(e.get('kind', 'movie'))}: {html.escape((e.get('name') or '?')[:60])}" for e in moved]
    else:
        lines.append("Nothing moved yet.")
    return "\n".join(lines)


def _kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Check now", callback_data="ls:run")]])


def _owner(update: Update) -> bool:
    return not OWNER_ID or (update.effective_user and update.effective_user.id == OWNER_ID)


async def librarysort_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _owner(update):
        return
    if torrent.offsite_only():
        await update.effective_message.reply_text(OFFSITE_ONLY_TEXT, parse_mode="HTML")
        return
    await update.effective_message.reply_text(status_text(), parse_mode="HTML", reply_markup=_kb())


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _owner(update):
        await q.answer("Owner only")
        return
    await q.answer()
    data = q.data or ""
    if torrent.offsite_only():      # a button on an older message
        await q.message.reply_text(OFFSITE_ONLY_TEXT, parse_mode="HTML")
        return
    if data.startswith("ls:sw:"):
        try:
            ok, msg = await asyncio.to_thread(switch, data[6:])
        except Exception as e:  # noqa: BLE001
            ok, msg = False, f"Move failed: <code>{html.escape(str(e)[:150])}</code>"
        await q.message.reply_text(("✅ " if ok else "⚠️ ") + msg, parse_mode="HTML")
        return
    if data == "ls:run":
        if not torrent.qbit_is_configured():
            await q.message.reply_text("⚠️ qBittorrent isn't configured (QBIT_URL / QBIT_USER / QBIT_PASS).")
            return
        try:
            res = await asyncio.to_thread(sort_round)
        except Exception as e:  # noqa: BLE001
            await q.message.reply_text(f"⚠️ Couldn't reach qBittorrent: <code>{html.escape(str(e)[:150])}</code>",
                                       parse_mode="HTML")
            return
        if res["moved"] or res["skipped"]:
            text, kb = report(res)
            await q.message.reply_text(text, parse_mode="HTML", reply_markup=kb)
        else:
            await q.message.reply_text("✅ Nothing to move: every video download is already in the library.")


def register(app) -> None:
    app.add_handler(CommandHandler("librarysort", librarysort_cmd))
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^ls:"))
    if ENABLED and app.job_queue:
        app.job_queue.run_repeating(_job, interval=INTERVAL, first=90, name="library_sort")
    print(f"✅ Library sort registered  (/librarysort · {'every ' + str(INTERVAL) + 's' if ENABLED else 'off'})")
