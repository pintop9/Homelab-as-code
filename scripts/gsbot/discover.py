"""
🎬 discover.py — pick a genre, get good movies/shows you don't have  (/discover)
=================================================================
  1. /discover → 🎬 Movie or 📺 Show → a genre (or 🎲 Surprise me)
  2. Real ratings from TMDb, two modes (a button on the results switches):
       🔥 New & trending (default): released in the last DISCOVER_RECENT_YEARS
          years, trending on TMDb this week first, then the best-rated recent ones
       🏆 All-time best: the best-rated titles ever, with lots of votes
     minus what's already in your library (/storage folders), already in
     qBittorrent, or suggested to you in the last 60 days.
  3. The local AI (local_ai.py) picks 5 with some variety and writes one line on
     why each is worth it. Without the AI, the first 5 are shown.
  4. Per title:  🤖 Get  → searches like /dl, then 🧠 AI pick chooses the best
                           release for your system and downloads it
                 🔎       → just the search results, you choose
     Shows get Season 1.

Without TMDB_API_KEY the AI suggests titles from its own knowledge instead
(less reliable: the search still checks they exist).

Env
  TMDB_API_KEY          TMDb key (the same one as in Kometa's config.yml)
  DISCOVER_MIN_VOTES_MOVIE / _TV   🏆 all-time: votes a title needs (default 2000 / 500)
  DISCOVER_RECENT_YEARS            🔥 new: how far back counts as new (default 3)
  DISCOVER_RECENT_VOTES_MOVIE / _TV   🔥 new: votes a title needs (default 200 / 80)
  DISCOVER_RECENT_MIN_RATING       🔥 new: lowest TMDb rating (default 6.5)
  VIDEO_PATHS           library folders (default /storage/movies,/storage/shows)

Callback prefix "ds:"
"""
from __future__ import annotations

import asyncio
import datetime
import html
import json
import os
import random
import re
import shlex
import time
import urllib.parse
import urllib.request

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

import local_ai
import torrent2


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


BOT_DIR = os.path.dirname(os.path.abspath(__file__))
OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
TMDB_KEY = _env("TMDB_API_KEY", "")
LIB_PATHS = [p.strip() for p in _env("VIDEO_PATHS", "/storage/movies,/storage/shows").split(",") if p.strip()]
MIN_VOTES = {"movie": int(_env("DISCOVER_MIN_VOTES_MOVIE", "2000")),
             "tv": int(_env("DISCOVER_MIN_VOTES_TV", "500"))}
RECENT_YEARS = max(1, int(_env("DISCOVER_RECENT_YEARS", "3") or "3"))
RECENT_VOTES = {"movie": int(_env("DISCOVER_RECENT_VOTES_MOVIE", "200") or "200"),
                "tv": int(_env("DISCOVER_RECENT_VOTES_TV", "80") or "80")}
RECENT_MIN_RATING = float(_env("DISCOVER_RECENT_MIN_RATING", "6.5") or "6.5")
MODES = {"new": "🔥 New & trending", "best": "🏆 All-time best"}
# talk, news, reality, soap, kids: not what /discover is for
TV_SKIP_GENRES = {10767, 10763, 10764, 10766, 10762}
HISTORY_FILE = os.path.join(BOT_DIR, "discover_history.json")
HISTORY_DAYS = 60
SHOW_N = 5

GENRES = {
    "movie": [("💥 Action", 28), ("🗺 Adventure", 12), ("🎨 Animation", 16), ("😂 Comedy", 35),
              ("🕵️ Crime", 80), ("📚 Documentary", 99), ("🎭 Drama", 18), ("👨‍👩‍👧 Family", 10751),
              ("🧙 Fantasy", 14), ("🏛 History", 36), ("👻 Horror", 27), ("🔍 Mystery", 9648),
              ("❤️ Romance", 10749), ("🚀 Sci-Fi", 878), ("🔪 Thriller", 53), ("🎖 War", 10752)],
    "tv": [("💥 Action & Adventure", 10759), ("🎨 Animation", 16), ("😂 Comedy", 35), ("🕵️ Crime", 80),
           ("📚 Documentary", 99), ("🎭 Drama", 18), ("👨‍👩‍👧 Family", 10751), ("🔍 Mystery", 9648),
           ("🚀 Sci-Fi & Fantasy", 10765), ("🎖 War & Politics", 10768), ("🤠 Western", 37)],
}
KIND_LABEL = {"movie": "🎬 Movies", "tv": "📺 Shows"}

PICK_SCHEMA = {
    "type": "object",
    "properties": {"picks": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "why": {"type": "string"}},
        "required": ["id", "why"], "additionalProperties": False}}},
    "required": ["picks"], "additionalProperties": False,
}
MEMORY_SCHEMA = {
    "type": "object",
    "properties": {"titles": {"type": "array", "items": {
        "type": "object",
        "properties": {"title": {"type": "string"}, "year": {"type": "integer"},
                       "why": {"type": "string"}},
        "required": ["title", "year", "why"], "additionalProperties": False}}},
    "required": ["titles"], "additionalProperties": False,
}


# =============================================================
# 📚 what you already have
# =============================================================
def _norm(title: str) -> str:
    t = re.sub(r"\(\d{4}\)|\[\d{4}\]", "", (title or "").lower())
    t = re.sub(r"^(the|a|an)\s+", "", t.strip())
    return re.sub(r"[^a-z0-9]", "", t)


def library_titles() -> set[str]:
    have = set()
    import media_host
    for root in LIB_PATHS:
        try:
            if media_host.remote():
                rc, listing = media_host.run(
                    f"find {shlex.quote(root)} -mindepth 1 -maxdepth 1 -printf '%f\\n'", 20)
                if rc == 0:
                    have.update(_norm(name) for name in listing.splitlines())
            else:
                for name in os.listdir(root):
                    have.add(_norm(name))
        except OSError:
            pass
    try:
        for t in torrent2.qbit_downloads(""):
            n = re.sub(r"[._]+", " ", t.get("name") or "")
            m = re.search(r"\b(19|20)\d{2}\b|\bS\d{1,2}", n, re.I)
            have.add(_norm(n[:m.start()] if m else n))
    except Exception:  # noqa: BLE001 — qBittorrent down: library folders still count
        pass
    have.discard("")
    return have


def _history() -> dict:
    try:
        with open(HISTORY_FILE) as f:
            h = json.load(f)
    except (OSError, ValueError):
        h = {}
    cutoff = time.time() - HISTORY_DAYS * 86400
    return {k: v for k, v in h.items() if v > cutoff}


def _remember(keys: list[str]) -> None:
    h = _history()
    now = time.time()
    h.update({k: now for k in keys})
    try:
        with open(f"{HISTORY_FILE}.tmp", "w") as f:
            json.dump(h, f)
        os.replace(f"{HISTORY_FILE}.tmp", HISTORY_FILE)   # whole file or the old one, never half
    except OSError:
        pass


# =============================================================
# ⭐ TMDb
# =============================================================
def _tmdb(path: str, **params) -> dict:
    headers = {"Accept": "application/json"}
    if len(TMDB_KEY) > 40:           # v4 read-access token
        headers["Authorization"] = f"Bearer {TMDB_KEY}"
    else:                            # v3 API key (what Kometa uses)
        params["api_key"] = TMDB_KEY
    url = f"https://api.themoviedb.org/3{path}?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())


def _item(kind: str, r: dict, trending: bool = False) -> dict:
    title = r.get("title") or r.get("name") or ""
    date = r.get("release_date") or r.get("first_air_date") or ""
    return {"key": f"{kind}:{r.get('id')}", "title": title,
            "year": int(date[:4]) if date[:4].isdigit() else None, "date": date[:10],
            "rating": round(float(r.get("vote_average") or 0), 1),
            "votes": int(r.get("vote_count") or 0),
            "overview": (r.get("overview") or "").strip(), "trending": trending}


def _best_candidates(kind: str, genre: int) -> list[dict]:
    """🏆 The best-rated titles ever in the genre (lots of votes)."""
    params = {"with_genres": genre, "sort_by": "vote_average.desc",
              "vote_count.gte": MIN_VOTES[kind], "include_adult": "false", "language": "en-US"}
    if genre != 16:
        params["without_genres"] = "16"            # keep anime out of Drama, Action…
    if kind == "tv":
        params["without_genres"] = ",".join(filter(None, [params.get("without_genres"), "10767", "10763"]))
    out = []
    for page in (1, 2, 3):
        data = _tmdb(f"/discover/{kind}", page=page, **params)
        out += [_item(kind, r) for r in data.get("results", [])]
        if page >= int(data.get("total_pages") or 1):
            break
    return out


def recent_cutoff(today: datetime.date | None = None) -> datetime.date:
    today = today or datetime.date.today()
    try:
        return today.replace(year=today.year - RECENT_YEARS)
    except ValueError:                               # 29 Feb
        return today.replace(year=today.year - RECENT_YEARS, day=28)


def keep_recent(kind: str, genre: int, r: dict, cutoff: str, today: str) -> bool:
    """A TMDb result (trending or discover) that fits 🔥 New & trending."""
    gids = set(r.get("genre_ids") or [])
    date = (r.get("release_date") or r.get("first_air_date") or "")[:10]
    if not date or not cutoff <= date <= today:
        return False                                 # too old, unreleased or undated
    if genre and genre not in gids:
        return False
    if genre != 16 and 16 in gids:
        return False                                 # keep anime out of Drama, Action…
    if kind == "tv" and gids & TV_SKIP_GENRES:
        return False
    if r.get("adult"):
        return False
    return (int(r.get("vote_count") or 0) >= RECENT_VOTES[kind] // 2
            and float(r.get("vote_average") or 0) >= RECENT_MIN_RATING)


def _recent_candidates(kind: str, genre: int) -> list[dict]:
    """🔥 Trending this week first, then the best-rated of the last RECENT_YEARS."""
    today = datetime.date.today()
    cutoff, now = recent_cutoff(today).isoformat(), today.isoformat()
    out, seen = [], set()

    def add(r: dict, trending: bool) -> None:
        it = _item(kind, r, trending)
        if it["key"] not in seen:
            seen.add(it["key"])
            out.append(it)

    for page in (1, 2, 3):
        try:
            data = _tmdb(f"/trending/{kind}/week", page=page, language="en-US")
        except Exception:  # noqa: BLE001 — trending is a bonus; discover below still works
            break
        for r in data.get("results", []):
            if keep_recent(kind, genre, r, cutoff, now):
                add(r, True)
    date_key = "primary_release_date" if kind == "movie" else "first_air_date"
    without = ([] if genre == 16 else ["16"]) + ([str(g) for g in sorted(TV_SKIP_GENRES)] if kind == "tv" else [])
    params = {"sort_by": "vote_average.desc", "vote_count.gte": RECENT_VOTES[kind],
              "vote_average.gte": RECENT_MIN_RATING, f"{date_key}.gte": cutoff,
              f"{date_key}.lte": now, "include_adult": "false", "language": "en-US"}
    if genre:
        params["with_genres"] = genre
    if without:
        params["without_genres"] = ",".join(without)
    for page in (1, 2):
        data = _tmdb(f"/discover/{kind}", page=page, **params)
        for r in data.get("results", []):
            add(r, False)
        if page >= int(data.get("total_pages") or 1):
            break
    return out


def tmdb_candidates(kind: str, genre: int, mode: str = "new") -> list[dict]:
    if mode == "best":
        return _best_candidates(kind, genre)
    return _recent_candidates(kind, genre)


# =============================================================
# 🧠 choose
# =============================================================
async def suggest(kind: str, genre_id: int, genre_label: str, mode: str = "new") -> tuple[list[dict], str]:
    """Up to SHOW_N suggestions you don't have yet → (items, source label)."""
    have = await asyncio.to_thread(library_titles)
    seen = _history()
    what = "movies" if kind == "movie" else "TV shows"
    since = recent_cutoff().year

    if TMDB_KEY:
        cands = await asyncio.to_thread(tmdb_candidates, kind, genre_id, mode)
        fresh = [c for c in cands if _norm(c["title"]) not in have and c["key"] not in seen]
        label = "TMDb ratings" if mode == "best" else "TMDb trending + ratings"
        if mode != "best" and len(fresh) < SHOW_N:
            # Not enough new ones left in this genre: top up with all-time best
            try:
                more = await asyncio.to_thread(tmdb_candidates, kind, genre_id, "best")
            except Exception:  # noqa: BLE001
                more = []
            keys = {c["key"] for c in fresh}
            fresh += [c for c in more if c["key"] not in keys and _norm(c["title"]) not in have
                      and c["key"] not in seen]
            label += " · topped up with all-time best"
        pool = fresh[:30]
        if not pool:
            return [], "TMDb"
        lines = [f"id={i + 1} | {c['title']} ({c.get('date') or c['year'] or '?'})"
                 + (" | trending this week" if c.get("trending") else "")
                 + f" | TMDb {c['rating']}/10 from {c['votes']} votes | {c['overview'][:160]}"
                 for i, c in enumerate(pool)]
        if mode == "best":
            prompt = (f"These are the highest-rated {genre_label} {what} the owner doesn't have yet. "
                      f"Choose the {SHOW_N} most worth watching, with some variety (different decades, "
                      "styles and countries), and for each write one short sentence on why it's great, "
                      "without spoilers. Use only ids from the list.\n\n" + "\n".join(lines))
        else:
            prompt = (f"These are recent {genre_label} {what} (mostly released since {since}) the owner "
                      "doesn't have yet, the ones trending this week first. The owner wants NEW things: "
                      f"choose the {SHOW_N} most worth watching now, favouring the newest and the trending "
                      "ones over older titles, with some variety in style and country. For each write one "
                      "short sentence on why it's worth it, without spoilers. Use only ids from the "
                      "list.\n\n" + "\n".join(lines))
        try:
            text, source = await local_ai.ask(prompt, schema=PICK_SCHEMA)
            items, used = [], set()
            for p in local_ai.parse_json(text).get("picks", []):
                i = int(p.get("id", 0)) - 1
                if 0 <= i < len(pool) and i not in used:
                    used.add(i)
                    items.append({**pool[i], "why": str(p.get("why") or "")})
            if items:
                # the AI may return fewer than asked: fill up with the best-rated remaining ones
                for i, c in enumerate(pool):
                    if len(items) >= SHOW_N:
                        break
                    if i not in used:
                        used.add(i)
                        items.append({**c, "why": c["overview"][:150]})
                return items[:SHOW_N], f"{label} · {source.split(' · ')[0]}"
        except Exception:  # noqa: BLE001 — AI off: the list's own order (trending/best-rated first)
            pass
        return [{**c, "why": c["overview"][:150]} for c in pool[:SHOW_N]], label

    # No TMDb key: the AI suggests from memory; the /dl search checks they exist.
    if mode == "best":
        prompt = (f"List 15 critically acclaimed, highly rated {genre_label} {what} (real titles with the "
                  f"correct release year), with variety in decade and style. One short sentence each on "
                  f"why it's great, no spoilers.")
    else:
        prompt = (f"List 15 well-reviewed {genre_label} {what} released in {since} or later (real titles "
                  f"with the correct release year; the newest you know of), with variety in style. "
                  f"One short sentence each on why it's worth watching, no spoilers.")
    text, source = await local_ai.ask(prompt, schema=MEMORY_SCHEMA)
    items = []
    for t in local_ai.parse_json(text).get("titles", []):
        title = str(t.get("title") or "").strip()
        key = f"ai:{_norm(title)}"
        year = t.get("year")
        if mode != "best" and isinstance(year, int) and year < since:
            continue                                 # the model slipped in an old one
        if title and _norm(title) not in have and key not in seen:
            items.append({"key": key, "title": title, "year": t.get("year"), "rating": None,
                          "votes": 0, "why": str(t.get("why") or "")})
    return items[:SHOW_N], f"{source.split(' · ')[0]} memory (no TMDb key)"


# =============================================================
# 💬 views
# =============================================================
_sessions: dict[str, dict] = {}   # sid → {"kind", "items"}


def _kind_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🎬 Movie", callback_data="ds:k:movie"),
                                  InlineKeyboardButton("📺 Show", callback_data="ds:k:tv")]])


def _genre_kb(kind: str, mode: str = "new") -> InlineKeyboardMarkup:
    gs = GENRES[kind]
    rows, row = [], []
    for label, gid in gs:
        row.append(InlineKeyboardButton(label, callback_data=f"ds:g:{kind}:{gid}:{mode}"))
        if len(row) == 3:
            rows.append(row); row = []
    if row:
        rows.append(row)
    other = "best" if mode == "new" else "new"
    rows.append([InlineKeyboardButton("🎲 Surprise me", callback_data=f"ds:g:{kind}:0:{mode}"),
                 InlineKeyboardButton(f"Switch to {MODES[other]}", callback_data=f"ds:k:{kind}:{other}")])
    rows.append([InlineKeyboardButton("◀️ Back", callback_data="ds:home")])
    return InlineKeyboardMarkup(rows)


def _results_view(sid: str, items: list[dict], genre_label: str, kind: str, source: str,
                  mode: str = "new"):
    lines = [f"{MODES[mode].split()[0]} <b>{html.escape(genre_label)}</b> · {KIND_LABEL[kind]} you don't have yet",
             f"<i>{html.escape(MODES[mode].split(' ', 1)[1])} · {html.escape(source)}</i>", ""]
    rows = []
    for i, it in enumerate(items):
        rating = f"⭐ {it['rating']}" if it.get("rating") else "⭐ ?"
        hot = " · 🔥 trending" if it.get("trending") else ""
        lines.append(f"<b>{i + 1}. {html.escape(it['title'])}</b> ({it.get('year') or '?'}) · {rating}{hot}"
                     + (f"\n<i>{html.escape(it['why'])}</i>" if it.get("why") else "") + "\n")
        rows.append([InlineKeyboardButton(f"🤖 Get #{i + 1}", callback_data=f"ds:a:{sid}:{i}"),
                     InlineKeyboardButton(f"🔎 #{i + 1}", callback_data=f"ds:s:{sid}:{i}")])
    lines.append("🤖 <b>Get</b> = search + 🧠 AI picks the best release for your system and downloads it"
                 + (" (Season 1)" if kind == "tv" else "") + "\n🔎 = just show me the results")
    other = "best" if mode == "new" else "new"
    rows.append([InlineKeyboardButton("🔄 Other picks", callback_data=f"ds:m:{sid}"),
                 InlineKeyboardButton(MODES[other], callback_data=f"ds:t:{sid}")])
    rows.append([InlineKeyboardButton("◀️ Genres", callback_data=f"ds:k:{kind}:{mode}")])
    return "\n".join(lines)[:4000], InlineKeyboardMarkup(rows)


async def _edit(q, text: str, kb=None) -> None:
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except TelegramError:
        await q.message.chat.send_message(text, parse_mode="HTML", reply_markup=kb,
                                          disable_web_page_preview=True)


async def _show_suggestions(q, kind: str, gid: int, mode: str = "new") -> None:
    if gid == 0:
        label, gid = random.choice(GENRES[kind])
    else:
        label = next((l for l, g in GENRES[kind] if g == gid), "?")
    plain = re.sub(r"^\W+\s*", "", label)
    what = "movies" if kind == "movie" else "shows"
    await _edit(q, (f"🔎 Finding new and trending {html.escape(plain)} {what}" if mode == "new" else
                    f"🔎 Finding acclaimed {html.escape(plain)} {what}") + " you don't have yet…")
    try:
        items, source = await suggest(kind, gid, plain, mode)
    except Exception as e:  # noqa: BLE001
        await _edit(q, f"⚠️ Couldn't get suggestions: {html.escape(str(e)[:300])}", _genre_kb(kind, mode))
        return
    if not items:
        await _edit(q, f"🎉 You already have every {html.escape(plain)} title I found "
                       "(or saw them recently). Try another genre.", _genre_kb(kind, mode))
        return
    _remember([it["key"] for it in items])
    sid = f"{int(time.time()) % 100000:05d}{random.randint(0, 99):02d}"
    _sessions[sid] = {"kind": kind, "gid": gid, "label": plain, "items": items, "mode": mode}
    for old in list(_sessions)[:-20]:
        _sessions.pop(old)
    text, kb = _results_view(sid, items, plain, kind, source, mode)
    await _edit(q, text, kb)


async def _auto_pick_hook(context, msg, tag: str, entry: dict) -> None:
    import ai_torrents
    chat = msg.chat if getattr(msg, "chat", None) else await context.bot.get_chat(msg.chat_id)
    if not entry.get("results"):
        await chat.send_message("🤖 No releases found for this one. Try 🔎 another title.")
        return
    # _ai_pick says what happened itself (picked + sending, or why not), and falls
    # back to the 🎯 My system rules when the AI is off, so this always ends visibly.
    await ai_torrents._ai_pick(context, chat, tag, entry, auto=True)


async def _start_search(context, chat, it: dict, kind: str, auto: bool) -> None:
    # Title without any "(2011)" / empty "()" in it, so the year isn't doubled
    # (the log showed queries like "Bridesmaids () 2011 2011").
    title = re.sub(r"\(\s*(\d{4})?\s*\)", " ", it["title"])
    if it.get("year"):
        title = re.sub(rf"\b{re.escape(str(it['year']))}\b", " ", title)
    if not title.strip():
        title = it["title"]  # a title that is just the year
    query = title + (f" {it['year']}" if kind == "movie" and it.get("year") else "")
    query = re.sub(r"\s+", " ", re.sub(r"[:/\\]", " ", query)).strip()
    flow = {"query": query, "quality": "any", "media_type": "movie" if kind == "movie" else "show",
            "detected": "from /discover"}
    if kind == "tv":
        flow.update(season=1, season_asked=True)
    if auto:
        flow["on_results"] = _auto_pick_hook
    flows = context.user_data.setdefault(torrent2.DL_FLOW_KEY, {})
    flow_id = torrent2._new_flow_id()
    flows[flow_id] = flow
    msg = await chat.send_message(
        f"{'🤖' if auto else '🔎'} <b>{html.escape(it['title'])}</b>"
        + (" · Season 1" if kind == "tv" else "") + "\n<i>Searching…</i>", parse_mode="HTML")
    await torrent2._advance_flow(msg, context, flow_id, flow)


# =============================================================
# 🎛 handlers
# =============================================================
def _mode(parts: list[str], i: int) -> str:
    """Mode from callback data; old buttons without one get 🔥 New & trending."""
    return parts[i] if len(parts) > i and parts[i] in MODES else "new"


def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


async def discover_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    note = "" if TMDB_KEY else "\n<i>Tip: add TMDB_API_KEY to .env for real ratings (same key as Kometa).</i>"
    await update.message.reply_text("⭐ <b>Discover</b>: new, trending and acclaimed titles you don't "
                                    "have yet.\nMovie or show?" + note, parse_mode="HTML",
                                    reply_markup=_kind_kb())


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    parts = q.data.split(":")
    action = parts[1]
    if action == "home":
        await q.answer()
        await _edit(q, "⭐ <b>Discover</b>: movie or show?", _kind_kb())
    elif action == "k":
        await q.answer()
        mode = _mode(parts, 3)
        await _edit(q, f"{KIND_LABEL[parts[2]]} · {html.escape(MODES[mode])}: pick a genre", _genre_kb(parts[2], mode))
    elif action == "g":
        await q.answer("Looking…")
        context.application.create_task(_show_suggestions(q, parts[2], int(parts[3]), _mode(parts, 4)))
    elif action in ("m", "t"):
        s = _sessions.get(parts[2])
        if not s:
            await q.answer("Expired, run /discover again", show_alert=True)
            return
        mode = s.get("mode", "new")
        if action == "t":
            mode = "best" if mode == "new" else "new"
        await q.answer("More…" if action == "m" else MODES[mode])
        context.application.create_task(_show_suggestions(q, s["kind"], s["gid"], mode))
    elif action in ("a", "s"):
        s = _sessions.get(parts[2])
        if not s or int(parts[3]) >= len(s["items"]):
            await q.answer("Expired, run /discover again", show_alert=True)
            return
        await q.answer("🤖 On it…" if action == "a" else "Searching…")
        await _start_search(context, q.message.chat, s["items"][int(parts[3])], s["kind"], action == "a")


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^ds:"))
    app.add_handler(CommandHandler(["discover", "recommend"], discover_cmd))
    print(f"✅ /discover registered  (ratings: {'TMDb' if TMDB_KEY else 'AI memory, no TMDB_API_KEY'})")
