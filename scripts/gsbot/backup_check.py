"""
backup_check.py — a daily test that the backup Hermes model (Phi on NpuLaptop) still works
=================================================================
Once a day, at HERMES_BACKUP_CHECK_AT (Pi local time, default 08:00), the bot asks the backup
model one short question that needs a tool call, the same way Hermes would ask it: an
OpenAI-style chat request with one tool (disk_usage) and a reply-time limit.

  passes   the model answers within HERMES_BACKUP_TIMEOUT seconds with a call to disk_usage
           and arguments that are valid JSON. Nothing is sent.
  fails    no answer (PC off, port closed, server stopped), too slow, an error from the server,
           or a reply with no tool call / the wrong tool / broken arguments. The bot tries again
           after RETRY_MIN minutes; after HERMES_BACKUP_TRIES failed tries in one day it messages
           the owner once, with the reason, and stays quiet until the next day's check.

Off until HERMES_BACKUP_URL is set: the backup isn't reachable from the Pi yet.

Env
  HERMES_BACKUP_URL       OpenAI-style base URL of the backup model, e.g. http://<NPULAPTOP_IP>:8765/v3
                          for OVMS on NpuLaptop (empty = off). The Pi must reach it: firewall rule
                          "NPU agent OVMS (Pi)" (hermes/npu-agent/ovms/README.md). /chat/completions is added to it.
  HERMES_BACKUP_MODEL     model name the server knows it by (default phi4)
  HERMES_BACKUP_CHECK_AT  HH:MM, Pi local time (default 08:00)
  HERMES_BACKUP_TIMEOUT   seconds the reply may take (default 120)
  HERMES_BACKUP_TRIES     failed tries in one day before the message (default 2, 10 min apart)

Run once by hand, without Telegram:  python3 backup_check.py
State: backup_check_state.json (bot state, git-ignored). Failures show in /alerts → 📜 History;
/hermes status shows the last result (status_line()).
"""
from __future__ import annotations

import html
import json
import os
import socket
import time
import urllib.error
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "backup_check_state.json")
TICK_S = 600          # how often the job looks at the clock (also the gap between tries)
RETRY_MIN = TICK_S // 60
SOURCE = "backup"     # alert_log source

TOOL = {
    "type": "function",
    "function": {
        "name": "disk_usage",
        "description": "Show how full a disk or folder on the Raspberry Pi is.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "folder to check, e.g. /storage"}},
            "required": ["path"],
        },
    },
}
QUESTION = "How full is the disk at /storage on the Pi? Use a tool to check."


def _env(name: str, default: str = "") -> str:
    """A setting, without a trailing "  # comment" copied over from .env.example."""
    return (os.environ.get(name) or default).split(" #", 1)[0].strip() or default


def _int_env(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(_env(name, str(default)))))
    except ValueError:
        return default


def url() -> str:
    return _env("HERMES_BACKUP_URL").rstrip("/")


def model() -> str:
    return _env("HERMES_BACKUP_MODEL", "phi4")


def timeout_s() -> int:
    return _int_env("HERMES_BACKUP_TIMEOUT", 120, 10, 900)


def tries() -> int:
    return _int_env("HERMES_BACKUP_TRIES", 2, 1, 6)


def check_at() -> tuple[int, int]:
    """HERMES_BACKUP_CHECK_AT as (hour, minute); 08:00 when it can't be read."""
    raw = _env("HERMES_BACKUP_CHECK_AT", "08:00")
    try:
        h, m = (int(x) for x in raw.split(":", 1))
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except ValueError:
        pass
    return 8, 0


def enabled() -> bool:
    return bool(url())


# =============================================================
# when to run (pure)
# =============================================================
def _open_run(state: dict, now: datetime, max_tries: int) -> bool:
    """A run that failed, has tries left and tried less than 3 ticks ago: its next try belongs to the
    same run even after midnight. Without this, a check time like 23:55 started a run that the date
    change dropped: no retry and no message for that day's failure."""
    if state.get("done") or not 0 < int(state.get("tries", 0) or 0) < max_tries:
        return False
    try:
        ago = now.timestamp() - float((state.get("last") or {}).get("ts", 0))
    except (TypeError, ValueError):
        return False
    return 0 <= ago < 3 * TICK_S


def due(state: dict, now: datetime, at: tuple[int, int], max_tries: int) -> bool:
    """Run now? Once the day's check time has passed, until it passed or failed max_tries
    times that day. A restart after the check time still runs that day's check, and a run whose
    retries cross midnight (a check time just before it) still finishes (_open_run)."""
    if _open_run(state, now, max_tries):
        return True
    if (now.hour, now.minute) < at:
        return False
    today = now.strftime("%Y-%m-%d")
    if state.get("day") != today:
        return True
    return not state.get("done") and int(state.get("tries", 0)) < max_tries


def record(state: dict, now: datetime, ok: bool, reason: str, seconds: float, max_tries: int) -> bool:
    """Write one try into state. Returns True when the owner should get the failure message."""
    today = now.strftime("%Y-%m-%d")
    if state.get("day") != today and not _open_run(state, now, max_tries):
        state.clear()
        state["day"] = today
    state["tries"] = int(state.get("tries", 0)) + 1
    state["last"] = {"ts": now.timestamp(), "ok": ok, "reason": reason, "seconds": round(seconds, 1)}
    if ok:
        state["done"] = True
        return False
    if state["tries"] >= max_tries:
        state["done"] = True
        return True
    return False


# =============================================================
# the check
# =============================================================
def request_body(model_name: str) -> dict:
    return {
        "model": model_name,
        "messages": [
            {"role": "system", "content": "You are Hermes, an IT agent for a Raspberry Pi. "
                                          "Answer with a tool call when a tool can answer."},
            {"role": "user", "content": QUESTION},
        ],
        "tools": [TOOL],
        "tool_choice": "auto",
        "max_tokens": 128,
        "temperature": 0,
    }


def evaluate(reply: dict) -> tuple[bool, str]:
    """Does the reply call disk_usage with JSON arguments? (ok, reason)"""
    try:
        msg = reply["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return False, "the reply had no answer in it"
    calls = msg.get("tool_calls") or []
    if not calls:
        text = " ".join(str(msg.get("content") or "").split())[:120]
        return False, "it answered in words instead of using a tool" + (f": “{text}”" if text else "")
    fn = (calls[0] or {}).get("function") or {}
    name = fn.get("name") or "?"
    if name != TOOL["function"]["name"]:
        return False, f"it called the wrong tool ({name})"
    args = fn.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except ValueError:
            return False, "its tool call had broken arguments"
    if not isinstance(args, dict):
        return False, "its tool call had broken arguments"
    return True, "tool call ok"


def run_check(base_url: str | None = None, model_name: str | None = None,
              limit: int | None = None, opener=urllib.request.urlopen) -> tuple[bool, str, float]:
    """Ask the backup model once. Returns (ok, reason, seconds). Never raises."""
    base_url = (base_url if base_url is not None else url()).rstrip("/")
    limit = limit or timeout_s()
    if not base_url:
        return False, "HERMES_BACKUP_URL isn't set", 0.0
    data = json.dumps(request_body(model_name or model())).encode()
    req = urllib.request.Request(base_url + "/chat/completions", data=data,
                                 headers={"Content-Type": "application/json"})
    t0 = time.monotonic()
    try:
        with opener(req, timeout=limit) as r:
            reply = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return False, f"the server answered with error {e.code}", time.monotonic() - t0
    except (socket.timeout, TimeoutError):
        return False, f"no reply within {limit} s", time.monotonic() - t0
    except (urllib.error.URLError, ConnectionError, OSError) as e:
        why = getattr(e, "reason", e)
        if isinstance(why, (socket.timeout, TimeoutError)):
            return False, f"no reply within {limit} s", time.monotonic() - t0
        return False, f"it didn't answer ({why})", time.monotonic() - t0
    except ValueError:
        return False, "the reply wasn't JSON", time.monotonic() - t0
    secs = time.monotonic() - t0
    if secs > limit:
        return False, f"the reply took {secs:.0f} s (limit {limit} s)", secs
    ok, reason = evaluate(reply)
    return ok, reason, secs


def status_line(state: dict | None = None) -> str:
    """One plain-text line for /hermes status: the last daily check's result."""
    if not enabled():
        return "🧯 Backup Hermes (NpuLaptop): daily check off (HERMES_BACKUP_URL empty)"
    last = (state if state is not None else load_state()).get("last") or {}
    h, m = check_at()
    if not last.get("ts"):
        return f"🧯 Backup Hermes (NpuLaptop): not checked yet (daily at {h:02d}:{m:02d})"
    try:
        when = datetime.fromtimestamp(float(last["ts"])).strftime("%d %b %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        when = "?"
    if last.get("ok"):
        return f"🧯 Backup Hermes (NpuLaptop): passed its check {when} ({float(last.get('seconds') or 0):.0f} s)"
    return f"🧯 Backup Hermes (NpuLaptop): failed its check {when}: {last.get('reason') or '?'}"


def render_failure(reason: str, n_tries: int, at_url: str) -> str:
    return (f"🛟 <b>Backup Hermes failed its daily check</b>\n"
            f"The backup model didn't pass the tool-call test: {html.escape(reason)}.\n"
            f"Tried {n_tries}× ({RETRY_MIN} min apart) at <code>{html.escape(at_url)}</code>.\n"
            f"Main Hermes isn't affected. Check that NpuLaptop is on and its model server runs.")


# =============================================================
# state + the bot job
# =============================================================
def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        print(f"[BACKUP_CHECK] can't save state: {e}")


def _owner_id() -> int:
    try:
        return int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
    except ValueError:
        return 0


async def backup_check_job(context) -> None:
    import asyncio
    from telegram.error import NetworkError, TelegramError
    state = load_state()
    pending = state.get("unsent")
    if pending:                                  # yesterday's or an earlier failure Telegram missed
        try:
            await context.bot.send_message(_owner_id(), pending, parse_mode="HTML",
                                           disable_web_page_preview=True)
            state.pop("unsent", None)
            save_state(state)
        except NetworkError:
            return
        except TelegramError as e:
            print(f"[BACKUP_CHECK] message refused: {e}")
            state.pop("unsent", None)
            save_state(state)
    now = datetime.now()
    if not due(state, now, check_at(), tries()):
        return
    ok, reason, secs = await asyncio.to_thread(run_check)
    print(f"[BACKUP_CHECK] {'pass' if ok else 'fail'} in {secs:.1f}s: {reason}")
    if not record(state, now, ok, reason, secs, tries()):
        save_state(state)
        return
    text = render_failure(reason, int(state.get("tries", 1)), url())
    try:
        import alert_log
        alert_log.note(SOURCE, text)
    except Exception:  # noqa: BLE001
        pass
    try:
        await context.bot.send_message(_owner_id(), text, parse_mode="HTML", disable_web_page_preview=True)
    except NetworkError as e:
        print(f"[BACKUP_CHECK] Telegram not reachable, sending later: {e}")
        state["unsent"] = text
    except TelegramError as e:
        print(f"[BACKUP_CHECK] message refused: {e}")
    save_state(state)


def register(app) -> None:
    if not enabled():
        print("⬜ Backup Hermes daily check: off (HERMES_BACKUP_URL empty)")
        return
    if not (app.job_queue and _owner_id()):
        print("⚠️ Backup Hermes daily check: no job queue or TELEGRAM_ALLOWED_USER_ID")
        return
    app.job_queue.run_repeating(backup_check_job, interval=TICK_S, first=90, name="backup_check")
    h, m = check_at()
    print(f"✅ Backup Hermes daily check: {h:02d}:{m:02d}, {model()} at {url()}")


def _load_dotenv() -> None:
    path = os.path.join(HERE, ".env")
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                v = v.split(" #", 1)[0].strip().strip('"').strip("'")
                os.environ.setdefault(k.strip(), v)
    except OSError:
        pass


if __name__ == "__main__":
    _load_dotenv()
    if not enabled():
        raise SystemExit("HERMES_BACKUP_URL isn't set (scripts/gsbot/.env)")
    ok, reason, secs = run_check()
    print(f"{'PASS' if ok else 'FAIL'} in {secs:.1f} s: {reason}  ({model()} at {url()})")
    raise SystemExit(0 if ok else 1)
