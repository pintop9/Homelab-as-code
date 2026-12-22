"""
updates_view.py — safe container updates  (/updates, 🛟 in the menu)
=================================================================
What scripts/safe-update.sh did: one container at a time, checked, rolled back when
its new image breaks. Read-only: the screen shows its state files, it never runs it.

  🛟 home     last run (when, result, what was updated / failed) + the latest changes
  📜 Log      the end of updates.log: when, which container, old → new image, result
  📦 Images   the image each container runs now (known good) and the one before it

Alerts: safe-update.sh sends its own Telegram message (rollback, still broken, failed
download, success), so it works even while the bot is down or being updated. A job here
copies those events into the /alerts history (source "updates") without sending again.

State: SAFE_UPDATE_STATE_DIR (default /opt/logs/safe-update): history.jsonl,
known-good.json, last-run.json, updates.log. Owner only.

Callback prefix "up:"  ·  up:h (home) · up:log · up:img
"""
from __future__ import annotations

import html
import json
import os
import time
from collections import deque
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

try:
    import alert_log
except Exception:  # noqa: BLE001
    alert_log = None

OWNER_ID = int((os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "0").strip() or "0")
STATE_DIR = (os.environ.get("SAFE_UPDATE_STATE_DIR") or "/opt/logs/safe-update").strip()
ALERT_INTERVAL = int((os.environ.get("SAFE_UPDATE_ALERT_INTERVAL") or "300").strip() or "300")
SEEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "updates_state.json")  # bot state, git-ignored (*_state.json)

ICON = {"updated": "✅", "rolled_back": "🔁", "rollback_failed": "❌", "pull_failed": "⚠️",
        "skipped": "⏭", "unchanged": "▫️", "ok": "✅"}
WORDS = {"updated": "updated", "rolled_back": "rolled back", "rollback_failed": "STILL BROKEN after rollback",
         "pull_failed": "download failed", "skipped": "skipped", "ok": "all good"}
EVENTS = ("updated", "rolled_back", "rollback_failed", "pull_failed")   # what the history and alerts show


# =============================================================
# reading the state files (all optional: nothing has run yet → empty)
# =============================================================
def _path(name: str) -> str:
    return os.path.join(STATE_DIR, name)


def _json(name: str, default):
    try:
        with open(_path(name), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def history(limit: int = 400) -> list[dict]:
    """The last `limit` lines of history.jsonl, oldest first."""
    out = []
    try:
        with open(_path("history.jsonl"), encoding="utf-8") as fh:
            for line in deque(fh, maxlen=limit):
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def log_tail(n: int = 25) -> list[str]:
    try:
        with open(_path("updates.log"), encoding="utf-8", errors="replace") as fh:
            return [l.rstrip("\n") for l in deque(fh, maxlen=n)]
    except OSError:
        return []


def _ts(value: str) -> float:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except (TypeError, ValueError):
        return 0.0


def _when(value: str) -> str:
    t = _ts(value)
    return time.strftime("%d %b %H:%M", time.localtime(t)) if t else "?"


def _short(ref: str) -> str:
    return (ref or "").rsplit(":", 1)[-1][:12] or "?"


def event_text(e: dict) -> str:
    """One history event as plain text (also what goes into /alerts history)."""
    r, svc = e.get("result", ""), e.get("service", "?")
    old, new = _short(e.get("old_digest") or e.get("old_id")), _short(e.get("new_digest") or e.get("new_id"))
    if r == "updated":
        return f"{svc} updated {old} → {new}"
    if r == "rolled_back":
        return f"{svc}: new image {new} failed ({e.get('reason', '')}), back on {old}"
    if r == "rollback_failed":
        return f"{svc} STILL BROKEN after rollback: {e.get('reason', '')}"
    if r == "pull_failed":
        return f"{svc}: couldn't download the new image, kept {old}"
    return f"{svc}: {WORDS.get(r, r)}"


# =============================================================
# screens
# =============================================================
def home_text() -> str:
    last = _json("last-run.json", None)
    lines = ["🛟 <b>Safe updates</b> · one container at a time, checked, rolled back if broken"]
    if not last:
        lines += ["", "No safe update has run yet.",
                  "On the Pi, in the repo: <code>sudo bash scripts/pi-weekly-maintenance.sh</code> and answer <b>y</b>, "
                  "or <code>sudo bash scripts/safe-update.sh</code>."]
        return "\n".join(lines)
    res = last.get("result", "?")
    lines += ["", f"<b>Last run</b> {_when(last.get('start'))} · {ICON.get(res, '•')} {html.escape(WORDS.get(res, res))}"]
    upd = last.get("updated") or []
    lines.append(f"   updated: {html.escape(', '.join(upd)) if upd else 'nothing new'}"
                 f" · unchanged: {len(last.get('unchanged') or [])}")
    if last.get("failed"):
        lines.append(f"   ⚠️ <b>{html.escape(last['failed'])}</b>: {html.escape(str(last.get('reason', ''))[:200])}")

    events = [e for e in history() if e.get("result") in EVENTS][-12:]
    lines += ["", "<b>Latest changes</b>"]
    if not events:
        lines.append("   none yet (every container was already up to date)")
    for e in reversed(events):
        lines.append(f"{ICON.get(e.get('result'), '•')} {_when(e.get('ts'))} · {html.escape(event_text(e))}")
    lines += ["", "Undo the last update of one container on the Pi: "
              "<code>sudo bash scripts/safe-update.sh --rollback &lt;name&gt;</code>"]
    return "\n".join(lines)


def log_text() -> str:
    tail = log_tail(30)
    if not tail:
        return "📜 <b>Update log</b>\n\nEmpty: no safe update has run yet."
    body = html.escape("\n".join(tail))[-3500:]
    return f"📜 <b>Update log</b> · last {len(tail)} lines of <code>{html.escape(_path('updates.log'))}</code>\n\n<pre>{body}</pre>"


def images_text() -> str:
    good = _json("known-good.json", {})
    if not good:
        return "📦 <b>Images</b>\n\nNothing recorded yet."
    lines = ["📦 <b>Images</b> · what each container runs now (known good) · the one before it", ""]
    for svc in sorted(good):
        cur, prev = good[svc].get("current") or {}, good[svc].get("previous") or {}
        since = _when(cur.get("since"))
        p = _short(prev.get("digest") or prev.get("id")) if prev else "-"
        lines.append(f"<code>{html.escape(svc):<13}</code> {_short(cur.get('digest') or cur.get('id'))} "
                     f"since {since} · before: {p}")
    return "\n".join(lines)


def _kb(view: str = "h") -> InlineKeyboardMarkup:
    row = [InlineKeyboardButton("🔄 Refresh", callback_data=f"up:{view}")]
    if view != "h":
        row.insert(0, InlineKeyboardButton("◀️ Back", callback_data="up:h"))
    else:
        row += [InlineKeyboardButton("📜 Log", callback_data="up:log"),
                InlineKeyboardButton("📦 Images", callback_data="up:img")]
    return InlineKeyboardMarkup([row, [InlineKeyboardButton("🏠 Menu", callback_data="nav:home")]])


def _render(view: str) -> str:
    return {"log": log_text, "img": images_text}.get(view, home_text)()


def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


async def updates_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update) or not update.effective_chat:
        return
    await update.effective_chat.send_message(home_text(), parse_mode="HTML", reply_markup=_kb("h"),
                                             disable_web_page_preview=True)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q:
        return
    if not _is_owner(update):
        await q.answer("Owner only.")
        return
    await q.answer()
    view = (q.data or "up:h").split(":", 1)[1] or "h"
    try:
        await q.edit_message_text(_render(view), parse_mode="HTML", reply_markup=_kb(view),
                                  disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


# =============================================================
# /alerts history: copy new events in (safe-update.sh already sent the message)
# =============================================================
def _seen() -> float:
    try:
        with open(SEEN_FILE, encoding="utf-8") as fh:
            return float(json.load(fh).get("ts", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return -1.0      # first start: don't replay old history


def _save_seen(ts: float) -> None:
    try:
        tmp = SEEN_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"ts": ts}, fh)
        os.replace(tmp, SEEN_FILE)
    except OSError as e:
        print(f"[updates_view] can't save state: {e}")


def new_events(seen: float) -> tuple[list[dict], float]:
    events = [e for e in history() if e.get("result") in EVENTS]
    latest = max([_ts(e.get("ts")) for e in events] + [max(seen, 0.0)])
    if seen < 0:
        return [], latest
    return [e for e in events if _ts(e.get("ts")) > seen], latest


async def alert_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    seen = _seen()
    events, latest = new_events(seen)
    for e in events:
        if alert_log:
            alert_log.note("updates", event_text(e), kind=e.get("result", ""))
    if latest != seen:
        _save_seen(latest)


def register(app) -> None:
    app.add_handler(CommandHandler("updates", updates_cmd))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^up:"))
    if app.job_queue and ALERT_INTERVAL > 0:
        app.job_queue.run_repeating(alert_job, interval=ALERT_INTERVAL, first=60, name="safe_update_alerts")
    print(f"✅ /updates registered  (state {STATE_DIR})")
