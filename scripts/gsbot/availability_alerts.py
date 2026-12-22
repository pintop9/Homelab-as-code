"""
availability_alerts.py — a message when a service stops answering, and one when it's back
=================================================================
Every AVAIL_ALERT_INTERVAL seconds (default 120, 0 = off) the bot runs the same checks as
/services (availability.py) and compares them with the last round:

  🔴 down      a service failed AVAIL_ALERT_CONFIRM checks in a row (default 2, so a quick
               restart, a deploy or Watchtower's nightly recreate doesn't alert)
  🟢 back up   a service that was reported down answers again (with how long it was down)

Everything that changed in one round goes in one message. Only "down" counts: a container
that is unhealthy or still starting, or an app that answers with a 5xx error, shows in
/services but doesn't alert.

Two subscriptions in /alerts, both on by default:
  service_down  🐳 Docker, 🏠 the Pi's apps, 📦 the seedbox, 🌍 the internet
  pc_down       🖥 Hermes, Ollama and the media PC (the PC may sleep at night, so it has
                its own switch)

Single containers are left to 🩺 auto-diagnose (autodiag.py), which already reports a
stopped container with its likely cause and buttons, and says when it's fixed. Here only
"Docker isn't answering at all" alerts for the 🐳 group. With auto-diagnose off
(AUTODIAG_INTERVAL=0), every container alerts here instead.

When Telegram itself can't be reached (the internet is down), the messages wait and go out
once it answers again; a service that went down and came back meanwhile shows as
"was down 10:02 to 10:15".

Kometa, CONTAINER_SCHEDULE and AVAILABILITY_SKIP are left out as in /services; add names
that should show in /services but never alert to AVAIL_ALERT_SKIP (comma-separated).
State: avail_alert_state.json (bot state, git-ignored).

Buttons under a "down" message, one row per service that is still down in it:
  a container (a 🐳 container, or a 🏠 app whose container runs on the Pi)
      📜 <name> log   the 🐳 Docker log screen (logs_view.py), sent as a new message
      🔁 Restart      asks first in a new message, then restarts it (logs_view → autodiag)
  anything else (seedbox, internet, PC, Docker as a whole, an app reached by its URL)
      🔄 Check again  runs the /services checks now and answers for that one service
At most MAX_ROWS rows; more goes behind 🚦 All services (/services). The alert message itself
is never edited, so it stays as the record. Nothing restarts on its own here: a running app
that stops answering is freezewatch.py's job.
Callback prefix "va:"   va:k:<group>:<name> (answer in a new message) · va:e:… (update that answer)
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "avail_alert_state.json")

ALERT_TYPE = "service_down"
PC_ALERT_TYPE = "pc_down"
WHOLE_DOCKER = {"Docker", "Docker on the Pi"}    # availability.check_all's "no containers found" rows
PENDING_MAX = 60
MAX_ROWS = 6                                     # button rows under one "down" message
CB_MAX = 64                                      # Telegram's limit for callback data, in bytes
HOST_ID = {"Pi": "pi", "media PC": "media"}      # media_host.hosts() labels → logs_view host ids
API: dict = {}                                   # register(): list_containers


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _int_env(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(_env(name, str(default)))))
    except ValueError:
        return default


def interval_s() -> int:
    """Seconds between rounds; 0 = off. At least 60 s: every round asks GitHub's API once,
    which allows 60 calls an hour without a key (a rate-limited 403 still counts as up, but
    other parts of the bot share that limit)."""
    v = _int_env("AVAIL_ALERT_INTERVAL", 120, 0, 3600)
    return 0 if v == 0 else max(60, v)


def confirm_n() -> int:
    return _int_env("AVAIL_ALERT_CONFIRM", 2, 1, 10)


def autodiag_watches_containers() -> bool:
    try:
        return int(_env("AUTODIAG_INTERVAL", "60") or "0") > 0
    except ValueError:
        return True


def skip_names() -> set[str]:
    return {n.strip().lower() for n in _env("AVAIL_ALERT_SKIP").split(",") if n.strip()}


# =============================================================
# which results can alert
# =============================================================
def watched(results: list[dict], containers_too: bool | None = None,
            skip: set[str] | None = None) -> list[dict]:
    """The results that can alert: single containers only when auto-diagnose isn't watching
    them, never a name in AVAIL_ALERT_SKIP."""
    containers_too = (not autodiag_watches_containers()) if containers_too is None else containers_too
    skip = skip_names() if skip is None else skip
    out = []
    for r in results:
        name = r.get("name", "")
        if r.get("group") == "docker" and name not in WHOLE_DOCKER and not containers_too:
            continue
        short = name.split(" · ")[-1].lower()     # "media PC · plex" → plex
        if name.lower() in skip or short in skip:
            continue
        out.append(r)
    return out


def _key(r: dict) -> str:
    return f"{r.get('group', '')}:{r.get('name', '')}"


# =============================================================
# the state machine (pure: no I/O, so it's easy to test)
# =============================================================
def step(state: dict, results: list[dict], now: float, confirm: int = 2) -> list[dict]:
    """Compare one round's results with state["services"] and update it.
    Returns the events of this round: {kind: down|up, key, group, name, detail, since, ts}.
    state["services"][key] = {bad: failed checks in a row, since: first failed check,
    alerted: a down event went out, detail}."""
    svcs = state.setdefault("services", {})
    events = []
    seen = set()
    for r in results:
        key = _key(r)
        seen.add(key)
        s = svcs.get(key) or {"bad": 0, "since": None, "alerted": False, "detail": ""}
        if r.get("state") == "down":
            s["bad"] = int(s.get("bad") or 0) + 1
            if s.get("since") is None:
                s["since"] = now
            s["detail"] = r.get("detail", "")
            if s["bad"] >= confirm and not s.get("alerted"):
                s["alerted"] = True
                events.append({"kind": "down", "key": key, "group": r.get("group", ""),
                               "name": r.get("name", ""), "detail": s["detail"],
                               "since": s["since"], "ts": now})
            svcs[key] = s
        else:
            if s.get("alerted"):
                events.append({"kind": "up", "key": key, "group": r.get("group", ""),
                               "name": r.get("name", ""), "detail": "", "since": s.get("since"),
                               "ts": now})
            svcs.pop(key, None)
    for key in [k for k in svcs if k not in seen]:
        # no longer checked (container removed, setting changed): close it quietly, or say so
        s = svcs.pop(key)
        if s.get("alerted"):
            group, _, name = key.partition(":")
            events.append({"kind": "gone", "key": key, "group": group, "name": name, "detail": "",
                           "since": s.get("since"), "ts": now})
    return events


def alert_type_for(event: dict) -> str:
    return PC_ALERT_TYPE if event.get("group") == "pc" else ALERT_TYPE


# =============================================================
# 🖼 messages
# =============================================================
def _hm(ts: float | None) -> str:
    return time.strftime("%H:%M", time.localtime(ts)) if ts is not None else "?"


def _dur(seconds: float) -> str:
    m = max(1, int(round(seconds / 60)))
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h} h {m} min" if m else f"{h} h"
    d, h = divmod(h, 24)
    return f"{d} d {h} h" if h else f"{d} d"


def _collapse(events: list[dict]) -> list[dict]:
    """Keep the newest event per service; a down that came back before it could be sent
    becomes one "blip" (was down from … to …)."""
    out: dict[str, dict] = {}
    for e in events:
        prev = out.get(e["key"])
        if prev and prev["kind"] == "down" and e["kind"] in ("up", "gone"):
            since = prev.get("since") if prev.get("since") is not None else e.get("since")
            out[e["key"]] = dict(e, kind="blip", since=since,
                                 detail=prev.get("detail", ""))
        else:
            out[e["key"]] = e
    return list(out.values())


def render(events: list[dict], now: float | None = None) -> tuple[str, str]:
    """(HTML message, plain one-line summary) for one alert type's events."""
    now = now or time.time()
    events = _collapse(events)
    downs = [e for e in events if e["kind"] == "down"]
    ups = [e for e in events if e["kind"] in ("up", "gone")]
    blips = [e for e in events if e["kind"] == "blip"]

    def name(e):
        return f"<b>{html.escape(e['name'])}</b>"

    if downs and not ups and not blips:
        title = "🔴 <b>Not answering</b>" if len(downs) == 1 else f"🔴 <b>{len(downs)} services not answering</b>"
    elif ups and not downs and not blips:
        title = "🟢 <b>Back up</b>" if len(ups) == 1 else f"🟢 <b>{len(ups)} services back up</b>"
    else:
        title = "🚦 <b>Services changed</b>"
    lines = [title, ""]
    for e in downs:
        detail = f": {html.escape(e['detail'])}" if e.get("detail") else ""
        lines.append(f"🔴 {name(e)}{detail} <i>(since {_hm(e.get('since'))})</i>")
    for e in ups:
        how_long = f", was down {_dur(e['ts'] - e['since'])}" if e.get("since") is not None else ""
        what = "no longer checked" if e["kind"] == "gone" else "answers again"
        lines.append(f"🟢 {name(e)} {what}{how_long}")
    for e in blips:
        detail = f" ({html.escape(e['detail'])})" if e.get("detail") else ""
        lines.append(f"↕️ {name(e)} was down {_hm(e.get('since'))} to {_hm(e['ts'])}{detail}")
    lines += ["", f"<i>{time.strftime('%H:%M', time.localtime(now))} · /services for the full list</i>"]

    parts = []
    if downs:
        parts.append("down: " + ", ".join(e["name"] for e in downs))
    if ups:
        parts.append("back: " + ", ".join(e["name"] for e in ups))
    if blips:
        parts.append("was down: " + ", ".join(e["name"] for e in blips))
    return "\n".join(lines), "; ".join(parts)


def telegram_reachable(results: list[dict]) -> bool:
    """False only when this round's Telegram check failed: then sending is pointless."""
    for r in results:
        if r.get("group") == "internet" and r.get("name") == "Telegram":
            return r.get("state") != "down"
    return True


# =============================================================
# state file
# =============================================================
def load_state(path: str = "") -> dict:
    try:
        with open(path or STATE_FILE, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict, path: str = "") -> None:
    path = path or STATE_FILE
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, path)
    except OSError as e:
        print(f"[avail_alerts] can't save state: {e}")


def queue(state: dict, events: list[dict]) -> None:
    pending = state.setdefault("pending", [])
    pending.extend(events)
    del pending[:-PENDING_MAX]


# =============================================================
# ⌨️ buttons under a "down" message
# =============================================================
def _app_containers() -> dict[str, str]:
    """🏠 app label in /services → its container (availability.LOCAL_APPS, and Pi-hole)."""
    import availability
    out = {label: container for _k, label, container, _env, _url in availability.LOCAL_APPS}
    out["Pi-hole (DNS)"] = "pihole"
    return out


def container_for(event: dict, pi_containers: set[str]) -> tuple[str, str] | None:
    """(host, container) when a down service is a Docker container the 🐳 log view can open,
    else None. A 🏠 app counts only when its container runs on the Pi right now (an app reached
    by a URL in .env may live elsewhere)."""
    import logs_view
    group, name = event.get("group", ""), event.get("name", "")
    if group == "docker" and name not in WHOLE_DOCKER:
        label, sep, cname = name.partition(" · ")      # "media PC · plex" when the PC has containers
        host = HOST_ID.get(label) if sep else "pi"
        cname = cname if sep else name
    elif group == "pi":
        cname = _app_containers().get(name, "")
        host = "pi" if cname in pi_containers else None
    else:
        return None
    if not host or not logs_view.NAME_OK.match(cname or ""):
        return None
    return host, cname


def check_cb(action: str, group: str, name: str) -> str | None:
    data = f"va:{action}:{group}:{name}"
    return data if len(data.encode()) <= CB_MAX else None


def parse_check_cb(data: str) -> tuple[str, str, str]:
    """va:<action>:<group>:<name> → (action, group, name); a name may hold ":"."""
    parts = (data or "").split(":", 3)
    parts += [""] * (4 - len(parts))
    return parts[1], parts[2], parts[3]


def _short(name: str, n: int = 18) -> str:
    return name if len(name) <= n else name[:n - 1] + "…"


def button_rows(events: list[dict], pi_containers: set[str], max_rows: int = MAX_ROWS) -> list[list[tuple[str, str]]]:
    """Rows of (label, callback data) for the services still down in this message, one row each,
    a container once even when two checks point at it. Past max_rows: 🚦 All services."""
    import logs_view
    rows, seen = [], set()
    for e in _collapse(events):
        if e["kind"] != "down":
            continue
        target = container_for(e, pi_containers)
        if target:
            if target in seen:
                continue
            seen.add(target)
            host, cname = target
            rows.append([(f"📜 {_short(cname)} log", logs_view.cb("o", host, cname)),
                         ("🔁 Restart", logs_view.cb("q", host, cname))])
        else:
            data = check_cb("k", e.get("group", ""), e.get("name", ""))
            if data and data not in seen:
                seen.add(data)
                rows.append([(f"🔄 Check {_short(e.get('name', ''), 24)} again", data)])
    if len(rows) > max_rows:
        more = len(rows) - (max_rows - 1)
        rows = rows[:max_rows - 1] + [[(f"🚦 All services (+{more} more)", "mn:r:svc")]]
    return rows


def keyboard(events: list[dict], pi_containers: set[str]):
    """InlineKeyboardMarkup for one message, or None when nothing in it is down."""
    rows = button_rows(events, pi_containers)
    if not rows:
        return None
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=data) for label, data in row]
                                 for row in rows])


# =============================================================
# 🔄 Check again
# =============================================================
def check_again_text(group: str, name: str, results: list[dict], now: float | None = None) -> str:
    """One service's line from a fresh /services round."""
    at = time.strftime("%H:%M:%S", time.localtime(now or time.time()))
    who = f"<b>{html.escape(name)}</b>"
    r = next((x for x in results if x.get("group") == group and x.get("name") == name), None)
    if r is None:
        line = f"⚪ {who} isn't checked any more (removed, or its setting changed)."
    elif r.get("state") == "up":
        ms = f" ({r['ms']} ms)" if r.get("ms") is not None else ""
        line = f"🟢 {who} answers now{ms}."
    elif r.get("state") == "paused":
        line = f"⏸ {who} is paused."
    else:
        icon = "🟠" if r.get("state") == "warn" else "🔴"
        what = "answers, but" if r.get("state") == "warn" else "still not answering"
        detail = f": {html.escape(r['detail'])}" if r.get("detail") else ""
        line = f"{icon} {who} {what}{detail}."
    return f"{line}\n<i>checked {at}</i>"


async def on_callback(update, context) -> None:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.error import TelegramError
    import availability
    import media_host
    q = update.callback_query
    action, group, name = parse_check_cb(q.data)
    if action not in ("k", "e") or not group or not name:
        await q.answer("Unknown button")
        return
    await q.answer(f"Checking {name}…")
    try:
        containers = await asyncio.to_thread(API.get("list_containers") or (lambda: []))
        results, _ = await asyncio.to_thread(availability.check_all, containers, media_host.remote())
        text = check_again_text(group, name, results)
    except Exception as e:  # noqa: BLE001
        text = f"⚠️ Couldn't run the check: {html.escape(type(e).__name__)}"
    data = check_cb("e", group, name)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Check again", callback_data=data)]]) if data else None
    if action == "e":      # tapped on an earlier answer: update it in place
        try:
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
            return
        except TelegramError as e:
            if "not modified" in str(e).lower():
                return
    await q.message.reply_text(text, parse_mode="HTML", reply_markup=kb)   # the alert stays as it was


def register(app, list_containers=None) -> None:
    from telegram.ext import CallbackQueryHandler
    API["list_containers"] = list_containers
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^va:"))
    print("✅ Service-down alert buttons (va:)")
