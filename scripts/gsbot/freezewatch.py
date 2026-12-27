"""
🧊 freezewatch.py — restart a media app that is running but frozen
=================================================================
Docker's restart policy only helps when an app crashes. An app that hangs (the
container still "Up", the web page never answers) sits there until someone notices.

Every FREEZE_INTERVAL seconds (default 120) the bot opens one small page of each app:

  Sonarr   /ping      Radarr   /ping      Jackett  /
  Jellyfin /health    Plex     /identity

Any answer (even 401 or an error page) counts as alive: only "no answer in
FREEZE_TIMEOUT seconds" or "connection refused" counts against it. While everything
answers, that is all it does: five tiny HTTP requests, no Docker call, no AI.

Only when an app doesn't answer does it ask Docker about that one container. It
counts as frozen only when the container is running, not paused (the stream guard
pauses some apps while you watch), not restarting, and up longer than FREEZE_GRACE
seconds (it may still be starting). In the Pi's first FREEZE_BOOT_QUIET seconds nothing is
restarted: after the power cut of 2026-12-25 Jellyfin took about 10 minutes to answer. The Pi has
no clock battery, so its clock jumps at the first time sync and Docker's start time of a container
that started before it is off by that jump: a container's age is capped at the Pi's uptime, which
setting the time doesn't change. Jackett also needs the VPN (gluetun) healthy and
Jackett on its current network, else the VPN guard (vpn.py) owns it. A stopped,
paused, missing or scheduled container is never touched (autodiag, the scheduler and
the stream guard own those).

After FREEZE_STRIKES checks in a row without an answer (default 3, about 5 minutes),
the bot restarts it, waits up to FREEZE_START_WAIT seconds for it to answer again,
and sends you one Telegram line with the result.

Loop guard: each app is restarted at most once per FREEZE_COOLDOWN_HOURS (default 6).
Frozen again in that time → one alert with 🔄 Restart / 📜 Logs buttons, no restart.
If more than FREEZE_MAX_AT_ONCE apps (default 2) freeze together, the Pi itself is the
likely problem (load, memory, a drive), so it restarts nothing and tells you once.

Env
  FREEZE_WATCH            on (default) | off
  FREEZE_INTERVAL         seconds between checks (default 120)
  FREEZE_TIMEOUT          seconds to wait for an answer (default 10)
  FREEZE_STRIKES          checks in a row without an answer before a restart (default 3)
  FREEZE_GRACE            seconds after a container starts before it's judged (default 300)
  FREEZE_BOOT_QUIET       seconds after the Pi starts in which nothing is restarted (default 900)
  FREEZE_START_WAIT       seconds to wait for an answer after the restart (default 120)
  FREEZE_COOLDOWN_HOURS   at most one automatic restart per app in this time (default 6)
  FREEZE_MAX_AT_ONCE      more apps frozen together than this = no restarts, one alert (default 2)
  FREEZE_APPS             default sonarr,radarr,jackett,jellyfin,plex
  FREEZE_SKIP             apps to leave alone (also: CONTAINER_SCHEDULE and AVAILABILITY_SKIP names)
  Addresses: SONARR_URL, RADARR_URL, JACKETT_HOST, JELLYFIN_URL, PLEX_URL (as everywhere else).

Callback prefix "fz:"
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import statefile

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes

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


BOT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BOT_DIR, "freezewatch_state.json")
OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
ENABLED = _env("FREEZE_WATCH", "on").lower() not in ("off", "0", "no", "false")
INTERVAL = int(_num("FREEZE_INTERVAL", 120, 30, 3600))
TIMEOUT = _num("FREEZE_TIMEOUT", 10, 2, 60)
STRIKES = int(_num("FREEZE_STRIKES", 3, 1, 20))
GRACE = _num("FREEZE_GRACE", 300, 0, 3600)
BOOT_QUIET = _num("FREEZE_BOOT_QUIET", 900, 0, 7200)
START_WAIT = _num("FREEZE_START_WAIT", 120, 10, 600)
COOLDOWN = _num("FREEZE_COOLDOWN_HOURS", 6, 0.5, 168) * 3600
MAX_AT_ONCE = int(_num("FREEZE_MAX_AT_ONCE", 2, 1, 10))
ABSENT_RECHECK = 3600        # an app with no container here is looked at again after this long
VPN_CTR = _env("VPN_CONTAINER", "gluetun")

# app → (label, container, URL env var, default URL, small page that needs no login)
APPS = {
    "sonarr": ("Sonarr", "sonarr", "SONARR_URL", "http://127.0.0.1:8989", "/ping"),
    "radarr": ("Radarr", "radarr", "RADARR_URL", "http://127.0.0.1:7878", "/ping"),
    "jackett": ("Jackett", "jackett", "JACKETT_HOST", "http://127.0.0.1:9117", "/"),
    "jellyfin": ("Jellyfin", "jellyfin", "JELLYFIN_URL", "http://127.0.0.1:8096", "/health"),
    "plex": ("Plex", "plex", "PLEX_URL", "http://127.0.0.1:32400", "/identity"),
}


def watched_apps() -> list[str]:
    want = [a.strip().lower() for a in _env("FREEZE_APPS", ",".join(APPS)).split(",") if a.strip()]
    skip = {a.strip().lower() for a in _env("FREEZE_SKIP").split(",") if a.strip()}
    try:
        import availability
        skip |= availability.skipped_names()      # part-time (scheduled) containers, AVAILABILITY_SKIP
    except Exception:  # noqa: BLE001
        pass
    return [a for a in want if a in APPS and a not in skip and APPS[a][1] not in skip]


def check_url(app: str) -> str:
    _label, _ctr, env, default, path = APPS[app]
    return (_env(env) or default).rstrip("/") + path


# =============================================================
# 🔎 looking (blocking: run in a thread)
# =============================================================
def probe(app: str, timeout: float = TIMEOUT) -> tuple[bool, str]:
    """(answered, detail). Any HTTP answer counts, even 401 or 500: the app isn't frozen."""
    import availability
    state, detail, _ms = availability.http_probe(check_url(app), timeout)
    if detail.startswith("refused"):
        detail = "connection refused"
    return state != "down", detail


def _dk(name: str) -> list[str]:
    import media_host
    return media_host.docker_argv(name)


def inspect(name: str) -> dict | None:
    """docker inspect of one container. None = no such container; {"_unknown": True} = Docker
    didn't answer, so nothing can be said (never counted, never cached as missing)."""
    import autodiag
    rc, out = autodiag._run(_dk(name) + ["inspect", name], 15)
    if rc != 0:
        return None if "no such" in out.lower() else {"_unknown": True}
    try:
        return (json.loads(out) or [None])[0]
    except ValueError:
        return {"_unknown": True}


def _started(c: dict) -> float:
    raw = (c.get("State") or {}).get("StartedAt", "") or ""
    try:   # "2026-12-17T00:44:50.123456789Z" → seconds (fractions dropped)
        return datetime.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0


def uptime() -> float | None:
    """Seconds since the Pi started, on a clock that setting the time doesn't change (None: unknown)."""
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return None


def host_uptime(name: str) -> float | None:
    """uptime() for a container on this Pi; None for one on the media PC, whose start isn't the Pi's."""
    import media_host
    return None if media_host.on_media(name) else uptime()


def container_view(c: dict | None, now: float, up: float | None = None) -> dict:
    """What matters about a container that didn't answer. up: the Pi's uptime(), if known.
    Docker's StartedAt is a time of day: a container started before the first time sync after a
    power cut looks as old as the clock's jump. It can't be older than the Pi's uptime, so the
    age is capped there."""
    if not c:
        return {"exists": False}
    if c.get("_unknown"):
        return {"exists": True, "unknown": True}
    st = c.get("State") or {}
    age = now - _started(c) if _started(c) else 1e9
    if up is not None:
        age = min(age, up)
    view = {"exists": True, "running": bool(st.get("Running")), "paused": bool(st.get("Paused")),
            "restarting": bool(st.get("Restarting")), "age": age}
    if up is not None:
        view["uptime"] = up
    return view


def vpn_ok_for(c: dict | None) -> bool:
    """Jackett lives in gluetun's network: only ours to restart when the VPN is healthy and
    Jackett is on its current network. Otherwise the VPN guard (vpn.py) fixes it."""
    try:
        import vpn
        if vpn.busy():
            return False
        g = inspect(VPN_CTR)
        if not g or g.get("_unknown") or not (g.get("State") or {}).get("Running"):
            return False
        health = ((g.get("State") or {}).get("Health") or {}).get("Status", "")
        if health and health != "healthy":
            return False
        return c is None or vpn._attached(c, g)
    except Exception:  # noqa: BLE001
        return False


def frozen_reason(view: dict, vpn_ok: bool = True) -> str:
    """'' when the app counts as frozen, else why it doesn't count (for logs and tests)."""
    if not view.get("exists"):
        return "absent"
    if view.get("unknown"):
        return "docker didn't answer"
    if not view.get("running") or view.get("restarting"):
        return "not running"      # autodiag / the scheduler own stopped containers
    if view.get("paused"):
        return "paused"           # the stream guard paused it on purpose
    if view.get("age", 1e9) < GRACE:
        return "starting"
    if view.get("uptime", 1e9) < BOOT_QUIET:
        return "Pi just started"   # after a power cut everything starts at once: give it time
    if not vpn_ok:
        return "vpn"
    return ""


# =============================================================
# 🧠 deciding (pure: tested)
# =============================================================
def decide(state: dict, results: dict, now: float, *, strikes: int = STRIKES,
           cooldown: float = COOLDOWN, max_at_once: int = MAX_AT_ONCE,
           interval: float = INTERVAL) -> list[dict]:
    """results: app → {"answered": bool, "detail": str, "reason": str ('' = frozen)}.
    Updates state; returns actions: {"do": "restart"|"again"|"many", "apps": [...]}"""
    if now - state.get("last", now) > 3 * interval:      # the bot was off: old counts mean nothing
        state["strikes"], state["since"] = {}, {}
    state["last"] = now
    st, since = state.setdefault("strikes", {}), state.setdefault("since", {})
    restarts, alerted = state.setdefault("restarts", {}), state.setdefault("alerted", {})
    absent = state.setdefault("absent", {})
    for app, r in results.items():
        if r.get("answered") or r.get("reason"):
            st.pop(app, None)
            since.pop(app, None)
            alerted.pop(app, None)
            if r.get("reason") == "absent":
                absent[app] = now + ABSENT_RECHECK
            continue
        absent.pop(app, None)
        st[app] = st.get(app, 0) + 1
        since.setdefault(app, now)
    for app in list(absent):
        if absent[app] < now:
            absent.pop(app)
    for app in list(restarts):
        restarts[app] = [t for t in restarts[app] if now - t < cooldown]
        if not restarts[app]:
            restarts.pop(app)

    ready = sorted(a for a, n in st.items() if n >= strikes)
    if not ready:
        if not st:
            state.pop("many", None)
        return []
    failing = sorted(st)          # several failing together = the Pi, not the apps
    if len(failing) > max_at_once:
        if "many" in state and now - state["many"] < cooldown:
            return []
        state["many"] = now
        return [{"do": "many", "apps": failing}]
    actions = []
    for app in ready:
        if restarts.get(app):
            if app not in alerted or now - alerted[app] >= cooldown:
                alerted[app] = now
                actions.append({"do": "again", "apps": [app]})
            continue
        restarts.setdefault(app, []).append(now)
        st.pop(app, None)
        actions.append({"do": "restart", "apps": [app], "since": since.pop(app, now)})
    return actions


def _load() -> dict:
    try:
        with open(STATE_FILE) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(state: dict) -> None:
    # "last" (the time of the last look) only matters while an app has strikes: with none,
    # a stale one resets nothing, so a quiet round leaves the file alone
    quiet = not (state.get("strikes") or state.get("since"))
    try:
        statefile.write_json(STATE_FILE, state, ignore=("last",) if quiet else ())
    except OSError:
        pass


# =============================================================
# 🔧 acting (blocking)
# =============================================================
def look(state: dict, now: float) -> dict:
    """Probe every watched app; ask Docker only about the ones that didn't answer."""
    import media_host
    absent = state.get("absent", {})
    # an app on the media PC is only checked at its address from .env (127.0.0.1 isn't it)
    apps = [a for a in watched_apps() if absent.get(a, 0) < now
            and (_env(APPS[a][2]) or not media_host.on_media(APPS[a][1]))]
    if not apps:
        return {}
    with ThreadPoolExecutor(max_workers=len(apps)) as ex:
        answers = dict(zip(apps, ex.map(probe, apps)))
    results = {}
    for app, (answered, detail) in answers.items():
        r = {"answered": answered, "detail": detail, "reason": ""}
        if not answered:
            c = inspect(APPS[app][1])
            r["reason"] = frozen_reason(container_view(c, now, host_uptime(APPS[app][1])),
                                        vpn_ok_for(c) if app == "jackett" else True)
        results[app] = r
    return results


def restart(app: str) -> tuple[bool, bool, str]:
    """(restarted, answers again, detail). Re-checks under the container lock first, so it
    never races the stream guard's pause or the scheduler's stop."""
    import autodiag
    import media_host
    name = APPS[app][1]
    with media_host.CONTAINER_LOCK:
        # another app's restart may have taken minutes: look again right before acting, so an app
        # that recovered meanwhile (say Plex in the middle of a film) is never cut off
        c = inspect(name)
        reason = frozen_reason(container_view(c, time.time(), host_uptime(name)), vpn_ok_for(c) if app == "jackett" else True)
        if not reason and probe(app)[0]:
            reason = "answers again"
        if reason:
            return False, False, f"skipped: {reason}"
        ok, msg = autodiag.restart_container(name)
    if not ok:
        return False, False, msg
    deadline = time.time() + START_WAIT
    while time.time() < deadline:
        answered, _ = probe(app, min(TIMEOUT, 5))
        if answered:
            return True, True, ""
        time.sleep(5)
    return True, False, ""


# =============================================================
# 📨 messages
# =============================================================
def _esc(s: str) -> str:
    return html.escape(s or "")


def _mins(seconds: float) -> str:
    m = max(1, round(seconds / 60))
    return f"{m} min" if m < 120 else f"{m // 60} h {m % 60} min"


def _hours(seconds: float) -> str:
    h = seconds / 3600
    return f"{h:g} h"


def _kb(app: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Restart now", callback_data=f"fz:rs:{app}"),
                                  InlineKeyboardButton("📜 Logs", callback_data=f"fz:lg:{app}")]])


def restart_text(app: str, frozen_for: float, detail: str, restarted: bool, answers: bool,
                 why: str = "") -> str:
    label = APPS[app][0]
    seen = f"It was running but hadn't answered for about {_mins(frozen_for)}"
    seen += f" ({_esc(detail)})." if detail else "."
    if not restarted:
        return (f"⚠️ <b>{label} is frozen, and the restart didn't work</b>\n{seen}\n"
                f"Restart: <code>{_esc(why[-300:])}</code>")
    if answers:
        return (f"🔄 <b>{label} was frozen, so I restarted it</b>\n{seen} It answers again now.\n"
                f"<i>I do this at most once every {_hours(COOLDOWN)} per app.</i>")
    return (f"🔄 <b>{label} was frozen, so I restarted it</b>\n{seen} It isn't answering yet "
            f"after {_mins(START_WAIT)}. If it stays frozen, I'll tell you instead of restarting it again.")


def again_text(app: str, frozen_for: float, detail: str) -> str:
    label = APPS[app][0]
    return (f"🧊 <b>{label} is frozen again</b>\nIt hasn't answered for about {_mins(frozen_for)}"
            + (f" ({_esc(detail)})" if detail else "")
            + f". I already restarted it in the last {_hours(COOLDOWN)}, so I'm leaving it alone "
              "to avoid a restart loop. Its logs may show why.")


def many_text(apps: list[str]) -> str:
    names = ", ".join(APPS[a][0] for a in apps)
    return (f"🧊 <b>{len(apps)} apps stopped answering at once</b>: {names}\n"
            "When several freeze together, the Pi itself is the likely cause (high load, low memory "
            "or a drive), so I'm not restarting them. /diag and /top show the Pi's state.")


async def _send(bot, text: str, kb=None, history: bool = True) -> None:
    """history=False for button replies (logs, restart results): they aren't alerts, and logs
    don't belong in /alerts history."""
    if history and _alert_log:
        _alert_log.note("freeze", text)
    try:
        await bot.send_message(OWNER_ID, text, parse_mode="HTML", reply_markup=kb,
                               disable_web_page_preview=True)
    except TelegramError as e:
        print(f"[freeze] send failed: {e}")


# =============================================================
# ⏱ background job
# =============================================================
async def watch_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    state = _load()
    now = time.time()
    try:
        results = await asyncio.to_thread(look, state, now)
    except Exception as e:  # noqa: BLE001
        print(f"[freeze] check failed: {type(e).__name__}: {e}")
        return
    actions = decide(state, results, now)
    _save(state)
    for a in actions:
        if a["do"] == "many":
            await _send(context.bot, many_text(a["apps"]))
            continue
        app = a["apps"][0]
        detail = results.get(app, {}).get("detail", "")
        if a["do"] == "again":
            frozen_for = now - state.get("since", {}).get(app, now) + INTERVAL
            await _send(context.bot, again_text(app, frozen_for, detail), _kb(app))
            continue
        print(f"[freeze] {app} hasn't answered for {STRIKES} checks: restarting it")
        restarted, answers, why = await asyncio.to_thread(restart, app)
        if not restarted and why.startswith("skipped"):
            state = _load()           # it stopped or got paused meanwhile: not a freeze after all
            state.get("restarts", {}).pop(app, None)
            _save(state)
            continue
        text = restart_text(app, now - a.get("since", now) + INTERVAL, detail, restarted, answers, why)
        await _send(context.bot, text, None if restarted and answers else _kb(app))


# =============================================================
# 🎛 buttons
# =============================================================
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    u = update.effective_user
    if not OWNER_ID or u is None or u.id != OWNER_ID:
        await q.answer("Owner only", show_alert=True)
        return
    parts = q.data.split(":")
    action, app = (parts[1], parts[2]) if len(parts) > 2 else ("", "")
    if app not in APPS:
        await q.answer()
        return
    import autodiag
    name = APPS[app][1]
    if action == "rs":
        await q.answer("Restarting…")
        _ok, msg = await asyncio.to_thread(autodiag.restart_container, name)
        await _send(context.bot, _esc(msg), history=False)
    elif action == "lg":
        await q.answer()
        logs = await asyncio.to_thread(autodiag.container_logs, name, 40)
        await _send(context.bot, f"📜 <b>{_esc(name)}</b> (last 40 lines)\n"
                                 f"<pre>{_esc(logs[-3500:]) or '(empty)'}</pre>", history=False)
    else:
        await q.answer()


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^fz:"))
    on = ENABLED and app.job_queue and OWNER_ID
    if on:
        app.job_queue.run_repeating(watch_job, interval=INTERVAL, first=INTERVAL + 60, name="freezewatch")
    print(f"✅ freeze watch {'every ' + str(INTERVAL) + 's' if on else 'off'}  "
          f"(restarts a frozen {', '.join(APPS[a][0] for a in watched_apps()) or 'nothing'})")
