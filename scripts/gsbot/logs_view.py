"""
🐳 logs_view.py — every container, its log, a restart  (/docker, /logs)
=================================================================
One screen for the containers on the Pi (and the media PC, when MEDIA_HOST is set):

  /docker  (/logs)   every container, 🔴 stopped first, then 🟢 running
     tap one         its last 40 log lines (secrets blanked, as in /fix)
       🔄 Refresh    🕐 Last hour    ⚠️ Errors only (error / warn / fatal lines)
       📜 200 lines  (sent as a .txt file when it doesn't fit one message)
       🔵 Explain    free local AI reads the log (local_ai.py)
       🔁 Restart    asks first, then restarts it (autodiag.restart_container)
     ⚠️ Errors everywhere   scripts/health_sweep.py: every container's error lines from the
                            last 24 h, repeats grouped (Pi containers only)

From a 🔴 service-down alert (availability_alerts.py) the same screens open as new messages,
so the alert stays as it was: 📜 log (dk:o), 🔁 Restart (dk:q asks, dk:R restarts, dk:n cancels).

Read-only except 🔁 Restart. A container name in a button must be one Docker lists right now:
nothing typed is run. Owner only (TELEGRAM_ALLOWED_USER_ID).

Callback prefix "dk:"   dk:<action>[:<host>:<name>]
"""
from __future__ import annotations

import asyncio
import html
import io
import json
import os
import re
import subprocess
import sys
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

try:
    from fixer import redact
except Exception:  # noqa: BLE001
    def redact(text: str) -> str:
        return text

BOT_DIR = os.path.dirname(os.path.abspath(__file__))
SWEEP = os.path.join(os.path.dirname(BOT_DIR), "health_sweep.py")
OWNER_ID = int((os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "0").strip() or "0")

SHORT_LINES = 40
LONG_LINES = 200
MAX_PRE = 3400                    # characters of log in one message (Telegram's limit is 4096)
# a container name; 53 characters at most so "dk:c:media:<name>" fits Telegram's 64-byte button data
NAME_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,52}$")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
ERR_RX = re.compile(r"\b(error|err|fatal|panic|exception|traceback|critical|warn|warning|failed)\b",
                    re.IGNORECASE)
HOST_LABEL = {"pi": "Pi", "media": "media PC"}


# =============================================================
# 🧰 pure helpers (tested)
# =============================================================
def parse_ps(raw: str, host_id: str) -> list[dict]:
    """`docker ps -a --format '{{.Names}}|{{.Status}}'` → [{name, status, up, host}]."""
    out = []
    for line in raw.splitlines():
        name, _, status = line.strip().partition("|")
        if not NAME_OK.match(name):
            continue
        out.append({"name": name, "status": status.strip(), "host": host_id,
                    "up": status.strip().lower().startswith("up")})
    return out


def order(containers: list[dict]) -> list[dict]:
    """Stopped first (they're the ones you came for), then by name."""
    return sorted(containers, key=lambda c: (c["up"], c["name"].lower()))


def errors_only(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if ERR_RX.search(ln))


def fit_tail(text: str, limit: int = MAX_PRE) -> tuple[str, bool]:
    """The newest part of a log that fits `limit` characters, cut at a line. (text, was_cut)."""
    if len(text) <= limit:
        return text, False
    tail = text[-limit:]
    nl = tail.find("\n")
    return (tail[nl + 1:] if 0 <= nl < 200 else tail), True


def cb(action: str, host: str = "", name: str = "") -> str:
    return ":".join(p for p in ("dk", action, host, name) if p)


def parse_cb(data: str) -> tuple[str, str, str]:
    parts = (data or "").split(":", 3)
    return (parts[1] if len(parts) > 1 else "L",
            parts[2] if len(parts) > 2 else "",
            parts[3] if len(parts) > 3 else "")


def render_sweep(report: dict, remote: bool = False) -> str:
    """health_sweep.py --json → one message, grouped per container / service."""
    findings = report.get("findings") or []
    hours = report.get("hours", 24)
    head = f"⚠️ <b>Errors everywhere</b> · last {hours:g} h · {report.get('containers', '?')} containers"
    if remote:
        head += "\n<i>Containers on this Pi only; tap a media PC container for its log.</i>"
    if not findings:
        return head + "\n\n✅ Nothing found."
    by: dict[str, list[dict]] = {}
    for f in findings:
        by.setdefault(f.get("where") or "?", []).append(f)
    parts = [head]
    for where, fs in by.items():
        lines = [f"\n<b>{html.escape(where)}</b>"]
        for f in fs[:5]:
            icon = "🔴" if f.get("level") == "PROBLEM" else "🟡"
            lines.append(f"{icon} {html.escape(f.get('what', ''))}")
            if f.get("detail"):
                lines.append(f"   <code>{html.escape(redact(f['detail'])[:160])}</code>")
        if len(fs) > 5:
            lines.append(f"   <i>+{len(fs) - 5} more</i>")
        parts.append("\n".join(lines))
    text = "\n".join(parts)
    if len(text) > 3900:
        text = text[:3850].rsplit("\n", 1)[0] + "\n<i>… cut, too long for one message</i>"
    return text


# =============================================================
# 🐳 docker
# =============================================================
def _docker(host: str) -> list[str]:
    import media_host
    return media_host.docker_argv(media=(host == "media"))


def _run(args: list[str], timeout: int = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, errors="replace")
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError:
        return 127, f"{args[0]}: not installed"
    except subprocess.TimeoutExpired:
        return 124, "timed out"


def list_all() -> tuple[list[dict], list[str]]:
    """Every container on every machine, and an error line for a machine that didn't answer."""
    import media_host
    out, errs = [], []
    for label, argv in media_host.hosts():
        host = "media" if label == "media PC" else "pi"
        rc, raw = _run(argv + ["ps", "-a", "--format", "{{.Names}}|{{.Status}}"], 20)
        if rc != 0:
            errs.append(f"{label}: {raw.strip()[-200:] or 'docker did not answer'}")
            continue
        out += parse_ps(raw, host)
    return order(out), errs


def find(host: str, name: str) -> dict | None:
    if host not in HOST_LABEL or not NAME_OK.match(name or ""):
        return None
    containers, _ = list_all()
    return next((c for c in containers if c["host"] == host and c["name"] == name), None)


def read_logs(host: str, name: str, lines: int, since: str = "") -> str:
    args = _docker(host) + ["logs", "--tail", str(int(lines))]
    if since:
        args += ["--since", since]
    rc, out = _run(args + [name], 30)
    return redact(ANSI.sub("", out).rstrip())


# =============================================================
# ⌨️ screens
# =============================================================
def list_screen() -> tuple[str, InlineKeyboardMarkup]:
    containers, errs = list_all()
    up = sum(1 for c in containers if c["up"])
    text = (f"🐳 <b>Docker</b>  🟢 {up} running · 🔴 {len(containers) - up} stopped\n"
            "<i>Tap a container for its log and a restart.</i>")
    for e in errs:
        text += f"\n⚠️ {html.escape(e)}"
    two_hosts = len({c["host"] for c in containers}) > 1
    btns = []
    for c in containers:
        label = ("🟢 " if c["up"] else "🔴 ") + c["name"]
        if two_hosts and c["host"] == "media":
            label += " (PC)"
        btns.append(InlineKeyboardButton(label, callback_data=cb("c", c["host"], c["name"])))
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([InlineKeyboardButton("⚠️ Errors everywhere (24 h)", callback_data=cb("e"))])
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data=cb("L")),
                 InlineKeyboardButton("🏠 Menu", callback_data="mn:h")])
    return text, InlineKeyboardMarkup(rows)


def _log_keyboard(host: str, name: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Refresh", callback_data=cb("c", host, name)),
         InlineKeyboardButton("🕐 Last hour", callback_data=cb("h", host, name))],
        [InlineKeyboardButton("⚠️ Errors only", callback_data=cb("x", host, name)),
         InlineKeyboardButton(f"📜 {LONG_LINES} lines", callback_data=cb("f", host, name))],
        [InlineKeyboardButton("🔵 Explain (free)", callback_data=cb("a", host, name)),
         InlineKeyboardButton("🔁 Restart", callback_data=cb("r", host, name))],
        [InlineKeyboardButton("⬅️ Containers", callback_data=cb("L")),
         InlineKeyboardButton("🏠 Menu", callback_data="mn:h")],
    ])


def log_screen(c: dict, mode: str) -> tuple[str, InlineKeyboardMarkup]:
    """mode: c = last 40 lines · h = last hour · x = errors only (from the last 500 lines)."""
    host, name = c["host"], c["name"]
    if mode == "h":
        log, what = read_logs(host, name, 500, "1h"), "last hour"
    elif mode == "x":
        log, what = errors_only(read_logs(host, name, 500)), "error and warning lines, last 500"
    else:
        log, what = read_logs(host, name, SHORT_LINES), f"last {SHORT_LINES} lines"
    shown, cut = fit_tail(log)
    icon = "🟢" if c["up"] else "🔴"
    text = (f"📜 <b>{html.escape(name)}</b> · {HOST_LABEL[host]} · {icon} {html.escape(c['status'])}\n"
            f"<i>{what}{', newest part' if cut else ''}</i>\n"
            f"<pre>{html.escape(shown) or '(nothing)'}</pre>")
    return text, _log_keyboard(host, name)


# =============================================================
# 🤖 handlers
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return not OWNER_ID or (u is not None and u.id == OWNER_ID)


async def _edit(q, text: str, kb) -> None:
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except TelegramError as e:
        if "not modified" not in str(e).lower():
            await q.message.reply_text(text, parse_mode="HTML", reply_markup=kb)


async def docker_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    text, kb = await asyncio.to_thread(list_screen)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=kb)


async def _explain(bot, chat_id: int, c: dict) -> None:
    try:
        import local_ai
    except Exception:  # noqa: BLE001
        await bot.send_message(chat_id, "🔵 The local AI module isn't installed (local_ai.py).")
        return
    log = await asyncio.to_thread(read_logs, c["host"], c["name"], 150)
    prompt = (f"These are the last log lines of the Docker container '{c['name']}' "
              f"({'running' if c['up'] else 'stopped'}: {c['status']}). In 3-6 short lines: what is it "
              f"doing, is anything wrong (quote the key line), and what to try.\n\n{log[-12000:]}")
    t0 = time.time()
    try:
        text, source = await local_ai.ask(prompt)
        await local_ai.send_answer(bot, chat_id, text, source, time.time() - t0)
    except Exception as e:  # noqa: BLE001
        await bot.send_message(chat_id, f"🔵 Local AI unavailable: {html.escape(str(e))}", parse_mode="HTML")


def _sweep() -> dict:
    try:
        p = subprocess.run([sys.executable, SWEEP, "--json", "--hours", "24"],
                           capture_output=True, text=True, timeout=300)
        return json.loads(p.stdout or "{}")
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    action, host, name = parse_cb(q.data)

    if action == "L":
        await q.answer()
        text, kb = await asyncio.to_thread(list_screen)
        await _edit(q, text, kb)
        return
    if action == "e":
        await q.answer("Reading every log, this can take a minute…")
        await _edit(q, "⚠️ <b>Errors everywhere</b>\n<i>Reading every container's log from the last 24 h…</i>",
                    None)
        report = await asyncio.to_thread(_sweep)
        import media_host
        text = (f"⚠️ Couldn't run the error check: {html.escape(report['error'])}" if "error" in report
                else render_sweep(report, media_host.remote()))
        await _edit(q, text, InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Containers", callback_data=cb("L")),
                                                    InlineKeyboardButton("🏠 Menu", callback_data="mn:h")]]))
        return

    if action == "n":
        await q.answer()
        await _edit(q, f"❌ <b>{html.escape(name)}</b> not restarted.", None)
        return

    c = await asyncio.to_thread(find, host, name)
    if c is None and action in ("o", "q"):        # from an alert: leave that message alone
        await q.answer("That container isn't there any more.", show_alert=True)
        return
    if c is None:
        await q.answer("That container isn't there any more. Showing the list again.", show_alert=True)
        text, kb = await asyncio.to_thread(list_screen)
        await _edit(q, text, kb)
        return

    if action in ("c", "h", "x"):
        await q.answer()
        text, kb = await asyncio.to_thread(log_screen, c, action)
        await _edit(q, text, kb)
    elif action == "o":
        await q.answer()
        text, kb = await asyncio.to_thread(log_screen, c, "c")
        await q.message.reply_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    elif action == "q":
        await q.answer()
        await q.message.reply_text(
            f"🔁 Restart <b>{html.escape(name)}</b> on the {HOST_LABEL[host]}?", parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Restart", callback_data=cb("R", host, name)),
                                                InlineKeyboardButton("❌ Cancel", callback_data=cb("n", host, name))]]))
    elif action == "f":
        await q.answer()
        log = await asyncio.to_thread(read_logs, host, name, LONG_LINES)
        if len(log) <= MAX_PRE:
            await q.message.reply_text(f"📜 <b>{html.escape(name)}</b> · last {LONG_LINES} lines\n"
                                       f"<pre>{html.escape(log) or '(nothing)'}</pre>", parse_mode="HTML")
        else:
            await q.message.reply_document(InputFile(io.BytesIO(log.encode()), filename=f"{name}-log.txt"),
                                           caption=f"📜 {name} · last {LONG_LINES} lines")
    elif action == "a":
        await q.answer("Asking the local AI…")
        context.application.create_task(_explain(context.bot, q.message.chat.id, c))
    elif action == "r":
        await q.answer()
        await _edit(q, f"🔁 Restart <b>{html.escape(name)}</b> on the {HOST_LABEL[host]}?",
                    InlineKeyboardMarkup([[InlineKeyboardButton("✅ Restart", callback_data=cb("R", host, name)),
                                           InlineKeyboardButton("❌ Cancel", callback_data=cb("c", host, name))]]))
    elif action == "R":
        await q.answer("Restarting…")
        import autodiag
        ok, msg = await asyncio.to_thread(autodiag.restart_container, name, media=(host == "media"))
        await q.message.reply_text(html.escape(msg), parse_mode="HTML")
        c = await asyncio.to_thread(find, host, name) or c
        text, kb = await asyncio.to_thread(log_screen, c, "c")
        await _edit(q, text, kb)
    else:
        await q.answer("Unknown button")


def register(app) -> None:
    app.add_handler(CommandHandler(["docker", "logs"], docker_cmd))
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^dk:"))
    print("✅ Docker logs: /docker /logs")
