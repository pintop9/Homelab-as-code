"""
🛡 vpn.py — the VPN in front of qBittorrent  (/vpn)
=================================================================
qBittorrent runs inside gluetun's network (docker-compose.yml, section NETWORK), so
every download goes through the VPN, and with the VPN down it has no internet
at all. This module shows and manages that from Telegram:

  /vpn                 status: connected?, VPN IP + location vs your home IP,
                       is qBittorrent really behind it, buttons below
  🌍 Location          pick a country (or /vpn <country>, /vpn city <name>)
  🔄 Reconnect         new connection / server in the same place

Behind the VPN: qBittorrent, Jackett and FlareSolverr (VPN_DEPENDENTS). After a
reconnect or location change, any of them still on the old connection is recreated
onto the new one with `docker compose up -d --no-deps --force-recreate` (a plain
`docker restart` can't do it once gluetun itself was recreated: the container it
points at is gone, so it would stay stopped and Sonarr/Radarr get "Connection
refused (gluetun:9117)").

Changing location rewrites SERVER_COUNTRIES / SERVER_CITIES in qbittorrent/vpn.env
and runs `docker compose up -d` in the repo. If the VPN doesn't come back within
VPN_WAIT seconds, the old location is put back automatically.

A guard job checks every VPN_GUARD_INTERVAL seconds and alerts you once (and
again when it's fixed) if the VPN is down, qBittorrent lost its connection to
it, or, worst case, the VPN IP equals your home IP. It also fixes the usual case
itself (VPN_HEAL): when the VPN is healthy but Jackett, qBittorrent or FlareSolverr
is stopped or still on an old connection, it recreates them onto the VPN, without a
message. Only if that doesn't hold (broken again within VPN_HEAL_QUIET) are you
told. Nothing extra runs while everything is fine. It also tells you when the
VPN reconnected by itself (gluetun logs a new "Public IP address is …" line),
at most once per VPN_ALERT_QUIET seconds: more reconnects in that time are
counted into the next alert, so a flapping connection can't flood Telegram.

📍 Follow my location (vpn_follow.py, on by default): share your location with the
bot in Telegram (once or as Live Location) and it moves the VPN to that country.

Works with any provider gluetun supports: nothing here is Surfshark-specific.

Env
  VPN_COMPOSE_DIR       folder with docker-compose.yml (default: the repo)
  VPN_ENV_FILE          the VPN settings file (default <repo>/qbittorrent/vpn.env)
  With MEDIA_HOST set (media_host.py) gluetun and qBittorrent run on the media PC: docker,
  `docker compose up -d` and vpn.env are used there, in its repo folder.
  VPN_CONTAINER         default gluetun · QBIT_CONTAINER default qbittorrent
  VPN_GUARD_INTERVAL    seconds (default 300, 0 = off)
  VPN_WAIT              seconds to wait for a new connection (default 120)
  VPN_ALERT_QUIET       seconds between "reconnected" alerts (default 1800)
  VPN_HEAL              1 (default) = the guard brings back stopped/detached VPN apps; 0 = only alert
  VPN_HEAL_QUIET        seconds: an app broken again this soon after a fix is reported, not fixed (1800)
  VPN_FOLLOW, VPN_FOLLOW_CITY, VPN_FOLLOW_MOVE_KM, VPN_FOLLOW_RECHECK: see vpn_follow.py

Callback prefix "vp:"
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import re
import shlex
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
import urllib.request

import media_host
import statefile
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

try:
    import alert_log as _alert_log
except Exception:  # noqa: BLE001 — the history is optional, alerts are not
    _alert_log = None


try:
    import hermes as _hermes      # lets Hermes jump in on this module's alerts (/alerts → 🤖 Hermes …)
except Exception:  # noqa: BLE001
    _hermes = None

try:
    from fixer import redact
except Exception:  # noqa: BLE001
    def redact(text: str) -> str:
        return text


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


BOT_DIR = os.path.dirname(os.path.abspath(__file__))


def _repo_dir() -> str:
    d = BOT_DIR
    while d != os.path.dirname(d):
        if os.path.isdir(os.path.join(d, ".git")):
            return d
        d = os.path.dirname(d)
    return _env("GSBOT_REPO_DIR", os.path.abspath(os.path.join(BOT_DIR, "..", "..")))


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
COMPOSE_DIR = _env("VPN_COMPOSE_DIR", "") or _repo_dir()
VPN_ENV = _env("VPN_ENV_FILE", "") or os.path.join(_repo_dir(), "qbittorrent", "vpn.env")
VPN_CTR = _env("VPN_CONTAINER", "gluetun")
QBIT_CTR = _env("QBIT_CONTAINER", "qbittorrent")
# containers that use the VPN's network (network_mode service:/container:gluetun)
DEPENDENTS = [c.strip() for c in _env("VPN_DEPENDENTS", f"{QBIT_CTR},jackett,flaresolverr").split(",")
              if c.strip()]
GUARD_INTERVAL = int(_env("VPN_GUARD_INTERVAL", "300") or "0")
WAIT = int(_env("VPN_WAIT", "120") or "120")
ALERT_QUIET = int(_env("VPN_ALERT_QUIET", "1800") or "1800")
HEAL = _env("VPN_HEAL", "1").lower() not in ("0", "false", "no", "off")
HEAL_QUIET = int(_env("VPN_HEAL_QUIET", "1800") or "1800")
DOCKER = _env("DOCKER_BIN", "docker")


def _dk() -> list[str]:
    """docker on the machine running the VPN containers (the media PC when MEDIA_HOST is set)."""
    return media_host.docker_argv(VPN_CTR) if DOCKER == "docker" else [DOCKER]


def _vpn_env_path() -> str:
    if media_host.on_media(VPN_CTR) and not _env("VPN_ENV_FILE", ""):
        return os.path.join(media_host.repo() or "/nonexistent", "qbittorrent", "vpn.env")
    return VPN_ENV


def _env_text() -> str | None:
    if media_host.on_media(VPN_CTR):
        return media_host.read_file(_vpn_env_path())
    try:
        return open(VPN_ENV).read()
    except OSError:
        return None


def env_exists() -> bool:
    return _env_text() is not None


STATE_FILE = os.path.join(BOT_DIR, "vpn_state.json")

COUNTRIES = [
    # Europe
    ("🇳🇱", "Netherlands"), ("🇩🇪", "Germany"), ("🇨🇭", "Switzerland"), ("🇸🇪", "Sweden"),
    ("🇬🇧", "United Kingdom"), ("🇫🇷", "France"), ("🇪🇸", "Spain"), ("🇮🇹", "Italy"),
    ("🇷🇴", "Romania"), ("🇵🇱", "Poland"), ("🇦🇹", "Austria"), ("🇧🇪", "Belgium"),
    ("🇩🇰", "Denmark"), ("🇳🇴", "Norway"), ("🇫🇮", "Finland"), ("🇮🇪", "Ireland"),
    ("🇵🇹", "Portugal"), ("🇨🇿", "Czech Republic"), ("🇬🇷", "Greece"), ("🇭🇺", "Hungary"),
    # rest of the world
    ("🇮🇱", "Germany"), ("🇺🇸", "United States"), ("🇨🇦", "Canada"), ("🇦🇺", "Australia"),
    ("🇯🇵", "Japan"),
]
# short names you can type: /vpn uk, /vpn usa, /vpn nl …
ALIASES = {"uk": "United Kingdom", "gb": "United Kingdom", "england": "United Kingdom",
           "us": "United States", "usa": "United States", "america": "United States",
           "nl": "Netherlands", "holland": "Netherlands", "de": "Germany", "ch": "Switzerland",
           "il": "Germany", "au": "Australia", "aus": "Australia", "ca": "Canada", "jp": "Japan",
           "czechia": "Czech Republic", "cz": "Czech Republic", "fr": "France", "es": "Spain",
           "it": "Italy", "se": "Sweden", "pl": "Poland"}


def resolve_country(text: str) -> str:
    """'germany' / 'uk' / 'czech' → the provider's name; unknown names are passed through Title Cased."""
    t = " ".join(text.split()).strip()
    low = t.lower()
    if low in ALIASES:
        return ALIASES[low]
    for _, name in COUNTRIES:
        if name.lower() == low:
            return name
    starts = [name for _, name in COUNTRIES if name.lower().startswith(low)]
    if len(starts) == 1 and len(low) >= 3:
        return starts[0]
    return t.title()


LOCATION_KEYS = ("SERVER_COUNTRIES", "SERVER_CITIES", "SERVER_REGIONS", "SERVER_HOSTNAMES")


# =============================================================
# 🧰 helpers
# =============================================================
def _run(args: list[str], timeout: int = 30, cwd: str | None = None) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return p.returncode, (p.stdout + p.stderr).strip()
    except FileNotFoundError:
        return 127, f"{args[0]}: not installed"
    except subprocess.TimeoutExpired:
        return 124, f"{' '.join(args[:3])}…: timed out after {timeout}s"


def _inspect(name: str) -> dict | None:
    rc, out = _run([*_dk(), "inspect", name], 15)
    if rc != 0:
        return None
    try:
        return (json.loads(out) or [None])[0]
    except ValueError:
        return None


def read_env() -> dict:
    out = {}
    try:
        for ln in (_env_text() or "").splitlines():
            m = re.match(r"^\s*([A-Z0-9_]+)\s*=(.*)$", ln)
            if m:
                out[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def write_location(values: dict[str, str | None]) -> None:
    """Set/remove only the location keys in vpn.env, keeping every other line."""
    lines = (_env_text() or "").splitlines()
    keep = [ln for ln in lines if not re.match(rf"^\s*({'|'.join(values)})\s*=", ln)]
    keep += [f"{k}={v}" for k, v in values.items() if v]
    text = "\n".join(keep).rstrip("\n") + "\n"
    if media_host.on_media(VPN_CTR):
        if not media_host.write_file(_vpn_env_path(), text):
            raise OSError(f"couldn't write {_vpn_env_path()} on the media PC")
        return
    tmp = VPN_ENV + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, VPN_ENV)


def home_ip() -> str:
    """Your real IP: the bot itself is NOT behind the VPN."""
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            with urllib.request.urlopen(url, timeout=8) as r:
                ip = r.read().decode().strip()
                if re.match(r"^[0-9a-fA-F:.]+$", ip):
                    return ip
        except Exception:  # noqa: BLE001
            continue
    return ""


def vpn_ip() -> dict:
    """The IP qBittorrent is seen with: asked from inside the gluetun container."""
    rc, out = _run([*_dk(), "exec", VPN_CTR, "wget", "-qO-", "-T", "10", "https://ipinfo.io/json"], 20)
    if rc == 0:
        try:
            d = json.loads(out)
            return {"ip": d.get("ip", ""), "city": d.get("city", ""), "country": d.get("country", ""),
                    "org": d.get("org", "")}
        except ValueError:
            pass
    # fallback: gluetun logs "Public IP address is 1.2.3.4 (Netherlands, North Holland, Amsterdam …)"
    rc, logs = _run([*_dk(), "logs", "--tail", "300", VPN_CTR], 15)
    hits = re.findall(r"Public IP address is ([0-9a-fA-F:.]+)(?: \(([^)]*)\))?", logs)
    if hits:
        ip, where = hits[-1]
        parts = [p.strip() for p in (where or "").split(" - ")[0].split(",")]
        return {"ip": ip, "country": parts[0] if parts else "", "city": parts[-1] if len(parts) > 1 else "",
                "org": ""}
    return {}


def _attached(c: dict, g: dict | None) -> bool:
    """Is container c using the CURRENT gluetun container's network?"""
    mode = (c.get("HostConfig") or {}).get("NetworkMode", "")
    ref = mode.split(":", 1)[1] if mode.startswith("container:") else ""
    return bool(g) and bool(ref) and (ref.lstrip("/") in (VPN_CTR, g.get("Name", "").lstrip("/"))
                                      or g.get("Id", "").startswith(ref[:12]))


def status() -> dict:
    g = _inspect(VPN_CTR)
    st = {"vpn_exists": bool(g), "vpn_running": False, "health": "", "deps": {},
          "vpn": {}, "home": "", "env": read_env(), "env_exists": env_exists()}
    if g:
        st["vpn_running"] = bool(g["State"].get("Running"))
        st["health"] = (g["State"].get("Health") or {}).get("Status", "")
    for name in _dependents():
        c = _inspect(name)
        if c:
            st["deps"][name] = {"running": bool(c["State"].get("Running")), "attached": _attached(c, g),
                                "state": c["State"].get("Status", "")}
    q = st["deps"].get(QBIT_CTR, {})
    st["qbit_running"], st["qbit_attached"] = q.get("running", False), q.get("attached")
    if st["vpn_running"]:
        st["vpn"] = vpn_ip()
    st["home"] = home_ip()
    return st


def problems(st: dict) -> list[str]:
    out = []
    if not st["env_exists"]:
        out.append("vpn.env is missing: the VPN isn't set up (see the README)")
    if not st["vpn_exists"]:
        out.append("the VPN container doesn't exist yet")
    elif not st["vpn_running"]:
        out.append(f"the VPN is stopped: {_traffic()} are paused (no leak)")
    elif st["health"] == "unhealthy":
        out.append(f"the VPN is up but not working: {_traffic()} are paused (no leak)")
    for name, d in st.get("deps", {}).items():
        if not d["running"]:
            out.append(f"{name} is stopped" + (": Sonarr/Radarr can't search" if name == "jackett" else ""))
        elif not d["attached"]:
            out.append(f"{name} isn't using the current VPN connection (it needs a restart)")
    ip, home = (st.get("vpn") or {}).get("ip"), st.get("home")
    if ip and home and ip == home:
        out.append(f"🚨 the VPN IP is your HOME IP ({ip})")
    return out


# =============================================================
# 🔧 actions
# =============================================================
# One VPN change at a time (a button, /vpn, or 📍 follow). The guard skips reconnects
# that happened during these windows: you asked for them, or follow told you already.
_BUSY = threading.Lock()
_SELF_WINDOWS: list[tuple[float, float]] = []


def busy() -> bool:
    return _BUSY.locked()


@contextmanager
def _self_action():
    with _BUSY:
        start = time.time()
        _SELF_WINDOWS.append((start - 5, float("inf")))      # open while the change runs
        del _SELF_WINDOWS[:-10]
        try:
            yield
        finally:
            _SELF_WINDOWS[-1] = (start - 5, time.time() + 30)


def _wait_connected(old_ip: str = "") -> dict:
    deadline = time.time() + WAIT
    while time.time() < deadline:
        time.sleep(5)
        g = _inspect(VPN_CTR)
        if g and (g["State"].get("Health") or {}).get("Status") == "healthy":
            v = vpn_ip()
            if v.get("ip"):
                return v
    return {}


def _compose_up() -> tuple[bool, str]:
    if media_host.on_media(VPN_CTR) and not _env("VPN_COMPOSE_DIR", ""):
        repo = media_host.repo()
        if not repo:
            return False, "can't find the repo folder on the media PC (set MEDIA_REPO in .env)"
        rc, out = media_host.run(f"cd {shlex.quote(repo)} && docker compose up -d", 240)
    else:
        rc, out = _run([*_dk(), "compose", "up", "-d"], 240, cwd=COMPOSE_DIR)
    return rc == 0, redact(out)[-500:]


def change_location(country: str, city: str = "") -> tuple[bool, str]:
    with _self_action():
        return _change_location(country, city)


def _change_location(country: str, city: str = "") -> tuple[bool, str]:
    if not env_exists():
        return False, "vpn.env is missing, so there's nothing to change yet."
    old = {k: read_env().get(k) for k in LOCATION_KEYS}
    new = {k: None for k in LOCATION_KEYS}
    new["SERVER_COUNTRIES"] = country
    if city:
        new["SERVER_CITIES"] = city
    write_location(new)
    ok, out = _compose_up()
    v = _wait_connected() if ok else {}
    if v:
        # anything still on the old (dead) VPN network gets restarted onto the new one
        _restart_dependents(only_detached=True)
        return True, f"✅ Connected via {_where(v)}"
    # put the old location back
    write_location(old)
    _compose_up()
    back = _wait_connected()
    why = out if not ok else f"no connection within {WAIT}s (is \"{country}\" a valid name for your provider?)"
    return False, (f"❌ Couldn't connect in {country}{' / ' + city if city else ''}: {why}\n"
                   + (f"↩️ Back on {_where(back)}" if back else "↩️ Restored the old setting, but the VPN isn't up yet."))


def reconnect() -> tuple[bool, str]:
    with _self_action():
        return _reconnect()


def _reconnect() -> tuple[bool, str]:
    rc, out = _run([*_dk(), "restart", VPN_CTR], 90)
    if rc != 0:
        return False, f"❌ restart failed: {redact(out)[-300:]}"
    v = _wait_connected()
    # qBittorrent, Jackett, FlareSolverr share gluetun's network: restart them onto it
    _restart_dependents(only_detached=False)
    return (True, f"✅ Reconnected via {_where(v)}") if v else (False, f"⚠️ Restarted, but no connection within {WAIT}s.")


def _broken(c: dict | None, g: dict | None) -> bool:
    """Stopped, or running on a VPN network that isn't the current gluetun's."""
    return bool(c) and (not c["State"].get("Running") or not _attached(c, g))


def _recreate(names: list[str]) -> tuple[bool, str]:
    """Put VPN apps back onto the CURRENT gluetun network.

    `docker compose up -d --no-deps --force-recreate` resolves network_mode
    service:gluetun to today's gluetun container. A plain `docker restart` keeps the
    old container id, which is gone once gluetun was recreated (location change,
    image update), so it fails and the app stays down. That is the fallback only."""
    if not names:
        return True, ""
    args = ["up", "-d", "--no-deps", "--force-recreate", *names]
    if media_host.on_media(VPN_CTR) and not _env("VPN_COMPOSE_DIR", ""):
        repo = media_host.repo()
        rc, out = (media_host.run(f"cd {shlex.quote(repo)} && docker compose "
                                  + " ".join(shlex.quote(a) for a in args), 240) if repo
                   else (1, "no repo folder on the media PC"))
    else:
        rc, out = _run([*_dk(), "compose", *args], 240, cwd=COMPOSE_DIR)
    if rc == 0:
        return True, ""
    bad = []
    for name in names:                        # compose missing / not this repo: old way
        if _run([*_dk(), "restart", name], 90)[0] != 0:
            bad.append(name)
    return not bad, redact(out)[-300:]


def _dependents() -> list[str]:
    """The apps behind the VPN, minus one that is off on purpose (/schedule, `name=manual`, not
    started): the guard would otherwise report it as down and start it again."""
    names = [n for n in DEPENDENTS if n != QBIT_CTR or not _offsite_only()]
    try:
        import scheduler
        return [n for n in names if not scheduler.parked(n)]
    except Exception:  # noqa: BLE001
        return names


def _offsite_only() -> bool:
    """Downloads run on the offsite box and the Pi has no qBittorrent: it isn't guarded, restarted or
    listed here any more. Jackett and FlareSolverr still are."""
    try:
        import torrent2
        return torrent2.offsite_only()
    except Exception:  # noqa: BLE001
        return False


def _traffic() -> str:
    """What goes through the VPN, for the screen's wording."""
    return "searches" if _offsite_only() else "downloads"


def _restart_dependents(only_detached: bool) -> list[str]:
    g = _inspect(VPN_CTR)
    todo = []
    for name in _dependents():
        c = _inspect(name)
        if c and (not only_detached or _broken(c, g)):
            todo.append(name)
    _recreate(todo)
    return todo


def heal(st: dict, state: dict, now: float) -> list[str]:
    """Guard's self-repair. VPN healthy + an app behind it stopped or detached →
    recreate it. Not again for HEAL_QUIET seconds per app: then the alert speaks."""
    if not HEAL or busy() or not st.get("vpn_running") or st.get("health") == "unhealthy":
        return []
    healed = {k: v for k, v in (state.get("healed") or {}).items() if now - v < HEAL_QUIET}
    todo = [n for n, d in st.get("deps", {}).items()
            if (not d["running"] or not d["attached"]) and n not in healed]
    if not todo:
        state["healed"] = healed
        return []
    if not _BUSY.acquire(blocking=False):     # a VPN change started meanwhile: it fixes them itself
        return []
    try:
        ok, why = _recreate(todo)
    finally:
        _BUSY.release()
    for n in todo:
        healed[n] = now
    state["healed"] = healed
    print(f"[vpn] guard recreated {', '.join(todo)} onto the VPN" + ("" if ok else f" (failed: {why})"))
    if _alert_log:
        _alert_log.note("vpn", f"Recreated {', '.join(todo)} onto the VPN" + ("" if ok else " (failed)"))
    return todo


def _where(v: dict) -> str:
    place = ", ".join(x for x in (v.get("city"), v.get("country")) if x)
    return f"{place or '?'} · {v.get('ip', '?')}"


# =============================================================
# 💬 views
# =============================================================
def render(st: dict) -> str:
    env = st["env"]
    probs = problems(st)
    head = "🛡 <b>VPN: protected</b>" if not probs else "⚠️ <b>VPN: needs attention</b>"
    lines = [head, ""]
    v = st.get("vpn") or {}
    if v.get("ip"):
        lines.append(f"🌍 {_traffic().capitalize()} appear from: <b>{html.escape(_where(v))}</b>"
                     + (f"\n   <i>{html.escape(v['org'])}</i>" if v.get("org") else ""))
    if st.get("home"):
        lines.append(f"🏠 Your home IP: <code>{html.escape(st['home'])}</code> (hidden from trackers)")
    provider = env.get("VPN_SERVICE_PROVIDER", "?")
    loc = env.get("SERVER_CITIES") or env.get("SERVER_COUNTRIES") or "any"
    lines.append(f"⚙️ {html.escape(provider)} · {html.escape(env.get('VPN_TYPE', '?'))} · location setting: "
                 f"<b>{html.escape(loc)}</b>")
    follow = _follow()
    if follow:
        lines.append(follow.status_line())
    health = st["health"] or ("running" if st["vpn_running"] else "stopped")
    lines.append(f"📶 VPN container: {html.escape(health)}")
    for name, d in st.get("deps", {}).items():
        lines.append(f"   {'✅' if d['running'] and d['attached'] else '⚠️'} {html.escape(name)}: "
                     + ("behind the VPN" if d["attached"] else "NOT behind the current VPN")
                     + ("" if d["running"] else " · stopped"))
    if probs:
        lines += [""] + [f"• {html.escape(p)}" for p in probs]
    what = "searches" if _offsite_only() else "downloads and searches"
    lines += ["", f"<i>Always on: if the VPN drops, {what} have no internet, so "
                  "they never use your home IP.</i>"]
    return "\n".join(lines)


def _follow():
    """vpn_follow.py (📍 follow my location), or None if it can't load: /vpn works without it."""
    try:
        import vpn_follow
        return vpn_follow
    except Exception as e:  # noqa: BLE001
        print(f"[vpn] follow-my-location unavailable: {e}")
        return None


def _main_kb() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("🌍 Change location", callback_data="vp:loc"),
         InlineKeyboardButton("🔄 Reconnect", callback_data="vp:re")],
        [InlineKeyboardButton("🔁 Refresh", callback_data="vp:st")],
    ]
    follow = _follow()
    if follow:
        on = follow.enabled()
        rows[1].append(InlineKeyboardButton("📍 Stop following me" if on else "📍 Follow my location",
                                            callback_data=f"vp:fl:{'off' if on else 'on'}"))
    return InlineKeyboardMarkup(rows)


def _loc_kb() -> InlineKeyboardMarkup:
    rows, row = [], []
    for flag, name in COUNTRIES:
        row.append(InlineKeyboardButton(f"{flag} {name}", callback_data=f"vp:c:{name}"))
        if len(row) == 3:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("◀️ Back", callback_data="vp:st")])
    return InlineKeyboardMarkup(rows)


def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


async def _send_status(chat, edit_query=None) -> None:
    st = await asyncio.to_thread(status)
    text, kb = render(st), _main_kb()
    if edit_query:
        try:
            await edit_query.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
            return
        except TelegramError:
            pass
    await chat.send_message(text, parse_mode="HTML", reply_markup=kb)


async def _do(chat, label: str, fn, *args) -> None:
    text = (f"⏳ Another VPN change is running. {html.escape(label)} starts once it's done…" if busy()
            else f"⏳ {html.escape(label)}… (up to {WAIT}s)")
    msg = await chat.send_message(text, parse_mode="HTML")
    ok, text = await asyncio.to_thread(fn, *args)
    try:
        await msg.edit_text(html.escape(text), parse_mode="HTML", reply_markup=_main_kb())
    except TelegramError:
        await chat.send_message(html.escape(text), parse_mode="HTML", reply_markup=_main_kb())


async def vpn_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    args = context.args or []
    chat = update.effective_chat
    if len(args) == 1 and args[0].lower() in ("country", "city"):   # /vpn city with no name
        await chat.send_message(f"Which {args[0].lower()}? e.g. <code>/vpn {args[0].lower()} "
                                f"{'Frankfurt' if args[0].lower() == 'city' else 'Germany'}</code>",
                                parse_mode="HTML")
        return
    if len(args) >= 2 and args[0].lower() in ("country", "city"):
        value = " ".join(args[1:]).strip()
        if args[0].lower() == "country":
            value = resolve_country(value)
            context.application.create_task(_do(chat, f"Connecting in {value}", change_location, value))
        else:
            country = read_env().get("SERVER_COUNTRIES", "")
            context.application.create_task(_do(chat, f"Connecting in {value}", change_location, country, value))
        return
    if args and args[0].lower() == "follow":               # /vpn follow on|off
        follow = _follow()
        want = (args[1].lower() if len(args) > 1 else "")
        if follow and want in ("on", "off"):
            follow.set_enabled(want == "on")
            await chat.send_message(follow.status_line(), parse_mode="HTML")
        else:
            await chat.send_message((follow.status_line() if follow else "📍 Follow my location isn't available.")
                                    + "\n<i>/vpn follow on · /vpn follow off</i>", parse_mode="HTML")
        return
    if args and args[0].lower() not in ("status", "st"):   # /vpn germany, /vpn uk, /vpn czech republic
        value = resolve_country(" ".join(args))
        context.application.create_task(_do(chat, f"Connecting in {value}", change_location, value))
        return
    await context.bot.send_chat_action(chat.id, "typing")
    await _send_status(chat)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    parts = q.data.split(":", 2)
    chat = q.message.chat
    if parts[1] == "st":
        await q.answer("Checking…")
        await _send_status(chat, q)
    elif parts[1] == "loc":
        await q.answer()
        cur = read_env().get("SERVER_COUNTRIES", "?")
        await q.edit_message_text(f"🌍 Where should {_traffic()} come from? (now: {html.escape(cur)})\n"
                                  "<i>Or type it: /vpn germany · /vpn uk · /vpn city Amsterdam</i>",
                                  parse_mode="HTML", reply_markup=_loc_kb())
    elif parts[1] == "c":
        await q.answer(f"Switching to {parts[2]}…")
        context.application.create_task(_do(chat, f"Connecting in {parts[2]}", change_location, parts[2]))
    elif parts[1] == "fl" and len(parts) > 2:
        follow = _follow()
        if follow:
            follow.set_enabled(parts[2] == "on")
            await q.answer("📍 Following your location" if parts[2] == "on" else "📍 Not following any more")
        await _send_status(chat, q)
    elif parts[1] == "re":
        await q.answer("Reconnecting…")
        context.application.create_task(_do(chat, "Reconnecting", reconnect))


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
        statefile.write_json(STATE_FILE, d)
    except OSError:
        pass


# gluetun logs this line every time the tunnel (re)connects, container restart or not.
# With `docker logs --timestamps`, Docker puts its own UTC time first.
_CONNECT_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\S*\s.*?Public IP address is ([0-9a-fA-F:.]+)",
                         re.M)


def connects_in(logs: str, windows: list[tuple[float, float]]) -> list[tuple[float, str]]:
    """(time, ip) of each new VPN connection in the logs, minus the ones we made ourselves."""
    out = []
    for m in _CONNECT_RE.finditer(logs or ""):
        try:
            t = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        if not any(a <= t <= b for a, b in windows):
            out.append((t, m.group(2)))
    return out


def _connect_logs(since: float) -> str | None:
    """Only the log lines since the last check: cheap, a few lines at most."""
    rc, out = _run([*_dk(), "logs", "--timestamps", "--since", str(int(since)), VPN_CTR], 15)
    return out if rc == 0 else None      # None: read failed, so the same span is read again next time


def reconnect_alert(state: dict, new: int, now: float, down: bool) -> int:
    """How many reconnects to report now (0 = stay quiet). Updates state.

    At most one alert per ALERT_QUIET seconds; reconnects in between are added to the
    next one. While the VPN is down the down/back alerts speak for it instead."""
    if down:
        state.pop("rc_pending", None)
        return 0
    pending = state.get("rc_pending", 0) + new
    if pending and now - state.get("rc_last", 0) >= ALERT_QUIET:
        state["rc_last"] = now
        state.pop("rc_pending", None)
        return pending
    if pending:
        state["rc_pending"] = pending
    return 0


async def guard_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    if not env_exists():
        return                    # not set up yet: nothing to guard
    st = await asyncio.to_thread(status)
    state = _load()
    now = time.time()
    if any(not d["running"] or not d["attached"] for d in st.get("deps", {}).values()):
        if await asyncio.to_thread(heal, st, state, now):
            st = await asyncio.to_thread(status)        # judge what's left after the fix
    probs = problems(st)
    hits = []
    if not busy():               # mid-change: leave those lines for the next check, once the change is marked as ours
        since = max(state.get("logs_since") or now, now - 6 * 3600)    # very first check: nothing to report
        if since < now and st.get("vpn_running"):
            logs = await asyncio.to_thread(_connect_logs, since)
            if logs is not None:                                   # failed read: keep the cursor, try again
                state["logs_since"] = now
                seen = state.get("rc_seen", 0)                     # a line read twice (it landed mid-read) counts once
                hits = [h for h in connects_in(logs, list(_SELF_WINDOWS)) if h[0] > seen]
                if hits:
                    state["rc_seen"] = max(t for t, _ in hits)
        else:
            state["logs_since"] = now
    # only a VPN outage mutes reconnect alerts; a warning about a download app doesn't
    vpn_bad = (not st.get("vpn_running") or st.get("health") == "unhealthy"
               or any(p.startswith("🚨") for p in probs))
    # after an outage, the "VPN back" alert speaks for the reconnect, but only when it is sent (no problems left)
    outage = vpn_bad or bool(state.get("alerted_down") and not probs)
    if not vpn_bad:
        state.pop("alerted_down", None)          # VPN is fine again: later reconnects are news, app warnings or not
    n = reconnect_alert(state, len(hits), now, outage)
    if n:
        text = (f"🔄 <b>VPN reconnected</b>{f' {n} times' if n > 1 else ''}: now via "
                f"{html.escape(_where(st.get('vpn') or {}))}\n<i>Downloads carry on through the VPN.</i>")
        if _alert_log:
            _alert_log.note('vpn', text)
        try:
            await context.bot.send_message(OWNER_ID, text, parse_mode="HTML")
        except TelegramError as e:
            print(f"[vpn] alert failed: {e}")
    leak = any(p.startswith("🚨") for p in probs)
    seen = state.get("count", 0) + 1 if probs else 0
    state["count"] = seen
    # a leak is reported at once; anything else after two checks in a row (restarts are normal)
    if probs and not state.get("alerted") and (leak or seen >= 2):
        state["alerted"] = time.time()
        facts = f"VPN guard for {_traffic()} (gluetun) reports:\n" + "\n".join(probs)
        if _alert_log:
            _alert_log.note('vpn', facts)
        down = not st["vpn_running"] or st["health"] == "unhealthy"
        if down or leak:
            state["alerted_down"] = True        # the "VPN back" alert will speak for any reconnect
        alert = (f"🔌 <b>VPN disconnected</b>: {_traffic()} are paused until it's back (your home IP stays hidden)\n\n"
                 if down else "") + render(st)
        if not (_hermes and not leak and await _hermes.take_over(
                context.application, "hermes_stream", facts, "vpn", alert, _main_kb())):
            try:      # a leak always gets the plain alert at once
                await context.bot.send_message(OWNER_ID, alert, parse_mode="HTML", reply_markup=_main_kb())
            except TelegramError as e:
                print(f"[vpn] alert failed: {e}")
            if _hermes:
                _hermes.notify_problem(context.application, "hermes_stream", facts, key="vpn")
    elif not probs and state.get("alerted"):
        state.pop("alerted")
        state.pop("alerted_down", None)
        if _alert_log:
            _alert_log.note('vpn', "VPN back: " + _where(st.get('vpn') or {}))
        try:
            await context.bot.send_message(OWNER_ID, f"✅ <b>VPN back</b>: {html.escape(_where(st.get('vpn') or {}))}",
                                           parse_mode="HTML")
        except TelegramError:
            pass
    _save(state)


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^vp:"))
    app.add_handler(CommandHandler("vpn", vpn_cmd))
    if app.job_queue and GUARD_INTERVAL > 0 and OWNER_ID:
        app.job_queue.run_repeating(guard_job, interval=GUARD_INTERVAL, first=120, name="vpn_guard")
    follow = _follow()
    if follow:
        follow.register(app)
    setup = "set up" if env_exists() else "not set up (no vpn.env)"
    print(f"✅ /vpn registered  ({setup}, guard {'every ' + str(GUARD_INTERVAL) + 's' if GUARD_INTERVAL else 'off'})")
