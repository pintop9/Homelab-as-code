"""
🌐 uplink.py — is the Pi's way out all right, and what happened when it wasn't  (/uplink)
=================================================================================
Reads the uplink monitor (monitoring/uplink/exporter.py, container uplink-exporter, role
monitoring) once a minute: router, internet, DNS, the Cloudflare tunnel, Jellyfin's public
address and the share of packets the Pi had to send again.

  /uplink   the state now, part by part, and the last incidents
            🔄 Refresh · 📜 Incidents · ♻️ Restart tunnel (asks first)

In the background (UPLINK_WATCH):
  • An incident opens when the state has been bad for UPLINK_BAD_ROUNDS checks in a row
    (a blip is not an incident) and closes after two good checks.
  • You get one message when it opens, if Telegram can be reached at all, and a report when
    it is over: from when to when, the worst state, how many packets were re-sent, how long
    the tunnel was down. A report that can't be sent yet is kept and sent when it can.
  • Self-healing (UPLINK_HEAL): the tunnel holding no connection for UPLINK_HEAL_AFTER seconds
    while the internet itself works means cloudflared is stuck, so it is restarted, at most
    once per UPLINK_HEAL_QUIET seconds. Nothing else is restarted: a bad line is not fixed by
    restarting things on the Pi. The time down is what the bot itself saw, on a clock that can't
    jump, and nothing is restarted in the Pi's first 10 minutes: after a power cut the Pi's clock
    is minutes off until the internet corrects it (2026-12-25: a tunnel that was just starting
    looked 5 minutes down and was restarted).
  • Heartbeat (UPLINK_HEARTBEAT_URL): a ping to an outside check service (healthchecks.io
    style) every UPLINK_HEARTBEAT_SECONDS. When the Pi or its internet is gone the pings stop
    and that service tells you, which the Pi itself can't. During an open incident the ping
    goes to <url>/fail. The address is a secret: it is never printed.

Written after 2026-12-23: the line dropped 10-39% of the Pi's packets for an hour, everything
outgoing failed together, and it took a manual triage to see that it was the line.

Settings (.env, all optional)
  UPLINK_STATUS_URL         http://127.0.0.1:9104/status
  UPLINK_WATCH              on | off
  UPLINK_CHECK_SECONDS      60
  UPLINK_BAD_ROUNDS         3
  UPLINK_HEAL               on | off
  UPLINK_HEAL_AFTER         300
  UPLINK_HEAL_QUIET         1800
  UPLINK_TUNNEL_CONTAINER   cloudflared
  UPLINK_HEARTBEAT_URL      (empty = no heartbeat)
  UPLINK_HEARTBEAT_SECONDS  300
  UPLINK_STATE_FILE         uplink_state.json next to this file (git-ignored)

Callback prefix "upk:"  ·  upk:r (refresh) · upk:i (incidents) · upk:t / upk:tt (restart tunnel)
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import subprocess
import time
import urllib.request

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

HERE = os.path.dirname(os.path.abspath(__file__))


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


def _int_env(name: str, default: int, low: int = 1) -> int:
    try:
        return max(low, int(_env(name, str(default))))
    except ValueError:
        return default


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
STATUS_URL = _env("UPLINK_STATUS_URL", "http://127.0.0.1:9104/status")
WATCH = _env("UPLINK_WATCH", "on").lower() != "off"
CHECK_SECONDS = _int_env("UPLINK_CHECK_SECONDS", 60, 15)
BAD_ROUNDS = _int_env("UPLINK_BAD_ROUNDS", 3)
GOOD_ROUNDS = 2
HEAL = _env("UPLINK_HEAL", "on").lower() != "off"
HEAL_AFTER = _int_env("UPLINK_HEAL_AFTER", 300, 60)
HEAL_QUIET = _int_env("UPLINK_HEAL_QUIET", 1800, 300)
HEAL_MAX_LOSS = 0.05     # re-sent share from which the line itself is bad (the monitor's UPLINK_LOSS_PCT)
HEAL_MIN_ANSWERED = 0.8  # internet probes answered, below which the line itself is bad
CLOCK_SLACK = 30         # seconds the time of day may drift from uptime() before it counts as set
BOOT_QUIET = 600        # seconds after the Pi starts in which the tunnel is left to come up by itself
TUNNEL_CONTAINER = _env("UPLINK_TUNNEL_CONTAINER", "cloudflared") or "cloudflared"
HEARTBEAT_URL = _env("UPLINK_HEARTBEAT_URL")
HEARTBEAT_SECONDS = _int_env("UPLINK_HEARTBEAT_SECONDS", 300, 60)
KEEP_INCIDENTS = 50
KEEP_PENDING = 5

# worst last, the same order as the monitor's
RANK = {"ok": 0, "degraded": 1, "public": 2, "tunnel": 3, "dns": 4, "internet": 5, "router": 6}
WORDS = {
    "ok": "All good",
    "degraded": "The line is dropping packets",
    "public": "Jellyfin's public address doesn't answer",
    "tunnel": "The tunnel to Cloudflare is down",
    "dns": "DNS doesn't answer",
    "internet": "No internet (the router answers)",
    "router": "The router doesn't answer",
}
SHORT = {"degraded": "line dropping packets", "public": "public address down", "tunnel": "tunnel down",
         "dns": "DNS down", "internet": "no internet", "router": "router unreachable"}


def state_file() -> str:
    return _env("UPLINK_STATE_FILE") or os.path.join(HERE, "uplink_state.json")


# =============================================================
# 📡 reading the monitor
# =============================================================
def fetch_status(timeout: float = 5) -> dict | None:
    """Blocking. The monitor's /status answer, or None when it isn't there or isn't fresh."""
    try:
        with urllib.request.urlopen(STATUS_URL, timeout=timeout) as r:
            st = json.loads(r.read(200_000))
    except Exception:  # noqa: BLE001  (not running, role off, mid-restart)
        return None
    if not isinstance(st, dict) or not st.get("fresh") or st.get("state") not in RANK:
        return None
    return st


# =============================================================
# 🧠 incidents (pure: tests feed it states)
# =============================================================
def new_memory() -> dict:
    return {"bad": 0, "good": 0, "bad_since": 0.0, "good_since": 0.0, "early": [], "open": None,
            "incidents": [], "pending": [], "healed_at": 0.0}


def load_memory() -> dict:
    mem = new_memory()
    try:
        with open(state_file(), encoding="utf-8") as fh:
            saved = json.load(fh)
        if isinstance(saved, dict):
            for k in ("open", "incidents", "pending", "healed_at"):
                if k in saved:
                    mem[k] = saved[k]
    except (OSError, ValueError):
        pass
    if not isinstance(mem["incidents"], list):
        mem["incidents"] = []
    if not isinstance(mem["pending"], list):
        mem["pending"] = []
    return mem


def dump_memory(mem: dict) -> str:
    """What is kept across a restart, as text. Made where the memory is changed (the event loop),
    so the file write in a thread never walks a dict that a button press is changing."""
    return json.dumps({k: mem[k] for k in ("open", "incidents", "pending", "healed_at")})


def write_memory(text: str) -> None:
    path = state_file()
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except OSError as e:
        print(f"[uplink] couldn't save {os.path.basename(path)}: {e}")


def save_memory(mem: dict) -> None:
    write_memory(dump_memory(mem))


def _note(inc: dict, st: dict, seconds: float) -> None:
    """Add one bad check to an open incident."""
    state = st["state"]
    if RANK[state] > RANK.get(inc["worst"], 0):
        inc["worst"] = state
    inc["states"][state] = inc["states"].get(state, 0) + seconds
    loss = st.get("retrans_ratio")
    if loss is not None:
        inc["max_loss"] = max(inc.get("max_loss") or 0, loss)
    ok = st.get("success_ratio")
    if ok is not None:
        inc["min_answered"] = min(inc["min_answered"] if inc.get("min_answered") is not None else 1, ok)
    if st.get("tunnel") == 0:
        inc["tunnel_down"] = inc.get("tunnel_down", 0) + seconds


def step(mem: dict, st: dict | None, now: float, interval: float = CHECK_SECONDS) -> list[tuple[str, dict]]:
    """One check. Returns what happened: ("opened", incident) and/or ("closed", incident).
    st None (the monitor couldn't be read) changes nothing: no news is not bad news."""
    events: list[tuple[str, dict]] = []
    if st is None:
        return events
    if st["state"] != "ok":
        if mem["bad"] == 0:
            mem["bad_since"] = now
            mem["early"] = []
        mem["bad"] += 1
        mem["good"] = 0
        if mem["open"] is None and mem["bad"] >= BAD_ROUNDS:
            inc = {"start": mem["bad_since"], "end": None, "worst": st["state"], "states": {}}
            for earlier in mem.get("early") or []:     # the checks before it counted as an incident
                _note(inc, earlier, interval)
            _note(inc, st, interval)
            mem["early"] = []
            mem["open"] = inc
            events.append(("opened", inc))
        elif mem["open"] is None:
            mem["early"] = (mem.get("early") or []) + [st]
        elif mem["open"] is not None:
            _note(mem["open"], st, interval)
    else:
        if mem["good"] == 0:
            mem["good_since"] = now
        mem["good"] += 1
        mem["bad"] = 0
        if mem["open"] is not None and mem["good"] >= GOOD_ROUNDS:
            inc = mem["open"]
            inc["end"] = mem["good_since"]
            mem["open"] = None
            mem["incidents"] = (mem["incidents"] + [inc])[-KEEP_INCIDENTS:]
            events.append(("closed", inc))
    return events


def follow_clock(mem: dict, now: float, up: float) -> None:
    """When the time of day jumps (NTP sets it right after a power cut), move the times this run
    of the bot noted by the same amount, so an open incident keeps its real start and length.
    The gap between the time of day and uptime() stays put unless the clock is set; it is kept
    in memory only, as it means nothing after a restart."""
    off = now - up
    last = mem.get("clock_off")
    mem["clock_off"] = off
    if last is None:
        mem["run_since"] = now          # times from before (the saved file) were taken by another run
        return
    if abs(off - last) <= CLOCK_SLACK:
        return
    d = off - last
    since = mem.get("run_since") or now
    for k in ("bad_since", "good_since", "healed_at"):
        if mem.get(k) and mem[k] >= since:
            mem[k] += d
    if mem.get("open") and float(mem["open"].get("start") or 0) >= since:
        mem["open"]["start"] += d
    mem["run_since"] = since + d


_tunnel_down_at: float | None = None      # when this run of the bot first saw the tunnel down, in uptime()


def uptime() -> float:
    """Seconds since the Pi started. Setting the time of day doesn't change it."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def seen_down(st: dict | None, up: float) -> float:
    """For how long the checks have found the tunnel down without a break. No answer from the monitor
    says nothing about the tunnel, so it neither counts as up nor starts the count."""
    global _tunnel_down_at
    if st is not None:
        if st["state"] != "tunnel":
            _tunnel_down_at = None
        elif _tunnel_down_at is None:
            _tunnel_down_at = up
    return up - _tunnel_down_at if _tunnel_down_at is not None else 0.0


def should_heal(mem: dict, st: dict | None, now: float, down: float, up: float) -> bool:
    """cloudflared stuck: it runs, holds no connection, and has for a while, although the internet
    works (the monitor only says "tunnel" when router, internet and DNS are fine). `down` is from
    seen_down() and `up` from uptime(): the monitor's own "since" is a time of day, which can jump."""
    if not HEAL or st is None or st["state"] != "tunnel" or up < BOOT_QUIET or down < HEAL_AFTER:
        return False
    # the monitor says "tunnel" before it looks at loss and failed probes: on a bad line the tunnel
    # drops because of the line, and restarting it would only blame the tunnel in the report
    loss, answered = st.get("retrans_ratio"), st.get("success_ratio")
    if (loss is not None and loss >= HEAL_MAX_LOSS) or (answered is not None and answered < HEAL_MIN_ANSWERED):
        return False
    return now - float(mem.get("healed_at") or 0) >= HEAL_QUIET


# =============================================================
# 🖼 words
# =============================================================
def _dur(s: float) -> str:
    s = int(max(0, s))
    if s >= 3600:
        return f"{s // 3600} h {s % 3600 // 60} min"
    return f"{s // 60} min" if s >= 60 else f"{s} s"


def _clock(ts: float, now: float | None = None) -> str:
    t = time.localtime(ts)
    same_day = time.strftime("%F", t) == time.strftime("%F", time.localtime(now or time.time()))
    return time.strftime("%H:%M", t) if same_day else time.strftime("%-d %b %H:%M", t)


def _ms(seconds) -> str:
    if seconds is None:
        return ""
    return f"{seconds * 1000:.0f} ms" if seconds < 1 else f"{seconds:.1f} s"


def incident_line(inc: dict, now: float | None = None) -> str:
    """'00:31-01:39 (1 h 8 min) · line dropping packets, up to 39% re-sent · tunnel down 12 min'"""
    end = inc.get("end")
    when = f"{_clock(inc['start'], now)}–{time.strftime('%H:%M', time.localtime(end))}" if end else f"since {_clock(inc['start'], now)}"
    length = _dur((end or now or time.time()) - inc["start"])
    bits = [SHORT.get(inc.get("worst", ""), inc.get("worst", "?"))]
    if (inc.get("max_loss") or 0) >= 0.01:
        bits[0] += f", up to {inc['max_loss'] * 100:.0f}% of packets re-sent"
    if inc.get("tunnel_down") and inc.get("worst") != "tunnel":
        bits.append(f"tunnel down {_dur(inc['tunnel_down'])}")
    if inc.get("healed"):
        bits.append("tunnel restarted by the bot")
    return f"{when} ({length}) · " + " · ".join(bits)


def report(inc: dict) -> str:
    lines = ["✅ <b>The uplink is back</b>",
             f"It was bad from {_clock(inc['start'], inc.get('end'))} to "
             f"{time.strftime('%H:%M', time.localtime(inc['end']))} ({_dur(inc['end'] - inc['start'])}).",
             f"Worst: {html.escape(WORDS.get(inc['worst'], inc['worst']).lower())}."]
    states = sorted(inc.get("states", {}).items(), key=lambda kv: -RANK.get(kv[0], 0))
    if len(states) > 1:
        lines.append("Along the way: " + ", ".join(f"{SHORT.get(s, s)} {_dur(sec)}" for s, sec in states) + ".")
    if (inc.get("max_loss") or 0) >= 0.01:
        lines.append(f"Up to {inc['max_loss'] * 100:.0f}% of the Pi's packets had to be sent again.")
    if inc.get("min_answered") is not None and inc["min_answered"] < 1:
        lines.append(f"At the lowest, {inc['min_answered'] * 100:.0f}% of the internet probes got an answer.")
    if inc.get("tunnel_down"):
        lines.append(f"Jellyfin's tunnel had no connection for about {_dur(inc['tunnel_down'])}.")
    if inc.get("healed"):
        lines.append("The bot restarted the tunnel once.")
    lines.append("<i>Details: /uplink, or the Uplink dashboard in Grafana.</i>")
    return "\n".join(lines)


def _mark(ok) -> str:
    return "⬜" if ok is None else ("✅" if ok else "❌")


def render(st: dict | None, mem: dict, now: float | None = None) -> tuple[str, InlineKeyboardMarkup]:
    now = now or time.time()
    lines = [f"🌐 <b>Uplink</b> · {time.strftime('%H:%M:%S', time.localtime(now))}"]
    if st is None:
        lines += ["", "⬜ The uplink monitor doesn't answer.",
                  "<i>It is the uplink-exporter container (role monitoring). Is monitoring on, and is it running? "
                  "🐳 /docker shows it.</i>"]
    else:
        state = st["state"]
        head = "✅" if state == "ok" else ("⚠️" if state == "degraded" else "🔴")
        since = float(st.get("since") or now)
        lines += ["", f"{head} <b>{html.escape(WORDS[state])}</b> · since {_clock(since, now)} ({_dur(now - since)})", ""]
        r = st.get("router") or {}
        lines.append(f"{_mark(r.get('ok'))} Router" + (f" <code>{html.escape(str(r.get('host')))}</code>" if r.get("host") else "")
                     + (f" · {_ms(r.get('seconds'))}" if r.get("ok") else ""))
        targets = st.get("targets") or []
        if targets:
            up = [t for t in targets if t.get("ok")]
            fastest = min((t["seconds"] for t in up), default=None)
            lines.append(f"{_mark(bool(up))} Internet · {len(up)} of {len(targets)} answer"
                         + (f" · {_ms(fastest)}" if up else ""))
        d = st.get("dns") or {}
        if d.get("ok") is not None:
            lines.append(f"{_mark(d['ok'])} DNS" + (f" · {_ms(d.get('seconds'))}" if d["ok"] else ""))
        if st.get("tunnel") is not None:
            n = int(st["tunnel"])
            lines.append(f"{_mark(n > 0)} Tunnel · {n} connection{'s' if n != 1 else ''}")
        p = st.get("public") or {}
        if p.get("ok") is not None:
            why = f" · HTTP {p['status']}" if p.get("status") and not p["ok"] else ""
            lines.append(f"{_mark(p['ok'])} Jellyfin from outside" + (f" · {_ms(p.get('seconds'))}" if p["ok"] else why))
        loss = st.get("retrans_ratio")
        if loss is not None:
            lines.append(f"{'✅' if loss < 0.01 else ('⚠️' if loss < 0.05 else '❌')} Packets sent again · {loss * 100:.2f}%")
    if mem.get("open"):
        lines += ["", "🚧 <b>Incident running</b>", "• " + html.escape(incident_line(mem["open"], now))]
    recent = (mem.get("incidents") or [])[-3:][::-1]
    if recent:
        lines += ["", "🕘 <b>Last incidents</b>"] + ["• " + html.escape(incident_line(i, now)) for i in recent]
    elif not mem.get("open"):
        lines += ["", "<i>No incident on record yet.</i>"]
    rows = [[InlineKeyboardButton("🔄 Refresh", callback_data="upk:r"),
             InlineKeyboardButton("📜 Incidents", callback_data="upk:i")]]
    if st is not None and st.get("tunnel") is not None:
        rows.append([InlineKeyboardButton("♻️ Restart tunnel", callback_data="upk:t")])
    rows.append([InlineKeyboardButton("🏠 Menu", callback_data="mn:h")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_incidents(mem: dict, now: float | None = None) -> tuple[str, InlineKeyboardMarkup]:
    items = (mem.get("incidents") or [])[-15:][::-1]
    lines = [f"📜 <b>Uplink incidents</b> ({len(mem.get('incidents') or [])} on record)", ""]
    if mem.get("open"):
        lines.append("🚧 " + html.escape(incident_line(mem["open"], now)))
    lines += ["• " + html.escape(incident_line(i, now)) for i in items] or ["<i>None yet.</i>"]
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="upk:r")]])
    return "\n".join(lines)[:4000], kb


# =============================================================
# 🛠 actions
# =============================================================
def restart_tunnel() -> tuple[bool, str]:
    """Blocking. docker restart of the tunnel container."""
    try:
        p = subprocess.run(["docker", "restart", TUNNEL_CONTAINER], capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, type(e).__name__
    return p.returncode == 0, (p.stderr or p.stdout or "").strip()[-200:]


def heartbeat(failing: bool, text: str) -> bool:
    """Blocking. One ping to the outside check service. Never prints the address."""
    if not HEARTBEAT_URL:
        return False
    url = HEARTBEAT_URL.rstrip("/") + ("/fail" if failing else "")
    try:
        req = urllib.request.Request(url, data=text.encode()[:1000], method="POST",
                                     headers={"User-Agent": "gsbot-uplink"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return 200 <= r.status < 300
    except Exception as e:  # noqa: BLE001
        print(f"[uplink] heartbeat ping failed: {type(e).__name__}")
        return False


# =============================================================
# 🤖 Telegram
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


def _mem(app) -> dict:
    if "uplink_mem" not in app.bot_data:
        app.bot_data["uplink_mem"] = load_memory()
    return app.bot_data["uplink_mem"]


async def _tell(bot, text: str) -> bool:
    try:
        await bot.send_message(OWNER_ID, text, parse_mode="HTML", disable_web_page_preview=True)
        return True
    except Exception as e:  # noqa: BLE001  (offline is the normal case here)
        print(f"[uplink] message not sent: {type(e).__name__}")
        return False


# One at a time: a check that is still waiting (a slow send on a bad line) and the next check, or a
# tap on ♻️ Restart tunnel, would otherwise change the same memory and write the same file.
_LOCK = asyncio.Lock()


async def watch_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    if not OWNER_ID or _LOCK.locked():       # the last check still runs: skip this round
        return
    async with _LOCK:
        await _watch(context)


async def _watch(context: ContextTypes.DEFAULT_TYPE) -> None:
    mem = _mem(context.application)
    st = await asyncio.to_thread(fetch_status)
    now = time.time()
    up = uptime()
    follow_clock(mem, now, up)
    changed = False
    for what, inc in step(mem, st, now):
        changed = True
        if what == "opened":
            await _tell(context.bot, f"🌐⚠️ <b>Uplink trouble</b>: {html.escape(WORDS[inc['worst']].lower())}, "
                                     f"since {_clock(inc['start'], now)}.\nI'll report when it is over. /uplink shows it now.")
        else:
            mem["pending"] = (mem["pending"] + [report(inc)])[-KEEP_PENDING:]
    down = seen_down(st, up)
    if should_heal(mem, st, now, down, up):
        mem["healed_at"] = now
        changed = True
        ok, out = await asyncio.to_thread(restart_tunnel)
        if mem["open"] is not None:
            mem["open"]["healed"] = True
        print(f"[uplink] tunnel restart: {'ok' if ok else 'failed ' + out}")
        await _tell(context.bot, ("♻️ <b>Tunnel restarted</b>: it held no connection for "
                                  f"{_dur(down)} while the internet works."
                                  if ok else f"⚠️ The tunnel holds no connection and restarting it failed: "
                                             f"<code>{html.escape(out)}</code>"))
    if mem["pending"] and (st is None or st["state"] in ("ok", "degraded", "public", "tunnel")):
        while mem["pending"]:
            if not await _tell(context.bot, mem["pending"][0]):
                break
            mem["pending"].pop(0)
            changed = True
    if changed or mem["open"] is not None:
        await asyncio.to_thread(write_memory, dump_memory(mem))


async def heartbeat_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    mem = _mem(context.application)
    st = await asyncio.to_thread(fetch_status)
    failing = mem.get("open") is not None
    text = WORDS.get(st["state"], "unknown") if st else "the uplink monitor doesn't answer"
    await asyncio.to_thread(heartbeat, failing, text)


async def uplink_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    st = await asyncio.to_thread(fetch_status)
    text, kb = render(st, _mem(context.application))
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def _edit(q, text: str, kb) -> None:
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except TelegramError as e:
        if "not modified" not in str(e).lower():
            raise


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    kind = (q.data or "").split(":", 1)[-1]
    mem = _mem(context.application)
    if kind == "i":
        await q.answer()
        await _edit(q, *render_incidents(mem))
    elif kind == "t":
        await q.answer()
        await _edit(q, f"♻️ Restart <b>{html.escape(TUNNEL_CONTAINER)}</b>? Jellyfin from outside drops for a few "
                       "seconds. It helps when the tunnel is stuck, not when the line itself is bad.",
                    InlineKeyboardMarkup([[InlineKeyboardButton("✅ Restart", callback_data="upk:tt"),
                                           InlineKeyboardButton("↩️ No", callback_data="upk:r")]]))
    elif kind == "tt":
        await q.answer("Restarting the tunnel…")
        async with _LOCK:
            ok, out = await asyncio.to_thread(restart_tunnel)
            mem["healed_at"] = time.time()
            await asyncio.to_thread(write_memory, dump_memory(mem))    # a bot restart keeps the quiet period
        await asyncio.sleep(8)
        st = await asyncio.to_thread(fetch_status)
        text, kb = render(st, mem)
        note = "♻️ Tunnel restarted." if ok else f"⚠️ Restart failed: <code>{html.escape(out)}</code>"
        await _edit(q, note + "\n\n" + text, kb)
    else:
        await q.answer()
        st = await asyncio.to_thread(fetch_status)
        await _edit(q, *render(st, mem))


def register(app) -> None:
    app.add_handler(CommandHandler("uplink", uplink_cmd))
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^upk:"))
    if app.job_queue and WATCH:
        app.job_queue.run_repeating(watch_job, interval=CHECK_SECONDS, first=45, name="uplink")
    if app.job_queue and HEARTBEAT_URL:
        app.job_queue.run_repeating(heartbeat_job, interval=HEARTBEAT_SECONDS, first=30, name="uplink_heartbeat")
    print(f"✅ /uplink registered  (watch={'on' if WATCH else 'off'} every {CHECK_SECONDS}s · "
          f"heal={'on' if HEAL else 'off'} · heartbeat={'on' if HEARTBEAT_URL else 'off'})")
