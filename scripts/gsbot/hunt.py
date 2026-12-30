"""
🏹 hunt.py — freeleech Hunt: PrivIndex freeleech torrents worth seeding for upload  (/hunt)
=================================================================
Freeleech downloads don't count against your PrivIndex ratio, but what you upload does. So a
popular freeleech torrent on the offsite box is free ratio. /hunt (🏹 Freeleech hunt in ⬇️ Get media):
  • asks Jackett's PrivIndex indexer for freeleech-tagged torrents (PrivIndex search
    tags:FREELEECH, HUNT_QUERY), once per entry of HUNT_CATEGORIES (all, movies, TV by default)
    so the list reaches further back than one page. Jackett returns PrivIndex's newest first
    and one page per search, so plain newest uploads (what this did at first) are mostly minutes
    old with a handful of seeders. If the tag search finds no freeleech, it falls back to that.
  • keeps the freeleech ones (same test as /freeleech: Jackett's download factor is 0)
  • drops what's too big (HUNT_MAX_GB) or wouldn't fit in the offsite box's free room
  • ranks the rest by popularity: most seeders first, then leechers (who you upload to), and
    shows the best HUNT_LIMIT
It is the normal results list: tap a name to pick it, then 📥. Nothing is grabbed by itself.
With PX_COOKIE set, the notes also show your PrivIndex account ratio (ratio.py, 📊 /ratio).

After 📥 the bot asks whether to copy it to the Pi (torrent2's copy question; 🌱 Seed only is the
first button here). Seed only goes to the offsite box in category px-hunt (HUNT_CATEGORY). The offsite box
sync treats that category as seed-only (OFFSITE_SEED_ONLY): it's never copied to the Pi, and it
leaves the offsite box by the PrivIndex clean-up rules once its hit-and-run is done. 📥 Copy to the Pi
sends it like any /dl grab (sb-movies / sb-shows / sb-other, by its PrivIndex category).
DL_ASK_COPY=off skips the question: every Hunt grab only seeds.

Freeleech can end at any time, and then the rest of a download counts. So the list is checked
live when you open it, a grab from a list older than HUNT_FRESH_MIN (30) minutes is refused, and
the size cap keeps downloads short. With the offsite box off (QBIT_OFFSITE), /hunt says so and stops:
the Pi can't seed from behind CGNAT.

No callback prefix of its own: the list's buttons are /dl's (dl:).
"""
from __future__ import annotations

import asyncio
import html
import importlib.util
import os
import time

from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

import torrent2 as t


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


HUNT_LIMIT = int(_float("HUNT_LIMIT", 10))
HUNT_MAX_GB = _float("HUNT_MAX_GB", 30)          # 0 = no cap
HUNT_CATEGORY = _env("HUNT_CATEGORY", "px-hunt")  # the offsite box qBittorrent category (seed-only)
# One PrivIndex search per entry: a Torznab category, or "all" for every category. Each search
# is one page of PrivIndex's newest, so a few of them reach further back.
HUNT_CATEGORIES = [c.strip() for c in _env("HUNT_CATEGORIES", "all,2000,5000").split(",") if c.strip()]
# PrivIndex search syntax for freeleech only; "off" = plain newest uploads
HUNT_QUERY = _env("HUNT_QUERY", "tags:FREELEECH")
GB = 1e9


def leechers(r: dict) -> int:
    """Jackett's Peers counts seeders too; a smaller number than Seeders is leechers already."""
    seeds, peers = int(r.get("seeders") or 0), int(r.get("peers") or 0)
    return peers - seeds if peers >= seeds else peers


def hunt_score(r: dict) -> tuple:
    """Bigger first: seeders (popularity), then leechers (who you upload to), then the upload
    bonus, then newer."""
    return (int(r.get("seeders") or 0), leechers(r), float(r.get("ul_factor") or 1),
            float(r.get("published") or 0))


def search(query: str) -> tuple[list[dict], int, str]:
    """Blocking. Every HUNT_CATEGORIES search, merged. (freeleech results, how many different
    torrents were checked, error): error only when every search failed."""
    free: list[dict] = []
    seen: set = set()   # the searches overlap ("all" holds movies and TV): count each torrent once
    errors = []
    for cat in HUNT_CATEGORIES or ["all"]:
        cats = [] if cat.lower() == "all" else [cat]
        found, _n, err = t.find_freeleech(query, cats, raw=bool(query), seen=seen)
        if err:
            errors.append(err)
            continue
        free += found
    if errors and not free and len(errors) == len(HUNT_CATEGORIES or ["all"]):
        return [], 0, errors[0]
    return t.merge_results(free, verbose=False), len(seen), ""   # the same torrent from two searches


ROOM_MAX_AGE = 3 * 3600   # the sync measures every hour; older than this, it's not running


def offsite_room() -> tuple[float | None, float | None]:
    """(free bytes, used %) from the offsite box sync's last disk check (hourly; ignored after ROOM_MAX_AGE),
    (None, None) when it isn't known."""
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        spec = importlib.util.spec_from_file_location(
            "offsite_sync", os.path.join(here, "..", "offsite", "offsite_sync.py"))
        sync = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sync)
        cfg = sync.Config(t.OFFSITE_ENV)
        usage = sync.load_state().get("usage") or {}
        used = usage.get("used")
        if used is None or cfg.quota_gb <= 0 or time.time() - float(usage.get("at") or 0) > ROOM_MAX_AGE:
            return None, None      # unknown, or old: the sync hasn't measured it lately (stopped?)
        quota = cfg.quota_gb * GB
        return max(0.0, quota - float(used)), float(used) * 100 / quota
    except Exception:  # noqa: BLE001 — the hunt still works without it
        return None, None


def pick(free: list[dict], room: float | None) -> tuple[list[dict], int, int]:
    """(ranked candidates, too big, no room)."""
    too_big = no_room = 0
    out = []
    for r in free:
        size = int(r.get("size") or 0)
        if HUNT_MAX_GB and size > HUNT_MAX_GB * GB:
            too_big += 1
        elif room is not None and size > room:
            no_room += 1
        else:
            out.append(r)
    out.sort(key=hunt_score, reverse=True)
    return out[:HUNT_LIMIT], too_big, no_room


def find() -> dict:
    """Blocking. Everything the list needs, or {"error": …}."""
    if not t.offsite_adds_on():
        return {"error": "🏹 Hunt grabs only seed on the offsite box, and sending downloads there is off. "
                         "Turn it on with QBIT_OFFSITE=on in the bot's .env (the Pi can't seed from home)."}
    query = "" if HUNT_QUERY.lower() in ("", "off", "none") else HUNT_QUERY
    free, checked, err = search(query)
    newest = not query
    if query and not err and not free:
        # PrivIndex didn't take the tag search: look at the newest uploads instead
        free, checked, err = search("")
        newest = True
    if err:
        return {"error": err}
    room, pct = offsite_room()
    picks, too_big, no_room = pick(free, room)
    now = time.time()
    for r in picks:
        r["offsite_category"] = HUNT_CATEGORY
        r["checked_at"] = now
        r["save_path"] = t._guess_save_path(r)   # where a copy goes if you pick 📥 Copy to the Pi
    return {"picks": picks, "free": len(free), "checked": checked, "too_big": too_big,
            "no_room": no_room, "room": room, "pct": pct, "newest": newest, "ratio": ratio_line()}


def ratio_line() -> str:
    """Your PrivIndex account ratio (📊 /ratio), when PX_COOKIE is set and it can be read."""
    try:
        import ratio
        return ratio.hunt_line()
    except Exception:  # noqa: BLE001 — the hunt still works without it
        return ""


def notes(found: dict) -> list[str]:
    where = ("newest PrivIndex torrent(s) are freeleech" if found.get("newest")
             else "PrivIndex freeleech torrent(s) checked")
    head = (f"{found['free']} of {found['checked']} {where}." if found.get("newest")
            else f"{found['free']} {where}.")
    if t.DL_ASK_COPY:
        out = [head + " After you pick, I ask: 🌱 seed only on the offsite box (never copied to the Pi), or "
               "📥 copy to the Pi too. Either way it leaves the offsite box by the PrivIndex clean-up rules."]
    else:
        out = [head + " Grabs only seed on the offsite box (never copied to the Pi) and leave it by the "
               "PrivIndex clean-up rules."]
    skipped = []
    if found["too_big"]:
        skipped.append(f"{found['too_big']} over {HUNT_MAX_GB:g} GB")
    if found["no_room"]:
        skipped.append(f"{found['no_room']} bigger than the offsite box's free room")
    if skipped:
        out.append("Left out: " + ", ".join(skipped) + ".")
    if found.get("ratio"):
        out.append(found["ratio"])
    if found["pct"] is not None:
        out.append(f"Offsite box {found['pct']:.0f}% full ({found['room'] / GB:.0f} GB free).")
    out.append(f"Freeleech can end: grab within {t.HUNT_FRESH_SECONDS // 60} min, or open 🏹 Hunt again.")
    return out


async def hunt_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = await update.effective_message.reply_text(
        "🏹 <b>Freeleech hunt</b>\n<i>🔎 Searching PrivIndex's freeleech (takes a few seconds)…</i>",
        parse_mode="HTML")
    context.application.create_task(_run(msg, context))


async def _run(msg, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        found = await asyncio.to_thread(find)
    except Exception as e:
        print(f"[hunt] crashed: {e!r}")
        t._report_bg("/hunt", e, context)
        await t._edit_msg(msg, f"❌ Hunt failed: <code>{html.escape(repr(e))}</code>", parse_mode="HTML")
        return
    if found.get("error"):
        await t._edit_msg(msg, f"❌ {html.escape(found['error'])}", parse_mode="HTML")
        return
    if not found["picks"]:
        why = next((n for n in notes(found) if n.startswith("Left out:")), "")
        await t._edit_msg(msg, "🏹 No freeleech worth grabbing on PrivIndex right now"
                               f" ({found['checked']} checked, {found['free']} freeleech)."
                               + (f"\n<i>{html.escape(why)}</i>" if why else "")
                               + "\n<i>Try again later: new freeleech shows up all the time.</i>",
                          parse_mode="HTML")
        return
    tag = t._new_tag()
    pending_map = context.user_data.setdefault(t.PENDING_KEY, {})
    picks = found["picks"]
    entry = {
        "query": "🏹 Freeleech hunt", "parsed": {}, "results": picks, "full_results": picks, "page": 0,
        "media_type": None, "quality": None, "save_path": "", "notes": notes(found),
        "order_txt": "Most seeders first, then leechers (who you upload to)",
        "by_episode": False, "detected": "", "freeleech_view": True, "hunt_view": True,
        "sort": "default", "qf": [], "af": [],
        "bot_username": getattr(context.bot, "username", "") or "",
        "chat_id": getattr(msg, "chat_id", None),
        "message_id": getattr(msg, "message_id", None),
    }
    pending_map[tag] = entry
    t._trim_pending(pending_map)
    text, kb = t._build_results_view(tag, entry)
    await t._edit_msg(msg, text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


def register(app) -> None:
    app.add_handler(CommandHandler(["hunt", "flhunt"], hunt_command))
    print(f"✅ /hunt registered  (PrivIndex freeleech for upload: top {HUNT_LIMIT}, "
          f"≤ {HUNT_MAX_GB:g} GB, offsite box category {HUNT_CATEGORY})")
