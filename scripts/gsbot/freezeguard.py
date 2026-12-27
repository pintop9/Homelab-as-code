"""
freezeguard.py: the bot gets going again by itself (no command)
================================================================
1. A frozen bot restarts. When something blocks the bot's event loop, no command, alert or job runs
   any more, yet the process looks fine to systemd. A small coroutine on the loop notes the time every
   30 s; a thread looks at it. No beat for GSBOT_FREEZE_MINUTES, and still none 30 s later: every
   thread's stack goes to the log (`journalctl -u gsbot`) and the process exits, so systemd starts it
   again. The next start tells the owner once.
   Nothing happens before the first beat (start-up waits for the internet as long as it takes) or once
   the bot is shutting down, and busy worker threads (long file copies) don't count.
2. Jobs that run once at the start (run_at_start) are tried again after 1, 5 and 15 minutes when they fail.

Settings (bot .env):
  GSBOT_FREEZE_GUARD=on|report|off   report = only write the stacks to the log, once per freeze
  GSBOT_FREEZE_MINUTES=10            at least 3
"""
from __future__ import annotations

import asyncio
import faulthandler
import json
import math
import os
import sys
import threading
import time

import statefile

RETRY_AFTER = (60, 300, 900)
FLAG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "freeze_state.json")
_guard: Guard | None = None


# =============================================================
# start-up jobs
# =============================================================
def run_at_start(queue, job, when, name: str, waits: tuple = RETRY_AFTER) -> None:
    """Run job(context) once, `when` seconds from now. It failed if it returns False or raises: then
    it runs again after each of `waits` in turn, until it works."""
    async def run(context) -> None:
        try:
            ok = await job(context) is not False
        except Exception as e:  # noqa: BLE001
            print(f"[start] {name}: {type(e).__name__}: {e}")
            ok = False
        if ok:
            return
        if not waits:
            print(f"[start] {name} failed again: left until the next start")
            return
        print(f"[start] {name} failed: trying again in {waits[0]} s")
        run_at_start(queue, job, waits[0], name, waits[1:])
    queue.run_once(run, when=when, name=name)


# =============================================================
# frozen event loop
# =============================================================
def mode() -> str:
    raw = (os.environ.get("GSBOT_FREEZE_GUARD") or "").strip().lower()
    return "off" if raw in ("off", "0", "false", "no") else "report" if raw == "report" else "on"


def limit_seconds() -> float:
    try:
        n = float((os.environ.get("GSBOT_FREEZE_MINUTES") or "").strip() or 10)
    except ValueError:
        n = 10
    return max(3, n if math.isfinite(n) else 10) * 60


class Guard:
    def __init__(self, limit: float, mode: str = "on", every: float = 30, recheck: float = 30,
                 flag: str | None = None):
        self.limit, self.mode, self.every, self.recheck = limit, mode, every, recheck
        self.flag = flag or FLAG_FILE
        self.beat: float | None = None          # time.monotonic() of the loop's last beat
        self.update_id: int | None = None       # the last Telegram update the bot began to handle
        self._reported: float | None = None
        self._stop = threading.Event()

    async def beating(self) -> None:
        while True:
            self.beat = time.monotonic()
            await asyncio.sleep(self.every)

    def start(self) -> None:
        threading.Thread(target=self._watch, name="freezeguard", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _watch(self) -> None:
        while not self._stop.wait(self.every):
            beat = self.beat
            if beat is None or beat == self._reported or time.monotonic() - beat <= self.limit:
                continue
            # A machine that hung for a while stops this thread and the loop alike: look once more, and
            # don't trust a second look that was itself held up.
            t = time.monotonic()
            if self._stop.wait(self.recheck):
                return
            if self.beat == beat and time.monotonic() - t <= 2 * self.recheck:
                self._act(beat)

    def _act(self, beat: float) -> None:
        self._reported = beat
        # in its own thread: a log or a disk that hangs must not keep the frozen bot alive
        t = threading.Thread(target=self._report, args=(time.monotonic() - beat,), daemon=True)
        t.start()
        t.join(10)
        if self.mode != "on":
            return
        if self.beat != beat or self._stop.is_set():      # it came back just now
            _forget(self.flag)
            return
        os._exit(1)

    def _report(self, age: float) -> None:
        print(f"[freeze] the bot's event loop has been frozen for {age:.0f} s. "
              + ("Restarting." if self.mode == "on" else "Not restarted (GSBOT_FREEZE_GUARD=report)."),
              file=sys.stderr, flush=True)
        faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
        if self.mode == "on":
            try:
                statefile.write_json(self.flag, {"minutes": max(1, round(age / 60)), "update_id": self.update_id})
            except OSError as e:
                print(f"[freeze] can't save {self.flag}: {e}", file=sys.stderr)


def _forget(flag: str) -> None:
    try:
        os.remove(flag)
    except FileNotFoundError:
        pass
    except OSError as e:
        print(f"[freeze] can't remove {flag}: {e}")


def _last_freeze() -> dict:
    try:
        with open(FLAG_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


async def _tell(context) -> bool | None:
    """The message after such a restart. The flag file goes once it was sent."""
    from telegram.error import TelegramError
    last, owner = _last_freeze(), int((os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "0").strip() or "0")
    if last and owner:
        try:
            await context.bot.send_message(
                owner, f"🧊 The bot was frozen for {last.get('minutes', '?')} min and restarted itself. "
                       "If your last command got no answer, send it again.")
        except TelegramError as e:
            print(f"[freeze] message failed: {e}")
            return False
    _forget(FLAG_FILE)
    return None


def register(app) -> None:
    """Called by gsbot2.main() only: tgsim, /demo and the tests never get a guard."""
    global _guard
    from telegram import Update
    from telegram.ext import ApplicationHandlerStop, TypeHandler
    last = _last_freeze()
    if last and app.job_queue:
        run_at_start(app.job_queue, _tell, when=5, name="freeze_tell")
    if mode() == "off":
        print("✅ Freeze guard off")
        return
    guard = _guard = Guard(limit_seconds(), mode())
    handled = last.get("update_id")

    async def note(update, _context) -> None:
        # Telegram sends an update again when the bot died before confirming it. The one it froze on
        # (and those just before) were begun already: never run them twice.
        if isinstance(handled, int) and 0 <= handled - update.update_id < 100:
            print(f"[freeze] update {update.update_id} was begun before the restart: skipped")
            raise ApplicationHandlerStop
        guard.update_id = update.update_id

    tasks = []

    async def begin(_app) -> None:
        tasks.append(asyncio.create_task(guard.beating()))

    async def end(_app) -> None:
        guard.stop()
        for t in tasks:
            t.cancel()

    app.add_handler(TypeHandler(Update, note), group=-1000)
    app.post_init, app.post_shutdown = begin, end
    guard.start()
    print(f"✅ Freeze guard: {guard.mode}, after {guard.limit / 60:g} min without a sign of life")


def stop() -> None:
    if _guard:
        _guard.stop()
