"""
⏰ scheduler.py — run part-time containers only when they're needed  (/schedule)
=================================================================================
Some containers only do something at certain hours (Kometa runs its collections at
03:00) but sit in memory and wake the CPU all day. CONTAINER_SCHEDULE gives each one
a time window: inside it the container runs, outside it the bot stops it.

  CONTAINER_SCHEDULE   "kometa=02:50-07:00"   (default)
                       several: "kometa=02:50-07:00; bazarr=01:00-08:00+18:00-20:00"
                       a window may cross midnight (22:00-06:00). "off" = no schedule.
                       "qbittorrent=manual": no window at all. The container stays off until
                       you tap ▶️ Start in /schedule, then runs until you tap ⏹ Stop there.

How it stops and starts, safely:
- Stopping: the restart policy is set to "no" first (so Docker doesn't start it again at
  boot, and /diag doesn't report it as a stopped container), then `docker stop`.
- Busy containers aren't stopped: if it uses more than SCHEDULE_BUSY_CPU % CPU (Kometa
  still building collections), the stop waits, at most SCHEDULE_MAX_WAIT_MIN minutes.
- Starting: only containers the scheduler stopped itself, with their old restart policy.
  A container you stopped by hand stays stopped.
- A container paused by the stream guard (/stream) is left alone until it's unpaused.
- `docker compose up -d` (an auto-update) may start a stopped one: the next check
  (every SCHEDULE_CHECK_SECONDS) stops it again.
- ⏸ Off in /schedule starts everything it stopped and leaves all containers alone.
- A `manual` container is stopped at once (no waiting for it to be idle: you asked for it off).
  ▶️ Start uses `docker start`; when that fails (its VPN container was recreated meanwhile),
  `docker compose up -d --no-deps <name>` from the repo makes it anew.

  /schedule   each container's window, state and next change · turn the scheduler on/off

Env (all optional):
  CONTAINER_SCHEDULE      kometa=02:50-07:00
  SCHEDULE_CHECK_SECONDS  300
  SCHEDULE_BUSY_CPU       10      % of one core
  SCHEDULE_MAX_WAIT_MIN   180

Callback prefix "cs:"
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import threading
import time

import statefile
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes


def _env(name: str, default: str = "") -> str:
    v = os.environ.get(name)
    return (v if v is not None else default).strip()


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)) or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)).rstrip("%") or default)
    except ValueError:
        return default


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
INTERVAL = max(60, _int("SCHEDULE_CHECK_SECONDS", 300))
BUSY_CPU = max(0.0, _float("SCHEDULE_BUSY_CPU", 10.0))
MAX_WAIT_S = max(0, _int("SCHEDULE_MAX_WAIT_MIN", 180)) * 60
STATE_FILE = _env("SCHEDULE_STATE_FILE",
                  os.path.join(os.path.dirname(os.path.abspath(__file__)), "schedule_state.json"))

try:
    from media_host import CONTAINER_LOCK as _LOCK   # shared with the stream guard's pause/unpause
except Exception:  # noqa: BLE001
    _LOCK = threading.Lock()
# one scheduler pass (job, /schedule, buttons) and one state save at a time; always taken
# before _LOCK, never inside it, so it can't deadlock with the stream guard
_STATE_LOCK = threading.RLock()

MANUAL_WORDS = ("manual", "ondemand", "on-demand")
REPO_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def parse_schedule(text: str) -> dict[str, list[tuple[int, int]]]:
    """'kometa=02:50-07:00; bazarr=01:00-08:00+18:00-20:00' → {name: [(start_min, end_min)]}.
    Bad entries are skipped with a log line, never a crash (a typo mustn't kill the bot)."""
    out: dict[str, list[tuple[int, int]]] = {}
    if not text or text.lower() in ("off", "none", "0", "no"):
        return out
    for entry in re.split(r"[;,\n]", text):
        entry = entry.strip()
        if not entry:
            continue
        name, _, spans = entry.partition("=")
        name = name.strip()
        if spans.strip().lower() in MANUAL_WORDS and re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", name):
            out[name] = []          # no window: off until started from /schedule
            continue
        windows = []
        for span in spans.split("+"):
            a, _, b = span.strip().partition("-")
            ma, mb = _HHMM.match(a.strip()), _HHMM.match(b.strip())
            if not (ma and mb):
                windows = []
                break
            start = int(ma.group(1)) * 60 + int(ma.group(2))
            end = int(mb.group(1)) * 60 + int(mb.group(2))
            if start != end:
                windows.append((start, end))
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", name) or not windows:
            print(f"[schedule] ignoring {entry!r}: expected name=HH:MM-HH:MM or name=manual")
            continue
        out[name] = windows
    return out


SCHEDULE = parse_schedule(_env("CONTAINER_SCHEDULE", "kometa=02:50-07:00"))


def in_window(windows: list[tuple[int, int]], minute: int) -> bool:
    """minute = minutes since local midnight. A window may cross midnight."""
    for start, end in windows:
        if start < end and start <= minute < end:
            return True
        if start > end and (minute >= start or minute < end):
            return True
    return False


def next_change(windows: list[tuple[int, int]], minute: int) -> int:
    """Minutes until the container should change state (start or stop)."""
    now_in = in_window(windows, minute)
    for step in range(1, 24 * 60 + 1):
        if in_window(windows, (minute + step) % (24 * 60)) != now_in:
            return step
    return 0


def _fmt(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


# =============================================================
# docker (blocking — call via asyncio.to_thread)
# =============================================================
def _docker(name: str, *args: str, timeout: int = 60) -> tuple[int, str]:
    try:
        import media_host   # the media PC when MEDIA_HOST is set and the container lives there
        argv = media_host.docker_argv(name)
    except Exception:  # noqa: BLE001
        argv = ["docker"]
    try:
        p = subprocess.run([*argv, *args], capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


_UNKNOWN = "unknown"


def _info(name: str) -> dict | str | None:
    """Running/paused/restart policy. None = no such container here, _UNKNOWN = docker (or the
    SSH link to the media PC) didn't answer: then nothing about it is changed or forgotten."""
    rc, out = _docker(name, "inspect", name, "--format",
                      "{{.State.Running}} {{.State.Paused}} {{.HostConfig.RestartPolicy.Name}}")
    if rc != 0:
        return None if "no such" in out.lower() else _UNKNOWN
    running, paused, policy = (out.split() + ["", "", ""])[:3]
    return {"running": running == "true", "paused": paused == "true", "policy": policy or "no"}


def _cpu(name: str) -> float:
    rc, out = _docker(name, "stats", "--no-stream", "--format", "{{.CPUPerc}}", name, timeout=30)
    try:
        return float(out.strip().rstrip("%")) if rc == 0 else 0.0
    except ValueError:
        return 0.0


# =============================================================
# state
# =============================================================
_state: dict = {"enabled": True, "stopped": {}, "waiting": {}, "manual": [], "last": {}, "checked": 0.0}


def is_manual(name: str) -> bool:
    return SCHEDULE.get(name) == []


def parked(name: str) -> bool:
    """A manual container nobody started from /schedule: it is off on purpose, so the VPN guard
    and friends must not start it or report it as down."""
    return _state["enabled"] and is_manual(name) and name not in _state["manual"]


def _load() -> None:
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            _state["enabled"] = bool(data.get("enabled", True))
            _state["stopped"] = dict(data.get("stopped") or {})
            _state["waiting"] = dict(data.get("waiting") or {})
            _state["manual"] = [n for n in (data.get("manual") or []) if isinstance(n, str)]
    except (OSError, ValueError):
        pass


def _save() -> None:
    with _STATE_LOCK:
        _save_locked()


def _save_locked() -> None:
    try:
        statefile.write_json(STATE_FILE, {k: _state[k] for k in ("enabled", "stopped", "waiting", "manual")})
    except OSError as e:
        print(f"[schedule] can't save state: {e}")


def _give_back_policy(name: str) -> bool:
    """Put back the restart policy we saved when stopping it. The saved one is only dropped once
    docker took it, so a failed update is tried again next round (and never left at `no`)."""
    policy = _state["stopped"].get(name) or "unless-stopped"
    rc, out = _docker(name, "update", f"--restart={policy}", name)
    if rc != 0:
        print(f"[schedule] {name}: restart policy {policy} not restored yet: {out[:120]}")
        return False
    _state["stopped"].pop(name, None)
    return True


def _start(name: str) -> str:
    restored = _give_back_policy(name)
    rc, out = _docker(name, "start", name)
    if rc != 0 and is_manual(name) and _compose_up(name):
        _state["stopped"].pop(name, None)      # made anew, with the policy from docker-compose.yml
        return "started (made anew from docker-compose.yml)"
    if rc != 0:
        return f"start failed: {out[:120]}"
    return "started" if restored else "started (restart policy: next round)"


def _compose_up(name: str) -> bool:
    """`docker start` can't bring back a container whose VPN container (network_mode
    service:gluetun) was recreated while it was off: its network is gone. Compose makes it anew.
    Only for containers on this machine."""
    try:
        import media_host
        if media_host.docker_argv(name) != ["docker"]:
            return False
    except Exception:  # noqa: BLE001
        pass
    try:
        p = subprocess.run(["docker", "compose", "up", "-d", "--no-deps", "--pull", "never", name],
                           capture_output=True, text=True, timeout=240, cwd=REPO_DIR)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"[schedule] {name}: compose up failed: {e}")
        return False
    if p.returncode != 0:
        print(f"[schedule] {name}: compose up failed: {(p.stderr or p.stdout).strip()[-200:]}")
    return p.returncode == 0


def _stop(name: str, info: dict) -> str:
    _state["stopped"].setdefault(name, info["policy"])   # "no" stays "no" when it comes back
    _save()   # remember the old policy before touching anything
    _docker(name, "update", "--restart=no", name)
    rc, out = _docker(name, "stop", name, timeout=120)
    return "stopped" if rc == 0 else f"stop failed: {out[:120]}"


def run_once(now: float | None = None) -> list[str]:
    """One pass over the schedule. Returns human lines for what changed."""
    with _STATE_LOCK:     # the job and /schedule can both run a pass: one at a time
        return _run_once(now)


def _run_once(now: float | None) -> list[str]:
    now = now or time.time()
    lt = time.localtime(now)
    minute = lt.tm_hour * 60 + lt.tm_min
    changes = []
    # stopped by us but no longer scheduled (scheduler off, CONTAINER_SCHEDULE changed or off):
    # give them back their old restart policy and start them
    for name in [n for n in _state["stopped"] if not _state["enabled"] or n not in SCHEDULE]:
        with _LOCK:
            res = _restore_one(name)
        if res:
            changes.append(f"▶️ {name} {res} (no longer scheduled)")
    if not _state["enabled"]:
        _save()
        return changes
    for name, windows in SCHEDULE.items():
        # one container at a time, and never while the stream guard is pausing/unpausing:
        # the state read below stays true until this container's start/stop is done
        with _LOCK:
            res = _apply_window(name, windows, minute, now, changes)
        if res is not None:
            _state["last"][name] = res
    _state["checked"] = now
    _save()
    return changes


def _apply_window(name: str, windows: list[tuple[int, int]], minute: int, now: float,
                  changes: list[str]) -> str | None:
    """Start or stop one container for its window. Returns its state line (None = not here)."""
    info = _info(name)
    if info is None:                       # not on this machine (role not installed)
        _state["stopped"].pop(name, None)
        return None
    if info == _UNKNOWN:                   # docker didn't answer: keep what we know, try next round
        return "docker didn't answer: checking again next round"
    manual = not windows
    want = name in _state["manual"] if manual else in_window(windows, minute)
    if info["paused"]:                     # the stream guard has it: its turn first
        res = "paused by the stream guard"
    elif want:
        _state["waiting"].pop(name, None)
        if not info["running"] and manual:      # you tapped ▶️ Start: also when stopped by hand
            res = _start(name)
            changes.append(f"▶️ {name} {res} (started from /schedule)")
        elif not info["running"] and name in _state["stopped"]:
            res = _start(name)
            a, b = next((w for w in windows if in_window([w], minute)), windows[0])
            changes.append(f"▶️ {name} {res} (window {_fmt(a)}–{_fmt(b)})")
        elif info["running"] and name in _state["stopped"]:   # started by someone else (compose up)
            _give_back_policy(name)
            res = "running"
        else:
            res = "running" if info["running"] else "stopped (by hand: left alone)"
    else:
        if info["running"]:
            first = _state["waiting"].setdefault(name, now)
            busy = not manual and BUSY_CPU and _cpu(name) > BUSY_CPU
            if busy and now - first < MAX_WAIT_S:
                res = "busy: stopping once it's idle"
            else:
                res = _stop(name, info)
                _state["waiting"].pop(name, None)
                changes.append(f"⏹ {name} {res}" + (" (was still busy, waited long enough)" if busy else ""))
        else:
            if info["policy"] != "no" and name in _state["stopped"]:
                _docker(name, "update", "--restart=no", name)   # recreated meanwhile: keep it down
            res = "off until you start it" if manual else "stopped (outside its window)"
    return res


def restore_all() -> list[str]:
    """Start everything the scheduler stopped (when it's turned off)."""
    with _STATE_LOCK:
        return _restore_all()


def _restore_one(name: str) -> str | None:
    """Give one container we stopped its old policy back and start it. Call with _LOCK held."""
    info = _info(name)
    if info is None:
        _state["stopped"].pop(name, None)
        return None
    if info == _UNKNOWN:
        return "docker didn't answer: trying again next round"
    if info["running"]:                    # started by someone else meanwhile
        return "running" if _give_back_policy(name) else "running (restart policy: next round)"
    return _start(name)


def _restore_all() -> list[str]:
    out = []
    for name in list(_state["stopped"]):
        with _LOCK:
            res = _restore_one(name)
        if res:
            out.append(f"{name}: {res}")
    _state["waiting"].clear()
    _save()
    return out


# =============================================================
# Telegram
# =============================================================
def _render() -> tuple[str, InlineKeyboardMarkup]:
    lt = time.localtime()
    minute = lt.tm_hour * 60 + lt.tm_min
    lines = ["⏰ <b>Container schedule</b>", ""]
    hidden = _retired()
    if not set(SCHEDULE) - hidden:
        lines.append("No schedule set (CONTAINER_SCHEDULE in the bot's .env, e.g. "
                     "<code>kometa=02:50-07:00</code>).")
    manual_rows = []
    for name, windows in SCHEDULE.items():
        if name in hidden:
            continue
        if not windows:
            on = name in _state["manual"]
            state = _state["last"].get(name, "not checked yet")
            lines.append(f"• <b>{name}</b> runs only when you start it here: {state}.")
            manual_rows.append([InlineKeyboardButton(f"⏹ Stop {name}" if on else f"▶️ Start {name}",
                                                     callback_data=f"cs:{'of' if on else 'on'}:{name}")])
            continue
        spans = " + ".join(f"{_fmt(a)}–{_fmt(b)}" for a, b in windows)
        nxt = next_change(windows, minute)
        verb = "stops" if in_window(windows, minute) else "starts"
        state = _state["last"].get(name, "not checked yet")
        lines.append(f"• <b>{name}</b> runs {spans}: {state}. "
                     f"{verb.capitalize()} in {nxt // 60} h {nxt % 60:02d} min.")
    lines += ["", "Scheduler: " + ("on" if _state["enabled"] else
                                   "⏸ off (all containers left alone)") + f" · checks every {INTERVAL // 60} min"]
    rows = manual_rows if _state["enabled"] else []
    rows.append([InlineKeyboardButton("⏸ Turn off" if _state["enabled"] else "▶️ Turn on", callback_data="cs:tg"),
                 InlineKeyboardButton("🔄 Refresh", callback_data="cs:rf")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _retired() -> set[str]:
    """Offsite box only: the Pi's qBittorrent container is kept off as scheduled, but has no row here."""
    try:
        import torrent2
        if torrent2.offsite_only():
            return {_env("QBIT_CONTAINER", "qbittorrent") or "qbittorrent"}
    except Exception:  # noqa: BLE001
        pass
    return set()


def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return not OWNER_ID or (u is not None and u.id == OWNER_ID)


async def _notify(context: ContextTypes.DEFAULT_TYPE, lines: list[str]) -> None:
    if not (OWNER_ID and lines):
        return
    try:
        await context.bot.send_message(OWNER_ID, "⏰ Schedule\n" + "\n".join(lines), disable_notification=True)
    except Exception as e:  # noqa: BLE001
        print(f"[schedule] notify: {e}")


async def schedule_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        changes = await asyncio.to_thread(run_once)
    except Exception as e:  # noqa: BLE001
        print(f"[schedule] job error: {e}")
        return
    for c in changes:
        print(f"[schedule] {c}")
    if any("failed" in c for c in changes):
        await _notify(context, [c for c in changes if "failed" in c])


async def schedule_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    await asyncio.to_thread(run_once)
    text, kb = _render()
    await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=kb)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not _is_owner(update):
        await query.answer("Owner only", show_alert=True)
        return
    action, _, target = query.data.split(":", 1)[1].partition(":")
    await query.answer()
    if action in ("on", "of"):
        if is_manual(target):
            with _STATE_LOCK:
                _state["manual"] = [n for n in _state["manual"] if n != target] + ([target] if action == "on" else [])
                _save()
            changes = await asyncio.to_thread(run_once)
            if any("failed" in c for c in changes):
                await _notify(context, [c for c in changes if "failed" in c])
    elif action == "tg":
        _state["enabled"] = not _state["enabled"]
        if _state["enabled"]:
            await asyncio.to_thread(run_once)
        else:
            await asyncio.to_thread(restore_all)
            with _STATE_LOCK:
                _state["last"] = {n: "left alone (scheduler off)" for n in SCHEDULE}
                _save()
    else:
        await asyncio.to_thread(run_once)
    text, kb = _render()
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
    except BadRequest:
        pass  # message unchanged


def register(app) -> None:
    _load()
    app.add_handler(CommandHandler("schedule", schedule_cmd))
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^cs:"))
    # also with nothing scheduled, while something we stopped earlier still waits to be started
    if app.job_queue and (SCHEDULE or _state["stopped"]):
        app.job_queue.run_repeating(schedule_job, interval=INTERVAL, first=75, name="container_schedule")
    names = ", ".join(f"{n} {'+'.join(f'{_fmt(a)}-{_fmt(b)}' for a, b in w) or 'manual'}" for n, w in SCHEDULE.items())
    print(f"✅ Schedule registered  (/schedule · {names or 'nothing scheduled'} · every {INTERVAL}s)")
