"""
ai_usage.py — how much Claude and Codex are being used  (/usage)
=================================================================
/usage          both          /claude usage · /co usage   one of them

🟠 Claude
  • tokens today and over 7 days, from Claude Code's own transcripts
    (~/.claude/projects/**/*.jsonl: the bot's /claude runs AND Claude Code in a terminal)
  • the bot's /claude runs: how many, turns, and cost when an API key is used
  • plan limits (5-hour / weekly) have no API: claude.ai/settings/usage shows them
🟢 Codex
  • plan limits from Codex itself (`codex app-server` → account/rateLimits/read):
    % used of the 5-hour and weekly windows, when each resets, plan, credits
    (needs a ChatGPT login; with an API key Codex has no plan limits)
  • tokens per day from account/usage/read, and the bot's /co runs (tokens per run)

The bot's own runs are kept in ai_usage.json (bot state, git-ignored), last 90 days.

Env: CODEX_BIN (default: codex on PATH, ~/.local/bin, ~/.npm-global/bin), CLAUDE_HOME (~/.claude)
"""
from __future__ import annotations

import asyncio
import glob
import html
import json
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone

from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

BOT_DIR = os.path.dirname(os.path.abspath(__file__))
LEDGER = os.path.join(BOT_DIR, "ai_usage.json")
KEEP_DAYS = 90
OWNER_ID = int((os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "0").strip() or "0")
_LOCK = threading.Lock()


# =============================================================
# the bot's own runs
# =============================================================
def _load() -> dict:
    try:
        with open(LEDGER, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def record(tool: str, *, input_tokens: int = 0, output_tokens: int = 0, cached_tokens: int = 0,
           cost_usd: float | None = None, turns: int | None = None) -> None:
    """Called after each /claude or /co run. Never raises."""
    try:
        with _LOCK:
            d = _load()
            rows = d.setdefault(tool, [])
            rows.append({"t": time.time(), "in": int(input_tokens or 0), "out": int(output_tokens or 0),
                         "cached": int(cached_tokens or 0), "cost": cost_usd, "turns": turns})
            cutoff = time.time() - KEEP_DAYS * 86400
            d[tool] = [r for r in rows if r.get("t", 0) >= cutoff]
            tmp = LEDGER + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(d, fh)
            os.replace(tmp, LEDGER)
    except Exception as e:  # noqa: BLE001 — usage is a nice-to-have, never break a run
        print(f"[usage] can't record: {e}")


def _bot_runs(tool: str, since: float) -> dict:
    rows = [r for r in _load().get(tool, []) if r.get("t", 0) >= since]
    costs = [r["cost"] for r in rows if isinstance(r.get("cost"), (int, float))]
    return {"runs": len(rows), "in": sum(r.get("in", 0) for r in rows), "out": sum(r.get("out", 0) for r in rows),
            "cached": sum(r.get("cached", 0) for r in rows), "cost": sum(costs) if costs else None}


def _n(x: int) -> str:
    return f"{x / 1e6:.1f}M" if x >= 1e6 else f"{x / 1e3:.0f}k" if x >= 1e3 else str(int(x))


def _midnight() -> float:
    now = datetime.now()
    return datetime(now.year, now.month, now.day).timestamp()


# =============================================================
# 🟠 Claude: Claude Code's transcripts (bot + terminal)
# =============================================================
def claude_local_tokens() -> dict:
    """Sum the usage Claude Code wrote to its transcripts: today and the last 7 days.
    Each API message is written several times while it streams; count each message id once."""
    home = os.path.expanduser(os.environ.get("CLAUDE_HOME") or "~/.claude")
    since7 = time.time() - 7 * 86400
    today = _midnight()
    per_msg: dict[str, tuple[float, dict]] = {}
    for path in glob.glob(os.path.join(home, "projects", "**", "*.jsonl"), recursive=True):
        try:
            if os.path.getmtime(path) < since7:
                continue
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"usage"' not in line:
                        continue
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    msg = e.get("message") or {}
                    u = msg.get("usage") if isinstance(msg, dict) else None
                    if not isinstance(u, dict):
                        continue
                    try:
                        ts = datetime.fromisoformat(str(e.get("timestamp", "")).replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        continue
                    if ts < since7:
                        continue
                    per_msg[msg.get("id") or e.get("requestId") or e.get("uuid") or f"{path}:{ts}"] = (ts, u)
        except OSError:
            continue
    out = {"today": {"in": 0, "out": 0, "cache_read": 0, "msgs": 0},
           "week": {"in": 0, "out": 0, "cache_read": 0, "msgs": 0}, "found": bool(per_msg)}
    for ts, u in per_msg.values():
        for key, ok in (("week", True), ("today", ts >= today)):
            if not ok:
                continue
            b = out[key]
            b["msgs"] += 1
            b["in"] += int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
            b["out"] += int(u.get("output_tokens") or 0)
            b["cache_read"] += int(u.get("cache_read_input_tokens") or 0)
    return out


def claude_text() -> str:
    lines = ["🟠 <b>Claude</b>"]
    loc = claude_local_tokens()
    if loc["found"]:
        t, w = loc["today"], loc["week"]
        lines.append(f"   today: {_n(t['in'])} in · {_n(t['out'])} out · {_n(t['cache_read'])} cache read "
                     f"({t['msgs']} messages)")
        lines.append(f"   7 days: {_n(w['in'])} in · {_n(w['out'])} out · {_n(w['cache_read'])} cache read "
                     f"({w['msgs']} messages)")
        lines.append("   <i>(bot + Claude Code in a terminal, from ~/.claude transcripts)</i>")
    else:
        lines.append("   no Claude Code transcripts in the last 7 days")
    b7 = _bot_runs("claude", time.time() - 7 * 86400)
    if b7["runs"]:
        cost = f" · ${b7['cost']:.2f}" if b7["cost"] else ""
        lines.append(f"   bot /claude runs, 7 days: {b7['runs']}{cost}")
    lines.append("   plan limits (5-hour / weekly): <a href=\"https://claude.ai/settings/usage\">claude.ai/settings/usage</a>"
                 " · API key spend: <a href=\"https://console.anthropic.com/usage\">console</a>")
    return "\n".join(lines)


# =============================================================
# 🟢 Codex: plan limits + tokens from the app-server
# =============================================================
def codex_bin() -> str:
    explicit = (os.environ.get("CODEX_BIN") or "").strip()
    if explicit:
        return explicit
    for p in (shutil.which("codex"), os.path.expanduser("~/.local/bin/codex"),
              os.path.expanduser("~/.npm-global/bin/codex")):
        if p and os.path.exists(p):
            return p
    return ""


def codex_account(timeout: float = 25) -> dict:
    """Ask `codex app-server` (JSON lines over stdio) for rate limits + token usage."""
    exe = codex_bin()
    if not exe:
        return {"error": "Codex isn't installed (scripts/gsbot/install-codex.sh)"}
    try:
        p = subprocess.Popen([exe, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True)
    except OSError as e:
        return {"error": f"can't start codex: {e}"}
    want = {2: "limits", 3: "usage", 4: "account"}
    out: dict = {}
    try:
        for msg in ({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "gsbot", "version": "1"}}},
                    {"method": "initialized"},
                    {"id": 2, "method": "account/rateLimits/read", "params": {"excludeResetCreditDetails": True}},
                    {"id": 3, "method": "account/usage/read", "params": {}},
                    {"id": 4, "method": "account/read", "params": {}}):
            p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()
        end = time.time() + timeout
        result: dict = {}
        reader = threading.Thread(target=_read_lines, args=(p, want, result), daemon=True)
        reader.start()
        reader.join(max(0.0, end - time.time()))
        out = result
        if not out:
            out = {"error": "Codex didn't answer in time"}
    except OSError as e:
        out = {"error": f"codex: {e}"}
    finally:
        try:
            p.kill()
        except OSError:
            pass
    return out


def _read_lines(p, want: dict, result: dict) -> None:
    for line in p.stdout:
        try:
            m = json.loads(line)
        except ValueError:
            continue
        key = want.get(m.get("id"))
        if key:
            result[key] = m.get("result") if "result" in m else {"error": (m.get("error") or {}).get("message", "error")}
            if len([k for k in want.values() if k in result]) == len(want):
                return


def _window(w: dict | None, label: str) -> str | None:
    if not isinstance(w, dict) or w.get("usedPercent") is None:
        return None
    pct = int(w["usedPercent"])
    bar = "▰" * round(pct / 10) + "▱" * (10 - round(pct / 10))
    mins = w.get("windowDurationMins")
    name = label if not mins else ("5-hour" if mins <= 360 else "weekly" if mins >= 7 * 1440 - 60 else f"{mins // 60} h")
    reset = ""
    if w.get("resetsAt"):
        left = int(w["resetsAt"]) - time.time()
        if left > 0:
            reset = (f" · resets in {int(left // 3600)} h {int(left % 3600 // 60)} min" if left < 86400
                     else " · resets " + datetime.fromtimestamp(int(w["resetsAt"])).strftime("%a %H:%M"))
    return f"   {name}: {bar} {pct}% used{reset}"


def codex_text() -> str:
    lines = ["🟢 <b>Codex</b>"]
    acc = codex_account()
    if acc.get("error"):
        lines.append(f"   ⚠️ {html.escape(acc['error'])}")
    else:
        lim = acc.get("limits") or {}
        if lim.get("error"):
            why = lim["error"]
            if "authentication" in why:
                why = "plan limits need a ChatGPT login (codex login --device-auth); with an API key there are none"
            lines.append(f"   ℹ️ {html.escape(why)}")
        else:
            snap = lim.get("rateLimits") or {}
            plan = snap.get("planType")
            if plan:
                lines.append(f"   plan: {html.escape(str(plan))}")
            for key, label in (("primary", "short window"), ("secondary", "long window")):
                row = _window(snap.get(key), label)
                if row:
                    lines.append(row)
            cr = snap.get("credits") or {}
            if cr.get("unlimited"):
                lines.append("   credits: unlimited")
            elif cr.get("hasCredits") and cr.get("balance"):
                lines.append(f"   credits: {html.escape(str(cr['balance']))}")
            if lim.get("ordinaryUsageAllowed") is False:
                lines.append("   ⛔ limit reached: Codex is paused until the window resets")
        use = acc.get("usage") or {}
        days = [b for b in (use.get("dailyUsageBuckets") or []) if isinstance(b, dict)]
        if days:
            today = datetime.now(timezone.utc).date().isoformat()
            week = (datetime.now(timezone.utc).date() - timedelta(days=6)).isoformat()
            t = sum(int(b.get("tokens") or 0) for b in days if str(b.get("startDate", ""))[:10] == today)
            w = sum(int(b.get("tokens") or 0) for b in days if str(b.get("startDate", ""))[:10] >= week)
            lines.append(f"   tokens: today {_n(t)} · 7 days {_n(w)}")
    b7 = _bot_runs("codex", time.time() - 7 * 86400)
    if b7["runs"]:
        lines.append(f"   bot /co runs, 7 days: {b7['runs']} · {_n(b7['in'])} in · {_n(b7['out'])} out")
    lines.append("   details: <a href=\"https://chatgpt.com/codex/settings/usage\">chatgpt.com/codex/settings/usage</a>")
    return "\n".join(lines)


# =============================================================
# /usage
# =============================================================
async def send_usage(message, which: str = "both") -> None:
    """which: both | claude | codex."""
    wait = await message.reply_text("📊 Checking usage…")
    parts = []
    if which in ("both", "claude"):
        parts.append(await asyncio.to_thread(claude_text))
    if which in ("both", "codex"):
        parts.append(await asyncio.to_thread(codex_text))
    text = "📊 <b>AI usage</b>\n\n" + "\n\n".join(parts)
    try:
        await wait.edit_text(text, parse_mode="HTML", disable_web_page_preview=True)
    except Exception:  # noqa: BLE001
        await message.reply_text(text, parse_mode="HTML", disable_web_page_preview=True)


async def usage_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    if not OWNER_ID or not u or u.id != OWNER_ID:
        await update.message.reply_text("🔒 /usage is owner-only.")
        return
    arg = (" ".join(context.args or [])).strip().lower()
    which = "claude" if arg in ("claude", "cl", "c") else "codex" if arg in ("codex", "co") else "both"
    await send_usage(update.message, which)


def register(app) -> None:
    app.add_handler(CommandHandler("usage", usage_cmd))
    print("✅ /usage registered (Claude + Codex)")
