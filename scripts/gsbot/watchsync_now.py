"""
🔁 watchsync_now.py — sync Plex ⇄ Jellyfin watch progress now  (/watchsync)
=================================================================
The watchsync container (luigi311/jellyplex-watched, docker-compose.yml) copies watched
state and resume points between Plex and Jellyfin once every WATCHSYNC_EVERY seconds
(30 min). Finished a film on Jellyfin and want to carry on in Plex right away? Tap
📺 Watch → 🔁 Sync watched, or type /watchsync.

What it does
  • looks at the container first: missing (watch sync not set up), stopped, paused or
    Docker not answering → says so and changes nothing. A stopped container stays stopped:
    you may have turned it off on purpose (watchsync/setup.sh or 🐳 Docker turn it back on).
  • a pass already running (the 30-minute one) → it is not cut off; the bot waits for it
  • otherwise `docker restart watchsync`: the app starts every run with a pass
  • then it reads only the new log lines every WATCHSYNC_POLL seconds (10) until the pass
    ends ("Looping in …" or "Retrying in …"), at most WATCHSYNC_WAIT seconds (900),
    and edits its message: how long it took, what changed (the app's own "… as watched for …"
    lines), any errors. 📜 Log shows the last lines, 🔁 Sync again runs one more.
Nothing runs on a timer here: no CPU at all until you tap it, one docker call every
10 s while a pass you asked for runs.

Env (optional)
  WATCHSYNC_CONTAINER   container name (default watchsync)
  WATCHSYNC_POLL        seconds between log reads while waiting (default 10)
  WATCHSYNC_WAIT        give up waiting after this many seconds (default 900); the pass goes on

Callback prefix "wsn:"  ·  wsn:go (sync now) · wsn:force (restart even mid-pass) · wsn:log
"""
from __future__ import annotations

import asyncio
import html
import os
import re
import subprocess
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _num(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(float(_env(name, str(default))))))
    except ValueError:
        return default


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
CONTAINER = _env("WATCHSYNC_CONTAINER", "watchsync")
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", CONTAINER):
    CONTAINER = "watchsync"
POLL = _num("WATCHSYNC_POLL", 10, 2, 120)
WAIT = _num("WATCHSYNC_WAIT", 900, 30, 7200)
SHOW_MAX = 8            # changed items listed by name; the rest is a count
ERR_MAX = 3

# the app's own lines at the end of a pass (src/main.py): "Looping in 1800" / "Retrying in 1800"
_END_RE = re.compile(r"^(Looping|Retrying) in (\d+(?:\.\d+)?)$")
# loguru format: "2026-12-17 10:00:00.123 | SUCCESS  | src.plex:update_watched:528 - Plex: Dune as watched …"
_LINE_RE = re.compile(r"^\S+ \S+ \| (\w+)\s*\| \S+ - (.*)$")

_running = False        # one wait at a time: a second tap is told the first is still on it


# =============================================================
# 🧮 reading the log (pure, tested)
# =============================================================
def parse_line(line: str) -> tuple[str, str]:
    """(level, message) of one log line; ("", line) for lines in another shape (data dumps)."""
    m = _LINE_RE.match(line.strip())
    return (m.group(1).upper(), m.group(2).strip()) if m else ("", line.strip())


def end_of(line: str) -> tuple[str, float] | None:
    """("done" | "failed", seconds to the next pass) when the line ends a pass, else None."""
    level, msg = parse_line(line)
    m = _END_RE.match(msg) if level == "INFO" else None
    if not m:
        return None
    return ("done" if m.group(1) == "Looping" else "failed"), float(m.group(2))


def busy(lines: list[str]) -> bool:
    """True when the last lines show a pass in progress: anything logged after the last
    "Looping in" / "Retrying in", or no such line at all (the container just started)."""
    text = [ln for ln in lines if ln.strip()]
    for i in range(len(text) - 1, -1, -1):
        if end_of(text[i]):
            return i != len(text) - 1
    return True


def last_pass(lines: list[str]) -> list[str]:
    """The lines of the last finished pass: after the one-but-last end line, up to the last."""
    ends = [i for i, ln in enumerate(lines) if end_of(ln)]
    if not ends:
        return list(lines)
    start = ends[-2] + 1 if len(ends) > 1 else 0
    return lines[start:ends[-1] + 1]


def summarize(lines: list[str]) -> dict:
    """{"state": done|failed|running, "changes": [...], "errors": [...], "next": seconds|None}."""
    state, nxt, changes, errors = "running", None, [], []
    for ln in lines:
        end = end_of(ln)
        if end:
            state, nxt = end
        level, msg = parse_line(ln)
        if level == "SUCCESS":
            changes.append(msg.replace("[DRYRUN] ", ""))
        elif level in ("ERROR", "CRITICAL") and not msg.startswith("Traceback"):
            errors.append(msg)
    return {"state": state, "changes": changes, "errors": errors, "next": nxt}


def _dur(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


def _redact(text: str) -> str:
    try:
        from fixer import redact
        return redact(text)
    except Exception:  # noqa: BLE001 — never lose the message over the redactor
        return text


def result_text(summary: dict, took: float, waited_for_running: bool = False) -> str:
    esc = html.escape
    st, changes, errors = summary["state"], summary.get("changes", []), summary.get("errors", [])
    if st == "running":
        return (f"⏳ <b>Watch sync still running</b> after {_dur(took)}\n"
                "It goes on by itself. Tap 📜 Log to see where it is.")
    head = "✅ <b>Watch sync done</b>" if st == "done" else "❌ <b>Watch sync failed</b>"
    lines = [f"{head} · {_dur(took)}"]
    if waited_for_running:
        lines.append("<i>A pass was already running, so I waited for it instead of starting over.</i>")
    if st == "done":
        if changes:
            lines.append(f"{len(changes)} change{'s' if len(changes) != 1 else ''} between Plex and Jellyfin:")
            lines += [f"• {esc(_redact(c))[:160]}" for c in changes[:SHOW_MAX]]
            if len(changes) > SHOW_MAX:
                lines.append(f"• …and {len(changes) - SHOW_MAX} more")
        else:
            lines.append("Plex and Jellyfin already matched: nothing to change.")
    if errors:
        lines.append(f"⚠️ {len(errors)} error{'s' if len(errors) != 1 else ''}:")
        lines += [f"<code>{esc(_redact(e))[:200]}</code>" for e in errors[:ERR_MAX]]
    if summary.get("next"):
        lines.append(f"<i>Next automatic pass in {round(summary['next'] / 60)} min.</i>")
    return "\n".join(lines)


# =============================================================
# 🐳 docker (the only part that touches the machine)
# =============================================================
def _dk() -> list[str]:
    import media_host
    return media_host.docker_argv(CONTAINER)


def _run(args: list[str], timeout: int) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout)
        return p.returncode, (p.stdout + p.stderr)
    except FileNotFoundError:
        return 127, f"{args[0]}: not installed"
    except subprocess.TimeoutExpired:
        return 124, "timed out"


def container_state() -> str:
    """running | paused | restarting | stopped | missing | unknown"""
    rc, out = _run(_dk() + ["inspect", "-f", "{{.State.Status}}", CONTAINER], 15)
    if rc != 0:
        return "missing" if "no such" in out.lower() else "unknown"
    st = out.strip().lower()
    if st in ("running", "paused", "restarting"):
        return st
    return "stopped"          # exited, created, dead


def logs(since: float | None = None, tail: int | None = None) -> list[str]:
    args = _dk() + ["logs"]
    if since is not None:
        args += ["--since", str(int(since))]
    if tail is not None:
        args += ["--tail", str(tail)]
    _rc, out = _run(args + [CONTAINER], 20)
    return out.splitlines()


def restart() -> tuple[bool, str]:
    import media_host
    with media_host.CONTAINER_LOCK:      # never at the same moment as the scheduler or stream guard
        rc, out = _run(_dk() + ["restart", CONTAINER], 90)
    return rc == 0, out.strip()[-300:]


# =============================================================
# 💬 Telegram
# =============================================================
def _kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔁 Sync again", callback_data="wsn:go"),
                                  InlineKeyboardButton("📜 Log", callback_data="wsn:log")]])


def _kb_stuck() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Start over", callback_data="wsn:force"),
                                  InlineKeyboardButton("📜 Log", callback_data="wsn:log")]])


NOT_READY = {
    "missing": "🔁 <b>Watch sync isn't set up</b> on this machine.\n"
               "Turn it on once with <code>watchsync/setup.sh</code> on the Pi.",
    "stopped": "⏹ <b>Watch sync is off</b> (its container is stopped).\n"
               "Start it in 🐳 Docker → watchsync, or run <code>watchsync/setup.sh</code>.",
    "paused": "⏸ <b>Watch sync is paused.</b> Unpause it in 🐳 Docker → watchsync, then try again.",
    "unknown": "⚠️ Docker didn't answer, so I couldn't start a watch sync. Try again in a minute.",
}


async def _edit(bot, chat_id: int, message_id: int, text: str, kb=None) -> None:
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id,
                                    parse_mode="HTML", reply_markup=kb)
    except TelegramError:
        try:
            await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb)
        except TelegramError:
            pass


async def _wait_for_pass(since: float, deadline: float) -> bool:
    """Read only the lines logged since the last look, until a pass ends or the deadline."""
    seen, overlap = since, 0
    while time.time() < deadline:
        await asyncio.sleep(POLL)
        now = time.time()
        new = await asyncio.to_thread(logs, seen - overlap)
        seen, overlap = now, 2         # later looks overlap 2 s: docker's --since is whole seconds
        if any(end_of(ln) for ln in new):
            return True
    return False


async def run_sync(bot, chat_id: int, message_id: int, force: bool = False) -> None:
    global _running
    _running = True
    try:
        state = await asyncio.to_thread(container_state)
        if state in NOT_READY:
            await _edit(bot, chat_id, message_id, NOT_READY[state])
            return
        t0 = time.time()
        waited = False
        if not force and (state == "restarting" or busy(await asyncio.to_thread(logs, None, 40))):
            waited = True
            await _edit(bot, chat_id, message_id,
                        "⏳ <b>A watch sync pass is already running.</b> I'll tell you here when it ends.")
        else:
            ok, err = await asyncio.to_thread(restart)
            if not ok:
                await _edit(bot, chat_id, message_id,
                            f"❌ Couldn't restart watchsync: <code>{html.escape(_redact(err))}</code>", _kb())
                return
            await _edit(bot, chat_id, message_id, "🔁 <b>Syncing watch progress</b> between Plex and Jellyfin…")
        ended = await _wait_for_pass(t0, t0 + WAIT)
        took = time.time() - t0
        if not ended:
            await _edit(bot, chat_id, message_id, result_text({"state": "running"}, took), _kb_stuck())
            return
        # the lines of this pass: since the restart, or the tail around the pass we waited for
        lines = await asyncio.to_thread(logs, None, 3000) if waited else await asyncio.to_thread(logs, t0 - 1)
        await _edit(bot, chat_id, message_id, result_text(summarize(last_pass(lines)), took, waited), _kb())
    except Exception as e:  # noqa: BLE001 — a background task: report, don't vanish
        print(f"[watchsync] {e!r}")
        await _edit(bot, chat_id, message_id, f"⚠️ Watch sync check failed: <code>{html.escape(repr(e))[:300]}</code>")
    finally:
        _running = False


async def _start(context: ContextTypes.DEFAULT_TYPE, chat_id: int, force: bool = False) -> None:
    global _running
    if _running:
        await context.bot.send_message(chat_id, "⏳ Already on it: the sync from your last tap is still running.")
        return
    _running = True                    # before the first await, so a quick second tap waits too
    try:
        msg = await context.bot.send_message(chat_id, "🔁 Checking watch sync…")
    except TelegramError:
        _running = False
        raise
    context.application.create_task(run_sync(context.bot, chat_id, msg.message_id, force))


def _owner(update: Update) -> bool:
    u = update.effective_user
    return not OWNER_ID or (u is not None and u.id == OWNER_ID)


async def watchsync_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _owner(update):
        return
    await _start(context, update.effective_chat.id)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    action = (q.data or "").split(":", 1)[-1]
    if action in ("go", "force"):
        await q.answer("Starting…")
        await _start(context, q.message.chat_id, force=action == "force")
    elif action == "log":
        await q.answer()
        tail = "\n".join(ln for ln in await asyncio.to_thread(logs, None, 30) if ln.strip())
        await context.bot.send_message(
            q.message.chat_id,
            f"📜 <b>{html.escape(CONTAINER)}</b> (last 30 lines)\n"
            f"<pre>{html.escape(_redact(tail)[-3500:]) or '(empty)'}</pre>",
            parse_mode="HTML")
    else:
        await q.answer()


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^wsn:"))
    app.add_handler(CommandHandler("watchsync", watchsync_cmd))
    print(f"✅ Watch sync now registered  (/watchsync · on demand only · container {CONTAINER})")
