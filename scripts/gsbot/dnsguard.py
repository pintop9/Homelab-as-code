"""
🧱 dnsguard.py — is Pi-hole really working?  (/dns)
=================================================================
Pi-hole runs on the Pi as the `pihole` container and answers the whole house's DNS.
autodiag.py tells you when that container STOPS. This module watches for the
quieter failures, while the container is still running:

  1. answers     an A lookup of `pi.hole` and of an outside name (cloudflare.com)
                 through Pi-hole's published port. Only the outside name failing means
                 Pi-hole works but can't reach the internet's DNS ("upstream").
  2. blocking    ad blocking is switched on (`pihole-FTL --config dns.blocking.active`,
                 the same value `pihole status` reads; a timed "disable for 5 minutes"
                 sets it to false until the timer ends)
  3. lists       the blocklists (gravity) were updated in the last DNS_GUARD_GRAVITY_DAYS
                 (the `updated` time in gravity.db's info table), and hold any domains

A guard job runs the checks every DNS_GUARD_INTERVAL seconds, only when the container
exists and runs (a stopped one is autodiag's alert). After 2 failed checks in a row you
get one message saying what's wrong and what to try; "✅ Pi-hole back" when all pass again.

Env
  DNS_GUARD_INTERVAL      seconds (default 300, 0 = off)
  DNS_GUARD_SERVER        where to ask: host or host:port (default 127.0.0.1:53)
  DNS_GUARD_NAME          outside name to look up (default cloudflare.com)
  DNS_GUARD_GRAVITY_DAYS  blocklists older than this many days count as stale (default 14)
  DNS_GUARD_CONTAINER     the Pi-hole container (default pihole)

Callback prefix "dg:"
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import random
import socket
import struct
import subprocess
import time

import media_host
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

try:
    import alert_log as _alert_log
except Exception:  # noqa: BLE001 — the history is optional, alerts are not
    _alert_log = None


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)) or default)
    except ValueError:
        return default


BOT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BOT_DIR, "dnsguard_state.json")
OWNER_ID = _int("TELEGRAM_ALLOWED_USER_ID", 0)
GUARD_INTERVAL = _int("DNS_GUARD_INTERVAL", 300)
SERVER = _env("DNS_GUARD_SERVER", "127.0.0.1:53") or "127.0.0.1:53"
OUTSIDE = _env("DNS_GUARD_NAME", "cloudflare.com") or "cloudflare.com"
GRAVITY_DAYS = _int("DNS_GUARD_GRAVITY_DAYS", 14)
CTR = _env("DNS_GUARD_CONTAINER", "pihole") or "pihole"
LOCAL = "pi.hole"
FAILS_TO_ALERT = 2


# =============================================================
# 🔎 DNS lookup (pure Python, no dig)
# =============================================================
def split_server(text: str) -> tuple[str, int]:
    """'127.0.0.1' / '127.0.0.1:5353' / '[::1]:53' → (host, port)."""
    t = (text or "").strip()
    if t.startswith("["):
        host, _, rest = t[1:].partition("]")
        return host, int(rest.lstrip(":") or 53)
    if t.count(":") == 1:
        host, port = t.split(":")
        return host, int(port or 53)
    return t or "127.0.0.1", 53


def build_query(name: str, qid: int) -> bytes:
    q = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    for label in name.rstrip(".").split("."):
        q += bytes([len(label)]) + label.encode("ascii")
    return q + b"\0" + struct.pack(">HH", 1, 1)


RCODES = {0: "NOERROR", 1: "FORMERR", 2: "SERVFAIL", 3: "NXDOMAIN", 4: "NOTIMP", 5: "REFUSED"}


def parse_answer(data: bytes, qid: int) -> tuple[str, list[str]] | None:
    """A reply → (rcode name, IPv4 addresses). None if it isn't a reply to qid."""
    try:
        if len(data) < 12 or struct.unpack(">H", data[:2])[0] != qid:
            return None
        flags, qd, an = struct.unpack(">HHH", data[2:8])

        def skip(off: int) -> int:
            while True:
                n = data[off]
                if n == 0:
                    return off + 1
                if n & 0xC0 == 0xC0:
                    return off + 2
                off += n + 1

        off = 12
        for _ in range(qd):
            off = skip(off) + 4
        addrs = []
        for _ in range(an):
            off = skip(off)
            typ, _cls, _ttl, rdlen = struct.unpack(">HHIH", data[off:off + 10])
            off += 10
            if typ == 1 and rdlen == 4:
                addrs.append(socket.inet_ntoa(data[off:off + 4]))
            off += rdlen
        return RCODES.get(flags & 0xF, str(flags & 0xF)), addrs
    except (IndexError, struct.error):
        return None


def lookup(name: str, server: str = "", timeout: float = 3.0) -> dict:
    """One A lookup over UDP. {"ok": bool, "rcode": str, "addrs": [...], "error": str}."""
    host, port = split_server(server or SERVER)
    fam = socket.AF_INET6 if ":" in host else socket.AF_INET
    last = "no answer"
    for _ in range(2):                       # UDP: one more try, like any resolver
        qid = random.randrange(65536)
        try:
            with socket.socket(fam, socket.SOCK_DGRAM) as s:
                s.settimeout(timeout)
                s.sendto(build_query(name, qid), (host, port))
                got = parse_answer(s.recv(4096), qid)
        except OSError as e:
            last = "no answer" if isinstance(e, socket.timeout) else str(e)
            continue
        if got is None:
            last = "bad reply"
            continue
        rcode, addrs = got
        return {"ok": rcode == "NOERROR" and bool(addrs), "rcode": rcode, "addrs": addrs, "error": ""}
    return {"ok": False, "rcode": "", "addrs": [], "error": last}


# =============================================================
# 🐳 reading Pi-hole
# =============================================================
def _run(args: list[str], timeout: int = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except FileNotFoundError:
        return 127, f"{args[0]}: not installed"
    except subprocess.TimeoutExpired:
        return 124, f"{' '.join(args[:3])}…: timed out after {timeout}s"


def _dk() -> list[str]:
    return media_host.docker_argv(CTR)


def parse_container(rc: int, out: str) -> str:
    """`docker inspect -f '{{.State.Running}}'` → 'running' / 'stopped' / 'missing'."""
    if rc != 0:
        return "missing"
    return "running" if out.strip().splitlines()[-1:] == ["true"] else "stopped"


def parse_blocking(rc: int, out: str) -> bool | None:
    """`pihole-FTL --config dns.blocking.active` prints true / false. None = couldn't tell."""
    if rc != 0:
        return None
    last = (out.strip().splitlines() or [""])[-1].strip().lower()
    return {"true": True, "false": False}.get(last)


def parse_gravity(rc: int, out: str) -> dict:
    """gravity.db's info table as `property|value` lines → {"updated": epoch, "count": domains}."""
    info = {}
    if rc == 0:
        for ln in out.splitlines():
            k, sep, v = ln.strip().partition("|")
            if sep and v.strip().lstrip("-").isdigit():
                info[k.strip()] = int(v.strip())
    return {"updated": info.get("updated"), "count": info.get("gravity_count")}


def status() -> dict:
    """Every check, blocking calls with timeouts (run it in a thread)."""
    rc, out = _run([*_dk(), "inspect", "-f", "{{.State.Running}}", CTR], 15)
    st = {"container": parse_container(rc, out), "server": SERVER, "outside_name": OUTSIDE,
          "local": None, "outside": None, "blocking": None, "gravity": {}, "checked": time.time()}
    if st["container"] != "running":
        return st
    st["local"] = lookup(LOCAL)
    st["outside"] = lookup(OUTSIDE)
    st["blocking"] = parse_blocking(*_run([*_dk(), "exec", CTR, "pihole-FTL", "--config",
                                           "dns.blocking.active"]))
    st["gravity"] = parse_gravity(*_run([*_dk(), "exec", CTR, "pihole-FTL", "sqlite3",
                                         "/etc/pihole/gravity.db", "SELECT property, value FROM info"]))
    return st


# =============================================================
# 🧠 decisions (pure)
# =============================================================
def problems(st: dict, now: float, days: int = GRAVITY_DAYS) -> list[dict]:
    """What's wrong, each {"key", "text", "tip"}. Empty when fine or the container isn't running."""
    if st.get("container") != "running":
        return []
    out = []
    local, outside = st.get("local") or {}, st.get("outside") or {}
    if not local.get("ok") and not outside.get("ok"):
        out.append({"key": "down", "text": "Pi-hole isn't answering DNS: phones and PCs can't look up websites",
                    "tip": f"restart it: <code>docker restart {html.escape(CTR)}</code>, and see why: "
                           f"<code>docker logs {html.escape(CTR)} --tail 30</code>"})
    elif not outside.get("ok"):
        out.append({"key": "upstream",
                    "text": f"Pi-hole answers, but can't reach the internet's DNS (looking up "
                            f"{html.escape(st.get('outside_name') or OUTSIDE)} failed)",
                    "tip": "check the Pi's internet connection, then the upstream DNS servers in Pi-hole's "
                           f"settings; <code>docker logs {html.escape(CTR)} --tail 30</code> shows the errors"})
    elif not local.get("ok"):
        out.append({"key": "local", "text": "Pi-hole answers outside names but not its own name pi.hole",
                    "tip": f"restart it: <code>docker restart {html.escape(CTR)}</code>"})
    if st.get("blocking") is False:
        out.append({"key": "blocking", "text": "ad blocking is switched off",
                    "tip": f"press Enable in Pi-hole's admin page, or <code>docker exec {html.escape(CTR)} "
                           "pihole enable</code> (if you switched it off on purpose, ignore this)"})
    g = st.get("gravity") or {}
    if g.get("count") == 0:
        out.append({"key": "empty", "text": "the blocklists are empty: nothing gets blocked",
                    "tip": f"rebuild them: <code>docker exec {html.escape(CTR)} pihole -g</code>, and check the "
                           "lists in Pi-hole's admin page (Lists)"})
    updated = g.get("updated")
    if updated and days > 0 and now - updated > days * 86400:
        out.append({"key": "gravity", "text": f"the blocklists were last updated {int((now - updated) // 86400)} "
                                              "days ago",
                    "tip": f"update them: <code>docker exec {html.escape(CTR)} pihole -g</code>"})
    return out


def decide(state: dict, st: dict, probs: list[dict], now: float) -> str | None:
    """'alert' / 'back' / None. Updates state (count, alerted)."""
    if st.get("container") != "running":
        state["count"] = 0           # stopped or gone: autodiag speaks; don't count it
        return None
    if probs:
        state["count"] = state.get("count", 0) + 1
        if state["count"] >= FAILS_TO_ALERT and not state.get("alerted"):
            state["alerted"] = now
            state["keys"] = [p["key"] for p in probs]
            return "alert"
        return None
    state["count"] = 0
    if state.pop("alerted", None):
        state.pop("keys", None)
        return "back"
    return None


def alert_text(probs: list[dict]) -> str:
    lines = ["🧱 <b>Pi-hole needs attention</b> (the container is running, but:)", ""]
    for p in probs:
        lines += [f"• {p['text']}", f"   👉 {p['tip']}"]
    if any(p["key"] in ("down", "upstream") for p in probs):
        lines += ["", "🏠 If the house has no internet meanwhile: set the router's DNS to automatic."]
    lines += ["", "<i>/dns shows the checks.</i>"]
    return "\n".join(lines)


def _ago(sec: float) -> str:
    d = int(sec // 86400)
    if d:
        return f"{d} day{'s' if d != 1 else ''} ago"
    h = int(sec // 3600)
    return f"{h} h ago" if h else "less than an hour ago"


def render(st: dict, now: float | None = None) -> str:
    now = now or time.time()
    c = st.get("container")
    if c == "missing":
        return (f"🧱 <b>Pi-hole</b>\n\nNo <code>{html.escape(CTR)}</code> container on this host, "
                "so there's nothing to check.")
    if c == "stopped":
        return (f"🧱 <b>Pi-hole: stopped</b>\n\nThe <code>{html.escape(CTR)}</code> container isn't running. "
                "/diag explains why.")
    probs = problems(st, now)
    lines = ["🧱 <b>Pi-hole: working</b>" if not probs else "⚠️ <b>Pi-hole: needs attention</b>", ""]

    def ans(r: dict | None) -> str:
        r = r or {}
        if r.get("ok"):
            return "✅ " + html.escape(", ".join(r["addrs"][:2]))
        return "❌ " + html.escape(r.get("rcode") or r.get("error") or "no answer")

    lines.append(f"🔎 Answers (via {html.escape(st.get('server') or SERVER)})")
    lines.append(f"   {LOCAL}: {ans(st.get('local'))}")
    lines.append(f"   {html.escape(st.get('outside_name') or OUTSIDE)}: {ans(st.get('outside'))}")
    b = st.get("blocking")
    lines.append("🛡 Blocking: " + ("✅ on" if b else "❌ off" if b is False else "❔ couldn't read"))
    g = st.get("gravity") or {}
    if g.get("updated"):
        fresh = not any(p["key"] in ("gravity", "empty") for p in probs)
        lines.append(f"📋 Blocklists: {'✅' if fresh else '❌'} updated {_ago(now - g['updated'])}"
                     + (f" · {g['count']:,} domains" if g.get("count") is not None else ""))
    else:
        lines.append("📋 Blocklists: ❔ couldn't read when they were updated")
    if probs:
        lines += [""] + [f"• {p['text']}\n   👉 {p['tip']}" for p in probs]
    return "\n".join(lines)


# =============================================================
# 💬 /dns
# =============================================================
def _kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔁 Refresh", callback_data="dg:st")]])


def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


async def _send_status(chat, edit_query=None) -> None:
    st = await asyncio.to_thread(status)
    text = render(st)
    if edit_query:
        try:
            await edit_query.edit_message_text(text, parse_mode="HTML", reply_markup=_kb())
            return
        except TelegramError as e:
            if "not modified" in str(e).lower():
                return
    await chat.send_message(text, parse_mode="HTML", reply_markup=_kb())


async def dns_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    await context.bot.send_chat_action(update.effective_chat.id, "typing")
    await _send_status(update.effective_chat)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    await q.answer("Checking…")
    await _send_status(q.message.chat, q)


# =============================================================
# ⏱ guard
# =============================================================
def _load() -> dict:
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(d: dict) -> None:
    try:
        with open(f"{STATE_FILE}.tmp", "w") as f:
            json.dump(d, f)
        os.replace(f"{STATE_FILE}.tmp", STATE_FILE)   # whole file or the old one, never half
    except OSError:
        pass


async def guard_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    st = await asyncio.to_thread(status)
    now = time.time()
    probs = problems(st, now)
    state = _load()
    action = decide(state, st, probs, now)
    _save(state)
    if action == "alert":
        text = alert_text(probs)
    elif action == "back":
        text = "✅ <b>Pi-hole back</b>: it answers, blocks ads and its lists are fresh."
    else:
        return
    if _alert_log:
        _alert_log.note("dns", text)
    try:
        await context.bot.send_message(OWNER_ID, text, parse_mode="HTML",
                                       reply_markup=_kb() if action == "alert" else None)
    except TelegramError as e:
        print(f"[dns] alert failed: {e}")


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^dg:"))
    app.add_handler(CommandHandler("dns", dns_cmd))
    if app.job_queue and GUARD_INTERVAL > 0 and OWNER_ID:
        app.job_queue.run_repeating(guard_job, interval=GUARD_INTERVAL, first=180, name="dns_guard")
    print(f"✅ /dns registered  (Pi-hole guard {'every ' + str(GUARD_INTERVAL) + 's' if GUARD_INTERVAL else 'off'})")
