"""
🔭 Followed shows — auto-download new episodes
=================================================================
The bot keeps its own list of followed shows. Every WATCH_POLL_MINUTES it:

  1. asks TVmaze (free, no key) which episodes of each show have aired,
  2. works out which wanted episodes we don't have yet,
  3. searches Jackett for "<show> SxxEyy" (same parallel search as /dl),
     filtered by the show's quality and WATCH_MIN_SEEDERS,
  4. sends the best match to qBittorrent (shows path) and tells you. Public trackers come first;
     a private indexer (PrivIndex) only when no public release of that quality is found
     (WATCH_PREFER_PUBLIC=off: just the best-seeded). On that fallback a freeleech PrivIndex
     release (doesn't count against your ratio) beats a normal one of the same quality
     (WATCH_PREFER_FREELEECH=off to skip). With QBIT_OFFSITE=on a public grab stops
     seeding on the offsite box and leaves it once it's on the Pi (scripts/offsite/offsite_sync.py).

Optional extra source: if EPISODEFEED_RSS_URL is set, RSS items whose title
matches a followed show are grabbed too (de-duplicated by SxxEyy).

Also: after you /dl a show that is still airing, the bot offers
"🔔 Follow this show?" (hook registered in torrent2.ON_SHOW_DOWNLOADED).

Callback data prefix "w:" (registered before gsbot2's catch-all handler).
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import os
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

import torrent2 as torrent

try:
    import alert_log as _alert_log
except Exception:  # noqa: BLE001 — the history is optional, alerts are not
    _alert_log = None


def _env(name: str, default: str = "") -> str:
    v = os.environ.get(name, default)
    return v.strip() if isinstance(v, str) else v


WATCHLIST_FILE = _env("WATCHLIST_FILE", "watch_list.json")
WATCHLIST_SEEN_FILE = _env("WATCHLIST_SEEN_FILE", "watch_list_seen.json")   # RSS guids
RSS_FEED_URL = _env("EPISODEFEED_RSS_URL", "")
POLL_MINUTES = max(5, int(_env("WATCH_POLL_MINUTES", "30")))
GRACE_MINUTES = int(_env("WATCH_GRACE_MINUTES", "30"))     # wait after airing before searching
# A release uploaded this long before its episode aired is a fake (real ones appear hours before at most)
EARLY_HOURS = float(_env("WATCH_EARLY_HOURS") or "24")   # empty in .env = the default
MIN_SEEDERS = int(_env("WATCH_MIN_SEEDERS", "3"))         # fresh episodes have few seeders
MAX_TRIES = int(_env("WATCH_MAX_TRIES", "96"))            # ≈2 days at 30-min polls
PER_SHOW_PER_POLL = int(_env("WATCH_MAX_PER_POLL", "3"))
DEFAULT_QUALITY = (_env("WATCHLIST_DEFAULT_QUALITY", "1080p") or "1080p").lower()
PREFER_PUBLIC = _env("WATCH_PREFER_PUBLIC", "on").lower() not in ("0", "off", "false", "no")
PREFER_FREELEECH = _env("WATCH_PREFER_FREELEECH", "on").lower() not in ("0", "off", "false", "no")
ALLOWED_USER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")

QUALITIES = ["1080p", "2160p", "720p", "any"]
QUALITY_RANK = {"any": 0, "480p": 1, "720p": 2, "1080p": 3, "2160p": 4, "4k": 4}
ACTIVE_STATUSES = {"Running", "To Be Determined", "In Development"}
SE_RE = re.compile(r"\bs(\d{1,3})\s*e(\d{1,3})\b", re.IGNORECASE)


# =============================================================
# 💾 STATE
# =============================================================
def _load_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path: str, data) -> None:
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except Exception as e:
        print(f"[watch] save failed {path}: {e}")


def _norm(s: str) -> str:
    return " ".join(torrent._normalize_words((s or "").replace("'", "")))


def _slug_id(name: str) -> str:
    return hashlib.md5(_norm(name).encode("utf-8")).hexdigest()[:10]


def _ep_key(season: int, number: int) -> str:
    return f"s{int(season):02d}e{int(number):02d}"


def _ep_label(key: str) -> str:
    return key.upper()


def load_state() -> dict:
    data = _load_json(WATCHLIST_FILE, {})
    if isinstance(data, list):          # legacy format: plain list of shows
        data = {"shows": data}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("shows", [])
    data.setdefault("declined", [])
    data.setdefault("chat_id", None)
    shows = []
    for r in data["shows"]:
        if not isinstance(r, dict) or not (r.get("name") or "").strip():
            continue
        r["name"] = r["name"].strip()
        r.setdefault("id", str(r.get("tvmaze_id") or _slug_id(r["name"])))
        q = (r.get("quality") or DEFAULT_QUALITY).lower()
        r["quality"] = "2160p" if q == "4k" else (q if q in QUALITY_RANK else "any")
        r.setdefault("tvmaze_id", None)
        r.setdefault("from", None)       # [season, episode] — first wanted episode
        r.setdefault("got", [])          # episode keys already grabbed
        r.setdefault("tries", {})        # episode key -> failed searches
        r.setdefault("gave_up", [])
        r.setdefault("paused", False)
        r.setdefault("added_at", int(time.time()))
        shows.append(r)
    data["shows"] = shows
    return data


def save_state(state: dict) -> None:
    _save_json(WATCHLIST_FILE, state)


def find_show(state: dict, show_id: str) -> dict | None:
    for s in state["shows"]:
        if s["id"] == str(show_id):
            return s
    return None


def find_by_tvmaze(state: dict, tvmaze_id) -> dict | None:
    if not tvmaze_id:
        return None
    for s in state["shows"]:
        if str(s.get("tvmaze_id")) == str(tvmaze_id):
            return s
    return None


def find_by_name(state: dict, name: str) -> dict | None:
    n = _norm(name)
    for s in state["shows"]:
        if _norm(s["name"]) == n or s["id"] == name:
            return s
    return None


# Back-compat API used by older gsbot2 code paths
def list_watch() -> list[dict]:
    return load_state()["shows"]


# =============================================================
# 📺 TVMAZE
# =============================================================
_EP_CACHE: dict[int, tuple[float, list[dict]]] = {}
_SHOW_CACHE: dict[int, tuple[float, dict]] = {}
_CACHE_TTL = 20 * 60


def tvmaze_show(tvmaze_id: int, fresh: bool = False) -> dict:
    hit = _SHOW_CACHE.get(int(tvmaze_id))
    if hit and not fresh and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]
    data = torrent._tvmaze_get(f"/shows/{int(tvmaze_id)}?embed[]=nextepisode&embed[]=previousepisode")
    _SHOW_CACHE[int(tvmaze_id)] = (time.time(), data)
    return data


def tvmaze_episodes(tvmaze_id: int, fresh: bool = False) -> list[dict]:
    hit = _EP_CACHE.get(int(tvmaze_id))
    if hit and not fresh and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]
    out = []
    for e in torrent._tvmaze_get(f"/shows/{int(tvmaze_id)}/episodes"):
        if e.get("season") is None or e.get("number") is None or e.get("type") == "significant_special":
            continue
        out.append({"season": int(e["season"]), "number": int(e["number"]),
                    "name": e.get("name") or "", "airstamp": e.get("airstamp") or ""})
    _EP_CACHE[int(tvmaze_id)] = (time.time(), out)
    return out


def _ts(airstamp: str) -> float | None:
    try:
        return datetime.fromisoformat(airstamp.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _when(airstamp: str) -> str:
    t = _ts(airstamp)
    if t is None:
        return "TBA"
    return datetime.fromtimestamp(t).strftime("%a %d %b %H:%M")


def _aired(eps: list[dict], grace_min: int = 0) -> list[dict]:
    cutoff = time.time() - grace_min * 60
    return [e for e in eps if (_ts(e["airstamp"]) or 9e18) <= cutoff]


def _next_ep(eps: list[dict]) -> dict | None:
    now = time.time()
    future = [e for e in eps if (_ts(e["airstamp"]) or 0) > now]
    return min(future, key=lambda e: _ts(e["airstamp"])) if future else None


def _last_aired(eps: list[dict]) -> dict | None:
    aired = _aired(eps)
    return max(aired, key=lambda e: (e["season"], e["number"])) if aired else None


# =============================================================
# ➕ FOLLOW / UNFOLLOW
# =============================================================
def follow(tvmaze_show_data: dict, quality: str, mode: str, chat_id: int | None) -> tuple[dict, str]:
    """mode: "n" = only episodes airing from now on,
             "b" = also grab already-aired episodes of the current season."""
    state = load_state()
    tid = tvmaze_show_data["id"]
    eps = tvmaze_episodes(tid)
    last = _last_aired(eps)
    nxt = _next_ep(eps)
    if mode == "b" and last:
        start = [last["season"], 1]
    elif nxt:
        start = [nxt["season"], nxt["number"]]
    elif last:
        start = [last["season"], last["number"] + 1]
    else:
        start = [1, 1]

    existing = find_by_tvmaze(state, tid) or find_by_name(state, tvmaze_show_data.get("name", ""))
    if existing:
        existing.update(tvmaze_id=tid, quality=quality, paused=False, id=str(tid),
                        name=tvmaze_show_data.get("name") or existing["name"])
        if mode == "b" or not existing.get("from"):
            existing["from"] = start
        show, msg = existing, "Updated"
    else:
        show = {"id": str(tid), "tvmaze_id": tid, "name": tvmaze_show_data.get("name") or "?",
                "quality": quality, "from": start, "got": [], "tries": {}, "gave_up": [],
                "paused": False, "added_at": int(time.time())}
        state["shows"].append(show)
        msg = "Following"
    state["declined"] = [d for d in state["declined"] if str(d) != str(tid)]
    if chat_id:
        state["chat_id"] = chat_id
    state["shows"].sort(key=lambda s: s["name"].lower())
    save_state(state)
    return show, msg


def unfollow(show_id: str) -> bool:
    state = load_state()
    before = len(state["shows"])
    state["shows"] = [s for s in state["shows"] if s["id"] != str(show_id)]
    save_state(state)
    return len(state["shows"]) != before


# =============================================================
# 🔎 EPISODE GRABBING
# =============================================================
def _search_title(name: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (name or "").replace("'", ""))).strip()


def drop_too_early(results: list[dict], airstamp: str) -> list[dict]:
    """Without the releases uploaded before the episode can have existed. On 2026-12-25 the pick with the most
    seeders was a virus uploaded three days before the episode aired. No upload date or air time: kept."""
    aired = _ts(airstamp or "")
    if not aired:
        return results
    first = aired - EARLY_HOURS * 3600
    return [r for r in results if not r.get("published") or float(r["published"]) >= first]


async def _grab_episode(show: dict, season: int, number: int, airstamp: str = "") -> dict | None:
    """Search Jackett for one episode and send the best hit to qBittorrent.
    Returns the chosen result dict, or None if nothing suitable was found."""
    title = _search_title(show["name"])
    key = _ep_key(season, number)
    search = torrent.JackettSearch([f"{title} {key.upper()}"], must_words=torrent._normalize_words(title))
    search.start()
    await search.wait(torrent.SEARCH_TIMEOUT + 5)
    search.stop()
    parsed = {"title": title, "season": season, "episode": number,
              "quality": show.get("quality") or "any"}
    results = torrent._filter_and_sort(search.results_so_far(), parsed, min_seeders=MIN_SEEDERS)
    found = len(results)
    results = drop_too_early(results, airstamp)
    if len(results) < found:
        print(f"[watch] {show['name']} {key.upper()}: {found - len(results)} release(s) uploaded before it aired, left out")
    if not results:
        return None
    results = rank_for_follow(results, show.get("quality") or "any")
    # Try the top few in order until qBittorrent confirms one.
    for best in results[:3]:
        res = await torrent.qbit_add_verified_async(best, save_path=torrent.QBIT_SHOWS_PATH)
        if res.get("ok"):
            return best
        print(f"[watch] {show['name']} {key.upper()}: add not confirmed: {res.get('error')}")
    return None


def rank_for_follow(results: list[dict], quality: str) -> list[dict]:
    """Best first: the exact quality asked for (a 1080p follow shouldn't grab a 20 GB 2160p file
    just because it has more seeders), then public trackers before private ones (PrivIndex is
    the fallback when no public release has that quality), then seeders.

    When the pick is a normal (not freeleech) private release, freeleech private releases of the
    same quality move ahead of it: they don't count against your ratio. Only the same quality,
    so freeleech never picks a worse (or bigger) file than the normal choice would have been."""
    want = QUALITY_RANK.get(quality or "any", 0)
    ranked = sorted(results, key=lambda r: (
        bool(want) and torrent._quality_rank_from_title(r.get("title", "")) != want,
        PREFER_PUBLIC and bool(r.get("private")),
        -int(r.get("seeders", 0) or 0)))
    if not (PREFER_FREELEECH and ranked):
        return ranked
    top = ranked[0]
    if not top.get("private") or torrent.is_freeleech(top):
        return ranked
    q = torrent._quality_rank_from_title(top.get("title", ""))
    free = [r for r in ranked if r.get("private") and torrent.is_freeleech(r)
            and torrent._quality_rank_from_title(r.get("title", "")) == q]
    return free + [r for r in ranked if not any(r is f for f in free)]


def _wanted(show: dict, eps: list[dict]) -> list[dict]:
    start = tuple(show.get("from") or (1, 1))
    have = set(show.get("got") or []) | set(show.get("gave_up") or [])
    out = [e for e in _aired(eps, GRACE_MINUTES)
           if (e["season"], e["number"]) >= start and _ep_key(e["season"], e["number"]) not in have]
    return sorted(out, key=lambda e: (e["season"], e["number"]))


async def check_show(show: dict, limit: int | None = None) -> dict:
    """Process one show (mutates `show`). Returns {"grabbed": [...], "gave_up": [...], "error": str}."""
    out = {"grabbed": [], "gave_up": [], "error": ""}
    if not show.get("tvmaze_id"):
        try:
            hits = await asyncio.to_thread(torrent.tvmaze_find_shows, show["name"])
        except Exception as e:
            out["error"] = f"TVmaze lookup failed: {e}"
            return out
        if not hits:
            out["error"] = "not found on TVmaze"
            return out
        show["tvmaze_id"] = hits[0]["id"]
    try:
        eps = await asyncio.to_thread(tvmaze_episodes, show["tvmaze_id"])
    except Exception as e:
        out["error"] = f"TVmaze episodes failed: {e}"
        return out
    if not show.get("from"):
        nxt, last = _next_ep(eps), _last_aired(eps)
        show["from"] = ([nxt["season"], nxt["number"]] if nxt
                        else [last["season"], last["number"] + 1] if last else [1, 1])

    for e in _wanted(show, eps)[:(PER_SHOW_PER_POLL if limit is None else limit)]:
        key = _ep_key(e["season"], e["number"])
        try:
            best = await _grab_episode(show, e["season"], e["number"], e.get("airstamp") or "")
        except Exception as ex:
            out["error"] = f"{key.upper()}: {ex}"
            best = None
        if best:
            show["got"].append(key)
            show["tries"].pop(key, None)
            out["grabbed"].append({"key": key, "title": best.get("title", ""),
                                   "seeders": best.get("seeders", 0), "name": e.get("name", ""),
                                   "source": torrent.source_name(best)})
        else:
            show["tries"][key] = int(show["tries"].get(key, 0)) + 1
            if show["tries"][key] >= MAX_TRIES:
                show["gave_up"].append(key)
                show["tries"].pop(key, None)
                out["gave_up"].append(key)
    show["got"] = show["got"][-1000:]
    return out


# ---- catch-up: download everything aired (+ optionally follow) -------------
CATCHUP_EP_FALLBACK_MAX = int(_env("CATCHUP_EP_FALLBACK_MAX", "30"))   # per season with no pack


def plan_catchup(eps: list[dict]) -> dict:
    """{"packs": [season,...] (fully aired seasons), "current": season|None,
        "current_eps": [ep,...] (aired eps of the airing season), "total": n}"""
    aired = _aired(eps)
    if not aired:
        return {"packs": [], "current": None, "current_eps": [], "total": 0}
    by_season: dict[int, list[dict]] = {}
    for e in eps:
        by_season.setdefault(e["season"], []).append(e)
    aired_keys = {(e["season"], e["number"]) for e in aired}
    packs, current, current_eps = [], None, []
    for sn in sorted(by_season):
        season_eps = by_season[sn]
        aired_here = [e for e in season_eps if (e["season"], e["number"]) in aired_keys]
        if not aired_here:
            continue
        if len(aired_here) == len(season_eps):
            packs.append(sn)
        else:
            current, current_eps = sn, sorted(aired_here, key=lambda e: e["number"])
    return {"packs": packs, "current": current, "current_eps": current_eps,
            "total": sum(len([e for e in by_season[s] if (e["season"], e["number"]) in aired_keys])
                         for s in by_season)}


async def _grab_season_pack(name: str, season: int, quality: str) -> dict | None:
    title = _search_title(name)
    search = torrent.JackettSearch([f"{title} S{season:02d}", f"{title} Season {season}"],
                                   must_words=torrent._normalize_words(title))
    search.start()
    await search.wait(torrent.SEARCH_TIMEOUT + 5)
    search.stop()
    parsed = {"title": title, "season": season, "season_pack": True, "quality": quality or "any"}
    results = torrent._filter_and_sort(search.results_so_far(), parsed, min_seeders=1)
    # exact single-season packs only (a multi-season pack would duplicate other seasons)
    results = [r for r in results if torrent.season_pack_kind(r.get("title", ""), season) == 3]
    results = rank_for_follow(results, quality or "any")
    for best in results[:3]:
        res = await torrent.qbit_add_verified_async(best, save_path=torrent.QBIT_SHOWS_PATH)
        if res.get("ok"):
            return dict(best, _dup=res.get("duplicate"))
        print(f"[catchup] {name} S{season:02d} pack not confirmed: {res.get('error')}")
    return None


def _catchup_text(name: str, quality: str, items: list[dict], follow_note: str, done: bool) -> str:
    icon = {"wait": "▫️", "run": "⏳", "ok": "✅", "dup": "ℹ️", "miss": "❌", "eps": "🧩"}
    lines = [f"📦 <b>{'Downloaded' if done else 'Downloading'} all aired: {html.escape(name)}</b>",
             f"<i>{html.escape(quality)} · season packs for finished seasons, single episodes "
             f"for the one still airing</i>", ""]
    for it in items:
        extra = f" — <i>{html.escape(it['note'], quote=False)}</i>" if it.get("note") else ""
        lines.append(f"{icon[it['st']]} <b>{html.escape(it['label'])}</b>{extra}")
    if follow_note:
        lines += ["", follow_note]
    if done:
        ok = sum(1 for it in items if it["st"] in ("ok", "dup", "eps"))
        lines += ["", f"<b>{ok}/{len(items)}</b> part(s) in qBittorrent · /downloads for progress"]
    return "\n".join(lines)


async def catch_up(bot, chat_id: int, tid: int, quality: str, do_follow: bool) -> None:
    """Download every aired episode of a show in as few torrents as possible
    and (optionally) follow it for future episodes. One live progress message."""
    try:
        await _catch_up(bot, chat_id, tid, quality, do_follow)
    except Exception as e:
        print(f"[catchup] crashed: {e!r}")
        torrent._report_bg("download-all", e, None, bot)
        try:
            await bot.send_message(chat_id, f"❌ Download-all failed: <code>{html.escape(str(e)[:200])}</code>\n"
                                            "Details in /fix.", parse_mode="HTML")
        except TelegramError:
            pass


async def _catch_up(bot, chat_id: int, tid: int, quality: str, do_follow: bool) -> None:
    show_info = await asyncio.to_thread(tvmaze_show, tid)
    eps = await asyncio.to_thread(tvmaze_episodes, tid, True)
    name = show_info.get("name") or "?"
    plan = plan_catchup(eps)
    items = [{"key": ("pack", sn), "label": f"Season {sn} pack", "st": "wait"} for sn in plan["packs"]]
    if plan["current"] is not None:
        n = len(plan["current_eps"])
        items.append({"key": ("cur", plan["current"]),
                      "label": f"Season {plan['current']} — {n} aired episode{'s' if n != 1 else ''}",
                      "st": "wait"})
    if not items:
        await bot.send_message(chat_id, f"ℹ️ Nothing has aired yet for <b>{html.escape(name)}</b>.",
                               parse_mode="HTML")
        return
    follow_note = ""
    show = None
    if do_follow:
        show, verb = follow(show_info, quality, "n", chat_id)
        if plan["current"] is not None:
            # the poller owns the airing season from E01 so nothing is missed
            state = load_state()
            s = find_show(state, show["id"])
            s["from"] = [plan["current"], 1]
            save_state(state)
            show = s
        nxt = _next_ep(eps)
        follow_note = (f"🔔 <b>{verb}</b> — new episodes download automatically"
                       + (f" (next: {_ep_label(_ep_key(nxt['season'], nxt['number']))} "
                          f"{_when(nxt['airstamp'])})" if nxt else "") + ".")
    msg = await bot.send_message(chat_id, _catchup_text(name, quality, items, follow_note, False),
                                 parse_mode="HTML")

    async def redraw(done=False):
        try:
            await msg.edit_text(_catchup_text(name, quality, items, follow_note, done), parse_mode="HTML")
        except TelegramError:
            pass

    got_keys: list[str] = []
    retry_seasons: list[int] = []
    async with _POLL_LOCK:      # don't race the 30-min poller
        await asyncio.to_thread(torrent.refresh_configured_indexers)
        for it in items:
            it["st"] = "run"
            await redraw()
            kind, sn = it["key"]
            try:
                if kind == "pack":
                    got = await _grab_season_pack(name, sn, quality)
                    if got:
                        got_keys.extend(_ep_key(e["season"], e["number"]) for e in eps if e["season"] == sn)
                        it["st"] = "dup" if got.get("_dup") else "ok"
                        it["note"] = ("already in qBittorrent · " if got.get("_dup") else "") + \
                            f"{torrent._human_size(got.get('size', 0))} · 🌱 {got.get('seeders', 0)}" + \
                            (f" · 🔐 {torrent.source_name(got)}" if torrent.source_name(got) else "")
                        continue
                    # no pack → fall back to single episodes of that season
                    season_eps = [e for e in _aired(eps) if e["season"] == sn][:CATCHUP_EP_FALLBACK_MAX]
                    it["note"] = f"no pack — fetching {len(season_eps)} episodes one by one"
                    await redraw()
                    tmp = {"name": name, "quality": quality}
                    okc = 0
                    for e in season_eps:
                        if await _grab_episode(tmp, e["season"], e["number"], e.get("airstamp") or ""):
                            okc += 1
                            got_keys.append(_ep_key(e["season"], e["number"]))
                    if okc < len([e for e in _aired(eps) if e["season"] == sn]):
                        retry_seasons.append(sn)
                    it["st"] = "eps" if okc else "miss"
                    it["note"] = f"no pack · {okc}/{len(season_eps)} episodes added"
                else:
                    if show is not None:
                        res = await check_show(show, limit=CATCHUP_EP_FALLBACK_MAX)
                        state = load_state()
                        s = find_show(state, show["id"])
                        if s:
                            for k in ("tvmaze_id", "from", "got", "tries", "gave_up"):
                                s[k] = show[k]
                            save_state(state)
                        okc = len(res["grabbed"])
                    else:
                        tmp = {"name": name, "quality": quality}
                        okc = 0
                        for e in plan["current_eps"]:
                            if await _grab_episode(tmp, e["season"], e["number"], e.get("airstamp") or ""):
                                okc += 1
                    total = len(plan["current_eps"])
                    it["st"] = "ok" if okc == total else ("eps" if okc else "miss")
                    it["note"] = f"{okc}/{total} episodes added" + \
                        (" — I will keep retrying the rest" if do_follow and okc < total else "")
            except Exception as e:
                print(f"[catchup] {name} {it['label']}: {e!r}")
                torrent._report_bg(f"download-all {name}", e, None, bot)
                it["st"], it["note"] = "miss", f"error: {e}"[:120]
                if kind == "pack":
                    retry_seasons.append(sn)
        if do_follow and show is not None and retry_seasons:
            # Anything that couldn't be fetched now is left to the follower:
            # start it at the earliest incomplete season and mark everything
            # already grabbed as done, so the 30-min poll retries only the gaps.
            state = load_state()
            s = find_show(state, show["id"])
            if s:
                first = min(retry_seasons)
                if tuple(s.get("from") or (99, 99)) > (first, 1):
                    s["from"] = [first, 1]
                s["got"] = list(dict.fromkeys((s.get("got") or []) + got_keys))[-1000:]
                save_state(state)
            for it in items:
                if it["key"][0] == "pack" and it["key"][1] in retry_seasons and it["st"] in ("miss", "eps"):
                    it["note"] = (it.get("note") or "") + " — I will keep retrying the missing episodes"
    await redraw(done=True)


# ---- optional RSS source -------------------------------------------------
def _fetch_rss_items(url: str) -> list[dict]:
    req = urllib.request.Request(url, headers={"User-Agent": "DevOpsBot/2.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        root = ET.fromstring(resp.read())
    items = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        enc = item.find("enclosure")
        if enc is not None and enc.get("url"):
            link = link if link.startswith("magnet:") else enc.get("url")
        guid = (item.findtext("guid") or "").strip() or link or title
        if title and link:
            items.append({"title": title, "link": link, "guid": guid})
    return items


def _rss_quality_ok(quality: str, title: str) -> bool:
    """An RSS item fits a followed show's quality only when it IS that quality ("any" takes
    everything). The Jackett pass (rank_for_follow) already puts the exact quality first, so a
    1080p follow doesn't grab a 20 GB 2160p file; RSS used to take any higher quality. RSS sees
    one item at a time and can't rank, so it skips the rest: the Jackett pass still finds the
    episode, and falls back to another quality there when that's all there is."""
    want = QUALITY_RANK.get(quality or "any", 0)
    return not want or torrent._quality_rank_from_title(title) == want


async def _rss_pass(state: dict) -> list[dict]:
    if not RSS_FEED_URL:
        return []
    try:
        items = await asyncio.to_thread(_fetch_rss_items, RSS_FEED_URL)
    except Exception as e:
        print(f"[watch] RSS fetch failed: {e}")
        return []
    seen = _load_json(WATCHLIST_SEEN_FILE, {"seen": []})
    # Ordered oldest → newest (a dict keeps insertion order), so the trim below drops the
    # oldest guids. A plain set trimmed with [-3000:] dropped random ones instead.
    seen_order = dict.fromkeys(g for g in (seen.get("seen") or []) if isinstance(g, str))
    grabbed = []
    for it in items:
        if it["guid"] in seen_order:
            continue
        m = SE_RE.search(it["title"])
        if not m:
            continue
        key = _ep_key(int(m.group(1)), int(m.group(2)))
        words = set(torrent._normalize_words(it["title"]))
        for show in state["shows"]:
            if show.get("paused") or key in show["got"]:
                continue
            sw = torrent._normalize_words(_search_title(show["name"]))
            if not sw or not all(w in words for w in sw):
                continue
            if not _rss_quality_ok(show["quality"], it["title"]):
                continue
            start = tuple(show.get("from") or (1, 1))
            if (int(m.group(1)), int(m.group(2))) < start:
                continue
            try:
                lnk = it["link"]
                res = await torrent.qbit_add_verified_async(
                    {"magnet": lnk if lnk.startswith("magnet:") else "",
                     "link": "" if lnk.startswith("magnet:") else lnk,
                     "title": it.get("title") or ""},
                    save_path=torrent.QBIT_SHOWS_PATH)
                if not res.get("ok"):
                    print(f"[watch] RSS add not confirmed: {res.get('error')}")
                    continue
            except Exception as e:
                print(f"[watch] RSS add failed: {e}")
                continue
            show["got"].append(key)
            show["tries"].pop(key, None)
            grabbed.append({"show": show["name"], "key": key, "title": it["title"], "src": "RSS"})
            break
        seen_order[it["guid"]] = None
    seen["seen"] = list(seen_order)[-3000:]
    _save_json(WATCHLIST_SEEN_FILE, seen)
    return grabbed


_POLL_LOCK = asyncio.Lock()


async def poll_all(only_id: str | None = None) -> dict:
    """Run one check over all (or one) followed shows."""
    if not torrent.downloads_ready():
        return {"ok": False, "error": "qBittorrent is not configured", "grabbed": [], "gave_up": []}
    if _POLL_LOCK.locked():
        return {"ok": False, "error": "a check is already running", "grabbed": [], "gave_up": []}
    async with _POLL_LOCK:
        await asyncio.to_thread(torrent.refresh_configured_indexers)
        state = load_state()
        grabbed, gave_up, errors = [], [], []
        grabbed += await _rss_pass(state) if only_id is None else []
        for show in state["shows"]:
            if (only_id and show["id"] != only_id) or (show.get("paused") and not only_id):
                continue
            res = await check_show(show)
            grabbed += [dict(g, show=show["name"], src="Jackett") for g in res["grabbed"]]
            gave_up += [{"show": show["name"], "key": k} for k in res["gave_up"]]
            if res["error"]:
                errors.append(f"{show['name']}: {res['error']}")
        # Re-load + merge so edits made while we were searching aren't lost.
        fresh = load_state()
        by_id = {s["id"]: s for s in state["shows"]}
        for s in fresh["shows"]:
            src = by_id.get(s["id"])
            if src:
                for k in ("tvmaze_id", "from", "got", "tries", "gave_up"):
                    s[k] = src[k]
        save_state(fresh)
        return {"ok": True, "error": "; ".join(errors), "grabbed": grabbed, "gave_up": gave_up,
                "count": len(state["shows"]), "ts": datetime.now().strftime("%H:%M")}


def _poll_summary(res: dict, verbose: bool) -> str:
    if not res.get("ok"):
        return f"❌ {html.escape(res.get('error') or 'failed')}"
    lines = []
    for g in res["grabbed"]:
        ep = f" — <i>{html.escape(g['name'])}</i>" if g.get("name") else ""
        lines.append(f"📥 <b>{html.escape(g['show'])}</b> {_ep_label(g['key'])}{ep}\n"
                     f"   <code>{html.escape(g['title'][:80])}</code>"
                     + (f" · 🌱{g['seeders']}" if g.get("seeders") else "")
                     + (" · RSS" if g.get("src") == "RSS" else "")
                     + (f" · 🔐 <b><u>{html.escape(g['source'])}</u></b>" if g.get("source") else ""))
    for g in res["gave_up"]:
        lines.append(f"🫥 <b>{html.escape(g['show'])}</b> {_ep_label(g['key'])} — not found after "
                     f"{MAX_TRIES} checks, gave up (try /dl manually)")
    if verbose:
        if not lines:
            lines.append("✅ Checked — nothing new to grab right now.")
        if res.get("error"):
            lines.append(f"<i>⚠️ {html.escape(res['error'][:300])}</i>")
    return "\n".join(lines)


async def poll_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        res = await poll_all()
    except Exception as e:
        print(f"[watch] poll job crashed: {e!r}")
        torrent._report_bg("followed-shows poll", e, context)
        return
    if res.get("grabbed") or res.get("gave_up"):
        chat = load_state().get("chat_id") or ALLOWED_USER_ID
        if _alert_log:
            _alert_log.note('watch', _poll_summary(res, verbose=False))
        if chat:
            try:
                await context.bot.send_message(
                    chat, "🔭 <b>Followed shows</b>\n\n" + _poll_summary(res, verbose=False),
                    parse_mode="HTML", disable_web_page_preview=True)
            except TelegramError as e:
                print(f"[watch] notify failed: {e}")


# =============================================================
# 🎨 UI
# =============================================================
async def _edit_or_send(query, target, text: str, kb) -> None:
    if query is not None:
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb,
                                          disable_web_page_preview=True)
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
        except TelegramError:
            pass
        target = query.message
    await target.reply_text(text, parse_mode="HTML", reply_markup=kb,
                            disable_web_page_preview=True)


def _show_line(s: dict) -> str:
    icon = "⏸" if s.get("paused") else "🟢"
    nxt_txt = ""
    if s.get("tvmaze_id"):
        hit = _EP_CACHE.get(int(s["tvmaze_id"]))
        if hit:
            nxt = _next_ep(hit[1])
            nxt_txt = (f" · next {_ep_label(_ep_key(nxt['season'], nxt['number']))} {_when(nxt['airstamp'])}"
                       if nxt else " · no upcoming episode")
    last = _ep_label(s["got"][-1]) if s.get("got") else "—"
    pending = len(s.get("tries") or {})
    pend_txt = f" · ⏳ {pending} searching" if pending else ""
    return (f"{icon} <b>{html.escape(s['name'])}</b> · {html.escape(s['quality'])}\n"
            f"   last grabbed {last}{nxt_txt}{pend_txt}")


async def _warm_cache(shows: list[dict]) -> None:
    async def one(s):
        try:
            await asyncio.to_thread(tvmaze_episodes, s["tvmaze_id"])
        except Exception:
            pass
    await asyncio.gather(*(one(s) for s in shows if s.get("tvmaze_id")))


async def show_list(target=None, query=None) -> None:
    state = load_state()
    shows = state["shows"]
    await _warm_cache(shows)
    lines = [f"🔭 <b>Followed shows</b> ({len(shows)})",
             f"<i>Auto-check every {POLL_MINUTES} min · new episodes → "
             + ("the offsite box" if torrent.offsite_adds_on() else "qBittorrent")
             + (" · + RSS feed" if RSS_FEED_URL else "") + "</i>", ""]
    if not shows:
        lines.append("<i>You're not following any show yet.</i>")
        lines.append("Use <code>/follow ted lasso</code>, or download a show with /dl "
                     "and I'll offer to follow it.")
    for s in shows[:25]:
        lines.append(_show_line(s))
    rows = []
    for s in shows[:20]:
        rows.append([InlineKeyboardButton(f"{'⏸' if s.get('paused') else '📺'} {s['name'][:40]}",
                                          callback_data=f"w:s:{s['id']}")])
    rows.append([InlineKeyboardButton("🔄 Check all now", callback_data="w:c:*"),
                 InlineKeyboardButton("➕ Follow a show", callback_data="w:h")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="nav:back"),
                 InlineKeyboardButton("🏠 Menu", callback_data="nav:home")])
    await _edit_or_send(query, target, "\n".join(lines), InlineKeyboardMarkup(rows))


async def show_detail(query, show_id: str, note: str = "") -> None:
    state = load_state()
    s = find_show(state, show_id)
    if not s:
        await show_list(query=query)
        return
    lines = [f"📺 <b>{html.escape(s['name'])}</b>"]
    if s.get("tvmaze_id"):
        try:
            info = await asyncio.to_thread(tvmaze_show, s["tvmaze_id"])
            eps = await asyncio.to_thread(tvmaze_episodes, s["tvmaze_id"])
            net = (info.get("network") or info.get("webChannel") or {}).get("name") or ""
            lines.append(f"<i>{html.escape(info.get('status') or '?')}"
                         + (f" · {html.escape(net)}" if net else "") + "</i>")
            nxt = _next_ep(eps)
            if nxt:
                lines.append(f"🗓 Next: <b>{_ep_label(_ep_key(nxt['season'], nxt['number']))}</b> "
                             f"{_when(nxt['airstamp'])}" + (f" — {html.escape(nxt['name'])}" if nxt['name'] else ""))
            elif info.get("status") == "Ended":
                lines.append("🏁 Show has ended — nothing more to follow.")
            wanted = _wanted(s, eps)
            if wanted:
                lines.append("⏳ Waiting for: " + ", ".join(
                    _ep_label(_ep_key(e["season"], e["number"])) for e in wanted[:8]))
        except Exception as e:
            lines.append(f"<i>⚠️ TVmaze: {html.escape(str(e)[:80])}</i>")
    start = s.get("from") or [1, 1]
    lines.append(f"🎞 Quality: <b>{html.escape(s['quality'])}</b> · min seeders {MIN_SEEDERS}")
    lines.append(f"▶️ Wants episodes from <b>{_ep_label(_ep_key(*start))}</b> on")
    if s.get("got"):
        lines.append("📥 Grabbed: " + ", ".join(_ep_label(k) for k in s["got"][-8:]))
    if s.get("gave_up"):
        lines.append("🫥 Gave up: " + ", ".join(_ep_label(k) for k in s["gave_up"][-5:]))
    if s.get("paused"):
        lines.append("⏸ <b>Paused</b> — not auto-downloading.")
    if note:
        lines += ["", note]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔎 Check now", callback_data=f"w:c:{s['id']}"),
         InlineKeyboardButton(f"🎞 {s['quality']} ⟳", callback_data=f"w:q:{s['id']}")],
        [InlineKeyboardButton("▶️ Resume" if s.get("paused") else "⏸ Pause", callback_data=f"w:p:{s['id']}"),
         InlineKeyboardButton("❌ Unfollow", callback_data=f"w:u:{s['id']}")],
        [InlineKeyboardButton("⬅️ Followed shows", callback_data="w:l")],
    ])
    await _edit_or_send(query, None, "\n".join(lines), kb)


def _follow_card(info: dict, quality: str, header: str = "") -> tuple[str, InlineKeyboardMarkup]:
    tid = info["id"]
    eps = _EP_CACHE.get(int(tid), (0, []))[1]
    last, nxt = _last_aired(eps), _next_ep(eps)
    lines = []
    if header:
        lines += [header, ""]
    lines.append(f"📺 <b>{html.escape(torrent._show_label(info))}</b>")
    lines.append(f"<i>Status: {html.escape(info.get('status') or '?')}</i>")
    if last:
        lines.append(f"Latest aired: <b>{_ep_label(_ep_key(last['season'], last['number']))}</b> "
                     f"({_when(last['airstamp'])})")
    if nxt:
        lines.append(f"Next: <b>{_ep_label(_ep_key(nxt['season'], nxt['number']))}</b> "
                     f"{_when(nxt['airstamp'])}")
    lines.append("")
    lines.append(f"Follow to auto-download new episodes in <b>{html.escape(quality)}</b>?")
    plan = plan_catchup(eps)
    n_all = plan["total"]
    rows = []
    if n_all:
        rows.append([InlineKeyboardButton(f"📦🔔 Download all {n_all} aired eps + follow",
                                          callback_data=f"w:A:{tid}:{quality}:f")])
    rows.append([InlineKeyboardButton("🔔 Follow — new episodes only", callback_data=f"w:f:{tid}:n:{quality}")])
    if last and nxt and last["season"] == nxt["season"]:
        n = sum(1 for e in _aired(eps) if e["season"] == last["season"])
        rows.append([InlineKeyboardButton(f"🔔 Follow + grab aired S{last['season']:02d} ({n} eps)",
                                          callback_data=f"w:f:{tid}:b:{quality}")])
    rows.append([InlineKeyboardButton(f"🎞 Quality: {quality} ⟳", callback_data=f"w:Q:{tid}:{quality}"),
                 InlineKeyboardButton("🙅 No thanks", callback_data=f"w:x:{tid}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


# =============================================================
# 💡 SUGGEST AFTER /dl
# =============================================================
async def suggest_after_download(context, chat_id: int, info: dict) -> None:
    """torrent2 hook: offer to follow a show that's still airing."""
    state = load_state()
    tid = info.get("tvmaze_id")
    try:
        if not tid:
            hits = await asyncio.to_thread(torrent.tvmaze_find_shows, info.get("title") or "")
            if not hits:
                return
            tid = hits[0]["id"]
        if find_by_tvmaze(state, tid) or str(tid) in {str(d) for d in state["declined"]}:
            return
        show = await asyncio.to_thread(tvmaze_show, tid)
        if show.get("status") not in ACTIVE_STATUSES:
            return
        await asyncio.to_thread(tvmaze_episodes, tid)
    except Exception as e:
        print(f"[watch] suggestion lookup failed: {e!r}")
        return
    q = info.get("quality") or DEFAULT_QUALITY
    q = q if q in QUALITIES else DEFAULT_QUALITY
    text, kb = _follow_card(show, q, header="💡 <b>This show is still airing.</b>")
    await context.bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb,
                                   disable_web_page_preview=True)


# =============================================================
# 🎛 COMMANDS + CALLBACKS
# =============================================================
async def follow_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = " ".join(context.args).strip()
    if not args:
        await update.message.reply_text(
            "Usage: <code>/follow &lt;show&gt; [720p|1080p|2160p|any]</code>\n"
            "e.g. <code>/follow ted lasso</code>", parse_mode="HTML")
        return
    quality = DEFAULT_QUALITY
    m = re.search(r"\b(2160p|4k|1080p|720p|any)\b", args, re.IGNORECASE)
    if m:
        quality = "2160p" if m.group(1).lower() == "4k" else m.group(1).lower()
        args = (args[:m.start()] + args[m.end():]).strip()
    msg = await update.message.reply_text(f"🔎 Looking up <b>{html.escape(args)}</b> on TVmaze…",
                                          parse_mode="HTML")
    try:
        hits = await asyncio.to_thread(torrent.tvmaze_find_shows, args)
    except Exception as e:
        await msg.edit_text(f"❌ TVmaze lookup failed: <code>{html.escape(str(e))}</code>", parse_mode="HTML")
        return
    if not hits:
        await msg.edit_text(f"❌ No show called <b>{html.escape(args)}</b> on TVmaze.", parse_mode="HTML")
        return
    if len(hits) > 1:
        rows = [[InlineKeyboardButton(f"📺 {torrent._show_label(h)}"[:60],
                                      callback_data=f"w:Q:{h['id']}:{quality}:pick")] for h in hits]
        await msg.edit_text("🤔 Several shows match — which one?", reply_markup=InlineKeyboardMarkup(rows))
        return
    show = await asyncio.to_thread(tvmaze_show, hits[0]["id"])
    await asyncio.to_thread(tvmaze_episodes, show["id"])
    text, kb = _follow_card(show, quality)
    await msg.edit_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def unfollow_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    key = " ".join(context.args).strip()
    s = find_by_name(load_state(), key) if key else None
    if not s:
        await update.message.reply_text("Usage: <code>/unfollow &lt;show name&gt;</code> "
                                        "(or open /watchlist)", parse_mode="HTML")
        return
    unfollow(s["id"])
    await update.message.reply_text(f"✅ Unfollowed <b>{html.escape(s['name'])}</b>", parse_mode="HTML")


async def watchlist_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_list(target=update.message)


async def checknow_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("🔄 Checking followed shows…")
    res = await poll_all()
    await msg.edit_text("🔭 <b>Followed shows</b>\n\n" + _poll_summary(res, verbose=True),
                        parse_mode="HTML", disable_web_page_preview=True)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        await query.answer()
    except TelegramError:
        pass
    parts = (query.data or "").split(":")
    act = parts[1] if len(parts) > 1 else ""
    chat_id = query.message.chat_id if query.message else None
    if chat_id:
        st = load_state()
        if st.get("chat_id") != chat_id:
            st["chat_id"] = chat_id
            save_state(st)

    if act == "l":
        await show_list(query=query)
    elif act == "h":
        await _edit_or_send(query, None,
                            "➕ <b>Follow a show</b>\n\nSend <code>/follow show name</code> "
                            "(optionally add 720p / 1080p / 2160p).\n\nOr download a show with "
                            "<code>/dl</code> — if it's still airing I'll offer to follow it.",
                            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Followed shows",
                                                                        callback_data="w:l")]]))
    elif act == "s" and len(parts) > 2:
        await show_detail(query, parts[2])
    elif act == "c" and len(parts) > 2:
        sid = None if parts[2] == "*" else parts[2]
        try:
            await query.edit_message_reply_markup(InlineKeyboardMarkup(
                [[InlineKeyboardButton("⏳ Checking… (this can take a minute)", callback_data="w:noop")]]))
        except TelegramError:
            pass
        res = await poll_all(only_id=sid)
        summary = _poll_summary(res, verbose=True)
        if sid:
            await show_detail(query, sid, note=summary)
        else:
            await _edit_or_send(query, None, "🔭 <b>Check finished</b>\n\n" + summary,
                                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Followed shows",
                                                                            callback_data="w:l")]]))
    elif act == "q" and len(parts) > 2:
        state = load_state()
        s = find_show(state, parts[2])
        if s:
            i = QUALITIES.index(s["quality"]) if s["quality"] in QUALITIES else -1
            s["quality"] = QUALITIES[(i + 1) % len(QUALITIES)]
            save_state(state)
        await show_detail(query, parts[2])
    elif act == "p" and len(parts) > 2:
        state = load_state()
        s = find_show(state, parts[2])
        if s:
            s["paused"] = not s.get("paused")
            save_state(state)
        await show_detail(query, parts[2])
    elif act == "u" and len(parts) > 2:
        s = find_show(load_state(), parts[2])
        name = s["name"] if s else "?"
        await _edit_or_send(query, None, f"❌ Stop following <b>{html.escape(name)}</b>?",
                            InlineKeyboardMarkup([[
                                InlineKeyboardButton("✅ Yes, unfollow", callback_data=f"w:U:{parts[2]}"),
                                InlineKeyboardButton("↩️ Keep", callback_data=f"w:s:{parts[2]}")]]))
    elif act == "U" and len(parts) > 2:
        unfollow(parts[2])
        await show_list(query=query)
    elif act == "Q" and len(parts) > 3:
        # quality cycle on a follow card (or pick from /follow disambiguation)
        tid, q = int(parts[2]), parts[3]
        if len(parts) < 5:  # cycle; ":pick" keeps it
            q = QUALITIES[(QUALITIES.index(q) + 1) % len(QUALITIES)] if q in QUALITIES else DEFAULT_QUALITY
        show = await asyncio.to_thread(tvmaze_show, tid)
        await asyncio.to_thread(tvmaze_episodes, tid)
        text, kb = _follow_card(show, q)
        await _edit_or_send(query, None, text, kb)
    elif act == "f" and len(parts) > 4:
        tid, mode, q = int(parts[2]), parts[3], parts[4]
        show_info = await asyncio.to_thread(tvmaze_show, tid)
        show, verb = follow(show_info, q, mode, chat_id)
        start = _ep_label(_ep_key(*show["from"]))
        await _edit_or_send(
            query, None,
            f"🔔 <b>{verb}: {html.escape(show['name'])}</b> ({html.escape(q)})\n"
            f"I'll grab episodes from <b>{start}</b> on, checking every {POLL_MINUTES} min.",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔎 Check now", callback_data=f"w:c:{show['id']}"),
                                   InlineKeyboardButton("🔭 Followed shows", callback_data="w:l")]]))
    elif act == "A" and len(parts) > 3:
        # w:A:<tid>:<quality>:<f|-> — download every aired episode (+ follow)
        tid, q = int(parts[2]), parts[3]
        do_follow = (parts[4] if len(parts) > 4 else "f") == "f"
        try:
            await query.edit_message_reply_markup(None)
        except TelegramError:
            pass
        context.application.create_task(catch_up(context.bot, chat_id, tid, q, do_follow))
    elif act == "x" and len(parts) > 2:
        state = load_state()
        if parts[2] not in {str(d) for d in state["declined"]}:
            state["declined"].append(parts[2])
            save_state(state)
        await _edit_or_send(query, None, "👌 OK — I won't suggest following this show again.\n"
                            "<i>(You can still /follow it any time.)</i>", None)


def register(app) -> None:
    """Call BEFORE gsbot2 adds its catch-all CallbackQueryHandler."""
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^w:"))
    app.add_handler(CommandHandler("follow", follow_cmd))
    app.add_handler(CommandHandler(["unfollow", "watchremove"], unfollow_cmd))
    app.add_handler(CommandHandler("watchlist", watchlist_cmd))
    app.add_handler(CommandHandler(["checknow", "watchrefresh"], checknow_cmd))
    app.add_handler(CommandHandler("watchadd", follow_cmd))
    torrent.CATCHUP_HOOK = catch_up
    if suggest_after_download not in torrent.ON_SHOW_DOWNLOADED:
        torrent.ON_SHOW_DOWNLOADED.append(suggest_after_download)
    if app.job_queue:
        app.job_queue.run_repeating(poll_job, interval=POLL_MINUTES * 60, first=90,
                                    name="watchlist_poll")
    print(f"✅ Watchlist registered  (poll every {POLL_MINUTES} min, "
          f"{len(load_state()['shows'])} show(s), RSS={'on' if RSS_FEED_URL else 'off'})")
