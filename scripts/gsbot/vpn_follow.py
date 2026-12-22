"""
📍 vpn_follow.py — the download VPN follows YOU: share your location in Telegram  (/vpn → 📍)
=================================================================
Share your location with the bot (📎 → Location, once or as Live Location) and it
moves the VPN (gluetun, in front of qBittorrent) to your provider's servers in the
country you're in, and the same city when the provider has one there
(VPN_FOLLOW_CITY). The move is the normal /vpn location change
(vpn.change_location): if the new place doesn't connect in VPN_WAIT seconds, the
old one is put back. Telegram tells you "📍 Moving the VPN to …", then
"✅ connected via …" or "❌ … back on …".

Light by design: nothing runs on a timer. A shared location costs one
reverse-geocoding request (OpenStreetMap's Nominatim, Photon as backup; no account),
sent with the coordinates rounded to about 1 km. Live Location updates are only
looked up again after you moved VPN_FOLLOW_MOVE_KM or VPN_FOLLOW_RECHECK seconds
passed, and the VPN only restarts when the country (or city) actually changes.
Only the country and city are kept (vpn_follow_state.json, bot state, git-ignored),
never the coordinates.

When you stop sharing, the VPN stays where it is: /vpn germany (or any place) to move
it back. Turn following off with the 📍 button in /vpn or /vpn follow off.

Env
  VPN_FOLLOW            on (default) / off; the /vpn button overrides it
  VPN_FOLLOW_CITY       on (default) / off: also match the city when the provider has one
  VPN_FOLLOW_MOVE_KM    km you must move before a Live Location is looked up again (default 25)
  VPN_FOLLOW_RECHECK    seconds before a Live Location is looked up again anyway (default 1800)
"""
from __future__ import annotations

import asyncio
import html
import json
import math
import os
import re
import time
import unicodedata
import urllib.parse
import urllib.request

import media_host
import vpn
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes, MessageHandler, filters

try:
    import alert_log as _alert_log
except Exception:  # noqa: BLE001
    _alert_log = None


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


def _on(value: str) -> bool:
    return value.lower() not in ("0", "off", "no", "false", "")


DEFAULT_ON = _on(_env("VPN_FOLLOW", "on"))
USE_CITY = _on(_env("VPN_FOLLOW_CITY", "on"))
def _num(name: str, default: float) -> float:
    """A number from .env; a typo falls back to the default instead of stopping the bot."""
    try:
        return float(_env(name, str(default)) or default)
    except ValueError:
        print(f"[vpn_follow] {name} isn't a number, using {default}")
        return default


MOVE_KM = _num("VPN_FOLLOW_MOVE_KM", 25)
RECHECK = int(_num("VPN_FOLLOW_RECHECK", 1800))
RETRY_AFTER = 120        # after a failed lookup, Live Location updates wait this long before trying again
STATE_FILE = os.path.join(vpn.BOT_DIR, "vpn_follow_state.json")
UA = {"User-Agent": "gsbot-vpn-follow/1.0 (self-hosted Telegram bot)", "Accept": "application/json"}

# last point that was looked up: (lat, lon, time). Memory only, never written to disk.
_LAST: dict = {}
_MOVING = False          # a follow move is scheduled or running
_FAILED_AT = 0.0         # time of the last failed lookup


# =============================================================
# 🌍 where is that?
# =============================================================
def _get_json(url: str) -> dict:
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
            return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001 — a failed lookup just means "no answer this time"
        return {}


def _nominatim(lat: float, lon: float) -> dict:
    q = urllib.parse.urlencode({"format": "jsonv2", "lat": f"{lat:.2f}", "lon": f"{lon:.2f}",
                                "zoom": 10, "accept-language": "en"})
    a = _get_json(f"https://nominatim.openstreetmap.org/reverse?{q}").get("address") or {}
    if not a.get("country"):
        return {}
    city = a.get("city") or a.get("town") or a.get("village") or a.get("municipality") or ""
    return {"country": a["country"], "city": city}


def _photon(lat: float, lon: float) -> dict:
    q = urllib.parse.urlencode({"lat": f"{lat:.2f}", "lon": f"{lon:.2f}", "lang": "en"})
    feats = _get_json(f"https://photon.komoot.io/reverse?{q}").get("features") or []
    p = (feats[0].get("properties") or {}) if feats and isinstance(feats[0], dict) else {}
    if not p.get("country"):
        return {}
    return {"country": p["country"], "city": p.get("city") or ""}


SOURCES = [_nominatim, _photon]


def place_of(lat: float, lon: float) -> dict:
    """{"country", "city"} for a point, or {} if no service answered."""
    for src in SOURCES:
        here = src(lat, lon)
        if here:
            return here
    return {}


def km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def worth_lookup(lat: float, lon: float, now: float) -> bool:
    """A fresh lookup only after moving MOVE_KM, or after RECHECK seconds."""
    if not _LAST:
        return True
    return km((_LAST["lat"], _LAST["lon"]), (lat, lon)) >= MOVE_KM or now - _LAST["t"] >= RECHECK


# =============================================================
# 🧭 matching a place to the provider's servers
# =============================================================
# what the lookup services call a country → what gluetun's server list calls it
COUNTRY_ALIASES = {
    "czechia": "czech republic", "united states of america": "united states", "usa": "united states",
    "uk": "united kingdom", "great britain": "united kingdom", "russian federation": "russia",
    "korea": "south korea", "republic of korea": "south korea", "korea republic of": "south korea",
    "turkiye": "turkey", "viet nam": "vietnam", "the netherlands": "netherlands", "holland": "netherlands",
    "hong kong sar china": "hong kong", "macedonia": "north macedonia", "moldova republic of": "moldova",
    "uae": "united arab emirates",
}


def norm(name: str) -> str:
    """'Türkiye' → 'turkiye', 'Korea, Republic of' → 'south korea', 'Bad-Homburg' → 'bad homburg'."""
    t = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    t = " ".join(re.sub(r"[^a-z0-9]+", " ", t).split())
    return COUNTRY_ALIASES.get(t, t)


def _servers_path() -> str:
    return os.path.join(os.path.dirname(vpn._vpn_env_path()), "gluetun", "servers.json")


def provider_places(env: dict) -> dict[str, dict] | None:
    """{norm(country): {"name": country, "cities": {norm(city): city}}} for your provider and VPN type,
    from gluetun's own server list (qbittorrent/gluetun/servers.json). None if it isn't there."""
    text = (media_host.read_file(_servers_path()) if media_host.on_media(vpn.VPN_CTR)
            else _read(_servers_path()))
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    provider = (env.get("VPN_SERVICE_PROVIDER") or "").strip().lower()
    block = data.get(provider) if isinstance(data, dict) else None
    if not isinstance(block, dict):
        return None
    vtype = (env.get("VPN_TYPE") or "").strip().lower()
    places: dict[str, dict] = {}
    for s in block.get("servers") or []:
        if not isinstance(s, dict) or not s.get("country") or not norm(s["country"]):
            continue
        if vtype and s.get("vpn") and s["vpn"].lower() != vtype:
            continue
        p = places.setdefault(norm(s["country"]), {"name": s["country"], "cities": {}})
        if s.get("city") and norm(s["city"]):          # a name norm() can't read would match "no city"
            p["cities"].setdefault(norm(s["city"]), s["city"])
    return places or None


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def pick(here: dict, places: dict | None, use_city: bool = True) -> tuple[str, str]:
    """(country, city) to set in vpn.env for this place; ("", "") if the provider has nothing there.

    Without a server list the country name is used as is: a wrong one doesn't connect,
    and vpn.change_location then puts the old setting back."""
    if places is None:
        return vpn.resolve_country(here["country"]), ""
    key = norm(here.get("country", ""))
    p = places.get(key) if key else None          # a name norm() can't read matches nothing
    if not p:
        return "", ""
    key = norm(here.get("city", ""))
    city = p["cities"].get(key) if use_city and key else None
    return p["name"], city or ""


def is_current(env: dict, country: str, city: str) -> bool:
    """Is vpn.env already set to this place? Only a different city in the same country isn't.
    SERVER_CITIES can be a list ("Frankfurt,Munich"): being one of them counts as already there."""
    countries = [norm(c) for c in (env.get("SERVER_COUNTRIES") or "").split(",") if c.strip()]
    if countries != [norm(country)]:
        return False
    have = [norm(c) for c in (env.get("SERVER_CITIES") or "").split(",") if norm(c)]
    return not city or not have or norm(city) in have


def same_place(a: dict | None, b: dict | None, use_city: bool = True) -> bool:
    if not a or not b or norm(a.get("country", "")) != norm(b.get("country", "")):
        return False
    return not use_city or norm(a.get("city", "")) == norm(b.get("city", ""))


def _place(d: dict) -> str:
    return ", ".join(x for x in (d.get("city"), d.get("country")) if x) or "?"


# =============================================================
# 💾 state + switch
# =============================================================
def load() -> dict:
    try:
        with open(STATE_FILE) as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save(d: dict) -> None:
    """Write to a temp file and swap it in, so a crash mid-write can't lose the on/off setting."""
    tmp = STATE_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, STATE_FILE)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def enabled(state: dict | None = None) -> bool:
    st = load() if state is None else state
    return bool(st.get("enabled", DEFAULT_ON))


def set_enabled(on: bool) -> None:
    st = load()
    st["enabled"] = on
    save(st)


def status_line() -> str:
    st = load()
    if not enabled(st):
        return "📍 Follow my location: <b>off</b> (/vpn follow on)"
    here = st.get("here")
    return ("📍 Follow my location: <b>on</b> · "
            + (f"last shared: {html.escape(_place(here))}" if here else "share your location here (📎 → Location)"))


async def _tell(bot, text: str) -> None:
    if _alert_log:
        _alert_log.note("vpn", text)
    try:
        await bot.send_message(vpn.OWNER_ID, text, parse_mode="HTML")
    except TelegramError as e:
        print(f"[vpn_follow] alert failed: {e}")


# =============================================================
# 📨 a shared location
# =============================================================
async def on_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    user = update.effective_user
    if not msg or not msg.location or not user or not vpn.OWNER_ID or user.id != vpn.OWNER_ID:
        return
    fresh = update.edited_message is None          # Live Location updates arrive as edits: stay quiet on those
    chat = update.effective_chat

    async def say(text: str) -> None:
        if fresh:
            try:
                await chat.send_message(text, parse_mode="HTML")
            except TelegramError:
                pass

    state = load()
    if not enabled(state):
        await say("📍 Following your location is off, so the VPN stays as it is. /vpn follow on to turn it on.")
        return
    if not vpn.env_exists():
        await say("📍 The VPN isn't set up yet (no vpn.env), so there's nothing to move.")
        return
    lat, lon, now = msg.location.latitude, msg.location.longitude, time.time()
    global _FAILED_AT
    if not fresh and (not worth_lookup(lat, lon, now) or now - _FAILED_AT < RETRY_AFTER):
        return
    here = await _to_thread(place_of, lat, lon)
    if not here:                                   # a later update tries again, after RETRY_AFTER
        _FAILED_AT = now
        await say("📍 I couldn't tell which country that is just now, so the VPN stays as it is.")
        return
    _LAST.update(lat=lat, lon=lon, t=now)
    _FAILED_AT = 0.0
    state = load()                                 # re-read: you may have turned following off meanwhile
    if not enabled(state):
        return
    prev = state.get("here")
    state["here"] = here
    save(state)

    env = vpn.read_env()
    places = await _to_thread(provider_places, env)
    country, city = pick(here, places, USE_CITY)
    provider = env.get("VPN_SERVICE_PROVIDER", "your VPN provider")
    cur = env.get("SERVER_CITIES") or env.get("SERVER_COUNTRIES") or "any"
    if not country:
        if fresh or not same_place(prev, here, False):
            await _tell(context.bot, f"📍 You're in <b>{html.escape(_place(here))}</b>, but {html.escape(provider)} "
                                     f"has no servers there. The VPN stays on <b>{html.escape(cur)}</b>; pick "
                                     f"another place with /vpn.")
        return
    if is_current(env, country, city):
        await say(f"📍 You're in <b>{html.escape(_place(here))}</b>. The VPN is already there.")
        return
    global _MOVING
    if vpn.busy() or _MOVING:
        _LAST.clear()                              # not handled: the next Live Location update tries again
        await say("📍 The VPN is being changed right now. Share your location again in a couple of minutes.")
        return
    _MOVING = True
    try:
        target = ", ".join(x for x in (city, country) if x)
        await _tell(context.bot, f"📍 You're in <b>{html.escape(_place(here))}</b>. Moving the VPN from "
                                 f"{html.escape(cur)} to <b>{html.escape(target)}</b>… downloads pause for a "
                                 f"minute or two, streaming isn't affected.")
        context.application.create_task(_switch(context.bot, country, city))
    except BaseException:
        _MOVING = False
        raise


async def _switch(bot, country: str, city: str) -> None:
    global _MOVING
    try:
        if not enabled():                          # turned off while this was waiting to start
            await _tell(bot, "📍 Following is off now, so the VPN stays where it was.")
            return
        try:
            ok, text = await _to_thread(vpn.change_location, country, city)
        except Exception as e:                     # e.g. vpn.env couldn't be written
            print(f"[vpn_follow] move failed: {e}")
            ok, text = False, f"⚠️ Couldn't move the VPN ({type(e).__name__}). It stays where it was."
        await _tell(bot, html.escape(text))
    finally:
        _MOVING = False


async def _to_thread(fn, *args):
    return await asyncio.to_thread(fn, *args)


def register(app) -> None:
    """Called from vpn.register (so gsbot2.py needs no change)."""
    app.add_handler(MessageHandler(filters.LOCATION, on_location))
    print(f"✅ VPN follows a shared location: {'on' if enabled() else 'off'}")
