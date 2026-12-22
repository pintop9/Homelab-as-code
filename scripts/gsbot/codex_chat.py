"""
codex_chat.py — talk to OpenAI Codex from Telegram  (/codex, /co)
=================================================================
Runs the Codex CLI on the Pi (`codex exec --json`), in the repo, the same way /claude
runs Claude Code. 🟢 marks Codex, 🟠 marks Claude.

  /co <task>       send one message (keeps the same conversation)
  /co              chat mode on/off: plain text goes to Codex until /co again
  /co new          start a fresh conversation
  /co stop         stop the running task
  /co status       login, version, folder, sandbox, current conversation
  /co log          every step of the current / last run, with command output
  /co usage        plan limits (5-hour / weekly) + tokens      (/usage = Claude + Codex)

Safety: Codex can't ask for approval from Telegram, so it runs in a sandbox instead
(CODEX_SANDBOX): workspace-write (default) = it may edit files in the repo and run
commands there, with no network and no writes elsewhere; read-only = look only.
Only the owner (TELEGRAM_ALLOWED_USER_ID) may use it.

Setup: bash scripts/gsbot/install-codex.sh (installs the CLI and logs in), then /fix → Restart.

Env
  CODEX_BIN          path to codex (default: PATH, ~/.local/bin, ~/.npm-global/bin)
  CODEX_CWD          working folder (default: the repo the bot runs from)
  CODEX_SANDBOX      workspace-write (default) | read-only | danger-full-access
  CODEX_MODEL        optional model override
  CODEX_TIMEOUT_MIN  stop a run after this many minutes (default 30)

Callback prefix "cx:"
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

import ai_usage

try:
    from fixer import redact
except Exception:  # noqa: BLE001
    def redact(text: str) -> str:
        return text

BOT_DIR = os.path.dirname(os.path.abspath(__file__))


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _default_cwd() -> str:
    d = BOT_DIR
    while d != os.path.dirname(d):
        if os.path.isdir(os.path.join(d, ".git")):
            return d
        d = os.path.dirname(d)
    return BOT_DIR


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
CWD = _env("CODEX_CWD") or _default_cwd()
SANDBOX = _env("CODEX_SANDBOX", "workspace-write")
MODEL = _env("CODEX_MODEL")
TIMEOUT = max(1, int(_env("CODEX_TIMEOUT_MIN", "30") or "30")) * 60
SESSIONS_FILE = os.path.join(BOT_DIR, "codex_sessions.json")
TG_LIMIT = 3900
TAG = "🟢 Codex"

_running: dict[int, dict] = {}   # chat id → state of the running task
_last: dict[int, dict] = {}      # chat id → state of the last finished task


# =============================================================
# sessions (one Codex conversation per chat)
# =============================================================
def _sessions() -> dict:
    try:
        with open(SESSIONS_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _set_session(chat_id: int, thread_id: str | None) -> None:
    d = _sessions()
    if thread_id:
        d[str(chat_id)] = thread_id
    else:
        d.pop(str(chat_id), None)
    try:
        with open(f"{SESSIONS_FILE}.tmp", "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        os.replace(f"{SESSIONS_FILE}.tmp", SESSIONS_FILE)   # whole file or the old one, never half
    except OSError as e:
        print(f"[codex] can't save session: {e}")


# =============================================================
# Telegram helpers
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


def _chunks(text: str, limit: int = TG_LIMIT) -> list[str]:
    out = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        cut = cut if cut > limit // 2 else limit
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        out.append(text)
    return out


async def _send(bot, chat_id: int, text: str, **kw):
    msg = None
    for part in _chunks(text):
        try:
            msg = await bot.send_message(chat_id, part, disable_web_page_preview=True, **kw)
        except TelegramError as e:
            print(f"[codex] send failed: {e}")
    return msg


def _short(v, n: int = 300) -> str:
    s = redact(str(v or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _ago(t: float) -> str:
    s = int(time.time() - t)
    return f"{s}s" if s < 60 else f"{s // 60}m {s % 60:02d}s"


def _stop_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⏹ Stop", callback_data="cx:stop"),
                                  InlineKeyboardButton("📜 Log", callback_data="cx:log")]])


# =============================================================
# one run: codex exec --json, events → progress message
# =============================================================
def _new_state(prompt: str) -> dict:
    return {"prompt": prompt, "started": time.time(), "steps": [], "items": {}, "msg": None,
            "proc": None, "usage": None, "error": "", "thread": None, "last_edit": 0.0}


def _render(st: dict, final: str | None = None) -> str:
    lines = [f"{TAG} · " + (final or f"⏳ Working · {_ago(st['started'])}")]
    if st.get("note") and not final:
        lines.append(f"🔁 {st['note'][:120]}")
    icons = {"run": "⏳", "ok": "✅", "err": "❌"}
    for s in st["steps"][-12:]:
        lines.append(f"{icons.get(s['state'], '•')} {s['desc']}")
    if len(st["steps"]) > 12:
        lines.insert(1, f"… {len(st['steps']) - 12} earlier step(s): /co log")
    return "\n".join(lines)


async def _refresh(bot, chat_id: int, st: dict, final: str | None = None, force: bool = False) -> None:
    if not force and final is None and time.time() - st["last_edit"] < 2.5:
        return
    st["last_edit"] = time.time()
    text = _render(st, final)[:TG_LIMIT]
    kb = None if final else _stop_kb()
    try:
        if st["msg"] is None:
            st["msg"] = await bot.send_message(chat_id, text, reply_markup=kb)
        else:
            await st["msg"].edit_text(text, reply_markup=kb)
    except TelegramError as e:
        if "not modified" not in str(e).lower():
            print(f"[codex] progress edit failed: {e}")


def _describe(item: dict) -> str:
    t = item.get("type")
    if t == "command_execution":
        return "💻 " + _short(item.get("command"), 120)
    if t == "file_change":
        changes = item.get("changes") or []
        names = ", ".join(os.path.basename(str(c.get("path", "?"))) for c in changes[:4])
        return f"✏️ {names or 'files'}" + (f" +{len(changes) - 4}" if len(changes) > 4 else "")
    if t == "mcp_tool_call":
        return f"🔌 {item.get('server', '')}.{item.get('tool', '')}"
    if t == "web_search":
        return "🌐 " + _short(item.get("query"), 100)
    if t == "todo_list":
        items = item.get("items") or []
        done = sum(1 for i in items if i.get("completed"))
        return f"🗒 plan {done}/{len(items)}"
    return f"• {t}"


def _cmd(prompt: str, thread: str | None) -> list[str]:
    exe = ai_usage.codex_bin()
    cmd = [exe, "exec"]
    if thread:
        cmd += ["resume", thread]
    cmd += ["--json", "--skip-git-repo-check",
            "-c", f'sandbox_mode="{SANDBOX}"', "-c", 'approval_policy="never"']
    if MODEL:
        cmd += ["-m", MODEL]
    cmd.append(prompt)
    return cmd


async def _handle_event(bot, chat_id: int, st: dict, ev: dict) -> None:
    kind = ev.get("type")
    if kind == "thread.started":
        st["thread"] = ev.get("thread_id")
        if st["thread"]:
            _set_session(chat_id, st["thread"])
    elif kind in ("item.started", "item.updated", "item.completed"):
        item = ev.get("item") or {}
        iid, t = item.get("id"), item.get("type")
        if t == "agent_message":
            if kind == "item.completed" and (item.get("text") or "").strip():
                await _send(bot, chat_id, f"{TAG}\n{redact(item['text'])}")
            return
        if t == "reasoning":
            return
        step = st["items"].get(iid)
        if step is None:
            step = {"desc": _describe(item), "state": "run", "out": "", "t": time.time()}
            st["items"][iid] = step
            st["steps"].append(step)
        step["desc"] = _describe(item)
        if kind == "item.completed":
            status = item.get("status")
            code = item.get("exit_code")
            failed = status == "failed" or (isinstance(code, int) and code != 0)
            step["state"] = "err" if failed else "ok"
            step["out"] = _short(item.get("aggregated_output") or "", 1500)
        await _refresh(bot, chat_id, st)
    elif kind == "turn.completed":
        st["usage"] = ev.get("usage") or {}
    elif kind == "turn.failed":
        st["error"] = _short(((ev.get("error") or {}).get("message")) or "turn failed", 600)
    elif kind == "error":
        msg = _short(ev.get("message") or "error", 600)
        if msg.lower().startswith("reconnecting"):
            # Codex retries a dropped connection by itself: show it, but it isn't a failure
            st["note"] = msg
            await _refresh(bot, chat_id, st)
        else:
            st["error"] = msg


async def _run(bot, chat_id: int, st: dict) -> None:
    final = None
    thread = _sessions().get(str(chat_id))
    try:
        if not ai_usage.codex_bin():
            raise RuntimeError("Codex isn't installed: bash scripts/gsbot/install-codex.sh")
        await _refresh(bot, chat_id, st, force=True)
        proc = await asyncio.create_subprocess_exec(
            *_cmd(st["prompt"], thread), cwd=CWD, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=4 * 1024 * 1024)
        st["proc"] = proc
        if st.get("stopping"):            # Stop was tapped while Codex was still starting
            await _kill(st)
            raise asyncio.CancelledError
        stderr_task = asyncio.create_task(proc.stderr.read())

        async def pump():
            async for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("{"):
                    continue
                try:
                    await _handle_event(bot, chat_id, st, json.loads(line))
                except ValueError:
                    continue

        await asyncio.wait_for(pump(), timeout=TIMEOUT)
        rc = await proc.wait()
        err_tail = (await stderr_task).decode("utf-8", "replace").strip()[-600:]
        u = st["usage"] or {}
        tokens = ""
        if u:
            tokens = f" · {ai_usage._n(int(u.get('input_tokens') or 0))} in / {ai_usage._n(int(u.get('output_tokens') or 0))} out"
            ai_usage.record("codex", input_tokens=int(u.get("input_tokens") or 0),
                            output_tokens=int(u.get("output_tokens") or 0),
                            cached_tokens=int(u.get("cached_input_tokens") or 0))
        if st["error"] or rc != 0:
            msg = st["error"] or _short(err_tail, 600) or f"exit {rc}"
            if "login" in msg.lower() or "auth" in msg.lower() or "401" in msg:
                msg += "\nLog in on the Pi: codex login --device-auth"
            if thread and any(x in msg.lower() for x in ("not found", "no session", "no rollout found")):
                _set_session(chat_id, None)
                msg += "\nThe old conversation is gone: the next message starts a new one."
            st["error"] = msg
            await _send(bot, chat_id, f"❌ {TAG}: {msg}")
            final = f"❌ Failed after {_ago(st['started'])}"
        else:
            final = f"✅ Done · {_ago(st['started'])}{tokens}"
    except asyncio.TimeoutError:
        final = f"⏱ Stopped: over {TIMEOUT // 60} min"
        await _kill(st)
    except asyncio.CancelledError:
        final = f"⏹ Stopped after {_ago(st['started'])}"
        await _kill(st)
    except Exception as e:  # noqa: BLE001 — report anything to the owner
        st["error"] = f"{type(e).__name__}: {redact(str(e))}"
        final = f"❌ Codex failed after {_ago(st['started'])}"
        await _send(bot, chat_id, f"❌ {_short(st['error'], 800)}")
    finally:
        for s in st["steps"]:
            if s["state"] == "run":
                s["state"] = "err"
        await _refresh(bot, chat_id, st, final or f"⚠️ Ended after {_ago(st['started'])}")
        st["proc"] = None
        _last[chat_id] = st
        _running.pop(chat_id, None)


async def _kill(st: dict) -> None:
    p = st.get("proc")
    if p and p.returncode is None:
        try:
            p.terminate()
            await asyncio.wait_for(p.wait(), 5)
        except (ProcessLookupError, asyncio.TimeoutError):
            try:
                p.kill()
            except ProcessLookupError:
                pass


async def start_task(application, bot, chat_id: int, prompt: str) -> str | None:
    """Start a Codex task; returns an error text if one is already running."""
    if chat_id in _running:
        return "Codex is still working on the last message: wait, or /co stop."
    st = _new_state(prompt)
    _running[chat_id] = st
    st["task"] = application.create_task(_run(bot, chat_id, st))
    return None


async def start_from_text(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str | None = None) -> None:
    err = await start_task(context.application, context.bot, update.effective_chat.id,
                           text if text is not None else update.message.text)
    if err:
        await update.message.reply_text(err)


async def _stop(chat_id: int) -> bool:
    st = _running.get(chat_id)
    if not st:
        return False
    st["stopping"] = True
    if st.get("proc") is None:
        # Codex is still starting: cancelling now could leave the new process running
        # unseen. _run kills it the moment it exists, and stops there.
        return True
    await _kill(st)
    t = st.get("task")
    if t and not t.done():
        t.cancel()
    return True


# =============================================================
# status / log
# =============================================================
async def _status_text(chat_id: int) -> str:
    exe = ai_usage.codex_bin()
    lines = [f"{TAG} · status"]
    if not exe:
        lines.append("❌ not installed: bash scripts/gsbot/install-codex.sh")
        return "\n".join(lines)
    for args, label in ((["--version"], "version"), (["login", "status"], "login")):
        try:
            p = await asyncio.create_subprocess_exec(exe, *args, stdout=asyncio.subprocess.PIPE,
                                                     stderr=asyncio.subprocess.STDOUT)
            out, _ = await asyncio.wait_for(p.communicate(), 20)
            lines.append(f"{label}: {_short(out.decode('utf-8', 'replace'), 200)}")
        except (OSError, asyncio.TimeoutError) as e:
            lines.append(f"{label}: ⚠️ {e}")
    lines += [f"folder: {CWD}", f"sandbox: {SANDBOX}" + (f" · model {MODEL}" if MODEL else ""),
              f"conversation: {_sessions().get(str(chat_id)) or 'new (none yet)'}",
              "running: " + (f"yes, {_ago(_running[chat_id]['started'])}" if chat_id in _running else "no")]
    return "\n".join(lines)


def _log_text(chat_id: int) -> str:
    st = _running.get(chat_id) or _last.get(chat_id)
    if not st:
        return f"{TAG}: nothing has run yet."
    lines = [f"{TAG} · log of: {_short(st['prompt'], 200)}"]
    for i, s in enumerate(st["steps"], 1):
        lines.append(f"\n{i}. {s['desc']} [{s['state']}]")
        if s.get("out"):
            lines.append(s["out"])
    if st.get("error"):
        lines.append(f"\n❌ {st['error']}")
    return "\n".join(lines)


# =============================================================
# /codex · /co
# =============================================================
async def codex_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        await update.message.reply_text("🔒 /codex is owner-only (set TELEGRAM_ALLOWED_USER_ID).")
        return
    chat_id = update.effective_chat.id
    arg = " ".join(context.args or []).strip()
    low = arg.lower()
    if low == "new":
        if chat_id in _running:
            await update.message.reply_text("Stop the running task first: /co stop")
            return
        _set_session(chat_id, None)
        await update.message.reply_text(f"{TAG}: 🆕 new conversation.")
        return
    if low == "stop":
        if not await _stop(chat_id):
            await update.message.reply_text("Nothing is running.")
        return
    if low == "status":
        await _send(context.bot, chat_id, await _status_text(chat_id))
        return
    if low == "log":
        await _send(context.bot, chat_id, _log_text(chat_id))
        return
    if low == "usage":
        await ai_usage.send_usage(update.message, "codex")
        return
    if arg:
        await start_from_text(update, context, arg)
        return
    on = not context.chat_data.get("codex_chat")
    context.chat_data["codex_chat"] = on
    if on:
        context.chat_data["claude_chat"] = False   # one AI at a time in chat mode
    await update.message.reply_text(
        f"{TAG}: 💬 chat mode on: your messages now go to Codex. Send /co again to leave."
        if on else f"{TAG}: 👋 chat mode off. Back to the normal bot.")


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    chat_id = q.message.chat.id
    action = q.data.split(":", 1)[1]
    if action == "stop":
        await q.answer("Stopping…" if await _stop(chat_id) else "Nothing is running")
    elif action == "log":
        await q.answer()
        await _send(context.bot, chat_id, _log_text(chat_id))


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^cx:"))
    app.add_handler(CommandHandler(["codex", "co"], codex_cmd))
    # plain text in Codex chat mode is routed by claude_chat.chat_text (both share group -1)
    state = f"codex at {ai_usage.codex_bin()}" if ai_usage.codex_bin() else "codex not installed"
    print(f"✅ /codex, /co registered  ({state}, sandbox {SANDBOX})")
