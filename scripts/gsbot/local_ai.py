"""
🔵 local_ai.py — a free AI on your own PC (Ollama), with Claude as backup  (/ai)
=================================================================
Talks to Ollama running on another computer on the LAN (the gaming PC). When
that PC is off or asleep, it can answer with Claude instead (paid, needs
ANTHROPIC_API_KEY), or send it a Wake-on-LAN packet.

Commands
  /ai <question>      ask (keeps a short conversation)
  /ai new             forget the conversation
  /ai status          is the PC up, which models it has, what's loaded on the GPU
  /ai wake            send Wake-on-LAN to the PC
  /ai model           list the models on the PC · /ai model <n or name> picks one (saved) · /ai model auto

Other modules use it too: `await local_ai.ask(prompt)` → (text, source).
autodiag uses it for 🔵 Explain and 🔵 Summarize logs.

Env
  LOCAL_AI_URL               Ollama address, e.g. http://192.168.1.50:11434 (empty = Claude only)
  LOCAL_AI_MODEL             optional preferred model; default = auto (loaded on the GPU, else newest installed)
  LOCAL_AI_TIMEOUT           seconds to wait for an answer (default 180)
  LOCAL_AI_KEEP_ALIVE        how long Ollama keeps the model on the GPU (default 30m); not sent when
                             the model is already loaded (Hermes's), so his stays as it is
  LOCAL_AI_WOL_MAC           the PC's MAC address, for /ai wake
  LOCAL_AI_WOL_BROADCAST     default 255.255.255.255
  LOCAL_AI_FALLBACK          claude (default when ANTHROPIC_API_KEY is set) | off
  LOCAL_AI_FALLBACK_MODEL    default claude-haiku-5-5 (cheapest; e.g. claude-sonnet-5-5 for more depth)
  LOCAL_AI_FALLBACK_EFFORT   default low (quick chat answers)
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import re
import socket
import time
import urllib.error
import urllib.request

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import CommandHandler, ContextTypes


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
URL = _env("LOCAL_AI_URL", "").rstrip("/")
MODEL = _env("LOCAL_AI_MODEL", "")     # empty = use whatever is installed on the PC
TIMEOUT = int(_env("LOCAL_AI_TIMEOUT", "180") or "180")
KEEP_ALIVE = _env("LOCAL_AI_KEEP_ALIVE", "30m")
WOL_MAC = _env("LOCAL_AI_WOL_MAC", "")
WOL_BCAST = _env("LOCAL_AI_WOL_BROADCAST", "255.255.255.255")
FALLBACK = _env("LOCAL_AI_FALLBACK", "claude" if os.environ.get("ANTHROPIC_API_KEY") else "off")
FB_MODEL = _env("LOCAL_AI_FALLBACK_MODEL", "claude-haiku-5-5")
FB_EFFORT = _env("LOCAL_AI_FALLBACK_EFFORT", "low")
HISTORY_TURNS = 6
# Model families from before 2025 (issue #115: mistral:7b is from 2023). Auto mode never picks them;
# /ai model <name> still can. hermes3 is Hermes's own tool model, not a chat model for /ai.
OUTDATED = {f.strip().lower() for f in _env("LOCAL_AI_OUTDATED", ",".join((
    "mistral", "mistral-nemo", "mixtral", "dolphin-mistral", "openhermes", "nous-hermes", "nous-hermes2",
    "hermes3", "hermes3-it", "llama2", "llama2-uncensored", "codellama", "llama3", "llama3.1", "llama3.2",
    "gemma", "gemma2", "codegemma", "qwen", "qwen2", "qwen2.5", "qwen2.5-coder", "phi", "phi3", "phi3.5",
    "orca-mini", "vicuna", "zephyr", "neural-chat", "starling-lm", "tinyllama", "wizardlm2",
))).split(",") if f.strip()}
RECOMMENDED = "qwen3:8b"     # 2025, fits an 8 GB graphics card

SYSTEM = (
    "You are the assistant inside a Telegram bot that runs the owner's Raspberry Pi 4 "
    "home media server (Docker: Plex, Sonarr, Radarr, Bazarr, Jackett, qBittorrent, "
    "Kometa, Watchtower; mergerfs pools under /storage). Answer in short plain text "
    "for a phone screen. No tables. If you're not sure, say so."
)

# /ai chat only: a general assistant. Server and IT work belongs to /hermes, which can actually log in
# and check; /ai can't, so it must not pretend to (other modules keep SYSTEM above).
CHAT_SYSTEM = (
    "You are a friendly, knowledgeable general assistant in a Telegram chat with the owner. Help with "
    "anything: questions, explanations, writing, ideas, translations, recommendations, everyday life. "
    "Answer in the language he writes in, in short plain text for a phone screen. No tables. "
    "If you're not sure, say so. You can't see or control his Raspberry Pi or other servers: if he "
    "asks you to check, fix or look at them, tell him to ask /hermes, his IT agent, which can."
)

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "local_ai_state.json")


def _load_choice() -> str:
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            return (json.load(fh).get("model") or "").strip()
    except (OSError, ValueError):
        return ""


def _save_choice(name: str) -> None:
    try:
        with open(f"{STATE_FILE}.tmp", "w", encoding="utf-8") as fh:
            json.dump({"model": name}, fh)
        os.replace(f"{STATE_FILE}.tmp", STATE_FILE)   # whole file or the old one, never half
    except OSError as e:
        print(f"[ai] can't save model choice: {e}")


_choice = _load_choice() or MODEL   # /ai model <x> (saved) > LOCAL_AI_MODEL > auto
_model = _choice or "auto"          # the model actually used last (for labels)
_tags_cache: tuple[float, list[dict]] = (0.0, [])


class AIUnavailable(Exception):
    pass


def _is_chat_model(m: dict) -> bool:
    name = (m.get("name") or "").lower()
    fam = " ".join((m.get("details") or {}).get("families") or [(m.get("details") or {}).get("family") or ""]).lower()
    return not any(w in name or w in fam for w in ("embed", "bert", "rerank", "clip"))


def installed_models(refresh: bool = False) -> list[dict]:
    """Chat models on the PC, newest first (cached 60 s)."""
    global _tags_cache
    if not refresh and time.time() - _tags_cache[0] < 60 and _tags_cache[1]:
        return _tags_cache[1]
    tags = [m for m in _http("/api/tags", timeout=4).get("models", []) if _is_chat_model(m)]
    tags.sort(key=lambda m: m.get("modified_at") or "", reverse=True)
    _tags_cache = (time.time(), tags)
    return tags


def is_outdated(name: str) -> bool:
    """A model from a family released before 2025 (the part before the ':' tag)."""
    return (name or "").lower().split(":", 1)[0].rsplit("/", 1)[-1] in OUTDATED


def _same(a: str, b: str) -> bool:
    strip = lambda n: (n or "").lower().removesuffix(":latest")
    return strip(a) == strip(b)


def resolve_model(refresh: bool = False) -> str:
    """Which model to use: the saved/configured one if it's installed, else the one already loaded
    on the GPU, else the newest installed, skipping models from before 2025 (OUTDATED) unless
    nothing else is there. Raises when the PC has none."""
    try:
        tags = installed_models(refresh)
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
        raise AIUnavailable(f"can't reach {URL} ({getattr(e, 'reason', e)})")
    names = [m["name"] for m in tags]
    if not names:
        raise AIUnavailable("no models on the PC yet. On the PC run e.g.: ollama pull qwen3:8b")
    if _choice:
        hit = next((n for n in names if _same(n, _choice)), None)
        if hit:
            return hit
        print(f"[ai] model {_choice!r} isn't on the PC; using an installed one instead")
    current = [n for n in names if not is_outdated(n)]
    if not current:
        print(f"[ai] only models from before 2025 on the PC ({', '.join(names)}); on the PC: ollama pull {RECOMMENDED}")
        current = names
    try:
        loaded = [m.get("name") for m in _http("/api/ps", timeout=3).get("models", [])]
        hit = next((n for n in current if any(_same(n, l) for l in loaded)), None)
        if hit:
            return hit
    except Exception:  # noqa: BLE001 — /api/ps is only a hint
        pass
    return current[0]


# =============================================================
# 🔌 Ollama
# =============================================================
def _http(path: str, body: dict | None = None, timeout: float = 5) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(URL + path, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or "{}")


def _strip_think(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()


def _loaded_ctx(name: str) -> int:
    """The context size Ollama loaded `name` with (0 = not loaded, or Ollama doesn't say)."""
    try:
        for m in _http("/api/ps", timeout=3).get("models", []):
            if _same(m.get("name") or m.get("model") or "", name):
                return int(m.get("context_length") or 0)
    except Exception:  # noqa: BLE001 — /api/ps is only a hint
        pass
    return 0


def _ollama_chat(messages: list[dict], schema: dict | None = None, _retry: bool = True) -> str:
    global _model
    _model = resolve_model()
    body = {"model": _model, "messages": messages, "stream": False}
    options: dict = {}
    ctx = _loaded_ctx(_model)
    if ctx:
        # Already loaded (usually Hermes's qwen3:8b): ask with the same context size, or Ollama loads
        # the model again and Hermes's next reply starts cold. Leave its keep-alive as it is too.
        options["num_ctx"] = ctx
    else:
        body["keep_alive"] = KEEP_ALIVE
    if schema:
        body["format"] = schema            # Ollama constrains the output to this JSON schema
        options["temperature"] = 0
    if options:
        body["options"] = options
    try:
        out = _http("/api/chat", body, timeout=TIMEOUT)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        if e.code == 404 and "not found" in detail:
            if _retry:                     # removed from the PC since the last check: pick again
                installed_models(refresh=True)
                return _ollama_chat(messages, schema, _retry=False)
            raise AIUnavailable(f"model {_model} isn't on the PC anymore")
        raise AIUnavailable(f"Ollama error {e.code}: {detail}")
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
        raise AIUnavailable(f"can't reach {URL} ({getattr(e, 'reason', e)})")
    if out.get("error"):
        raise AIUnavailable(out["error"])
    return _strip_think((out.get("message") or {}).get("content", ""))


def is_up() -> bool:
    if not URL:
        return False
    try:
        _http("/api/tags", timeout=2)
        return True
    except Exception:  # noqa: BLE001
        return False


# =============================================================
# 🟠 Claude fallback
# =============================================================
def _has_server_fallback(model: str) -> bool:
    """Haiku models have no server-side fallback; sending `fallbacks` to them returns a 400."""
    return "haiku" not in model.lower()


async def _claude(messages: list[dict], system: str, schema: dict | None = None) -> str:
    try:
        import anthropic
    except ImportError:
        raise AIUnavailable("Claude fallback needs: pip install anthropic")
    client = anthropic.AsyncAnthropic()
    kw = {}
    if _has_server_fallback(FB_MODEL):
        # if this model declines on safety grounds, the API retries on a fallback model
        kw = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    try:
        r = await client.beta.messages.create(
            model=FB_MODEL,
            max_tokens=16000,
            system=system,
            messages=messages,
            output_config={"effort": FB_EFFORT,
                           **({"format": {"type": "json_schema", "schema": schema}} if schema else {})},
            **kw,
        )
    except anthropic.AuthenticationError:
        raise AIUnavailable("Claude: the API key is invalid")
    except anthropic.RateLimitError:
        raise AIUnavailable("Claude: rate limited, try again in a minute")
    except anthropic.APIStatusError as e:
        raise AIUnavailable(f"Claude error {e.status_code}: {getattr(e, 'message', e)}")
    except anthropic.APIConnectionError:
        raise AIUnavailable("Claude: no internet connection")
    if r.stop_reason == "refusal":
        return "(Claude declined to answer this.)"
    return "\n".join(b.text for b in r.content if getattr(b, "type", "") == "text").strip()


# =============================================================
# 🧠 public helper
# =============================================================
async def ask(prompt: str, system: str = SYSTEM, history: list[dict] | None = None,
              allow_fallback: bool = True, schema: dict | None = None) -> tuple[str, str]:
    """Answer with the local model, else Claude. Returns (text, source label).
    With `schema` (a JSON schema) the answer is JSON matching it; use parse_json().
    Background jobs should pass allow_fallback=False so they never cost money."""
    msgs = list(history or []) + [{"role": "user", "content": prompt}]
    local_err = "LOCAL_AI_URL isn't set"
    if URL:
        try:
            text = await asyncio.to_thread(_ollama_chat, [{"role": "system", "content": system}] + msgs, schema)
            return text or "(empty answer)", f"🔵 Local · {_model}"
        except AIUnavailable as e:
            local_err = str(e)
    if allow_fallback and FALLBACK == "claude":
        text = await _claude(msgs, system, schema)
        return text or "(empty answer)", f"🟠 Claude · PC unavailable: {local_err}"
    raise AIUnavailable(local_err)


def parse_json(text: str):
    """JSON from a model answer, tolerating code fences or text around it."""
    t = re.sub(r"^```(?:json)?|```$", "", (text or "").strip(), flags=re.M).strip()
    try:
        return json.loads(t)
    except ValueError:
        m = re.search(r"\{.*\}", t, re.S)
        if m:
            return json.loads(m.group(0))
        raise


def wake() -> str:
    mac = re.sub(r"[^0-9a-fA-F]", "", WOL_MAC)
    if len(mac) != 12:
        return "Set LOCAL_AI_WOL_MAC to the PC's MAC address (e.g. a4:bb:6d:12:34:56)."
    packet = b"\xff" * 6 + bytes.fromhex(mac) * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.sendto(packet, (WOL_BCAST, 9))
    return "⏰ Wake-on-LAN sent. Give it ~30 s, then /ai status."


def status_text() -> str:
    lines = [f"🔵 Local AI · {URL or 'LOCAL_AI_URL not set'}"]
    if URL:
        try:
            names = [m["name"] for m in installed_models(refresh=True)]
            lines.append("PC: up ✅")
            try:
                use = resolve_model()
                how = ("your choice" if _choice and _same(use, _choice) else
                       f"auto: {_choice} isn't installed" if _choice else "auto")
                lines.append(f"Using: {use} ({how})")
            except AIUnavailable as e:
                lines.append(f"Using: nothing ({e})")
            lines.append("On the PC: " + (", ".join(names) or "no models yet") + "  ·  /ai model to pick")
            ps = _http("/api/ps", timeout=3).get("models", [])
            for m in ps:
                vram = m.get("size_vram", 0) / 2**30
                total = m.get("size", 0) / 2**30
                where = "all on GPU" if total and vram >= total * 0.99 else f"{vram:.1f} of {total:.1f} GB on GPU (rest on CPU, slower)"
                lines.append(f"Loaded now: {m.get('name')} · {where}")
            if not ps:
                lines.append("Loaded now: nothing (first answer takes longer)")
        except Exception as e:  # noqa: BLE001
            lines.append(f"PC: unreachable ❌ ({getattr(e, 'reason', e)})")
            if WOL_MAC:
                lines.append("Try /ai wake")
    fb = f"Claude {FB_MODEL}" if FALLBACK == "claude" else "off"
    lines.append(f"Fallback when the PC is off: {fb}")
    return "\n".join(lines)


# =============================================================
# 🎛 /ai
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


async def _typing(bot, chat_id: int, done: asyncio.Event) -> None:
    while not done.is_set():
        try:
            await bot.send_chat_action(chat_id, "typing")
        except TelegramError:
            pass
        try:
            await asyncio.wait_for(done.wait(), timeout=4)
        except asyncio.TimeoutError:
            pass


async def send_answer(bot, chat_id: int, text: str, source: str, secs: float, markup=None,
                      label: str = "") -> None:
    """markup goes on the last chunk only; label (e.g. '🧠 ') goes in front of the header."""
    head = html.escape(label) + f"<b>{html.escape(source.split(' · ')[0])}</b> · {html.escape(' · '.join(source.split(' · ')[1:]))} · {secs:.0f}s"
    starts = list(range(0, max(len(text), 1), 3000))
    for i in starts:
        raw = text[i:i + 3000]
        kb = markup if i == starts[-1] else None
        tag = "blockquote expandable" if len(raw) > 700 else "blockquote"
        try:
            await bot.send_message(chat_id, f"{head}\n<{tag}>{html.escape(raw)}</blockquote>",
                                   parse_mode="HTML", reply_markup=kb)
        except TelegramError:
            await bot.send_message(chat_id, f"{label}{source}\n{raw}", reply_markup=kb)


async def _answer(bot, chat_id: int, chat_data: dict, prompt: str) -> None:
    done = asyncio.Event()
    typing = asyncio.create_task(_typing(bot, chat_id, done))
    t0 = time.time()
    hist = chat_data.setdefault("ai_history", [])
    try:
        text, source = await ask(prompt, system=CHAT_SYSTEM, history=hist[-HISTORY_TURNS * 2:])
        hist += [{"role": "user", "content": prompt}, {"role": "assistant", "content": text}]
        del hist[:-HISTORY_TURNS * 2]
        import ai_mode
        await send_answer(bot, chat_id, text, source, time.time() - t0,
                          label=ai_mode.label(chat_id))   # 🧠 in front while the sticky /ai chat is on
    except AIUnavailable as e:
        hint = " Try /ai wake." if WOL_MAC else ""
        await bot.send_message(chat_id, f"🔵 Local AI unavailable: {e}.{hint}")
    except Exception as e:  # noqa: BLE001
        await bot.send_message(chat_id, f"🔵 AI failed: {type(e).__name__}: {str(e)[:300]}")
    finally:
        done.set()
        typing.cancel()


def _model_cmd(arg: str) -> str:
    """/ai model → list · /ai model <name or number> → use it (saved) · /ai model auto."""
    global _choice
    if not URL:
        return "LOCAL_AI_URL isn't set."
    try:
        names = [m["name"] for m in installed_models(refresh=True)]
        current = resolve_model()
    except (AIUnavailable, OSError) as e:
        return f"Can't read the PC's models: {e}"
    if not arg:
        lines = ["Models on the PC (newest first):"]
        lines += [f"{i}. {n}{'  (before 2025, auto skips it)' if is_outdated(n) else ''}{'  ← in use' if n == current else ''}"
                  for i, n in enumerate(names, 1)]
        if all(is_outdated(n) for n in names):
            lines.append(f"\nAll of these are from before 2025. On the PC: ollama pull {RECOMMENDED}")
        lines.append(f"\nMode: {'your choice (' + _choice + ')' if _choice else 'auto'}")
        lines.append("Pick one: /ai model <number or name> · back to auto: /ai model auto")
        return "\n".join(lines)
    if arg.lower() == "auto":
        _choice = ""
        _save_choice("")
        return f"Auto mode: using {resolve_model()} (the one loaded on the GPU, else the newest)."
    pick = names[int(arg) - 1] if arg.isdigit() and 0 < int(arg) <= len(names) else \
        next((n for n in names if _same(n, arg)), None)
    if not pick:
        return f"{arg} isn't on the PC. Installed: {', '.join(names)}"
    _choice = pick
    _save_choice(pick)
    return f"✅ Using {pick} from now on (saved, survives restarts)."


async def ai_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    args = context.args or []
    low = args[0].lower() if args else ""
    chat_id = update.effective_chat.id
    import ai_mode
    if not args:        # /ai alone: sticky chat, plain messages go to the local AI until /exit
        await ai_mode.enter(context.bot, chat_id, "ai", context.chat_data)
        await update.message.reply_text(
            "/ai <question> · /ai new · /ai status · /ai wake · /ai model <name>")
        return
    if low == "new" and len(args) == 1:
        context.chat_data["ai_history"] = []
        await update.message.reply_text("🆕 Forgot the conversation.")
        await ai_mode.enter(context.bot, chat_id, "ai", context.chat_data)
        return
    if low == "status" and len(args) == 1:
        await update.message.reply_text(await asyncio.to_thread(status_text))
        return
    if low == "wake" and len(args) == 1:
        await update.message.reply_text(await asyncio.to_thread(wake))
        return
    if low == "model" and len(args) <= 2:
        await update.message.reply_text(await asyncio.to_thread(_model_cmd, args[1] if len(args) == 2 else ""))
        return
    await ai_mode.enter(context.bot, chat_id, "ai", context.chat_data)   # follow-ups need no /ai
    # run in the background so the bot keeps answering other things meanwhile
    context.application.create_task(_answer(context.bot, chat_id, context.chat_data, " ".join(args)))


def register(app) -> None:
    app.add_handler(CommandHandler(["ai", "ask"], ai_cmd))
    where = URL or "not set"
    print(f"✅ /ai registered  (local={where}, model={_choice or 'auto (whatever is installed)'}, fallback={FALLBACK})")
