"""
🧭 menu.py — every slash command as a button  (/menu, /start)
=================================================================
The home screen groups all of the bot's commands into sections. Tapping a
button runs the real command, exactly as if you had typed it (the same
handler, the same checks). Commands that need text (/dl <name>, /ai <question>,
/claude <task>…) ask you to type it, and your next message is used.

Also:
  ⭐ Recent         the last commands you ran from the menu, on the home screen
  "/" list         Telegram's command list (the "/" button) is filled with every
                   command and a short description
  bottom keyboard  🏠 Menu · 🔍 Download · 📥 Downloads · 📡 Status · 🛡 VPN · 🩺 Diagnose
  🧰 More tools     🍓 Pi health tools used now and then (MORE_TOOLS); TYPED_ONLY commands
                   keep a "/" list entry but no button (Status or Docker shows the same)

Adding a command to the menu: add one line to SECTIONS below.
Buttons of a feature switched off in 🎛 Features (features.py) are left out of every screen and
of the "/" list.

Callback prefix "mn:"
"""
from __future__ import annotations

import os
import time

from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup,
                      KeyboardButton, ReplyKeyboardMarkup, Update)
from telegram.error import TelegramError
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, ContextTypes,
                          MessageHandler, filters)

import features
import freezeguard

OWNER_ID = int((os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "0").strip() or "0")
WAIT_SECONDS = 300       # how long a "type the name" prompt stays open
RECENT_MAX = 4

# (id, button label, command, preset args, prompt when it needs text, "/" list description)
#  - prompt None  → runs right away
#  - prompt "…?"  → asks you to type, then runs "/command <your text>"
#  - prompt with "|optional" → also offers a "run without text" button
SECTIONS = [
    ("dl", "⬇️ Get media", [
        ("dl",   "🔍 Movie / show",   "dl", "", "What should I search for? (e.g. <code>dune part two</code> or <code>ted lasso</code>)",
         "search and download (pick a season for shows)"),
        ("ab",   "🎧 Audiobook",      "ab", "", "Which audiobook? (title or author)", "audiobook search"),
        ("mag",  "🧲 Magnet link",    "magnet", "", "Paste the magnet link (<code>magnet:?xt=…</code>)", "add a magnet link (or just paste it)"),
        ("disc", "🧭 Discover",       "discover", "", None, "new and trending titles by genre, auto-download"),
        ("ton",  "🍿 Something to watch", "tonight", "", None, "pick a vibe, get highly rated picks"),
        ("pwl",  "📌 Plex watchlist", "plexwl", "", None, "your Plex watchlist downloads itself"),
        ("dls",  "📥 Downloads",      "downloads", "", None, "Pi + offsite box downloads, Sonarr/Radarr grabs"),
        ("upl",  "📤 Offsite box copies", "uploads", "", None, "what's coming from the offsite box, per file, live"),
        ("ren",  "✏️ Rename",         "rename", "", None, "episode naming, auto-rename"),
        ("trk",  "🔐 Trackers",       "trackers", "", None, "private indexer logins"),
        ("fl",   "🆓 PX freeleech",   "freeleech", "", None, "PrivIndex freeleech: no ratio hit"),
        ("hnt",  "🏹 Freeleech hunt", "hunt", "", None, "popular PX freeleech to seed: free upload"),
        ("rto",  "📊 Tracker ratio",  "ratio", "", None, "your private indexer ratio: account + offsite box"),
        ("trt",  "🧪 Test search",    "trtest", "", None, "check Jackett, qBittorrent, offsite box"),
    ]),
    ("tv", "📺 Watch", [
        ("wl",   "🔭 Followed shows", "watchlist", "", None, "shows you follow"),
        ("fol",  "➕ Follow a show",  "follow", "", "Which show should I follow?", "get new episodes automatically"),
        ("unf",  "➖ Unfollow",       "unfollow", "", "Which show should I stop following?", "stop following a show"),
        ("chk",  "🔄 Check episodes", "checknow", "", None, "look for new episodes now"),
        ("str",  "🎬 Who's watching", "stream", "", None, "who watches Plex/Jellyfin, how, upload used"),
        ("plx",  "🧩 Media check",    "mediacheck", "", None, "Plex or Jellyfin not showing new files?"),
        ("wsy",  "🔁 Sync watched",   "watchsync", "", None, "copy watched + resume points Plex ⇄ Jellyfin now"),
        ("lsrt", "📂 Library sort",   "librarysort", "", None, "downloads from outside the bot into Plex/Jellyfin"),
        ("brk",  "🩹 Broken files",   "brokenfiles", "", None, "videos Plex/Jellyfin can't read"),
        ("cln",  "🧹 Clean-up",       "clean", "", None, "duplicates, junk, public offsite box torrents"),
        ("avp",  "🎯 My system",      "avprofile", "", None, "your TV + sound system"),
        ("avs",  "🎛 AV setup (AI)",  "avsetup", "", None, "AI interview about your gear"),
    ]),
    ("net", "🛡 VPN & network", [
        ("vpn",  "🛡 VPN status",     "vpn", "", None, "VPN for downloads: status, country, reconnect"),
        ("vpnc", "🌍 VPN country",    "vpn", "", "Which country? (e.g. <code>germany</code>, <code>uk</code>, <code>australia</code>)", None),
        ("dns",  "🧱 Pi-hole (DNS)",  "dns", "", None, "Pi-hole: answers, blocking on, lists fresh"),
        ("spd",  "📶 Speed test",     "speedtest", "", None, "internet speed, straight and through the VPN"),
        ("spdd", "📱 Device speed test", "speedtest", "device", None, None),
        ("spds", "☁️ Offsite box speed test", "speedtest", "offsite", None, None),
    ]),
    ("pi", "🍓 Pi health", [
        ("sts",  "📡 Status",         "status", "", None, "snapshot: drives, temperatures, is every service up"),
        ("dk",   "🐳 Docker",         "docker", "", None, "every container: its log, errors, restart"),
        ("diag", "🩺 Diagnose",       "diag", "", None, "missing drives, stopped containers, why"),
        ("fix",  "🛠 Fix & update",   "fix", "", None, "Hermes check, errors, log, restart, rollback"),
        ("bug",  "🐞 Report a bug",   "fix", "", "What broke?", None),
        ("old",  "🧰 More tools…",    None, "", None, None),   # MORE_TOOLS below
    ]),
    ("ai", "🤖 Local AI & Hermes", [
        ("ai",   "🧠 Ask local AI",   "ai", "", "Your question?", "free local AI on your PC"),
        ("aic",  "💬 Local AI chat",  "ai", "", None, None),
        ("ais",  "💻 Local AI status", "ai", "status", None, None),
        ("aiw",  "⏰ Wake the PC",     "ai", "wake", None, None),
        ("hm",   "🛠 Hermes: fix a problem", "hermes", "", "What's wrong? (e.g. <code>Plex doesn't see new episodes</code>)", "IT agent on your PC, asks before fixing"),
        ("hmc",  "💬 Hermes chat",    "hermes", "", None, None),
        ("hmj",  "🧾 Hermes jobs",    "hermes", "jobs", None, "what Hermes is working on: stop, add a note, retry"),
        ("hms",  "📶 Hermes status",  "hermes", "status", None, None),
        ("hmi",  "🔧 Hermes: improve code", "hermes", "improve", None, "find one small security or UI fix, file it after your OK"),
        ("pc",   "💻 PC power & OS",  "pc", "", None, "PC status, switch OS, restart, shut down"),
        ("ext",  "🚪 Exit AI chat",   "exit", "", None, "leave /ai or /hermes chat mode"),
    ]),
    ("cc", "🟠 Claude & Codex", [
        ("cl",   "🟠 Claude: do a task", "claude", "", "What should Claude do on the Pi?", "Claude Code on the Pi"),
        ("clt",  "💬 Claude chat on/off", "claude", "", None, None),
        ("cls",  "📋 Claude status",  "claude", "status", None, None),
        ("btw",  "❔ Side question",   "btw", "", "Your side question for Claude?", "ask while Claude works"),
        ("co",   "🟢 Codex: do a task", "codex", "", "What should Codex do on the Pi?", "OpenAI Codex on the Pi"),
        ("cot",  "💬 Codex chat on/off", "codex", "", None, None),
        ("cos",  "📋 Codex status",   "codex", "status", None, None),
        ("use",  "📊 AI usage",       "usage", "", None, "Claude + Codex usage and plan limits"),
    ]),
    ("al", "🔔 Alerts & help", [
        ("alr",  "🔔 Alerts",         "alerts", "", None, "every alert: on/off, last fired, history"),
        ("snz",  "⏸ Snooze",          "snooze", "", None, "pause alerts"),
        ("rec",  "📜 Recent alerts",  "recent", "", None, "last alerts"),
        ("hlp",  "❓ Help",            "help", "", None, "all commands"),
        ("dmo",  "🎭 Demo mode",       "demo", "", None, "show the bot with made-up data"),
    ]),
]
# 🍓 Pi health → 🧰 More tools: used now and then
MORE_TOOLS = [
    ("top",  "🔥 Top processes",  "top", "", None, "what uses CPU/RAM"),
    ("new",  "📰 What's new",     "whatsnew", "", None, "what the last update brought"),
    ("upd",  "🛟 Container updates", "updates", "", None, "safe updates: what was updated or rolled back"),
    ("sch",  "⏰ Schedule",       "schedule", "", None, "part-time containers: when they run"),
    ("key",  "🔑 Keys",           "keys", "", None, "API keys, tokens, SSH keys: status, age (no values)"),
    ("apl",  "📒 API logs",       "apilogs", "", None, "API calls per service, errors"),
    ("ghr",  "🏃 GitHub runners", "ghr", "", None, "self-hosted CI runners: online, last run, logs"),
    ("upk",  "🌐 Uplink",         "uplink", "", None, "router, internet, tunnel: state now and past incidents"),
    ("ftr",  "🎛 Features",       "features", "", None, "switch bot parts and CI settings on/off"),
    ("stp",  "🔐 Root steps",     "steps", "", None, "sudo steps a merge needs: run with one tap"),
]
# typed commands with no button: 📡 Status or 🐳 Docker already shows what they show
TYPED_ONLY = [
    ("svc",  "🚦 Services",       "services", "", None, "is every service up"),
    ("mnt",  "📂 Mounts",         "mounts", "", None, "drives and pools, in detail"),
    ("tmp",  "🌡 Temperatures",   "temps", "", None, "every temperature sensor"),
]
ALL_ITEMS = [it for _, _, items in SECTIONS for it in items] + MORE_TOOLS + TYPED_ONLY
ITEMS = {it[0]: it for it in ALL_ITEMS}
SECTION_NAMES = {sid: name for sid, name, _ in SECTIONS}
SECTION_OF = {it[0]: sid for sid, _, items in SECTIONS for it in items}
SECTION_OF.update({it[0]: "pi" for it in MORE_TOOLS + TYPED_ONLY})

# bottom keyboard (always visible under the text box)
BOTTOM = [["🏠 Menu", "🔍 Download", "📥 Downloads"], ["📡 Status", "🛡 VPN", "🩺 Diagnose"]]
BOTTOM_ACTIONS = {"🏠 menu": None, "🔍 download": "dl", "📥 downloads": "dls",
                  "📡 status": "sts", "🛡 vpn": "vpn", "🩺 diagnose": "diag"}


# Offsite box only (no qBittorrent on the Pi): these two work through one, so their buttons go, and
# these "/" list descriptions stop naming it.
OFFSITE_ONLY_HIDDEN = {"ren", "lsrt"}
OFFSITE_ONLY_DESC = {"dls": "offsite box downloads, Sonarr/Radarr grabs", "trt": "check Jackett, offsite box",
                     "str": "who watches Plex/Jellyfin, how, upload used",
                     "vpn": "VPN for searches: status, country, reconnect"}


def _offsite_only() -> bool:
    try:
        import torrent2
        return torrent2.offsite_only()
    except Exception:  # noqa: BLE001
        return False


def _shown(item_id: str) -> bool:
    """False for a button whose feature is switched off in 🎛 Features."""
    if item_id in OFFSITE_ONLY_HIDDEN and _offsite_only():
        return False
    return not features.is_hidden(item_id)


def bottom_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([[KeyboardButton(t) for t in row] for row in BOTTOM],
                               resize_keyboard=True, is_persistent=True)


def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return not OWNER_ID or (u is not None and u.id == OWNER_ID)


# =============================================================
# ⌨️ screens
# =============================================================
def home_text() -> str:
    return ("🏠 <b>Menu</b>\n"
            "<i>Every command is a button. Pick a section, or a recent one.</i>")


# the most used ones, always one tap from home (so never repeated as a ⭐ recent)
QUICK = [[("dl", "🔍 Download"), ("dls", "📥 Downloads")],
         [("vpn", "🛡 VPN"), ("sts", "📡 Status"), ("dk", "🐳 Docker")]]
QUICK_IDS = {i for row in QUICK for i, _ in row}


def home_keyboard(user_data: dict | None = None) -> InlineKeyboardMarkup:
    rows = []
    recent = [r for r in (user_data or {}).get("mn_recent", [])
              if r in ITEMS and r not in QUICK_IDS and _shown(r)][:RECENT_MAX]
    if recent:
        rows.append([InlineKeyboardButton("⭐ " + ITEMS[r][1].split(" ", 1)[-1], callback_data=f"mn:r:{r}")
                     for r in recent[:2]])
        if len(recent) > 2:
            rows.append([InlineKeyboardButton("⭐ " + ITEMS[r][1].split(" ", 1)[-1], callback_data=f"mn:r:{r}")
                         for r in recent[2:]])
    rows += [[InlineKeyboardButton(label, callback_data=f"mn:r:{i}") for i, label in row] for row in QUICK]
    secs = [InlineKeyboardButton(name, callback_data=f"mn:s:{sid}") for sid, name, items in SECTIONS
            if any(_shown(it[0]) for it in items)]
    for i in range(0, len(secs), 2):
        rows.append(secs[i:i + 2])
    return InlineKeyboardMarkup(rows)


def section_keyboard(sid: str) -> InlineKeyboardMarkup:
    items = next((items for s, _, items in SECTIONS if s == sid), [])
    btns = []
    for it in items:
        if not _shown(it[0]):
            continue
        if it[0] == "old":
            btns.append(InlineKeyboardButton(it[1], callback_data="mn:old"))
        else:
            btns.append(InlineKeyboardButton(it[1] + (" ✍️" if it[4] else ""), callback_data=f"mn:r:{it[0]}"))
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([InlineKeyboardButton("🏠 Menu", callback_data="mn:h")])
    return InlineKeyboardMarkup(rows)


def more_keyboard() -> InlineKeyboardMarkup:
    """🍓 Pi health → 🧰 More tools: the tools used now and then, plus two storage screens of gsbot2."""
    btns = [InlineKeyboardButton(it[1], callback_data=f"mn:r:{it[0]}") for it in MORE_TOOLS if _shown(it[0])]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([InlineKeyboardButton("💾 Folder sizes", callback_data="action:drilldown"),
                 InlineKeyboardButton("🩺 Mount check", callback_data="run:mount_health")])
    rows.append([InlineKeyboardButton("⬅️ Pi health", callback_data="mn:s:pi"),
                 InlineKeyboardButton("🏠 Menu", callback_data="mn:h")])
    return InlineKeyboardMarkup(rows)


async def send_home(message, context) -> None:
    """Used by /start and /menu."""
    context.user_data["nav"] = ["home"]
    await message.reply_text(home_text(), parse_mode="HTML", reply_markup=home_keyboard(context.user_data))


async def _edit(q, text: str, kb) -> None:
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except TelegramError as e:
        if "not modified" not in str(e).lower():
            await q.message.reply_text(text, parse_mode="HTML", reply_markup=kb)


# =============================================================
# ▶️ running a command as if it was typed
# =============================================================
def _remember(context, item_id: str) -> None:
    if item_id in QUICK_IDS:
        return   # already on the home screen: a ⭐ copy would only repeat it
    rec = [r for r in context.user_data.get("mn_recent", []) if r != item_id]
    context.user_data["mn_recent"] = ([item_id] + rec)[:RECENT_MAX]


async def run_command(context, chat, user, command: str, args: str = "", message_id: int = 0) -> None:
    """Feed '/command args' through the bot's normal handlers, as the user.
    message_id: a real message in this chat, so a handler that quotes its message still works."""
    text = f"/{command}" + (f" {args}" if args else "")
    data = {
        "update_id": -int(time.time() * 1000) % 2_000_000_000,
        "message": {
            "message_id": message_id,
            "date": int(time.time()),
            "chat": chat.to_dict(),
            "from": user.to_dict(),
            "text": text,
            "entities": [{"type": "bot_command", "offset": 0, "length": len(command) + 1}],
        },
    }
    upd = Update.de_json(data, context.bot)
    context.application.create_task(context.application.process_update(upd), update=upd)


async def _start_item(q, context, item_id: str) -> None:
    it = ITEMS.get(item_id)
    if not it:
        await q.answer("Unknown button", show_alert=True)
        return
    _, label, cmd, preset, prompt, _ = it
    if prompt:
        context.user_data["mn_wait"] = {"id": item_id, "until": time.time() + WAIT_SECONDS}
        await q.answer()
        await q.message.reply_text(
            f"✍️ <b>{label}</b>\n{prompt}\n<i>Type it below, or tap Cancel.</i>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="mn:x")]]))
        return
    await q.answer(f"{label}…")
    _remember(context, item_id)
    await run_command(context, q.message.chat, q.from_user, cmd, preset, q.message.message_id)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    parts = q.data.split(":", 2)
    kind = parts[1] if len(parts) > 1 else "h"
    if kind == "h":
        await q.answer()
        context.user_data["nav"] = ["home"]
        await _edit(q, home_text(), home_keyboard(context.user_data))
    elif kind == "s":
        sid = parts[2] if len(parts) > 2 else ""
        await q.answer()
        await _edit(q, f"<b>{SECTION_NAMES.get(sid, 'Menu')}</b>\n<i>✍️ = asks you to type something</i>",
                    section_keyboard(sid))
    elif kind == "r":
        await _start_item(q, context, parts[2] if len(parts) > 2 else "")
    elif kind == "old":
        await q.answer()
        context.user_data["nav"] = ["home"]
        await _edit(q, "🧰 <b>More tools</b>\n<i>Pi tools you use now and then.</i>", more_keyboard())
    elif kind == "x":
        context.user_data.pop("mn_wait", None)
        await q.answer("Cancelled")
        try:
            await q.message.delete()
        except TelegramError:
            pass


# =============================================================
# ✍️ typed text: answers to a prompt, and the bottom keyboard
# =============================================================
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs before every other text handler. Only takes text meant for the menu."""
    msg = update.message
    if msg is None or not msg.text or not _is_owner(update):
        return
    text = msg.text.strip()

    wait = context.user_data.get("mn_wait")
    if wait and wait.get("until", 0) > time.time():
        context.user_data.pop("mn_wait", None)
        it = ITEMS.get(wait.get("id", ""))
        if it:
            _remember(context, it[0])
            args = (it[3] + " " + text).strip()
            await run_command(context, msg.chat, msg.from_user, it[2], args, msg.message_id)
            raise ApplicationHandlerStop
    elif wait:
        context.user_data.pop("mn_wait", None)   # expired: treat the text normally

    key = text.lower()
    if key in BOTTOM_ACTIONS:
        item_id = BOTTOM_ACTIONS[key]
        if item_id is None:
            await send_home(msg, context)
        else:
            it = ITEMS[item_id]
            if it[4]:
                context.user_data["mn_wait"] = {"id": item_id, "until": time.time() + WAIT_SECONDS}
                await msg.reply_text(f"✍️ <b>{it[1]}</b>\n{it[4]}", parse_mode="HTML",
                                     reply_markup=InlineKeyboardMarkup(
                                         [[InlineKeyboardButton("❌ Cancel", callback_data="mn:x")]]))
            else:
                _remember(context, item_id)
                await run_command(context, msg.chat, msg.from_user, it[2], it[3], msg.message_id)
        raise ApplicationHandlerStop


async def on_any_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Typing a real command cancels an open "type the name" prompt."""
    context.user_data.pop("mn_wait", None)


# =============================================================
# 📋 Telegram's "/" command list
# =============================================================
def bot_commands() -> list[BotCommand]:
    seen, out = set(), [BotCommand("menu", "every command as a button")]
    only = OFFSITE_ONLY_DESC if _offsite_only() else {}
    for item_id, _, cmd, preset, _, desc in ALL_ITEMS:
        if cmd and desc and cmd not in seen and not preset and _shown(item_id):
            seen.add(cmd)
            out.append(BotCommand(cmd, only.get(item_id, desc)[:256]))
    return out


async def _set_commands(context: ContextTypes.DEFAULT_TYPE) -> bool:
    try:
        await context.bot.set_my_commands(bot_commands())
    except TelegramError as e:
        print(f"[menu] set_my_commands failed: {e}")
        return False
    return True


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^mn:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text), group=-3)
    app.add_handler(MessageHandler(filters.COMMAND, on_any_command), group=-3)
    if app.job_queue:
        freezeguard.run_at_start(app.job_queue, _set_commands, when=3, name="menu_commands")
    print(f"✅ Menu: {len(ITEMS)} buttons in {len(SECTIONS)} sections, /menu")
