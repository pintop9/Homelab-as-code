"""
💬 whatsapp_watch.py — keep the WhatsApp bot running, and tell you each time it restarts
=================================================================
The WhatsApp translator bot (whatsapp-bot/, a systemd service on this Pi, not Docker)
already restarts itself when it crashes or WhatsApp disconnects (Restart=always), and
exits when WhatsApp stays offline for 5 minutes (whatsapp-bot/health.js). Nobody heard
about any of it. Every WA_WATCH_INTERVAL seconds (default 120) this looks at:

  - systemd:   systemctl show whatsapp-bot (no sudo needed): running? restarted?
  - heartbeat: whatsapp-bot/health.json, written by the bot every 30 s, with
               WhatsApp's state (starting, qr, online, offline)

and sends you one Telegram message when:

  ♻️ it restarted by itself      with why (whatsapp-bot/last-exit.json, else systemd's log)
  🧊 it's frozen                 running, but the heartbeat stopped for WA_FROZEN_SECONDS
                                 (default 300): Node itself is stuck, which systemd can't see.
                                 It restarts it (sudo rule from whatsapp-bot/install.sh, else
                                 it ends the stuck process, same user, and systemd starts a new one)
  🔴 it's stopped                after WA_DOWN_CHECKS checks (default 2). systemd gave up
                                 (6 starts in an hour): it starts it again. Stopped by hand
                                 (systemctl stop): only a message, with a 🔄 Restart button
  📱 it needs linking again      a QR code is waiting (unlinked on the phone): restarting won't help
  ✅ it's back                   after a 🔴 message

Restarts by you, by install.sh or by a reboot send nothing.

Loop guard: at most WA_MAX_RESTARTS restarts by this watcher in WA_COOLDOWN_HOURS (default 3 in 6 h).
After that: a message with 🔄 Restart / 📜 Logs buttons, no restart.

Env
  WA_WATCH            on (default) | alert (messages only, never restarts) | off
  WA_WATCH_INTERVAL   seconds between checks (default 120)
  WA_FROZEN_SECONDS   heartbeat older than this = frozen (default 300)
  WA_DOWN_CHECKS      checks in a row stopped before a message (default 2)
  WA_MAX_RESTARTS     restarts by this watcher per WA_COOLDOWN_HOURS (default 3)
  WA_COOLDOWN_HOURS   default 6
  WA_SERVICE          systemd service name (default whatsapp-bot)
  WA_BOT_DIR          the bot's folder (default: whatsapp-bot/ in this checkout)

/whatsapp: its state now, with 🔄 Restart and 📜 Logs.  Callback prefix "wa:"
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import shutil
import signal
import subprocess
import time

try:
    import alert_log as _alert_log
except Exception:  # noqa: BLE001 — the history is optional, alerts are not
    _alert_log = None


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _num(name: str, default: float, low: float, high: float) -> float:
    try:
        return max(low, min(high, float(_env(name, str(default)))))
    except ValueError:
        return default


HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "whatsapp_watch_state.json")
OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
MODE = _env("WA_WATCH", "on").lower()
if MODE in ("0", "no", "false"):
    MODE = "off"
elif MODE not in ("on", "alert", "off"):
    MODE = "on"
INTERVAL = int(_num("WA_WATCH_INTERVAL", 120, 30, 3600))
FROZEN = _num("WA_FROZEN_SECONDS", 300, 90, 3600)
DOWN_CHECKS = int(_num("WA_DOWN_CHECKS", 2, 1, 20))
MAX_RESTARTS = int(_num("WA_MAX_RESTARTS", 3, 0, 20))
COOLDOWN = _num("WA_COOLDOWN_HOURS", 6, 0.5, 168) * 3600
SERVICE = _env("WA_SERVICE", "whatsapp-bot")
BOT_DIR = _env("WA_BOT_DIR") or os.path.abspath(os.path.join(HERE, "..", "..", "whatsapp-bot"))
HISTORY_DAYS = 7


# =============================================================
# 🔎 looking (blocking: run in a thread)
# =============================================================
def _run(args: list[str], timeout: int = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except FileNotFoundError:
        return 127, f"{args[0]}: not installed"
    except subprocess.TimeoutExpired:
        return 124, f"{' '.join(args)}: timed out after {timeout}s"


def _systemctl() -> str:
    return shutil.which("systemctl") or "systemctl"


def parse_show(out: str) -> dict:
    """`systemctl show -p …` output (KEY=value lines) → what the watcher uses."""
    kv = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)

    def num(key: str) -> int:
        try:
            return int(kv.get(key, "0") or 0)
        except ValueError:
            return 0
    return {"installed": kv.get("LoadState") == "loaded", "active": kv.get("ActiveState", ""),
            "sub": kv.get("SubState", ""), "result": kv.get("Result", ""), "pid": num("MainPID"),
            "nrestarts": num("NRestarts"), "start": num("ExecMainStartTimestampMonotonic")}


def _read_json(name: str) -> dict | None:
    try:
        with open(os.path.join(BOT_DIR, name), encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def observe() -> dict:
    """systemd's view of the service plus the bot's heartbeat. installed=False when there is no
    such service here (or no systemd): then the watcher does nothing."""
    rc, out = _run([_systemctl(), "show", SERVICE, "-p",
                    "LoadState,ActiveState,SubState,Result,NRestarts,MainPID,ExecMainStartTimestampMonotonic"], 15)
    if rc != 0:
        return {"installed": False}
    obs = parse_show(out)
    # systemd's monotonic clock is CLOCK_MONOTONIC, the same as Python's time.monotonic() on Linux
    obs["uptime"] = time.monotonic() - obs["start"] / 1e6 if obs.get("start") else 0.0
    obs["hb"] = _read_json("health.json")
    return obs


def exit_reason(old_pid: int) -> str:
    """Why the previous process ended: the bot's own note when it's about that process, else the
    last line systemd wrote about it."""
    note = _read_json("last-exit.json")
    if note and old_pid and note.get("pid") == old_pid and note.get("reason"):
        return str(note["reason"])
    rc, out = _run(["journalctl", "-u", SERVICE, "-n", "80", "--no-pager", "-o", "cat"], 15)
    if rc == 0:
        for line in reversed(out.splitlines()):
            low = line.lower()
            if "oom" in low:
                return "out of memory (MemoryMax): systemd killed it"
            if "failed with result" in low or "main process exited" in low:
                return line.strip()[-200:]
    return ""


# =============================================================
# 🧠 deciding (pure: tested)
# =============================================================
def _hb_age(obs: dict, now: float) -> float | None:
    hb = obs.get("hb") or {}
    if not hb or hb.get("pid") != obs.get("pid"):
        return None          # no heartbeat yet, or an old one from the previous process
    try:
        return now - float(hb.get("at", 0)) / 1000
    except (TypeError, ValueError):
        return None


def decide(state: dict, obs: dict, now: float, *, mode: str = MODE, frozen: float = FROZEN,
           down_checks: int = DOWN_CHECKS, max_restarts: int = MAX_RESTARTS,
           cooldown: float = COOLDOWN) -> list[dict]:
    """Updates state, returns actions:
      {"do": "restarted", "n": how many, "old_pid": …}   it restarted by itself since the last look
      {"do": "frozen", "restart": bool}                   heartbeat stopped (restart=False: loop guard / alert mode)
      {"do": "down", "restart": bool, "failed": bool}     stopped for down_checks looks
      {"do": "up"}                                        running again after a "down"
      {"do": "link"}                                      a QR code is waiting
    """
    if not obs.get("installed"):
        return []
    acts: list[dict] = []
    restarts = state["restarts"] = [t for t in state.get("restarts", []) if now - t < cooldown]
    may_restart = mode == "on" and len(restarts) < max_restarts

    # ♻️ restarted by itself: systemd's restart count went up (by you, install.sh or a reboot: it doesn't)
    if "start" in state and obs.get("start") and obs["start"] != state["start"]:
        gained = obs.get("nrestarts", 0) - state.get("nrestarts", 0)
        if gained > 0 and not state.get("ours"):
            acts.append({"do": "restarted", "n": gained, "old_pid": state.get("pid", 0)})
            state.setdefault("history", []).append(now)
        state.pop("frozen_alerted", None)
    state.pop("ours", None)
    state.update({"start": obs.get("start", 0), "nrestarts": obs.get("nrestarts", 0), "pid": obs.get("pid", 0)})
    state["history"] = [t for t in state.get("history", []) if now - t < HISTORY_DAYS * 86400]

    running = obs.get("active") in ("active", "activating", "reloading", "deactivating")
    if not running:
        state["down"] = state.get("down", 0) + 1
        if state["down"] >= down_checks and not state.get("down_alerted"):
            state["down_alerted"] = now
            failed = obs.get("active") == "failed"
            # stopped by hand (inactive): yours to start. Failed (systemd gave up): start it again.
            restart = failed and may_restart
            if restart:
                restarts.append(now)
                state["ours"] = True
            acts.append({"do": "down", "restart": restart, "failed": failed})
        return acts
    state["down"] = 0
    if state.pop("down_alerted", None):
        acts.append({"do": "up"})

    hb = obs.get("hb") or {}
    age = _hb_age(obs, now)
    if age is not None and hb.get("state") == "qr":
        if not state.get("link_alerted"):
            state["link_alerted"] = now
            acts.append({"do": "link"})
    elif age is not None and hb.get("state") == "online":
        state.pop("link_alerted", None)

    if obs.get("active") == "active" and age is not None and age > frozen and obs.get("uptime", 0) > frozen:
        if may_restart:
            restarts.append(now)
            state["ours"] = True
            acts.append({"do": "frozen", "restart": True, "age": age})
        elif not state.get("frozen_alerted") or now - state["frozen_alerted"] >= cooldown:
            state["frozen_alerted"] = now
            acts.append({"do": "frozen", "restart": False, "age": age})
    return acts


def _load() -> dict:
    try:
        with open(STATE_FILE) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(state: dict) -> None:
    try:
        with open(f"{STATE_FILE}.tmp", "w") as f:
            json.dump(state, f)
        os.replace(f"{STATE_FILE}.tmp", STATE_FILE)
    except OSError:
        pass


# =============================================================
# 🔧 acting (blocking)
# =============================================================
def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def restart_bot(pid: int = 0) -> tuple[bool, str]:
    """(done, how). systemctl restart through the sudo rule whatsapp-bot/install.sh writes; without it,
    end the stuck process (it runs as this same user) and systemd starts a new one."""
    sc = _systemctl()
    _run(["sudo", "-n", sc, "reset-failed", SERVICE], 15)
    rc, out = _run(["sudo", "-n", sc, "restart", SERVICE], 90)
    if rc == 0:
        return True, "restarted"
    if pid and _alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
            for _ in range(15):
                time.sleep(1)
                if not _alive(pid):
                    break
            else:
                os.kill(pid, signal.SIGKILL)
            return True, "ended the stuck process; systemd starts a new one"
        except PermissionError:
            out = "it runs as another user and the sudo rule isn't installed"
        except ProcessLookupError:
            return True, "it had just ended; systemd starts a new one"
    return False, out[-300:] or "the sudo rule isn't installed"


def wait_running(old_pid: int, timeout: float = 60) -> bool:
    """True once systemd runs a new process (WhatsApp itself takes another minute to connect)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        obs = observe()
        if obs.get("active") == "active" and obs.get("pid") and obs.get("pid") != old_pid:
            return True
        time.sleep(5)
    return False


def logs(n: int = 40) -> str:
    rc, out = _run(["journalctl", "-u", SERVICE, "-n", str(n), "--no-pager", "-o", "short-iso"], 15)
    try:
        import autodiag
        out = autodiag.redact(out)
    except Exception:  # noqa: BLE001
        pass
    return out if rc == 0 else f"journalctl failed: {out[-300:]}"


# =============================================================
# 📨 messages
# =============================================================
def _esc(s: str) -> str:
    return html.escape(s or "")


def _mins(seconds: float) -> str:
    m = max(1, round(seconds / 60))
    return f"{m} min" if m < 120 else f"{m // 60} h {m % 60} min"


def _guard() -> str:
    return f"I restart it at most {MAX_RESTARTS} times in {COOLDOWN / 3600:g} h."


def restarted_text(n: int, reason: str) -> str:
    times = "" if n == 1 else f" ({n} times since the last check)"
    why = f"\nWhy: {_esc(reason)}" if reason else ""
    return f"♻️ <b>The WhatsApp bot restarted by itself</b>{times}{why}\nIt's running again."


def frozen_text(age: float, restart: bool, done: bool = True, how: str = "", back: bool = True) -> str:
    seen = f"It was running, but it stopped answering about {_mins(age)} ago."
    if not restart:
        return (f"🧊 <b>The WhatsApp bot is frozen</b>\n{seen} I'm leaving it alone: "
                + ("I'm set to alert only (WA_WATCH=alert)." if MODE == "alert" else
                   f"I already restarted it {MAX_RESTARTS} times in the last {COOLDOWN / 3600:g} h."))
    if not done:
        return (f"⚠️ <b>The WhatsApp bot is frozen, and I couldn't restart it</b>\n{seen}\n"
                f"<code>{_esc(how)}</code>\nOn the Pi: <code>sudo systemctl restart {SERVICE}</code>")
    after = "It's running again; WhatsApp reconnects within a minute." if back else \
        "systemd hasn't started it again yet. If it stays down, I'll tell you."
    return f"🔄 <b>The WhatsApp bot was frozen, so I restarted it</b>\n{seen} {after}\n<i>{_guard()}</i>"


def down_text(failed: bool, restart: bool, done: bool = True, how: str = "", back: bool = True) -> str:
    if not failed:
        return ("🔴 <b>The WhatsApp bot is stopped</b>\nsystemd shows it stopped normally "
                "(someone ran systemctl stop?), so I'm not starting it. 🔄 Restart starts it.")
    head = "🔴 <b>The WhatsApp bot crashed and systemd stopped retrying</b> (6 starts in an hour)."
    if not restart:
        return f"{head}\n" + ("I'm set to alert only (WA_WATCH=alert)." if MODE == "alert"
                             else "I've already restarted it as often as I'm allowed, so I'm leaving it.") \
            + " 📜 Logs shows why it keeps failing."
    if not done:
        return (f"{head}\nI couldn't start it: <code>{_esc(how)}</code>\n"
                f"On the Pi: <code>sudo systemctl restart {SERVICE}</code>")
    after = "It's running again." if back else "It didn't stay up. 📜 Logs shows why."
    return f"{head}\nI started it again. {after}\n<i>{_guard()}</i>"


UP_TEXT = "✅ <b>The WhatsApp bot is running again</b>"
LINK_TEXT = ("📱 <b>The WhatsApp bot needs linking again</b>\nIt's waiting for a QR code scan: the phone "
             "unlinked it, so restarting won't help. whatsapp-bot/README.md → Install, step 3.")


def status_text(obs: dict, state: dict, now: float) -> str:
    if not obs.get("installed"):
        return f"💬 <b>WhatsApp bot</b>\nNo <code>{_esc(SERVICE)}</code> service on this machine."
    lines = ["💬 <b>WhatsApp bot</b>"]
    up = obs.get("active") == "active"
    lines.append(f"{'🟢' if up else '🔴'} service: {_esc(obs.get('active'))} ({_esc(obs.get('sub'))})"
                 + (f", up {_mins(obs.get('uptime', 0))}" if up and obs.get("uptime") else ""))
    hb, age = obs.get("hb") or {}, _hb_age(obs, now)
    names = {"online": "🟢 connected", "offline": "🟠 not connected", "qr": "📱 needs linking (QR code)",
             "starting": "⏳ starting"}
    if age is None:
        lines.append("❔ WhatsApp: no heartbeat from this process yet")
    else:
        lines.append(f"WhatsApp: {names.get(hb.get('state'), _esc(str(hb.get('state'))))}, "
                     f"heartbeat {int(age)} s ago" + (" 🧊" if age > FROZEN else ""))
    day = sum(1 for t in state.get("history", []) if now - t < 86400)
    week = len(state.get("history", []))
    lines.append(f"♻️ restarted by itself: {day} in 24 h, {week} in 7 days")
    note = _read_json("last-exit.json")
    if note and note.get("reason"):
        lines.append(f"last exit: {_esc(str(note['reason']))}")
    lines.append(f"<i>watch: {MODE}" + (f", every {INTERVAL // 60} min" if MODE != "off" else "") + "</i>")
    return "\n".join(lines)


# =============================================================
# ⏱ background job + 🎛 buttons (telegram is only needed here)
# =============================================================
def _kb():
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Restart", callback_data="wa:rs"),
                                  InlineKeyboardButton("📜 Logs", callback_data="wa:lg")]])


async def _send(bot, text: str, kb=None, history: bool = True) -> None:
    from telegram.error import TelegramError
    if history and _alert_log:
        _alert_log.note("wa", text)
    try:
        await bot.send_message(OWNER_ID, text, parse_mode="HTML", reply_markup=kb,
                               disable_web_page_preview=True)
    except TelegramError as e:
        print(f"[whatsapp] send failed: {e}")


async def watch_job(context) -> None:
    state = _load()
    now = time.time()
    try:
        obs = await asyncio.to_thread(observe)
    except Exception as e:  # noqa: BLE001
        print(f"[whatsapp] check failed: {type(e).__name__}: {e}")
        return
    old_pid = state.get("pid", 0)
    acts = decide(state, obs, now)
    _save(state)
    for a in acts:
        if a["do"] == "restarted":
            reason = await asyncio.to_thread(exit_reason, a.get("old_pid") or old_pid)
            await _send(context.bot, restarted_text(a["n"], reason), _kb())
        elif a["do"] == "up":
            await _send(context.bot, UP_TEXT)
        elif a["do"] == "link":
            await _send(context.bot, LINK_TEXT, _kb())
        elif a["do"] in ("frozen", "down"):
            done, how, back = True, "", True
            if a["restart"]:
                print(f"[whatsapp] {a['do']}: restarting {SERVICE}")
                done, how = await asyncio.to_thread(restart_bot, obs.get("pid", 0))
                back = done and await asyncio.to_thread(wait_running, obs.get("pid", 0))
                st = _load()                     # the restart is ours: the next look shouldn't report it
                after = await asyncio.to_thread(observe)
                st.update({"start": after.get("start", 0), "nrestarts": after.get("nrestarts", 0),
                           "pid": after.get("pid", 0)})
                st.pop("ours", None)
                if a["do"] == "down" and back:
                    st.pop("down_alerted", None)
                    st["down"] = 0
                _save(st)
            text = (frozen_text(a.get("age", 0), a["restart"], done, how, back) if a["do"] == "frozen"
                    else down_text(a["failed"], a["restart"], done, how, back))
            await _send(context.bot, text, None if a["restart"] and done and back else _kb())


async def whatsapp_cmd(update, context) -> None:
    obs = await asyncio.to_thread(observe)
    await update.effective_message.reply_text(status_text(obs, _load(), time.time()), parse_mode="HTML",
                                              reply_markup=_kb() if obs.get("installed") else None)


async def on_callback(update, context) -> None:
    q = update.callback_query
    u = update.effective_user
    if not OWNER_ID or u is None or u.id != OWNER_ID:
        await q.answer("Owner only", show_alert=True)
        return
    action = q.data.split(":")[1] if ":" in q.data else ""
    if action == "rs":
        await q.answer("Restarting…")
        before = await asyncio.to_thread(observe)
        st = _load()
        st["ours"] = True                         # your restart: not reported as "restarted by itself"
        _save(st)
        done, how = await asyncio.to_thread(restart_bot, before.get("pid", 0))
        if not done:
            st = _load()
            st.pop("ours", None)
            _save(st)
        back = done and await asyncio.to_thread(wait_running, before.get("pid", 0))
        text = ("✅ WhatsApp bot restarted; WhatsApp reconnects within a minute." if back else
                f"⚠️ WhatsApp bot restart: {_esc(how) if not done else 'it is not running yet. 📜 Logs shows why.'}")
        if not done:
            text += f"\nOn the Pi: <code>sudo systemctl restart {SERVICE}</code>"
        await _send(context.bot, text, history=False)
    elif action == "lg":
        await q.answer()
        out = await asyncio.to_thread(logs, 40)
        await _send(context.bot, f"📜 <b>{_esc(SERVICE)}</b> (last 40 lines)\n<pre>{_esc(out[-3500:]) or '(empty)'}</pre>",
                    history=False)
    else:
        await q.answer()


def register(app) -> None:
    from telegram.ext import CallbackQueryHandler, CommandHandler
    app.add_handler(CommandHandler("whatsapp", whatsapp_cmd))
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^wa:"))
    on = MODE != "off" and app.job_queue and OWNER_ID
    if on:
        app.job_queue.run_repeating(watch_job, interval=INTERVAL, first=90, name="whatsapp_watch")
    print(f"✅ WhatsApp bot watch {f'every {INTERVAL}s ({MODE})' if on else 'off'}")
