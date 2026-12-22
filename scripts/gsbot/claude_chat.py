"""
claude_chat.py — talk to Claude Code from Telegram
=================================================================
Runs the Claude Code CLI that is installed on this computer (`claude`, from
`curl -fsSL https://claude.ai/install.sh | bash`), signed in with its own
login (`claude` → /login, i.e. your Claude subscription), not an API key.
The Claude Agent SDK (`pip install claude-agent-sdk`) only drives that CLI
so the bot can stream progress and ask for ✅/❌.
Claude can read files, run shell commands and edit config, so:

  • Only the owner (TELEGRAM_ALLOWED_USER_ID), in their own private chat with
    the bot, may use it. If that is not set, the feature stays off.
  • Auto mode (default): Claude Code's own safety check approves or blocks
    each command, so you aren't asked every time. If the check keeps blocking,
    or auto mode isn't available (old Claude Code or model), it falls back to
    ✅ Allow / ❌ Deny buttons in Telegram. CLAUDE_PERMISSION_MODE=ask asks for
    everything beyond reading files.

Commands
  /claude <message>   send one message (keeps the same conversation)   · short: /cl, /c
  /claude             toggle chat mode: plain text goes to Claude until /claude again
  /btw <question>     quick side question; doesn't interrupt or change the main task
  /claude new         start a fresh conversation
  /claude stop        interrupt the running task
  /claude status      session, folder, and the command to open it in a terminal
  /claude sessions    recent sessions (also ones started in a terminal) → tap to switch
  /claude resume <id> switch to a session by id
  /claude log         every step of the current / last run, with command output
  /claude debug       troubleshooting: versions, key, user, what it's waiting on, CLI errors
  /claude usage       tokens today / 7 days, cost of the bot's runs   (/usage = Claude + Codex)

Env vars
  CLAUDE_CLI_PATH          path to the installed `claude` (default: found on PATH,
                           ~/.local/bin, ~/.claude/local, /usr/local/bin, ~/.npm-global/bin);
                           "bundled" = old behaviour, the SDK's own copy
  CLAUDE_AUTH              login (default: the CLI's own sign-in; ANTHROPIC_API_KEY is
                           hidden from it) | key (use ANTHROPIC_API_KEY, paid per token)
  CLAUDE_TIMEOUT           seconds one /claude message may run before it is stopped (default 1800)
  CLAUDE_BTW_TIMEOUT       seconds for a /btw answer (default 120)
  CLAUDE_CWD               working directory (default: the git clone the bot runs from)
  CLAUDE_MODEL             optional model override (e.g. claude-haiku-5-5 for speed)
  CLAUDE_PERMISSION_MODE   auto (default) | ask | acceptEdits | bypassPermissions
  CLAUDE_MAX_TURNS         agent turns per message (default 30)
  CLAUDE_MAX_BUDGET_USD    spend cap per message, e.g. 1.00 (default: none)
  CLAUDE_APPROVAL_TIMEOUT  seconds to wait for ✅/❌ before denying (default 300)
"""

from __future__ import annotations

import asyncio
import html
import collections
import getpass
import json
import os
import shutil
import time
import uuid

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

try:
    import claude_agent_sdk as sdk
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        ClaudeSDKClient,
        PermissionResultAllow,
        PermissionResultDeny,
        ResultMessage,
        SystemMessage,
        TextBlock,
        ToolResultBlock,
        ToolUseBlock,
        UserMessage,
    )
    _SDK_ERROR = ""
except ImportError as e:  # bot keeps running without it
    sdk = None
    _SDK_ERROR = str(e)

import ai_usage

try:
    from fixer import redact
except Exception:  # noqa: BLE001
    def redact(text: str) -> str:
        return text


def _env(name: str, default: str = "") -> str:
    v = os.environ.get(name, default)
    return v.strip() if isinstance(v, str) else v


BOT_DIR = os.path.dirname(os.path.abspath(__file__))


def _default_cwd() -> str:
    """The git clone the bot runs from, else GSBOT_REPO_DIR, else the bot folder."""
    d = BOT_DIR
    while d != os.path.dirname(d):
        if os.path.isdir(os.path.join(d, ".git")):
            return d
        d = os.path.dirname(d)
    repo = _env("GSBOT_REPO_DIR", "")
    return repo if repo and os.path.isdir(repo) else BOT_DIR


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
CWD = _env("CLAUDE_CWD", "") or _default_cwd()
MODEL = _env("CLAUDE_MODEL", "") or None
PERM_MODES = ("auto", "ask", "acceptEdits", "bypassPermissions")


def _perm_mode(raw: str) -> str:
    """CLAUDE_PERMISSION_MODE, case-insensitive. Blank = auto; unknown = ask (safest)."""
    raw = (raw or "").strip()
    if not raw:
        return "auto"
    for m in PERM_MODES:
        if raw.lower() == m.lower():
            return m
    print(f"⚠️ claude_chat: unknown CLAUDE_PERMISSION_MODE={raw!r}, using ask")
    return "ask"


PERM_MODE = _perm_mode(_env("CLAUDE_PERMISSION_MODE", ""))
MAX_TURNS = int(_env("CLAUDE_MAX_TURNS", "30") or "30")
MAX_BUDGET = float(_env("CLAUDE_MAX_BUDGET_USD", "0") or "0") or None
APPROVAL_TIMEOUT = int(_env("CLAUDE_APPROVAL_TIMEOUT", "300") or "300")
SESSIONS_FILE = os.path.join(BOT_DIR, "claude_sessions.json")
CLI_SETTING = _env("CLAUDE_CLI_PATH", "")
AUTH = (_env("CLAUDE_AUTH", "login") or "login").lower()
TIMEOUT = int(_env("CLAUDE_TIMEOUT", "1800") or "1800")
BTW_TIMEOUT = int(_env("CLAUDE_BTW_TIMEOUT", "120") or "120")

INSTALL_HINT = ("Install Claude Code on this computer, as the same Linux user as the bot:\n"
                "curl -fsSL https://claude.ai/install.sh | bash\n"
                "then run `claude` once and sign in with /login. "
                "Or set CLAUDE_CLI_PATH to where `claude` is.")


def find_cli() -> str | None:
    """The Claude Code CLI installed on this computer, or None.
    systemd services get a short PATH, so the usual install folders are checked too."""
    if CLI_SETTING.lower() == "bundled":
        return None
    if CLI_SETTING:
        p = os.path.expanduser(CLI_SETTING)
        return p if os.path.isfile(p) and os.access(p, os.X_OK) else None
    hit = shutil.which("claude")
    if hit:
        return hit
    home = os.path.expanduser("~")
    for p in (os.path.join(home, ".local/bin/claude"), os.path.join(home, ".claude/local/claude"),
              "/usr/local/bin/claude", os.path.join(home, ".npm-global/bin/claude"),
              "/usr/bin/claude"):
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def cli_problem() -> str | None:
    """Why /claude can't run right now, or None."""
    if _SDK_ERROR:
        return "The bot needs the Claude Agent SDK to drive Claude Code. Run: pip install claude-agent-sdk"
    if CLI_SETTING.lower() == "bundled":
        return None
    if not find_cli():
        if CLI_SETTING:
            return f"CLAUDE_CLI_PATH={CLI_SETTING} is not an executable file.\n" + INSTALL_HINT
        return "Claude Code isn't installed on this computer.\n" + INSTALL_HINT
    return None


def _auth_env() -> dict:
    """With CLAUDE_AUTH=login, hide the API key so the CLI uses its own sign-in.
    (The SDK passes the bot's environment through; an empty value counts as unset.)"""
    if AUTH == "key":
        return {}
    return {"ANTHROPIC_API_KEY": ""} if os.environ.get("ANTHROPIC_API_KEY") else {}

# Tools that never need a ✅ (they only read).
READ_ONLY_TOOLS = ["Read", "Glob", "Grep", "LS", "TodoWrite"]

SYSTEM_APPEND = (
    "You are running on the owner's Raspberry Pi media server (Docker: Plex, "
    "Jellyfin, Sonarr, Radarr, Bazarr, Jackett, qBittorrent, Kometa, Watchtower; "
    "mergerfs pools under /storage). The owner talks to you through a Telegram "
    "bot on their phone, so keep replies short and plain text (no tables). "
    "Never print secrets such as tokens, API keys or passwords.\n"
    "Shell commands run with NO terminal and nobody can type into them. Never run "
    "anything that waits for input or runs forever: use `sudo -n` (fails instead of "
    "asking for a password), `docker logs --tail 100` not `-f`, no `tail -f`, `watch`, "
    "`top`, editors or pagers, add `--no-pager` to systemctl/journalctl, and wrap "
    "anything that might hang in `timeout 60`."
)
NON_INTERACTIVE_ENV = {
    "PAGER": "cat", "GIT_PAGER": "cat", "SYSTEMD_PAGER": "", "GIT_TERMINAL_PROMPT": "0",
    "DEBIAN_FRONTEND": "noninteractive",
}
BTW_APPEND = (
    "This is a quick side question (/btw) asked while you may still be working on "
    "the main task in another process. Answer briefly from what you already know. "
    "You have no tools here."
)

TG_LIMIT = 4000
TICK = 5          # seconds between progress-message refreshes
SHOW_STEPS = 8    # steps shown in the live progress message

# chat_id -> state of the running task (see _new_state)
_running: dict[int, dict] = {}
# chat_id -> state of the last finished task (for /claude log + debug)
_last: dict[int, dict] = {}
# approval id -> Future[bool]
_approvals: dict[str, asyncio.Future] = {}
# CLI stderr, for /claude debug
_stderr: collections.deque = collections.deque(maxlen=40)


# =============================================================
# 💾 session ids (survive bot restarts)
# =============================================================
def _load_sessions() -> dict:
    try:
        with open(SESSIONS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_session(chat_id: int, session_id: str | None) -> None:
    data = _load_sessions()
    if session_id:
        data[str(chat_id)] = session_id
    else:
        data.pop(str(chat_id), None)
    try:
        with open(f"{SESSIONS_FILE}.tmp", "w") as f:
            json.dump(data, f)
        os.replace(f"{SESSIONS_FILE}.tmp", SESSIONS_FILE)   # whole file or the old one, never half
    except OSError:
        pass


def _current_session(chat_id: int) -> str | None:
    st = _running.get(chat_id)
    if st and st.get("session_id"):
        return st["session_id"]
    return _load_sessions().get(str(chat_id))


# =============================================================
# 📤 Telegram helpers
# =============================================================
def _chunks(text: str, limit: int = TG_LIMIT) -> list[str]:
    out = []
    while text:
        if len(text) <= limit:
            out.append(text)
            break
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return out


async def _send(bot, chat_id: int, text: str, **kw):
    msg = None
    for part in _chunks(text.strip() or "…"):
        try:
            msg = await bot.send_message(chat_id, part, **kw)
        except TelegramError as e:
            print(f"[claude] send failed: {e}")
    return msg


CLAUDE_TAG = "🟠 <b>Claude</b>"


async def _send_claude(bot, chat_id: int, text: str, title: str = "") -> None:
    """Claude's own words: orange tag + quote block, so they stand out from the bot."""
    head = CLAUDE_TAG + (f" · {html.escape(title)}" if title else "")
    # 3500 leaves room for the tag and for &amp; etc. that escaping adds
    for part in _chunks(text.strip() or "…", 3500):
        tag = "blockquote expandable" if len(part) > 700 else "blockquote"
        try:
            await bot.send_message(chat_id, f"{head}\n<{tag}>{html.escape(part)}</{tag.split()[0]}>",
                                   parse_mode="HTML")
        except TelegramError:
            await _send(bot, chat_id, f"🟠 Claude{' · ' + title if title else ''}\n{part}")


def _short(v, n: int = 300) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    s = s.strip()
    return s if len(s) <= n else s[:n] + "…"


def _ago(t: float) -> str:
    s = int(time.time() - t)
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


def _describe_tool(name: str, inp: dict) -> str:
    if name == "Bash":
        return f"$ {_short(inp.get('command', ''), 400)}"
    if name in ("Edit", "Write", "MultiEdit", "NotebookEdit", "Read"):
        return f"{name} {inp.get('file_path', '')}"
    if name in ("Glob", "Grep"):
        return f"{name} {inp.get('pattern', '')}"
    if name in ("WebFetch", "WebSearch"):
        return f"{name} {inp.get('url') or inp.get('query', '')}"
    return f"{name} {_short(inp, 200)}"


def _describe_approval(name: str, inp: dict) -> str:
    """What an ✅ Allow would let through, in full: the whole command, and for a file change the
    text that goes in (not just the path). Long ones are cut, and say how much is missing."""
    def body(v, n: int) -> str:
        s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        return s if len(s) <= n else f"{s[:n]}\n… (+{len(s) - n} more characters not shown)"
    path = inp.get("file_path") or inp.get("notebook_path") or ""
    if name == "Bash":
        return "$ " + body(inp.get("command", ""), 3000)
    if name == "Write":
        return f"Write {path}\n── new content ──\n{body(inp.get('content', ''), 2500)}"
    if name == "Edit":
        return (f"Edit {path}\n── replace ──\n{body(inp.get('old_string', ''), 1200)}\n"
                f"── with ──\n{body(inp.get('new_string', ''), 1200)}")
    if name in ("MultiEdit", "NotebookEdit"):
        rest = {k: v for k, v in inp.items() if k not in ("file_path", "notebook_path")}
        return f"{name} {path}\n{body(rest, 2500)}"
    return _describe_tool(name, inp)


def _result_text(block) -> str:
    c = block.content
    if isinstance(c, list):
        c = "\n".join(x.get("text", "") for x in c if isinstance(x, dict))
    return redact(c or "")


def _is_owner(update: Update) -> bool:
    """The owner, in their own private chat with the bot (a private chat's id is
    the user's id). Claude can run commands, so never from a group."""
    u, chat = update.effective_user, update.effective_chat
    return (bool(OWNER_ID) and u is not None and u.id == OWNER_ID
            and chat is not None and chat.id == OWNER_ID)


def _stop_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⏹ Stop", callback_data="cc:stop")]])


# =============================================================
# 📊 live progress message
# =============================================================
def _new_state(prompt: str) -> dict:
    now = time.time()
    return {
        "prompt": prompt, "started": now, "last_event": now, "task": None, "client": None,
        "session_id": None, "steps": [], "tools": {}, "waiting": None, "status_msg": None,
        "result": None, "error": None, "mode": None,
    }


def _render_progress(st: dict, final: str | None = None) -> str:
    lines = ["🟠 Claude · " + (final or f"⏳ Working · {_ago(st['started'])}")]
    if not final:
        if st["waiting"]:
            lines.append(f"🔐 Waiting for you to tap Allow/Deny: {st['waiting']}")
        else:
            running = [s for s in st["steps"] if s["state"] == "run"]
            if running:
                lines.append(f"▶️ Running for {_ago(running[-1]['t'])}: {running[-1]['desc']}")
            else:
                lines.append(f"🤔 Thinking · last activity {_ago(st['last_event'])} ago")
    steps = st["steps"][-SHOW_STEPS:]
    if steps:
        hidden = len(st["steps"]) - len(steps)
        lines.append("")
        if hidden:
            lines.append(f"… {hidden} earlier steps (/claude log)")
        icon = {"run": "▶️", "ok": "✅", "err": "❌", "denied": "🚫"}
        for s in steps:
            line = f"{icon[s['state']]} {_short(s['desc'], 150)}"
            if s.get("out") and s["tool"] == "Bash":
                first = s["out"].strip().splitlines()[:2]
                if first:
                    line += "\n    ↳ " + _short(" | ".join(first), 120)
            lines.append(line)
    return "\n".join(lines)[:TG_LIMIT]


async def _refresh(bot, chat_id: int, st: dict, final: str | None = None) -> None:
    msg = st.get("status_msg")
    if not msg:
        return
    try:
        await bot.edit_message_text(_render_progress(st, final), chat_id=chat_id,
                                    message_id=msg.message_id,
                                    reply_markup=None if final else _stop_kb())
    except TelegramError:
        pass  # "message is not modified", rate limits… next tick will retry


async def _ticker(bot, chat_id: int, st: dict) -> None:
    try:
        while True:
            await asyncio.sleep(TICK)
            await _refresh(bot, chat_id, st)
    except asyncio.CancelledError:
        pass


# =============================================================
# 🤖 running Claude
# =============================================================
def _permission_callback(bot, chat_id: int, st: dict):
    async def can_use_tool(tool_name: str, tool_input: dict, _ctx):
        if tool_name in READ_ONLY_TOOLS:
            return PermissionResultAllow()
        aid = uuid.uuid4().hex[:12]
        fut = asyncio.get_running_loop().create_future()
        _approvals[aid] = fut
        desc = _describe_tool(tool_name, tool_input)
        st["waiting"] = desc
        await _refresh(bot, chat_id, st)
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Allow", callback_data=f"cc:y:{aid}"),
            InlineKeyboardButton("❌ Deny", callback_data=f"cc:n:{aid}"),
        ]])
        await _send(bot, chat_id, redact(f"🟠🔐 Claude wants to run:\n{_describe_approval(tool_name, tool_input)}"),
                    reply_markup=kb)
        try:
            ok = await asyncio.wait_for(fut, timeout=APPROVAL_TIMEOUT)
        except asyncio.TimeoutError:
            ok = False
            await _send(bot, chat_id, "⌛ No answer, denied.")
        finally:
            _approvals.pop(aid, None)
            st["waiting"] = None
            st["last_event"] = time.time()
        await _refresh(bot, chat_id, st)
        if ok:
            return PermissionResultAllow()
        return PermissionResultDeny(message="The owner denied this action in Telegram.")
    return can_use_tool


def _on_stderr(line: str) -> None:
    _stderr.append(f"{time.strftime('%H:%M:%S')} {redact(line.rstrip())}")


def _options(resume: str | None, **extra) -> "ClaudeAgentOptions":
    kw = dict(
        cwd=CWD,
        resume=resume,
        max_turns=MAX_TURNS,
        system_prompt={"type": "preset", "preset": "claude_code", "append": SYSTEM_APPEND},
        setting_sources=["project"],  # load CLAUDE.md from the repo
        env={**NON_INTERACTIVE_ENV, **_auth_env()},
        stderr=_on_stderr,
    )
    cli = find_cli()
    if cli:
        kw["cli_path"] = cli
    if MODEL:
        kw["model"] = MODEL
    if MAX_BUDGET:
        kw["max_budget_usd"] = MAX_BUDGET
    if PERM_MODE in ("auto", "acceptEdits", "bypassPermissions"):
        kw["permission_mode"] = PERM_MODE
    kw.update(extra)
    try:
        return ClaudeAgentOptions(**kw)
    except TypeError:  # older SDK without some field
        # Only drop fields that are nice-to-have. cli_path (which claude), tools and
        # fork_session (/btw stays read-only and off the main conversation) must
        # never be dropped silently.
        for k in ("setting_sources", "stderr"):
            kw.pop(k, None)
        try:
            return ClaudeAgentOptions(**kw)
        except TypeError:
            raise RuntimeError("This claude-agent-sdk is too old for /claude. "
                               "Run: pip install -U claude-agent-sdk") from None


def _note_session(chat_id: int, st: dict, sid: str | None) -> None:
    if sid and sid != st.get("session_id"):
        st["session_id"] = sid
        _save_session(chat_id, sid)   # saved early so /btw and the terminal can use it


_warned_no_auto = False


async def _note_mode(bot, chat_id: int, st: dict, data: dict) -> None:
    """Remember the mode Claude Code really runs in. If auto mode was asked for but
    isn't available (old Claude Code, model or plan), say so once per bot start:
    the ✅/❌ buttons are back until it is."""
    global _warned_no_auto
    mode = (data or {}).get("permissionMode")
    if not mode:
        return
    st["mode"] = mode
    if PERM_MODE == "auto" and mode != "auto" and not _warned_no_auto:
        _warned_no_auto = True
        await _send(bot, chat_id, "ℹ️ Auto mode isn't available to Claude Code here "
                                  f"(it started in {mode} mode), so commands ask for ✅/❌ again. "
                                  "Updating Claude Code (`claude update`) usually fixes it. "
                                  "Details: /claude debug")


async def _run(bot, chat_id: int, st: dict) -> None:
    extra = {}
    # auto keeps the ✅/❌ callback: Claude Code uses it when its check keeps
    # blocking, or when auto mode isn't available and it starts in manual mode.
    if PERM_MODE != "bypassPermissions":
        extra = {"allowed_tools": READ_ONLY_TOOLS,
                 "can_use_tool": _permission_callback(bot, chat_id, st)}
    ticker = asyncio.create_task(_ticker(bot, chat_id, st))
    final = None
    async def converse():
        nonlocal final
        opts = _options(_load_sessions().get(str(chat_id)), **extra)
        async with ClaudeSDKClient(options=opts) as client:
            st["client"] = client
            await client.query(st["prompt"])
            async for msg in client.receive_response():
                st["last_event"] = time.time()
                if isinstance(msg, SystemMessage):
                    _note_session(chat_id, st, (msg.data or {}).get("session_id"))
                    if msg.subtype in ("init", "status"):
                        await _note_mode(bot, chat_id, st, msg.data)
                elif isinstance(msg, AssistantMessage):
                    _note_session(chat_id, st, getattr(msg, "session_id", None))
                    for block in msg.content:
                        if isinstance(block, TextBlock) and block.text.strip():
                            await _send_claude(bot, chat_id, block.text)
                            st["last_text"] = block.text
                        elif isinstance(block, ToolUseBlock):
                            step = {"tool": block.name, "desc": _describe_tool(block.name, block.input),
                                    "state": "run", "t": time.time(), "out": ""}
                            st["steps"].append(step)
                            st["tools"][block.id] = step
                    await _refresh(bot, chat_id, st)
                elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
                    for block in msg.content:
                        if isinstance(block, ToolResultBlock):
                            step = st["tools"].get(block.tool_use_id)
                            if step:
                                step["out"] = _result_text(block)
                                denied = "denied this action" in step["out"]
                                step["state"] = "denied" if denied else ("err" if block.is_error else "ok")
                    await _refresh(bot, chat_id, st)
                elif isinstance(msg, ResultMessage):
                    _note_session(chat_id, st, msg.session_id)
                    st["result"] = msg
                    cost = f" · ${msg.total_cost_usd:.3f}" if msg.total_cost_usd else ""
                    u = getattr(msg, "usage", None) or {}
                    if isinstance(u, dict):
                        ai_usage.record(
                            "claude",
                            input_tokens=int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0),
                            output_tokens=int(u.get("output_tokens") or 0),
                            cached_tokens=int(u.get("cache_read_input_tokens") or 0),
                            cost_usd=msg.total_cost_usd, turns=msg.num_turns)
                    icon = "⚠️ Finished with an error" if msg.is_error else "✅ Done"
                    hint = _error_hint(f"{st.get('last_text', '')} {getattr(msg, 'result', '') or ''}") \
                        if msg.is_error else ""
                    if hint:
                        await _send(bot, chat_id, hint.strip())
                    final = f"{icon} · {msg.num_turns} turns · {msg.duration_ms / 1000:.0f}s{cost}"

    try:
        await asyncio.wait_for(converse(), timeout=TIMEOUT)
    except asyncio.TimeoutError:
        st["error"] = f"Timed out after {TIMEOUT}s (CLAUDE_TIMEOUT)"
        final = f"⏱ Stopped: no result after {_ago(st['started'])}"
        await _send(bot, chat_id, f"⏱ Claude took longer than {TIMEOUT // 60} min and was stopped. "
                                  "Ask again to continue (the conversation is kept).")
    except asyncio.CancelledError:
        final = f"⏹ Stopped after {_ago(st['started'])}"
    except Exception as e:  # noqa: BLE001 — report anything to the owner
        st["error"] = f"{type(e).__name__}: {redact(str(e))}"
        final = f"❌ Claude failed after {_ago(st['started'])}"
        await _send(bot, chat_id, f"❌ {_short(st['error'], 800)}{_error_hint(st['error'])}\nMore: /claude debug")
    finally:
        ticker.cancel()
        for s in st["steps"]:
            if s["state"] == "run":
                s["state"] = "err"
        await _refresh(bot, chat_id, st, final or f"⚠️ Ended after {_ago(st['started'])}")
        st["client"] = None
        _last[chat_id] = st
        _running.pop(chat_id, None)


async def start_task(application, bot, chat_id: int, prompt: str) -> str | None:
    """Start a Claude run in the background. Returns why it couldn't start, or None.
    Also used by other modules (e.g. autodiag's 🟠 Ask Claude button).
    Callers must check the user is the owner first."""
    problem = cli_problem()
    if problem:
        return problem
    if not OWNER_ID:
        return "🔒 Claude is owner-only (set TELEGRAM_ALLOWED_USER_ID)."
    if chat_id != OWNER_ID:
        return "🔒 Claude only runs in your private chat with the bot."
    if chat_id in _running:
        return ("⏳ Claude is still working on the last message.\n"
                "/btw <question> asks something on the side · /claude stop cancels it")
    st = _new_state(prompt)
    _running[chat_id] = st
    st["status_msg"] = await _send(bot, chat_id, _render_progress(st), reply_markup=_stop_kb(),
                                   disable_notification=True)
    # Run in the background: handlers run one at a time, and the ✅/❌
    # buttons must still get through while Claude waits on them.
    st["task"] = application.create_task(_run(bot, chat_id, st))
    return None


async def _start(update: Update, context: ContextTypes.DEFAULT_TYPE, prompt: str) -> None:
    err = await start_task(context.application, context.bot, update.effective_chat.id, prompt)
    if err:
        await update.message.reply_text(err)


async def _stop(chat_id: int) -> bool:
    st = _running.get(chat_id)
    if not st:
        return False
    for fut in list(_approvals.values()):
        if not fut.done():
            fut.set_result(False)
    client = st.get("client")
    try:
        if client:
            await asyncio.wait_for(client.interrupt(), timeout=5)
    except Exception:  # noqa: BLE001
        pass
    if st.get("task"):
        st["task"].cancel()
    return True


# =============================================================
# 💭 /btw — side question
# =============================================================
async def _btw(bot, chat_id: int, question: str) -> None:
    sid = _current_session(chat_id)
    extra = {"tools": [], "max_turns": 1,
             "system_prompt": {"type": "preset", "preset": "claude_code",
                               "append": SYSTEM_APPEND + "\n" + BTW_APPEND}}
    if sid:
        extra["fork_session"] = True   # read the main conversation, never write to it
    started = time.time()
    try:
        answer = []

        async def ask():
            async with ClaudeSDKClient(options=_options(sid, **extra)) as client:
                await client.query(question)
                async for msg in client.receive_response():
                    if isinstance(msg, AssistantMessage):
                        answer.extend(b.text for b in msg.content if isinstance(b, TextBlock))
        await asyncio.wait_for(ask(), timeout=BTW_TIMEOUT)
        text = "\n".join(a for a in answer if a.strip()) or "(no answer)"
        await _send_claude(bot, chat_id, text, title=f"💭 btw · {_ago(started)}")
    except asyncio.TimeoutError:
        await _send(bot, chat_id, f"💭 btw: no answer after {BTW_TIMEOUT}s (CLAUDE_BTW_TIMEOUT)")
    except Exception as e:  # noqa: BLE001
        await _send(bot, chat_id, f"💭 btw failed: {type(e).__name__}: {_short(redact(str(e)), 500)}")


async def btw_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_owner(update):
        return
    q = " ".join(context.args or []).strip()
    if not q:
        await update.message.reply_text(
            "/btw <question> — ask something on the side. It sees the current conversation, "
            "doesn't interrupt the running task, and isn't added to it.")
        return
    problem = cli_problem()
    if problem:
        await update.message.reply_text(problem)
        return
    await context.bot.send_chat_action(update.effective_chat.id, "typing")
    context.application.create_task(_btw(context.bot, update.effective_chat.id, q))


# =============================================================
# 🛠 status / sessions / log / debug
# =============================================================
def _terminal_cmd(sid: str | None) -> str:
    user = getpass.getuser()
    cmd = f"cd {CWD} && claude " + (f"--resume {sid}" if sid else "--continue")
    if user == "root":
        return f"sudo -i\n{cmd}"
    return f"(as user {user})\n{cmd}"


def _perm_text(chat_id: int) -> str:
    """Setting, plus what the current or last run really used if that differs."""
    st = _running.get(chat_id) or _last.get(chat_id) or {}
    real = st.get("mode")
    if real and real != PERM_MODE and not (PERM_MODE == "ask" and real == "default"):
        return f"{PERM_MODE} (last run: {real})"
    return PERM_MODE


def _status_text(chat_id: int, context) -> str:
    sid = _current_session(chat_id)
    st = _running.get(chat_id)
    run = "no"
    if st:
        run = f"yes, {_ago(st['started'])}" + (" · waiting for your approval" if st["waiting"] else "")
    return (f"Session: {sid or 'none yet (starts with your first message)'}\n"
            f"Folder: {CWD}\nPermissions: {_perm_text(chat_id)} · Model: {MODEL or 'default'}\n"
            f"Chat mode: {'on' if context.chat_data.get('claude_chat') else 'off'}\n"
            f"Running: {run}\n\n"
            f"Open this conversation in an SSH terminal:\n{_terminal_cmd(sid)}\n"
            f"Don't use it in Telegram and the terminal at the same moment.")


def _log_text(chat_id: int) -> str:
    st = _running.get(chat_id) or _last.get(chat_id)
    if not st:
        return "No run yet."
    head = "Current run" if chat_id in _running else "Last run"
    out = [f"{head} · started {_ago(st['started'])} ago\nPrompt: {_short(st['prompt'], 300)}", ""]
    icon = {"run": "▶️", "ok": "✅", "err": "❌", "denied": "🚫"}
    for i, s in enumerate(st["steps"][-30:], 1):
        out.append(f"{i}. {icon[s['state']]} {s['desc']}")
        if s.get("out"):
            out.append("   " + _short(s["out"], 400).replace("\n", "\n   "))
    if not st["steps"]:
        out.append("(no tool steps)")
    if st.get("error"):
        out += ["", f"Error: {st['error']}"]
    return "\n".join(out)


def _error_hint(err: str) -> str:
    low = err.lower()
    if any(w in low for w in ("not logged in", "not signed in", "isn't signed in", "please run /login",
                              "invalid api key", "authentication error", "oauth token has expired",
                              "credit balance is too low")):
        return ("\n\n🔑 Sign Claude Code in on this computer: open a terminal as the bot's "
                "Linux user, run `claude`, then /login.")
    if "cli not found" in low or "clinotfound" in low:
        return "\n\n" + INSTALL_HINT
    return ""


def _cli_exe() -> str:
    cli = find_cli()
    if cli:
        return cli
    p = os.path.join(os.path.dirname(sdk.__file__), "_bundled", "claude") if sdk else ""
    return p if p and os.path.exists(p) else "claude"


def _cli_version() -> str:
    try:
        import subprocess
        r = subprocess.run([_cli_exe(), "--version"], capture_output=True, text=True, timeout=20)
        return (r.stdout or r.stderr).strip() or "?"
    except Exception as e:  # noqa: BLE001
        return f"not found ({type(e).__name__})"


async def _debug_text(chat_id: int) -> str:
    if AUTH == "key":
        key = ("ANTHROPIC_API_KEY" if os.environ.get("ANTHROPIC_API_KEY") else "MISSING ❌")
    elif os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        key = "CLAUDE_CODE_OAUTH_TOKEN (subscription token)"
    else:
        creds = os.path.exists(os.path.expanduser("~/.claude/.credentials.json"))
        key = ("the CLI's own login (~/.claude)" if creds else
               "the CLI's own login: none found ❌ run `claude` → /login as this user")
    cli = find_cli()
    where = (cli or ("SDK's bundled copy (CLAUDE_CLI_PATH=bundled)" if CLI_SETTING.lower() == "bundled"
                     else "not installed ❌"))
    lines = [
        "🛠 Claude debug",
        f"SDK: {getattr(sdk, '__version__', '?') if sdk else 'not installed: ' + _SDK_ERROR}",
        f"CLI: {where}",
        f"CLI version: {await asyncio.to_thread(_cli_version) if (cli or sdk) else '-'}",
        f"Auth: {key} (CLAUDE_AUTH={AUTH})",
        f"Timeout: {TIMEOUT}s per message · /btw {BTW_TIMEOUT}s",
        f"Linux user: {getpass.getuser()} (sessions live in ~/.claude of this user)",
        f"Folder: {CWD} {'' if os.path.isdir(CWD) else '❌ does not exist'}",
        f"Permissions: {_perm_text(chat_id)} · Model: {MODEL or 'default'} · max turns {MAX_TURNS}",
        f"Pending approvals: {sum(1 for f in _approvals.values() if not f.done())}",
    ]
    st = _running.get(chat_id)
    if st:
        lines.append(f"Running {_ago(st['started'])} · last event {_ago(st['last_event'])} ago")
        if st["waiting"]:
            lines.append(f"→ Waiting for your Allow/Deny: {st['waiting']}")
        for s in st["steps"]:
            if s["state"] == "run":
                lines.append(f"→ Command running {_ago(s['t'])}: {s['desc']}")
        lines.append("Stuck? /claude stop, then ask again (it keeps the conversation).")
    else:
        lines.append("Running: no")
    last = _last.get(chat_id)
    if last and last.get("error"):
        lines.append(f"Last error: {_short(last['error'], 500)}")
    lines += ["", "CLI stderr (latest):"]
    lines += list(_stderr)[-15:] or ["(empty)"]
    return "\n".join(lines)


def _sessions_view(chat_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    try:
        items = sdk.list_sessions(directory=CWD, limit=8)
    except Exception as e:  # noqa: BLE001
        return f"Couldn't list sessions: {type(e).__name__}: {e}", None
    if not items:
        return "No sessions in this folder yet.", None
    cur = _current_session(chat_id)
    lines, rows = ["Recent sessions (tap to switch):"], []
    for i, s in enumerate(items, 1):
        title = _short(s.custom_title or s.summary or s.first_prompt or "(untitled)", 60)
        age = _ago(s.last_modified / 1000)
        mark = " ← current" if s.session_id == cur else ""
        lines.append(f"{i}. {title} · {age} ago{mark}\n   {s.session_id}")
        rows.append([InlineKeyboardButton(f"{i}. {_short(title, 30)}", callback_data=f"cc:r:{s.session_id}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


# =============================================================
# 🎛 handlers
# =============================================================
async def claude_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_owner(update):
        await update.message.reply_text("🔒 /claude is owner-only, in your private chat with the bot "
                                        "(set TELEGRAM_ALLOWED_USER_ID).")
        return
    chat_id = update.effective_chat.id
    args = context.args or []
    arg = " ".join(args).strip()
    low = arg.lower()

    if low == "new":
        if chat_id in _running:
            await update.message.reply_text("Stop the running task first: /claude stop")
            return
        _save_session(chat_id, None)
        await update.message.reply_text("🆕 New conversation.")
        return
    if low == "stop":
        if not await _stop(chat_id):
            await update.message.reply_text("Nothing is running.")
        return
    if low == "status":
        await _send(context.bot, chat_id, _status_text(chat_id, context))
        return
    if low == "log":
        await _send(context.bot, chat_id, _log_text(chat_id))
        return
    if low == "debug":
        await _send(context.bot, chat_id, await _debug_text(chat_id))
        return
    if low == "usage":
        await ai_usage.send_usage(update.message, "claude")
        return
    if low == "sessions" and not _SDK_ERROR:
        text, kb = _sessions_view(chat_id)
        await _send(context.bot, chat_id, text, reply_markup=kb)
        return
    if args and args[0].lower() == "resume" and len(args) == 2:
        if chat_id in _running:
            await update.message.reply_text("Stop the running task first: /claude stop")
            return
        _save_session(chat_id, args[1])
        await update.message.reply_text(f"🔗 Switched to session {args[1]}. Your next message continues it.")
        return
    if arg:
        await _start(update, context, arg)
        return

    on = not context.chat_data.get("claude_chat")
    context.chat_data["claude_chat"] = on
    if on:
        context.chat_data["codex_chat"] = False   # one AI at a time in chat mode
    await update.message.reply_text(
        "💬 Chat mode on: your messages now go to Claude. Send /claude again to leave."
        if on else "👋 Chat mode off. Back to the normal bot.")


async def chat_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs before the bot's normal text handler; takes the message in chat mode.
    Also routes Codex's chat mode (/co): both would sit in handler group -1, where only
    the first matching handler runs, so this one handler serves both."""
    if not _is_owner(update):
        return
    if context.chat_data.get("codex_chat"):
        import codex_chat
        await codex_chat.start_from_text(update, context)
        raise ApplicationHandlerStop
    if not context.chat_data.get("claude_chat"):
        return
    await _start(update, context, update.message.text)
    raise ApplicationHandlerStop


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    chat_id = q.message.chat.id if q.message else update.effective_chat.id
    parts = q.data.split(":", 2)
    if parts[1] == "stop":
        await q.answer("Stopping…" if await _stop(chat_id) else "Nothing is running")
        return
    if parts[1] == "r":
        if chat_id in _running:
            await q.answer("Stop the running task first", show_alert=True)
            return
        _save_session(chat_id, parts[2])
        await q.answer("Switched")
        await _send(context.bot, chat_id, f"🔗 Switched to session {parts[2]}. Your next message continues it.")
        return
    choice, aid = parts[1], parts[2]
    fut = _approvals.get(aid)
    if not fut or fut.done():
        await q.answer("Already answered or expired")
        return
    fut.set_result(choice == "y")
    await q.answer("Allowed, running…" if choice == "y" else "Denied")
    try:
        await q.edit_message_text(f"{q.message.text}\n\n{'✅ allowed' if choice == 'y' else '❌ denied'}")
    except TelegramError:
        pass


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^cc:"))
    app.add_handler(CommandHandler(["claude", "cl", "c"], claude_cmd))
    app.add_handler(CommandHandler("btw", btw_cmd))
    # group -1 runs before the bot's own text handler (group 0)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat_text), group=-1)
    problem = cli_problem()
    state = (problem.splitlines()[0] if problem else
             f"cli={find_cli() or 'bundled'}, auth={AUTH}, perm={PERM_MODE}, cwd={CWD}")
    if not OWNER_ID:
        state = "disabled: TELEGRAM_ALLOWED_USER_ID not set"
    print(f"✅ /claude registered  ({state})")
