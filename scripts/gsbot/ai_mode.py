"""
💬 Sticky AI chat: once you pick /ai or /hermes, plain messages keep going to that AI.

    /ai            → local AI chat on (the same conversation as /ai <question>)
    /hermes        → Hermes chat on (keeps the same A2A contextId between messages)
    /ai <q>, /hermes <q>, the menu's 💬 chat buttons → answer AND turn that chat on
    /exit, /stop, /done, or 🚪 Exit on the status bar → back to the normal bot

While a chat is on, one pinned status bar shows which AI you're talking to, with
🔁 Switch and 🚪 Exit buttons; replies stay clean (no buttons of their own) and each one
starts with 🧠 (local AI) or 🤖 (Hermes). In Hermes chat the bar shows the agent and model
(🤖 Coder · qwen3.5:9b), how full the conversation is (context N / num_ctx) and where alerts go,
redrawn after each reply (refresh); its buttons are 🔁 the other agent, 🆕 New, 💬 Chats (recent
conversations to resume, hermes.conversations_view) and 🚪 Exit. AI_CHAT_IDLE_MIN (default 30) idle minutes end
the chat; 2 minutes before that you get a quiet "⏳ ending soon · Keep chatting" note.

Commands keep working as normal while a chat is on. Hermes's ✅/❌ approval buttons and its
questions still work: a plain message while Hermes is asking you something answers it.
The mode lives in memory (a restart turns it off); the conversations themselves are kept the
way /ai and /hermes always kept them (chat_data). The ids of the pinned bar and the idle note
are also written to ai_mode_state.json, so after a restart the old bar is unpinned and closed
("ended (bot restarted)") instead of staying pinned with dead buttons.
"""
from __future__ import annotations

import html
import json
import os
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, TypeHandler, filters)

import freezeguard

OWNER_ID = int((os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "0").strip() or "0")
IDLE_SECONDS = max(0, int((os.environ.get("AI_CHAT_IDLE_MIN") or "30").strip() or "30")) * 60
WARN_SECONDS = 120                  # "ending soon" note this long before the idle timeout
NAMES = {"ai": "🧠 Local AI chat", "hermes": "🤖 Hermes chat"}
SHORT = {"ai": "🧠 Local AI", "hermes": "🤖 Hermes"}
OTHER = {"ai": "hermes", "hermes": "ai"}

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_mode_state.json")

# chat_id → {"mode": "ai" | "hermes", "last": ts, "bar": msg id | None, "warn": msg id | None}
_modes: dict[int, dict] = {}
# Bars left by the previous run of the bot (read from STATE_FILE at start), chat_id → same shape.
_stale: dict[int, dict] = {}


def _save() -> None:
    """Write every pinned bar / idle note id (this run's and not-yet-cleaned old ones) to disk."""
    out = {}
    for src in (_stale, _modes):
        for chat_id, st in src.items():
            ids = {k: st.get(k) for k in ("bar", "warn") if isinstance(st.get(k), int)}
            if ids:
                out[str(chat_id)] = {"mode": st.get("mode"), **ids}
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(out, f)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        print(f"⚠️ ai_mode: can't write {STATE_FILE}: {e}")


def _load() -> dict[int, dict]:
    try:
        with open(STATE_FILE) as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, dict) and str(k).lstrip("-").isdigit():
                out[int(k)] = {"mode": v.get("mode") if v.get("mode") in NAMES else "ai",
                               "bar": v.get("bar"), "warn": v.get("warn")}
    return out


async def clean_stale(bot, chat_id: int | None = None) -> bool:
    """Unpin and close the bars a previous run of the bot left pinned (all chats, or one).
    A bar is forgotten only once it's really cleaned. False = one is left, try again."""
    ids = list(_stale) if chat_id is None else [chat_id]
    done, ok = False, True
    for cid in ids:
        st = _stale.get(cid)
        if not st:
            continue
        if await _close(bot, cid, st, f"{NAMES[st['mode']]} · ended (bot restarted)"):
            _stale.pop(cid, None)
            done = True
        else:
            ok = False
    if done:
        _save()
    return ok


def _expired(st: dict) -> bool:
    return bool(IDLE_SECONDS) and time.time() - st["last"] > IDLE_SECONDS


def current(chat_id: int) -> str | None:
    st = _modes.get(chat_id)
    return st["mode"] if st and not _expired(st) else None


def label(chat_id: int) -> str:
    """'🧠 ' / '🤖 ' while that sticky chat is on, '' otherwise: put it in front of a reply."""
    mode = current(chat_id)
    return SHORT[mode].split(" ")[0] + " " if mode else ""


def _hermes_info(chat_data: dict | None) -> dict | None:
    """Agent, model and context use for Hermes chat's bar (hermes.bar_info); None if it can't be read."""
    try:
        import hermes
        return hermes.bar_info(chat_data)
    except Exception as e:  # noqa: BLE001 — the bar falls back to the plain text
        print(f"⚠️ ai_mode: Hermes bar info unavailable: {type(e).__name__}: {e}")
        return None


def _context_line(used: int, limit: int) -> str:
    if not used:
        return "new conversation"
    if not limit:
        return f"context {used:,} tokens"
    return f"context {used:,} / {limit:,} ({min(100, round(100 * used / limit))}%)"


def _bar_text(mode: str, chat_data: dict | None = None) -> str:
    info = _hermes_info(chat_data) if mode == "hermes" else None
    if not info:
        return (f"💬 <b>{html.escape(NAMES[mode])}</b> is on\n"
                f"<i>Just type: every message goes to {html.escape(SHORT[mode])}. /exit to stop.</i>")
    who = html.escape(info["who"])
    return (f"💬 <b>🤖 {who} · {html.escape(info['model'])}</b>\n"
            f"<i>{html.escape(_context_line(info['used'], info['limit']))}</i>\n"
            f"<i>Just type: every message goes to {who}. Alerts go to {html.escape(info['alerts'])}. "
            f"/exit to stop.</i>")


def _bar_kb(mode: str, chat_data: dict | None = None) -> InlineKeyboardMarkup:
    info = _hermes_info(chat_data) if mode == "hermes" else None
    if not info:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton(f"🔁 Switch to {SHORT[OTHER[mode]]}", callback_data=f"am:s:{OTHER[mode]}"),
            InlineKeyboardButton("🚪 Exit", callback_data="am:x")]])
    switch = [InlineKeyboardButton(f"🔁 {who} · {model}", callback_data=f"am:a:{i}")
              for i, who, model in info["others"]]
    tools = [InlineKeyboardButton("🆕 New", callback_data="am:n"),
             InlineKeyboardButton("💬 Chats", callback_data="hm:v:l"),      # hermes.on_button lists them
             InlineKeyboardButton("🚪 Exit", callback_data="am:x")]
    return InlineKeyboardMarkup([switch, tools] if switch else [tools])


async def refresh(bot, chat_id: int, chat_data: dict | None) -> None:
    """Redraw Hermes chat's pinned bar in this chat (after a reply, a switch or a new conversation)."""
    st = _modes.get(chat_id)
    if not st or st.get("mode") != "hermes" or not isinstance(st.get("bar"), int) or _expired(st):
        return
    text, kb = _bar_text("hermes", chat_data), _bar_kb("hermes", chat_data)
    if st.get("shown") == (text, str(kb.to_dict())):
        return                          # Telegram refuses an edit that changes nothing
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=st["bar"], parse_mode="HTML",
                                    reply_markup=kb)
        st["shown"] = (text, str(kb.to_dict()))
    except TelegramError:
        pass


async def refresh_all(bot, app) -> None:
    """Redraw every Hermes chat bar (after the agent was switched from /hermes status)."""
    for chat_id in list(_modes):
        await refresh(bot, chat_id, (getattr(app, "chat_data", None) or {}).get(chat_id))


async def _quiet(coro) -> bool:
    """False = Telegram couldn't be reached or was busy, so trying again can help. A final answer
    ("message not found") counts as done."""
    try:
        await coro
    except (BadRequest, Forbidden):
        pass
    except TelegramError:
        return False
    return True


async def _close(bot, chat_id: int, st: dict | None, text: str) -> bool:
    """Turn an old status bar into a plain line (no buttons), unpin it, drop any idle warning."""
    ok = True
    if not st:
        return ok
    if isinstance(st.get("warn"), int):
        ok &= await _quiet(bot.delete_message(chat_id, st["warn"]))
    if st.get("bar"):
        ok &= await _quiet(bot.unpin_chat_message(chat_id, message_id=st["bar"]))
        ok &= await _quiet(bot.edit_message_text(text, chat_id=chat_id, message_id=st["bar"], reply_markup=None))
    return ok


async def enter(bot, chat_id: int, mode: str, chat_data: dict | None = None, quiet: bool = False) -> None:
    """Turn sticky mode on (or keep it on). Posts and pins a new status bar only when the mode changes."""
    prev_st = _modes.get(chat_id)
    prev = current(chat_id)
    if chat_data is not None:      # one AI at a time: Claude/Codex chat would take the text first
        chat_data.pop("claude_chat", None)
        chat_data.pop("codex_chat", None)
    if prev == mode:
        prev_st["last"] = time.time()
        return
    st = {"mode": mode, "last": time.time(), "bar": None, "warn": None}
    _modes[chat_id] = st
    if prev_st:
        await _close(bot, chat_id, prev_st, f"{NAMES[prev_st['mode']]} · "
                     + (f"switched to {SHORT[mode]}" if prev else "ended"))
    if quiet:
        if prev_st:
            _save()
        return
    try:
        m = await bot.send_message(chat_id, _bar_text(mode, chat_data), parse_mode="HTML",
                                   reply_markup=_bar_kb(mode, chat_data))
    except TelegramError:
        _save()
        return
    bar = getattr(m, "message_id", None)
    st["bar"] = bar if isinstance(bar, int) else None
    _save()                         # before pinning: a crash right after must not leave an unknown pin
    if st["bar"]:
        await _quiet(bot.pin_chat_message(chat_id, st["bar"], disable_notification=True))


async def leave(bot, chat_id: int, why: str = "ended") -> str | None:
    st = _modes.pop(chat_id, None)
    if st:
        await _close(bot, chat_id, st, f"{NAMES[st['mode']]} · {why}")
        _save()
    return st["mode"] if st else None


def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


class _InMode(filters.MessageFilter):
    """Plain text from the owner in a chat that has a sticky AI mode on."""
    def filter(self, message) -> bool:
        u = message.from_user
        return bool(OWNER_ID and u and u.id == OWNER_ID and current(message.chat_id))


async def _keep_alive(bot, chat_id: int) -> None:
    st = _modes.get(chat_id)
    if not st or _expired(st):
        return                      # already idle: don't revive it
    st["last"] = time.time()
    warn, st["warn"] = st.get("warn"), None
    if isinstance(warn, int):
        await _quiet(bot.delete_message(chat_id, warn))
        _save()


async def _end_idle(bot, chat_id: int) -> None:
    mode = await leave(bot, chat_id, f"ended after {IDLE_SECONDS // 60} idle min")
    if mode:
        await _quiet(bot.send_message(
            chat_id, f"💤 {NAMES[mode]} ended after {IDLE_SECONDS // 60} idle minutes. "
            f"/{mode} starts it again (same conversation)."))


async def touch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Any owner message or button press keeps the chat alive, including the ones other handlers
    take first (replies to Hermes, its approval buttons), so the idle timeout counts real idleness.
    It also does the cleanup the jobs normally do, in case they didn't run (no job queue): a bar
    left by the previous run is closed, and an already idle chat is ended (and unpinned) now."""
    chat = update.effective_chat
    if not chat or not _is_owner(update):
        return
    if chat.id in _stale:
        await clean_stale(context.bot, chat.id)
    st = _modes.get(chat.id)
    if st and _expired(st):
        await _end_idle(context.bot, chat.id)
    elif st:
        await _keep_alive(context.bot, chat.id)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if msg is None or not msg.text:     # an edited message: leave it alone
        return
    chat_id = msg.chat_id
    mode = current(chat_id)
    if not mode:
        return
    _modes[chat_id]["last"] = time.time()
    text = msg.text.strip()
    app = context.application
    if mode == "ai":
        import local_ai
        app.create_task(local_ai._answer(context.bot, chat_id, context.chat_data, text))
    else:
        import hermes
        chat_data = context.chat_data
        out = None
        key = chat_data.get("hermes_ask")
        if key and key in app.bot_data.get("hermes_asks", {}):
            _, out = hermes._ask_answer(app, key, text)      # Hermes asked something: this answers it
            chat_data.pop("hermes_ask", None)
        build = out if out is not None else (lambda: hermes._message(text, chat_data.get("hermes_ctx"),
                                                                     quick=hermes.quick_ask(text)))
        app.create_task(hermes._queued(context.bot, app, chat_id, chat_data, build, ack=msg,
                                       ack_text="🤖 On it…"))
    raise ApplicationHandlerStop


async def _exit_reply(bot, chat_id: int, chat_data: dict) -> str:
    was = await leave(bot, chat_id, "ended")
    other = chat_data.pop("claude_chat", None) or chat_data.pop("codex_chat", None)
    chat_data.pop("codex_chat", None)
    if was:
        return f"👋 {NAMES[was]} off. Back to the normal bot. (The conversation is kept: /{was} picks it up again.)"
    if other:
        return "👋 Chat mode off. Back to the normal bot."
    return "No AI chat is on. Start one with /ai or /hermes."


async def exit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    await update.message.reply_text(await _exit_reply(context.bot, update.effective_chat.id, context.chat_data))


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    chat_id = q.message.chat_id if q.message else update.effective_chat.id
    parts = (q.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    if action == "s" and len(parts) > 2 and parts[2] in NAMES:          # 🔁 Switch
        await q.answer(f"Now: {SHORT[parts[2]]}")
        await enter(context.bot, chat_id, parts[2], context.chat_data)
        return
    if action == "a" and len(parts) > 2:                                # 🔁 other agent (Hermes ⇄ Coder)
        import hermes
        ok, note = hermes.switch_agent(context.application, int(parts[2]) if parts[2].isdigit() else -1)
        await q.answer(note, show_alert=not ok)
        if ok:
            await refresh_all(context.bot, context.application)
        return
    if action == "n":                                                   # 🆕 new conversation
        import hermes
        hermes.new_conversation(context.chat_data)
        await q.answer("New conversation")
        await refresh(context.bot, chat_id, context.chat_data)
        return
    if action == "k":                                                   # ⏳ Keep chatting
        st = _modes.get(chat_id)
        if st and not _expired(st):
            await q.answer("Kept on")
            await _keep_alive(context.bot, chat_id)
        else:
            await q.answer("That chat already ended. /ai or /hermes starts it again.", show_alert=True)
        return
    text = await _exit_reply(context.bot, chat_id, context.chat_data)  # 🚪 Exit (am:x)
    await q.answer("Chat off")
    await _quiet(context.bot.send_message(chat_id, text))


async def idle_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    bot = context.bot
    for chat_id, st in list(_modes.items()):
        if _expired(st):
            await _end_idle(bot, chat_id)
            continue
        left = IDLE_SECONDS - (time.time() - st["last"])
        if IDLE_SECONDS > 2 * WARN_SECONDS and left <= WARN_SECONDS and not st.get("warn"):
            try:
                m = await bot.send_message(
                    chat_id, f"⏳ {NAMES[st['mode']]} ends in {max(1, round(left / 60))} min.",
                    disable_notification=True,
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("💬 Keep chatting",
                                                                             callback_data="am:k")]]))
                st["warn"] = m.message_id if isinstance(getattr(m, "message_id", None), int) else True
                _save()
            except TelegramError:
                st["warn"] = True       # don't retry every minute


def register(app) -> None:
    # Earliest group, never stops propagation: only refreshes the idle timestamp.
    app.add_handler(TypeHandler(Update, touch), group=-10)
    app.add_handler(CommandHandler(["exit", "stop", "done"], exit_cmd))
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^am:"))
    # Group 0, registered before gsbot2's catch-all text handler, so it wins there; groups -5…-1
    # (Hermes replies, menu prompts, logins, interviews, Claude/Codex chat) still go first.
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & _InMode(), on_text))
    _stale.clear()
    _stale.update(_load())          # bars the previous run left pinned
    if app.job_queue:
        if _stale:
            async def _clean_job(context: ContextTypes.DEFAULT_TYPE) -> bool:
                return await clean_stale(context.bot)
            freezeguard.run_at_start(app.job_queue, _clean_job, when=3, name="ai_mode_stale_pins")
        if IDLE_SECONDS:
            app.job_queue.run_repeating(idle_job, interval=30, first=30, name="ai_mode_idle")
    else:
        print("⚠️ Sticky AI chat: no job queue, so idle chats and old pins are only cleaned up "
              "on your next message. Install: pip install \"python-telegram-bot[job-queue]\"")
    print(f"✅ Sticky AI chat: /exit /stop /done (idle timeout {IDLE_SECONDS // 60 or 'off'} min)")
