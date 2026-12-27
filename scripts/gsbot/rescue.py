"""
🛟 rescue.py — when the bot can't start, a small stand-in still answers /fix.

A crash while gsbot2.py starts (a module that doesn't load, a bad setting, an error before polling)
used to take Telegram with it: systemd restarted the bot every 10 seconds and every start failed
the same way, so the only way back was SSH. Now the error is caught, and this module, which needs
only python-telegram-bot and the standard library, takes the bot's place:

  • it tells the owner once per error (not on every retry): what failed and where
  • /fix (or any message) shows the rescue screen: 📜 Log · 🔁 Restart · ⏪ Rollback
  • ⏪ Rollback is /fix's own (fixer.py: one update back, automatic deploys wait for the next merge)
  • every RESCUE_RETRY_MINUTES (default 15, 0 = never) it tries the real bot again by itself, so an
    error that clears up (a drive that wasn't mounted yet) needs nothing from you
  • rescue_state.json says it is in rescue mode, so scripts/deploy_health.py counts a deploy that
    ends here as broken and rolls it back, as it did when the bot just crashed

Only crashes in the first RESCUE_WINDOW seconds of a run (default 300) come here: a bot that ran and
then crashed is restarted by systemd as before. Not covered: a syntax error in gsbot2.py itself (Python
reads the whole file before it runs any of it); CI's compile check and the deploy's rollback catch that.

  RESCUE           on | off                 (default on)
  RESCUE_WINDOW    seconds after the start  (default 300)
  RESCUE_RETRY_MINUTES                      (default 15, 0 = never)
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import re
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
TELL_AGAIN_AFTER = 6 * 3600        # the same error is told again only after this long
_STARTED = time.monotonic()


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _num(value: str, default: float) -> float:
    """A number from .env: empty or not a number is the default."""
    try:
        return float(value or default)
    except ValueError:
        return default


def enabled() -> bool:
    return _env("RESCUE", "on").lower() not in ("off", "0", "false", "no")


def owner_id() -> int:
    try:
        return int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
    except ValueError:
        return 0


def state_file() -> str:
    return _env("RESCUE_STATE_FILE") or os.path.join(HERE, "rescue_state.json")


# =============================================================
# 🧠 the error (pure: tests feed it exceptions)
# =============================================================
def redact(text: str) -> str:
    """fixer.redact when fixer loads (every secret in the environment), else at least the bot token."""
    try:
        import fixer
        return fixer.redact(text)
    except Exception:  # noqa: BLE001 — fixer itself may be what is broken
        pass
    for k, v in os.environ.items():
        if v and len(v) >= 6 and re.search(r"TOKEN|PASS|KEY|SECRET", k, re.IGNORECASE):
            text = text.replace(v, "«redacted»")
    return re.sub(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b", "«bot-token»", text)


def where(tb) -> str:
    """The last place in the bot's own files the error passed through: "watchlist.py:62"."""
    last = ""
    for fr in traceback.extract_tb(tb):
        if os.path.dirname(os.path.abspath(fr.filename)) == HERE:
            last = f"{os.path.basename(fr.filename)}:{fr.lineno}"
    if not last:
        frames = traceback.extract_tb(tb)
        if frames:
            last = f"{os.path.basename(frames[-1].filename)}:{frames[-1].lineno}"
    return last or "?"


def describe(exc_type, exc, tb) -> dict:
    """{what, where, sig, log}: one line for the message, the place, a key that stays the same while
    the same error repeats, and the traceback for 📜 Log. For a SyntaxError the place is its own."""
    what = f"{exc_type.__name__}: {exc}"
    place = where(tb)
    if isinstance(exc, SyntaxError) and exc.filename:
        place = f"{os.path.basename(exc.filename)}:{exc.lineno}"
    text = redact("".join(traceback.format_exception(exc_type, exc, tb)))
    sig = f"{exc_type.__name__}|{place}|{re.sub(r'[0-9]+', '#', str(exc))[:120]}"
    return {"what": redact(what)[:300], "where": place, "sig": sig, "log": text[-6000:]}


def should_rescue(exc_type, now: float | None = None) -> bool:
    """A crash in the first minutes of a run, with an owner to tell. Ctrl+C and a normal exit are not."""
    if not enabled() or not owner_id() or not _env("TELEGRAM_BOT_TOKEN"):
        return False
    if exc_type is None or issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
        return False
    return ((now if now is not None else time.monotonic()) - _STARTED) <= _num(_env("RESCUE_WINDOW"), 300)


# =============================================================
# 💾 state (also read by scripts/deploy_health.py)
# =============================================================
def load_state() -> dict:
    try:
        with open(state_file(), encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(d: dict) -> None:
    path = state_file()
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        os.replace(tmp, path)
    except OSError as e:
        print(f"[rescue] state not saved: {e}")


def worth_telling(st: dict, err: dict, now: float | None = None) -> bool:
    """Once per error: not again while the same error repeats on every retry."""
    now = now if now is not None else time.time()
    return st.get("told_sig") != err["sig"] or now - float(st.get("told_at") or 0) >= TELL_AGAIN_AFTER


def enter(err: dict) -> dict:
    st = load_state()
    st.update({"active": True, "pid": os.getpid(), "since": time.time(), "what": err["what"],
               "where": err["where"], "sig": err["sig"]})
    save_state(st)
    return st


def leave() -> None:
    st = load_state()
    st["active"] = False
    save_state(st)


# =============================================================
# 🖼 words
# =============================================================
def screen(err: dict, can_rollback: bool) -> tuple[str, list[list[tuple[str, str]]]]:
    retry = _num(_env("RESCUE_RETRY_MINUTES"), 15)
    text = ("🛟 <b>Rescue mode</b>: the bot couldn't start.\n\n"
            f"<code>{html.escape(err['what'])}</code>\n"
            f"at <code>{html.escape(err['where'])}</code>\n\n"
            "Everything else in the bot is off until it starts. "
            + (f"I try again by myself every {int(retry)} min." if retry > 0 else "I don't retry by myself."))
    row = [("📜 Log", "rsq:log"), ("🔁 Restart", "rsq:restart")]
    if can_rollback:
        row.append(("⏪ Rollback", "rsq:rb"))
    return text, [row]


def log_text(err: dict) -> str:
    body = err["log"]
    try:
        import fixer                                   # what the bot printed before it failed
        before = "\n".join(fixer.recent_log(15))
        if before:
            body = before + "\n…\n" + body
    except Exception:  # noqa: BLE001
        pass
    return f"📜 <b>Why it couldn't start</b>\n<pre>{html.escape(body[-3500:])}</pre>"


def _rollback_ask() -> tuple[bool, str]:
    try:
        import fixer
        return fixer.rollback_ask()
    except Exception as e:  # noqa: BLE001
        return False, f"Rollback isn't available here: {html.escape(type(e).__name__)}"


def _rollback() -> tuple[bool, str]:
    try:
        import fixer
        return fixer.rollback()
    except Exception as e:  # noqa: BLE001
        return False, f"Rollback failed: <code>{html.escape(redact(str(e))[:200])}</code>"


# =============================================================
# 🤖 the stand-in bot
# =============================================================
def _keyboard(rows):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in r] for r in rows])


class Rescue:
    """The handlers, apart from Telegram's Application, so tests can drive them."""

    def __init__(self, err: dict):
        self.err = err
        self.then = "retry"            # what to do once polling stops: retry | restart
        self.app = None

    def _owner(self, update) -> bool:
        u = getattr(update, "effective_user", None)
        return bool(u) and u.id == owner_id()

    def _stop(self, then: str) -> None:
        self.then = then
        if self.app is not None:
            self.app.stop_running()

    async def tell(self, bot) -> None:
        st = load_state()
        if not worth_telling(st, self.err):
            return
        can, _ = await asyncio.to_thread(_rollback_ask)
        text, rows = screen(self.err, can)
        try:
            await bot.send_message(owner_id(), text, parse_mode="HTML", reply_markup=_keyboard(rows))
            st = load_state()
            st.update({"told_sig": self.err["sig"], "told_at": time.time()})
            save_state(st)
        except Exception as e:  # noqa: BLE001 — offline: the next try tells
            print(f"[rescue] message not sent: {type(e).__name__}")

    async def on_message(self, update, context) -> None:
        if not self._owner(update) or not update.effective_message:
            return
        can, _ = await asyncio.to_thread(_rollback_ask)
        text, rows = screen(self.err, can)
        await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=_keyboard(rows))

    async def on_button(self, update, context) -> None:
        q = update.callback_query
        if not self._owner(update):
            await q.answer()
            return
        action = (q.data or "").split(":", 1)[-1]
        if action == "log":
            await q.answer()
            await q.message.reply_text(log_text(self.err), parse_mode="HTML")
        elif action == "restart":
            await q.answer("Restarting…")
            await q.edit_message_text("🔁 Starting the bot again…")
            self._stop("restart")
        elif action == "rb":
            can, ask = await asyncio.to_thread(_rollback_ask)
            await q.answer()
            rows = [[("⏪ Yes, roll back", "rsq:rby"), ("✖️ Cancel", "rsq:back")]] if can else [[("↩️ Back", "rsq:back")]]
            await q.edit_message_text(ask, parse_mode="HTML", reply_markup=_keyboard(rows))
        elif action == "rby":
            await q.answer("Rolling back…")
            ok, out = await asyncio.to_thread(_rollback)
            if ok:
                await q.edit_message_text(out + "\n\n🔁 Starting the bot again…", parse_mode="HTML")
                self._stop("restart")
            else:
                await q.edit_message_text(out, parse_mode="HTML", reply_markup=_keyboard([[("↩️ Back", "rsq:back")]]))
        else:                                   # back
            await q.answer()
            can, _ = await asyncio.to_thread(_rollback_ask)
            text, rows = screen(self.err, can)
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=_keyboard(rows))

    async def on_other_button(self, update, context) -> None:
        q = update.callback_query
        await q.answer("The bot is in rescue mode: send /fix", show_alert=self._owner(update))

    async def retry_later(self) -> None:
        minutes = _num(_env("RESCUE_RETRY_MINUTES"), 15)
        if minutes <= 0:
            return
        await asyncio.sleep(minutes * 60)
        print("[rescue] trying the real bot again")
        self._stop("retry")


def serve(err: dict) -> str:
    """Run the stand-in until Restart, a rollback or the retry time. Returns what to do next."""
    from telegram.ext import ApplicationBuilder, CallbackQueryHandler, MessageHandler, filters

    r = Rescue(err)

    async def post_init(app) -> None:
        await r.tell(app.bot)
        app.create_task(r.retry_later())

    app = ApplicationBuilder().token(_env("TELEGRAM_BOT_TOKEN")).post_init(post_init).build()
    r.app = app
    app.add_handler(CallbackQueryHandler(r.on_button, pattern=r"^rsq:"))
    app.add_handler(CallbackQueryHandler(r.on_other_button))            # buttons of the real bot's messages
    app.add_handler(MessageHandler(filters.ALL, r.on_message))
    asyncio.set_event_loop(asyncio.new_event_loop())     # the failed start may have closed the old one
    app.run_polling(bootstrap_retries=-1, drop_pending_updates=False)
    return r.then


def _hook(exc_type, exc, tb) -> None:
    if not should_rescue(exc_type):
        sys.__excepthook__(exc_type, exc, tb)
        return
    sys.__excepthook__(exc_type, exc, tb)                # the traceback still goes to the journal
    err = describe(exc_type, exc, tb)
    print(f"[rescue] the bot couldn't start ({err['where']}): rescue mode, /fix answers")
    enter(err)
    try:
        serve(err)
    except Exception as e:  # noqa: BLE001 — the stand-in failed too: exit, systemd tries again
        print(f"[rescue] the stand-in failed too: {type(e).__name__}: {redact(str(e))[:200]}")
        leave()
        os._exit(1)
    leave()
    if load_state().get("told_sig") == err["sig"]:
        try:                                             # the real bot says "✅ Bot is back" once it is
            open(os.path.join(HERE, ".fix_restarted"), "w").close()
        except OSError:
            pass
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(sys.executable, [sys.executable] + sys.argv)


def guard() -> None:
    """Call first thing in gsbot2.py when it runs as the bot: a crash while it starts opens rescue mode."""
    sys.excepthook = _hook
