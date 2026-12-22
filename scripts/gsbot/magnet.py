"""
🧲 Magnet links → qBittorrent

Paste a magnet link in the chat (or send /magnet <link>) and the bot asks
where it goes (movie / show / audiobook / default folder), then adds it to
qBittorrent through torrent2's verified add and reports what qBittorrent says.

  • Several magnets in one message → all of them go to the same place.
  • A magnet that already lists its own trackers is sent as-is (it may be from
    a private tracker); a bare magnet gets the public trackers torrent2 adds
    to Jackett magnets, so it doesn't sit on "fetching metadata".
  • Owner-only when TELEGRAM_ALLOWED_USER_ID is set.

Callback prefix "mg:"
"""
from __future__ import annotations

import html
import os
import re
import secrets
import urllib.parse

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

import torrent2 as torrent

OWNER_ID = int((os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "0").strip() or "0")
PENDING_KEY = "mg_pending"
MAX_MAGNETS = 20          # per message
MAX_PENDING = 8

# A magnet runs until whitespace or a character that can't be in a URL we'd accept.
_MAGNET_RE = re.compile(r"magnet:\?[^\s<>\"']+", re.IGNORECASE)
_DETECT_RE = re.compile(r"magnet:\?\S*xt=urn:bt(?:ih|mh):", re.IGNORECASE)
MAX_REPORT = 3900         # Telegram caps a message at 4096 characters

DESTINATIONS = {
    "movie": "🎬 Movie",
    "show": "📺 Show",
    "audiobook": "🎧 Audiobook",
    "other": "📁 Default folder",
}


# =============================================================
# Parsing (pure, tested)
# =============================================================
def scan_magnets(text: str) -> tuple[list[str], int, int]:
    """(magnets to add, how many were left out past MAX_MAGNETS, how many pure v2 links).

    Only magnets with a v1 hash (urn:btih:) are accepted: torrent2 checks
    duplicates and confirms the add by that hash. Hybrid v1+v2 magnets have one."""
    out, seen, v2_only = [], set(), 0
    for m in _MAGNET_RE.findall(text or ""):
        m = "magnet:?" + m.rstrip(".,;)]}>")[len("magnet:?"):]   # MAGNET:? → magnet:?
        xts = [v.lower() for v in urllib.parse.parse_qs(m[len("magnet:?"):]).get("xt", [])]
        ih = torrent.magnet_infohash(m) if any(v.startswith("urn:btih:") for v in xts) else ""
        if not ih:
            v2_only += any(v.startswith("urn:btmh:") for v in xts)
            continue
        if ih in seen:
            continue
        seen.add(ih)
        out.append(m)
    return out[:MAX_MAGNETS], max(0, len(out) - MAX_MAGNETS), v2_only


def parse_magnets(text: str) -> list[str]:
    """Every distinct magnet link (with a v1 BitTorrent hash) in text, in order."""
    return scan_magnets(text)[0]


def fit_report(lines: list[str], limit: int = MAX_REPORT) -> str:
    """Join result lines, dropping the tail (with a count) if it won't fit one message."""
    out, used = [], 0
    for i, line in enumerate(lines):
        if used + len(line) + 1 > limit - 40:
            out.append(f"…and {len(lines) - i} more (see 📥 Downloads)")
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out)


def magnet_name(magnet: str) -> str:
    """The display name (dn=) of a magnet, else a short hash."""
    params = urllib.parse.parse_qs(magnet[len("magnet:?"):])
    dn = (params.get("dn") or [""])[0].strip()
    if dn:
        return dn
    ih = torrent.magnet_infohash(magnet)
    return f"magnet {ih[:12]}…" if ih else "magnet link"


def has_trackers(magnet: str) -> bool:
    params = urllib.parse.parse_qs(magnet[len("magnet:?"):])
    return bool(params.get("tr"))


# =============================================================
# Telegram
# =============================================================
def _is_allowed(update: Update) -> bool:
    u = update.effective_user
    return not OWNER_ID or (u is not None and u.id == OWNER_ID)


def _keyboard(pid: str) -> InlineKeyboardMarkup:
    b = lambda k: InlineKeyboardButton(DESTINATIONS[k], callback_data=f"mg:{pid}:{k}")
    return InlineKeyboardMarkup([
        [b("movie"), b("show")],
        [b("audiobook"), b("other")],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"mg:{pid}:x")],
    ])


def _names_block(magnets: list[str]) -> str:
    lines = [f"• {html.escape(magnet_name(m)[:90])}" for m in magnets[:10]]
    if len(magnets) > 10:
        lines.append(f"• …and {len(magnets) - 10} more")
    return "\n".join(lines)


def _skipped_note(left_out: int, v2_only: int) -> str:
    notes = []
    if left_out:
        notes.append(f"⚠️ Only the first {MAX_MAGNETS} are used; {left_out} more were left out. "
                     "Send those in another message.")
    if v2_only:
        notes.append(f"⚠️ Skipped {v2_only} BitTorrent v2-only link(s) (no <code>btih</code> hash); "
                     "those aren't supported.")
    return ("\n\n" + "\n".join(notes)) if notes else ""


async def _offer(update: Update, context: ContextTypes.DEFAULT_TYPE, magnets: list[str],
                 note: str = "") -> None:
    pending = context.user_data.setdefault(PENDING_KEY, {})
    pid = secrets.token_hex(4)
    pending[pid] = magnets
    for k in list(pending)[:-MAX_PENDING]:
        pending.pop(k, None)
    n = len(magnets)
    title = "🧲 <b>Magnet link</b>" if n == 1 else f"🧲 <b>{n} magnet links</b>"
    await update.message.reply_text(
        f"{title}\n{_names_block(magnets)}{note}\n\nWhere should {'it' if n == 1 else 'they'} go?",
        parse_mode="HTML", reply_markup=_keyboard(pid))


async def magnet_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        await update.message.reply_text("🔒 /magnet is owner-only.")
        return
    magnets, left_out, v2_only = scan_magnets(update.message.text or "")
    if not magnets:
        await update.message.reply_text(
            "Usage: <code>/magnet magnet:?xt=urn:btih:…</code>\n"
            "Or just paste a magnet link in the chat." + _skipped_note(0, v2_only), parse_mode="HTML")
        return
    await _offer(update, context, magnets, _skipped_note(left_out, v2_only))


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A pasted magnet link wins over every other text handler (menu prompt, AI chats)."""
    if not _is_allowed(update):
        return
    magnets, left_out, v2_only = scan_magnets(update.message.text or "")
    if not magnets and not v2_only:
        return
    context.user_data.pop("mn_wait", None)   # an open menu prompt doesn't get the magnet
    if not magnets:
        await update.message.reply_text(_skipped_note(0, v2_only).strip(), parse_mode="HTML")
    else:
        await _offer(update, context, magnets, _skipped_note(left_out, v2_only))
    raise ApplicationHandlerStop


def _result_line(name: str, res: dict) -> str:
    name = html.escape(name[:80])
    if res.get("ok"):
        if res.get("duplicate"):
            return f"♻️ {name}\n   already in qBittorrent ({html.escape(res.get('state_text') or '')})"
        return f"✅ {name}\n   {html.escape(res.get('state_text') or 'added')}"
    return f"❌ {name}\n   {html.escape((res.get('error') or 'unknown error')[:200])}"


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    parts = (q.data or "").split(":")
    if len(parts) != 3:
        await q.answer()
        return
    _, pid, dest = parts
    if not _is_allowed(update):
        await q.answer("Owner only", show_alert=True)
        return
    magnets = context.user_data.get(PENDING_KEY, {}).pop(pid, None)
    if not magnets:
        await q.answer("This one expired. Paste the magnet again.", show_alert=True)
        return
    if dest == "x":
        await q.answer("Cancelled")
        await q.edit_message_text("❌ Magnet cancelled.")
        return
    if dest not in DESTINATIONS:
        await q.answer()
        return
    if not torrent.qbit_is_configured():
        await q.answer()
        await q.edit_message_text("⚠️ qBittorrent isn't configured (QBIT_URL / QBIT_USER / QBIT_PASS).")
        return

    await q.answer("Sending to qBittorrent…")
    save_path = torrent._save_path_for_media(None if dest == "other" else dest)
    where = f"{DESTINATIONS[dest]}" + (f" → <code>{html.escape(save_path)}</code>" if save_path else "")
    await q.edit_message_text(f"⏳ Sending {len(magnets)} to qBittorrent ({where})…", parse_mode="HTML")

    lines = []
    for m in magnets:
        name = magnet_name(m)
        try:
            # A magnet with its own trackers may be private: don't add public trackers to it.
            res = await torrent.qbit_add_verified_async(
                {"magnet": m, "title": name, "private": has_trackers(m)}, save_path=save_path)
        except Exception as e:
            print(f"[magnet] add failed: {e!r}")
            res = {"ok": False, "error": str(e)}
        print(f"[magnet] {name[:60]!r} → {'ok' if res.get('ok') else 'failed'} "
              f"({res.get('method') or res.get('error')})")
        lines.append(_result_line(name, res))

    await q.edit_message_text(
        f"🧲 <b>qBittorrent</b> ({where})\n\n" + fit_report(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📥 Downloads", callback_data="dv:run")]]))


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^mg:"), group=0)
    app.add_handler(CommandHandler("magnet", magnet_command))
    # Group -6: before the menu prompt (-3), AI / Claude chats (-1 … -5) and the catch-all.
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.Regex(_DETECT_RE),
                                   on_text), group=-6)
    print("✅ Magnet module registered  (/magnet, or paste a magnet link)")
