"""
🩺 checkup.py — a daily message with the errors nobody told you about
=================================================================================
Once a day (CHECKUP_HOUR, default 09:00) the bot runs the read-only check-up
(scripts/health_sweep.py, the same one behind 🐳 /logs → ⚠️ Errors everywhere) over the last
24 hours and sends what is worth a look:

  • every PROBLEM;
  • warnings that are not just a noisy log line: a container that restarted, a service that
    failed to start, a full disk, and log errors seen at least CHECKUP_MIN_COUNT times;
  • 🆕 first what was not in yesterday's message; what is still there from before is only counted.

Uplink first: when the line was bad in that window (the check-up's own "uplink" lines), the
message says so on top, and the errors that are only its echo (timeouts, "connection refused",
"no route", DNS failures) are folded into one line instead of forty.

Nothing new and no problem: no message. No command and no menu button: it is one message a
day, and its button opens the full list in /logs.

Written after 2026-12-24: 73 failed service starts, 3,000 VPN restarts and a container that had
restarted 25 times were all in the logs, and none of it had reached the owner.

Settings (.env, optional)
  CHECKUP              on | off
  CHECKUP_HOUR         9      hour of the day, the Pi's own time
  CHECKUP_MIN_COUNT    20     a log error seen fewer times than this in 24 h is left out
  CHECKUP_STATE_FILE   checkup_state.json next to this file (git-ignored)
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import json
import os
import re
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


def _int(name: str, default: int, low: int, high: int) -> int:
    try:
        return min(high, max(low, int(_env(name, str(default)))))
    except ValueError:
        return default


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
MIN_COUNT = _int("CHECKUP_MIN_COUNT", 20, 1, 100000)
MAX_NEW = 8
# an error that is only the line being down, seen from one app
_ECHO = re.compile(r"(?i)time[d ]?\s?out|i/o timeout|connection (refused|reset|error)|no route|unreachable|"
                   r"temporar(y|ily) (failure|unavailable)|name resolution|lookup .* on |dial (tcp|udp)|"
                   r"broken pipe|failed to connect|cannot receive|handshake|could ?n.t (reach|connect)|EAI_AGAIN")
_COUNT = re.compile(r"\bx(\d+)\b")


def enabled() -> bool:
    return _env("CHECKUP", "on").lower() not in ("off", "0", "false", "no")


def state_file() -> str:
    return _env("CHECKUP_STATE_FILE") or os.path.join(HERE, "checkup_state.json")


# =============================================================
# 🧠 choosing (pure: tests feed it findings)
# =============================================================
def key_of(f: dict) -> str:
    """The same trouble tomorrow has the same key: where, and the message with its numbers gone."""
    text = _COUNT.sub("", f.get("what") or "")
    if (f.get("what") or "").startswith(("log error", "bot error", "error x")):
        # the sweep's own pattern (paths, ids and numbers already gone): the first line it kept as
        # `detail` names one file, so the same error on another file tomorrow looked new every day
        text = f.get("pattern") or f.get("detail") or text
    text = re.sub(r"\b[0-9a-f]{8,}\b", "#", text)
    text = re.sub(r"\d+", "#", text)
    return f"{f.get('where', '?')}|{text.strip()[:120]}"


def count_of(f: dict) -> int | None:
    m = _COUNT.search(f.get("what") or "")
    return int(m.group(1)) if m else None


# journal lines that matter the first time, however rarely they come
_ALWAYS = re.compile(r"(?i)failed to start|failed with result|main process exited|out of memory|oom-kill|"
                     r"read-only file system|no space left|i/o error")


def always_told(f: dict) -> bool:
    """A service that failed to start once is worth a line; a log line seen twice is not."""
    return bool(_ALWAYS.search(f"{f.get('what', '')} {f.get('detail', '')}"))


def is_log_line(f: dict) -> bool:
    return (f.get("what") or "").startswith(("log error", "bot error", "error x"))


def choose(findings: list[dict], seen: set[str], min_count: int = MIN_COUNT) -> dict:
    """Split one check-up's findings into what the message shows.
    {uplink: [...], new: [...], old: [...], echo: [...]} (echo: only the bad line, seen from an app)."""
    uplink = [f for f in findings if f.get("where") == "uplink"]
    line_was_bad = bool(uplink)
    new, old, echo = [], [], []
    for f in findings:
        if f.get("where") == "uplink":
            continue
        problem = f.get("level") == "PROBLEM"
        n = count_of(f)
        if is_log_line(f):
            if line_was_bad and not problem and _ECHO.search(f"{f.get('what', '')} {f.get('detail', '')}"):
                echo.append(f)
                continue
            if not problem and (n or 0) < min_count and not always_told(f):
                continue
        (old if key_of(f) in seen else new).append(f)
    rank = lambda f: (f.get("level") != "PROBLEM", -(count_of(f) or 0))   # noqa: E731
    return {"uplink": uplink, "new": sorted(new, key=rank), "old": sorted(old, key=rank), "echo": echo}


def grouped(findings: list[dict]) -> list[dict]:
    """One line per container for its log errors (40 kinds of error from one app are one thing to
    look at), everything else as it is. Problems first, then restarts and failed starts, then logs."""
    out, logs = [], {}
    for f in findings:
        if is_log_line(f) and f.get("level") != "PROBLEM":
            logs.setdefault(f.get("where", "?"), []).append(f)
        else:
            out.append({"level": f.get("level"), "where": f.get("where", "?"), "what": f.get("what", ""),
                        "detail": f.get("detail", ""), "total": count_of(f) or 0, "log": False})
    for where, fs in logs.items():
        fs.sort(key=lambda f: -(count_of(f) or 0))
        total = sum(count_of(f) or 1 for f in fs)
        what = (f"{total:,} error lines, {len(fs)} kinds" if len(fs) > 1 else f"{total:,} error lines")
        out.append({"level": "WARNING", "where": where, "what": what, "detail": fs[0].get("detail", ""),
                    "total": total, "log": True})
    return sorted(out, key=lambda g: (g["level"] != "PROBLEM", g["log"], -g["total"]))


def worth_sending(c: dict) -> bool:
    """Something new, a problem that is still there, or a bad line: anything else stays quiet."""
    return bool(c["new"] or c["uplink"] or any(f.get("level") == "PROBLEM" for f in c["old"]))


def render(c: dict, hours: float = 24) -> str:
    e = html.escape
    lines = [f"🩺 <b>Daily check-up</b> · last {hours:g} h"]
    for f in c["uplink"][:4]:
        lines.append(f"🌐 {e(f.get('what', ''))}")
    if c["echo"]:
        apps = sorted({f.get("where", "?") for f in c["echo"]})
        lines.append(f"   <i>{len(c['echo'])} kinds of timeouts and connection errors in "
                     f"{e(', '.join(apps[:6]))}{'…' if len(apps) > 6 else ''} are that line, not those apps.</i>")
    if c["new"]:
        lines += ["", "🆕 <b>New since yesterday</b>"]
        items = grouped(c["new"])
        for g in items[:MAX_NEW]:
            icon = "🔴" if g["level"] == "PROBLEM" else "🟡"
            lines.append(f"{icon} <b>{e(g['where'])}</b>: {e(g['what'])}")
            if g["detail"]:
                lines.append(f"   <code>{e(_short(_redact(g['detail'])))}</code>")
        if len(items) > MAX_NEW:
            lines.append(f"   <i>+{len(items) - MAX_NEW} more</i>")
    still = [f for f in c["old"] if f.get("level") == "PROBLEM"]
    if still:
        lines += ["", "🔴 <b>Still a problem</b>"] + [f"• <b>{e(f.get('where', '?'))}</b>: {e(f.get('what', ''))}"
                                                     for f in still[:5]]
    rest = len(c["old"]) - len(still)
    if rest:
        lines += ["", f"<i>{rest} thing{'s' if rest != 1 else ''} from before still there.</i>"]
    lines += ["", "<i>The whole list: the button below. Known-harmless lines go in "
                  "scripts/health-sweep.ignore.</i>"]
    return "\n".join(lines)[:4000]


def _short(line: str, n: int = 110) -> str:
    """A log line without its leading time stamp and level, cut to fit one phone line or two."""
    line = re.sub(r"^\s*\[?\d{4}-\d\d-\d\d[T ][\d:.,+Z-]+\]?\s*", "", line)
    line = re.sub(r"^\s*\[?\d\d:\d\d:\d\d[.\d]*\]?\s*", "", line)
    line = re.sub(r"^(time=\S+\s+|t=\S+\s+|logger=\S+\s+)+", "", line)
    return line if len(line) <= n else line[: n - 1] + "…"


def _redact(text: str) -> str:
    try:
        import logs_view
        return logs_view.redact(text)
    except Exception:  # noqa: BLE001
        return re.sub(r"(?i)(api_?key|token|password|passwd|secret)=[^&\s\"']+", r"\1=(removed)", text)


# =============================================================
# 💾 what yesterday's message had
# =============================================================
def load_seen() -> set[str]:
    try:
        with open(state_file(), encoding="utf-8") as fh:
            return set(json.load(fh).get("keys") or [])
    except (OSError, ValueError, AttributeError):
        return set()


def save_seen(keys: set[str]) -> None:
    path = state_file()
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"keys": sorted(keys), "ts": time.time()}, fh)
        os.replace(tmp, path)
    except OSError as e:
        print(f"[checkup] couldn't save {os.path.basename(path)}: {e}")


# =============================================================
# 🤖 the job
# =============================================================
def _sweep() -> dict:
    import logs_view
    return logs_view._sweep()


async def checkup_job(context) -> None:
    if not OWNER_ID:
        return
    report = await asyncio.to_thread(_sweep)
    if report.get("error") or "findings" not in report:
        print(f"[checkup] the check-up didn't run: {str(report.get('error'))[:200]}")
        return
    findings = report["findings"]
    c = choose(findings, load_seen())
    shown = {key_of(f) for f in c["new"] + c["old"]}
    if not worth_sending(c):
        save_seen(shown)
        return
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    kb = None
    try:
        import logs_view
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⚠️ Errors everywhere (24 h)", callback_data=logs_view.cb("e"))]])
    except Exception:  # noqa: BLE001
        pass
    try:
        await context.bot.send_message(OWNER_ID, render(c, report.get("hours", 24)), parse_mode="HTML",
                                       reply_markup=kb, disable_web_page_preview=True)
    except Exception as e:  # noqa: BLE001  (offline: tomorrow's run still counts these as new)
        print(f"[checkup] message not sent: {type(e).__name__}")
        return
    save_seen(shown)


def register(app) -> None:
    on = enabled() and app.job_queue and OWNER_ID
    hour = _int("CHECKUP_HOUR", 9, 0, 23)
    if on:
        try:
            import keys_alert
            tz = keys_alert.local_zone()
        except Exception:  # noqa: BLE001
            tz = None
        app.job_queue.run_daily(checkup_job, time=dt.time(hour=hour, minute=7, tzinfo=tz), name="checkup")
    print(f"✅ Daily check-up {f'at {hour:02d}:07' if on else 'off'}  (log errors from {MIN_COUNT} a day)")
