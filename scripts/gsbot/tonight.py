"""
🍿 tonight.py — "find me something to watch" by vibe  (/tonight)
=================================================================
  1. /tonight → the vibe (😂 funny, 😱 tense, 🤯 mind-bending, ❤️ feel-good, 💥 action,
     🌍 something different, or ✍️ your own words) → movie / show / either →
     🔥 last 3 years / 🆕 since 2015 / 🕰 any era (the year is checked on TMDb, not trusted).
  2. Hermes's model (local_ai.ask: the PC's Ollama, Claude when the PC is off) suggests
     15 titles for that vibe as JSON.
  3. Every suggestion is checked on TMDb: it must exist, be rated at least TONIGHT_MIN_RATING
     with enough votes, and not be in your library, in qBittorrent, or suggested in the last
     60 days. The model's own rating claims are never shown.
  4. Up to TONIGHT_PICKS (10) titles, each with a ▶️ Trailer link (TMDb's official YouTube
     trailer, else a YouTube search) and the same buttons as /discover:
       🤖 Get → searches like /dl, 🧠 AI pick chooses the release and downloads it
       🔎     → just the search results, you choose
     Shows get Season 1. Nothing downloads until you tap.

Without TMDB_API_KEY the titles are shown unverified (marked ⭐ ?).

Env
  TMDB_API_KEY            same key as /discover and Kometa
  TONIGHT_MIN_RATING      default 7.0
  TONIGHT_MIN_VOTES       default 500 (movies) · shows need half of it
  TONIGHT_PICKS           how many titles to show (default 10)

Callback prefix "tn:"
"""
from __future__ import annotations

import asyncio
import html
import os
import random
import re
import time
import urllib.parse

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

import discover
import local_ai


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
MIN_RATING = float(_env("TONIGHT_MIN_RATING", "7.0") or "7.0")
MIN_VOTES = int(_env("TONIGHT_MIN_VOTES", "500") or "500")
SHOW_N = int(_env("TONIGHT_PICKS", "10") or "10")

VIBES = [
    ("fun", "😂 Funny, light"),
    ("tense", "😱 Tense, gripping"),
    ("mind", "🤯 Mind-bending"),
    ("feel", "❤️ Feel-good"),
    ("action", "💥 Big action"),
    ("diff", "🌍 Something different"),
]
VIBE_TEXT = {
    "fun": "funny and light, easy to watch, makes you laugh",
    "tense": "tense and gripping, a thriller you can't stop watching",
    "mind": "mind-bending, clever, with twists that make you think",
    "feel": "feel-good and warm, leaves you happy",
    "action": "big spectacular action, exciting and fun",
    "diff": "something different: acclaimed, unusual, maybe foreign-language or a hidden gem",
}
KINDS = {"movie": "🎬 Movie", "tv": "📺 Show", "any": "🎲 Either"}
# era → (button, how many years back; 0 = any)
ERAS = {"fresh": ("🔥 Last 3 years", 3), "new": ("🆕 Since 2015", 0), "any": ("🕰 Any era", 0)}


def _min_year(era: str) -> int | None:
    if era == "fresh":
        return time.localtime().tm_year - ERAS["fresh"][1]
    if era == "new":
        return 2015
    return None

SCHEMA = {
    "type": "object",
    "properties": {"titles": {"type": "array", "items": {
        "type": "object",
        "properties": {"title": {"type": "string"}, "year": {"type": "integer"},
                       "type": {"type": "string", "enum": ["movie", "tv"]},
                       "why": {"type": "string"}},
        "required": ["title", "year", "type", "why"], "additionalProperties": False}}},
    "required": ["titles"], "additionalProperties": False,
}

_sessions: dict[str, dict] = {}


def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


def _sid() -> str:
    sid = f"{int(time.time()) % 100000:05d}{random.randint(0, 99):02d}"
    for old in list(_sessions)[:-20]:
        _sessions.pop(old, None)
    return sid


# =============================================================
# ⭐ check the model's ideas against TMDb
# =============================================================
def _tmdb_match(title: str, year: int | None, kind: str) -> dict | None:
    params = {"query": title, "include_adult": "false"}
    if year:
        params["year" if kind == "movie" else "first_air_date_year"] = year
    res = discover._tmdb(f"/search/{kind}", **params).get("results") or []
    if not res and year:            # the model's year is often off by one
        params.pop("year", None)
        params.pop("first_air_date_year", None)
        res = discover._tmdb(f"/search/{kind}", **params).get("results") or []
    for r in res[:5]:
        date = r.get("release_date") or r.get("first_air_date") or ""
        y = int(date[:4]) if date[:4].isdigit() else None
        if year and y and abs(y - year) > 1:
            continue
        return {"key": f"{kind}:{r.get('id')}", "title": r.get("title") or r.get("name") or title,
                "year": y, "rating": round(float(r.get("vote_average") or 0), 1),
                "votes": int(r.get("vote_count") or 0), "kind": kind}
    return None


def _trailer(it: dict) -> str:
    """A YouTube link: the official trailer from TMDb, else a YouTube search."""
    kind, _, tid = str(it.get("key", "")).partition(":")
    if discover.TMDB_KEY and kind in ("movie", "tv") and tid.isdigit():
        try:
            vids = discover._tmdb(f"/{kind}/{tid}/videos").get("results") or []
            yt = [v for v in vids if v.get("site") == "YouTube" and v.get("key")]
            yt.sort(key=lambda v: (v.get("type") != "Trailer", not v.get("official"), v.get("iso_639_1") != "en"))
            if yt:
                return f"https://www.youtube.com/watch?v={yt[0]['key']}"
        except Exception:  # noqa: BLE001
            pass
    q = f"{it.get('title', '')} {it.get('year') or ''} trailer".strip()
    return "https://www.youtube.com/results?" + urllib.parse.urlencode({"search_query": q})


def _verify(ideas: list[dict], want: str) -> list[dict]:
    have = discover.library_titles()
    seen = discover._history()
    out, keys = [], set()
    for it in ideas:
        kind = it.get("type") if it.get("type") in ("movie", "tv") else ("tv" if want == "tv" else "movie")
        if want in ("movie", "tv") and kind != want:
            continue
        title = str(it.get("title") or "").strip()
        if not title or discover._norm(title) in have:
            continue
        if discover.TMDB_KEY:
            try:
                m = _tmdb_match(title, it.get("year"), kind)
            except Exception:  # noqa: BLE001
                m = None
            need = MIN_VOTES if kind == "movie" else MIN_VOTES // 2
            if not m or m["rating"] < MIN_RATING or m["votes"] < need:
                continue
            if m["key"] in seen or m["key"] in keys or discover._norm(m["title"]) in have:
                continue
        else:
            m = {"key": f"ai:{discover._norm(title)}", "title": title, "year": it.get("year"),
                 "rating": None, "votes": 0, "kind": kind}
            if m["key"] in seen or m["key"] in keys:
                continue
        keys.add(m["key"])
        out.append({**m, "why": str(it.get("why") or "")[:200]})
    out.sort(key=lambda x: -(x["rating"] or 0))
    return out


async def suggest(vibe: str, kind: str, era: str) -> tuple[list[dict], str]:
    what = {"movie": "movies", "tv": "TV shows", "any": "movies or TV shows"}[kind]
    since = _min_year(era)
    when = f"released {since} or later (nothing older)" if since else "from any decade"
    prompt = (f"The owner wants something to watch tonight. Vibe: {vibe}.\n"
              f"Suggest 25 critically acclaimed, highly rated {what} {when} that fit this vibe well. "
              "Only real titles with the correct release year; mix well-known picks with a few "
              "less obvious ones. For each, one short sentence on why it fits the vibe, no spoilers. "
              "type is 'movie' or 'tv'.")
    text, source = await local_ai.ask(prompt, schema=SCHEMA)
    ideas = local_ai.parse_json(text).get("titles", []) if text else []
    items = await asyncio.to_thread(_verify, ideas, kind)
    if since:       # the model sometimes ignores the era: TMDb's year decides
        items = [it for it in items if (it.get("year") or 0) >= since]
    label = source.split(" · ")[0]
    label += " · TMDb-checked" if discover.TMDB_KEY else " · not checked (no TMDB_API_KEY)"
    items = items[:SHOW_N]
    for it in items:
        it["trailer"] = await asyncio.to_thread(_trailer, it)
    return items, label


# =============================================================
# 💬 views
# =============================================================
def _vibe_kb() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(VIBES[i][1], callback_data=f"tn:v:{VIBES[i][0]}"),
             InlineKeyboardButton(VIBES[i + 1][1], callback_data=f"tn:v:{VIBES[i + 1][0]}")]
            for i in range(0, len(VIBES), 2)]
    rows.append([InlineKeyboardButton("✍️ In my own words", callback_data="tn:w")])
    return InlineKeyboardMarkup(rows)


def _kind_kb(sid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(v, callback_data=f"tn:k:{sid}:{k}")
                                  for k, v in KINDS.items()]])


def _era_kb(sid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"tn:e:{sid}:{k}")
                                  for k, (label, _) in ERAS.items()]])


def _results(sid: str, s: dict, items: list[dict], source: str):
    lines = [f"🍿 <b>For tonight</b> · {html.escape(s['vibe_label'])}", f"<i>{html.escape(source)}</i>", ""]
    rows = []
    for i, it in enumerate(items):
        rating = f"⭐ {it['rating']} ({it['votes']:,} votes)" if it.get("rating") else "⭐ ?"
        icon = "📺" if it["kind"] == "tv" else "🎬"
        trailer = f' · <a href="{html.escape(it["trailer"], quote=True)}">▶️ Trailer</a>' if it.get("trailer") else ""
        lines.append(f"<b>{i + 1}. {icon} {html.escape(it['title'])}</b> ({it.get('year') or '?'}) · {rating}{trailer}"
                     + (f"\n<i>{html.escape(it['why'][:160])}</i>" if it.get("why") else "") + "\n")
        rows.append([InlineKeyboardButton(f"🤖 Get #{i + 1}", callback_data=f"tn:a:{sid}:{i}"),
                     InlineKeyboardButton(f"🔎 #{i + 1}", callback_data=f"tn:s:{sid}:{i}")])
    lines.append("🤖 <b>Get</b> = search + 🧠 AI picks the best release and downloads it (shows: Season 1)"
                 "\n🔎 = just show me the results")
    rows.append([InlineKeyboardButton("🔄 Other picks", callback_data=f"tn:m:{sid}"),
                 InlineKeyboardButton("🎭 Other vibe", callback_data="tn:home")])
    text = "\n".join(lines)
    if len(text) > 4000 and any(it.get("why") for it in items):     # too long: drop the "why" lines
        return _results(sid, s, [{**it, "why": ""} for it in items], source)
    return text[:4000], InlineKeyboardMarkup(rows)


async def _edit(q, text: str, kb=None) -> None:
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except TelegramError:
        await q.message.chat.send_message(text, parse_mode="HTML", reply_markup=kb,
                                          disable_web_page_preview=True)


async def _show(q, sid: str) -> None:
    s = _sessions[sid]
    await _edit(q, f"🍿 Hermes is thinking of {html.escape(s['vibe_label'].lower())} picks"
                   + (" and checking their ratings…" if discover.TMDB_KEY else "…"))
    try:
        items, source = await suggest(s["vibe"], s["kind"], s["era"])
    except Exception as e:  # noqa: BLE001
        await _edit(q, f"⚠️ Couldn't get picks: {html.escape(str(e)[:300])}", _vibe_kb())
        return
    if not items:
        await _edit(q, "🤔 None of the ideas passed the rating check (or you have them already). "
                       "Try 🔄 again or another vibe.",
                    InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Try again", callback_data=f"tn:m:{sid}"),
                                           InlineKeyboardButton("🎭 Other vibe", callback_data="tn:home")]]))
        return
    discover._remember([it["key"] for it in items])
    s["items"] = items
    text, kb = _results(sid, s, items, source)
    await _edit(q, text, kb)


# =============================================================
# 🎛 handlers
# =============================================================
async def tonight_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    await update.message.reply_text("🍿 <b>What's the vibe tonight?</b>", parse_mode="HTML",
                                    reply_markup=_vibe_kb())


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The answer to "✍️ In my own words" (a reply to that prompt)."""
    msg = update.message
    wait = context.chat_data.get("tn_wait")
    if (msg is None or not msg.text or not wait or not _is_owner(update)
            or msg.reply_to_message is None or msg.reply_to_message.message_id != wait):
        return
    context.chat_data.pop("tn_wait", None)
    sid = _sid()
    vibe = msg.text.strip()[:300]
    _sessions[sid] = {"vibe": vibe, "vibe_label": f"“{vibe[:60]}”"}
    await msg.reply_text("Movie or show?", reply_markup=_kind_kb(sid))
    raise ApplicationHandlerStop


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    parts = q.data.split(":")
    action = parts[1]
    if action == "home":
        await q.answer()
        await _edit(q, "🍿 <b>What's the vibe tonight?</b>", _vibe_kb())
        return
    if action == "v":
        sid = _sid()
        key = parts[2]
        _sessions[sid] = {"vibe": VIBE_TEXT.get(key, key),
                          "vibe_label": dict(VIBES).get(key, key)}
        await q.answer()
        await _edit(q, f"{html.escape(_sessions[sid]['vibe_label'])} · movie or show?", _kind_kb(sid))
        return
    if action == "w":
        await q.answer()
        m = await q.message.reply_text("✍️ Describe the vibe (e.g. <i>cozy mystery, not too dark</i>):",
                                       parse_mode="HTML", reply_markup=ForceReply(selective=True))
        context.chat_data["tn_wait"] = m.message_id
        return
    s = _sessions.get(parts[2]) if len(parts) > 2 else None
    if not s:
        await q.answer("Expired, run /tonight again", show_alert=True)
        return
    sid = parts[2]
    if action == "k":
        s["kind"] = parts[3] if parts[3] in KINDS else "any"
        await q.answer()
        await _edit(q, f"{html.escape(s['vibe_label'])} · {KINDS[s['kind']]} · how recent?", _era_kb(sid))
    elif action in ("e", "m"):
        if action == "e":
            s["era"] = parts[3] if parts[3] in ERAS else "fresh"
        s.setdefault("kind", "any")
        s.setdefault("era", "fresh")
        await q.answer("Looking…")
        context.application.create_task(_show(q, sid))
    elif action in ("a", "s"):
        items = s.get("items") or []
        i = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else -1
        if not 0 <= i < len(items):
            await q.answer("Expired, run /tonight again", show_alert=True)
            return
        await q.answer("🤖 On it…" if action == "a" else "Searching…")
        await discover._start_search(context, q.message.chat, items[i], items[i]["kind"], action == "a")


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^tn:"))
    app.add_handler(CommandHandler("tonight", tonight_cmd))
    app.add_handler(MessageHandler(filters.REPLY & filters.TEXT & ~filters.COMMAND, on_text), group=-5)
    print(f"✅ /tonight registered  (ratings: {'TMDb' if discover.TMDB_KEY else 'unchecked, no TMDB_API_KEY'})")
