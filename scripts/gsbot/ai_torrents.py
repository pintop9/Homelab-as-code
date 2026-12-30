"""
🧠 ai_torrents.py — local AI picks torrents and watches downloads
=================================================================
1) 🧠 AI pick  (button on /dl results)
   Sends the visible results (title, size, seeders, tracker, quality/audio badges)
   plus your 🎯 My system profile to the local AI (local_ai.py), which picks the
   best one (one per episode in episode view) and says why, then sends it to
   qBittorrent straight away, with live tracking on the results message
   (AI_PICK_AUTO_DOWNLOAD=0: only select it, you tap 📥 Download).
   If the AI is off or answers nonsense, the release with the best 🎯 My system
   score (and enough seeders) is picked instead, so the download still happens.

2) Download monitor  (background, every AI_DL_MONITOR_INTERVAL seconds)
   Checks qBittorrent for downloads that won't finish on their own:
     error / missing files · stuck fetching metadata · stalled with no seeds ·
     no progress for hours · so slow it would take days
   A problem has to be seen twice in a row. Then you get one message with each
   torrent, what's wrong, and the AI's verdict (wait / replace / remove), with
   buttons: 📡 Reannounce, 🔍 Find another, 🗑 Remove (asks first), 🔕 Ignore.
   The monitor only uses the free local AI; if the PC is off, the message comes
   without the AI's verdict (never a paid Claude call from a background job).

Env
  AI_PICK_AUTO_DOWNLOAD    1 = 🧠 AI pick downloads right away (default), 0 = select only
  AI_DL_MONITOR_INTERVAL   seconds between checks (default 900, 0 = off)
  AI_DL_STALL_MINUTES      stalled/no-seeds for this long = problem (default 45)
  AI_DL_META_MINUTES       still fetching metadata after this long (default 20)
  AI_DL_NOPROGRESS_HOURS   no progress for this long (default 2)
  AI_DL_SLOW_DAYS          ETA longer than this = too slow (default 3)

Callback prefix "at:"
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes

import local_ai
import media_profile as mp
import statefile
import torrent2

try:
    import alert_log as _alert_log
except Exception:  # noqa: BLE001 — the history is optional, alerts are not
    _alert_log = None


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


BOT_DIR = os.path.dirname(os.path.abspath(__file__))
OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
INTERVAL = int(_env("AI_DL_MONITOR_INTERVAL", "900") or "0")
STALL_MIN = float(_env("AI_DL_STALL_MINUTES", "45") or "45")
META_MIN = float(_env("AI_DL_META_MINUTES", "20") or "20")
NOPROG_H = float(_env("AI_DL_NOPROGRESS_HOURS", "2") or "2")
SLOW_DAYS = float(_env("AI_DL_SLOW_DAYS", "3") or "3")
STATE_FILE = os.path.join(BOT_DIR, "ai_dl_monitor.json")
MAX_CANDIDATES = 25
AUTO_DOWNLOAD = _env("AI_PICK_AUTO_DOWNLOAD", "1").lower() not in ("0", "false", "off", "no")

# =============================================================
# 1) 🧠 AI pick
# =============================================================
PICK_SYSTEM = (
    "You choose torrents for a home media server. You get a request and a numbered list of "
    "search results. Pick the best release by these rules, in order:\n"
    "1. It must be exactly what was asked: right title, year, season and episode. No samples, "
    "trailers, extras or a different show/movie.\n"
    "2. Avoid fakes and bad copies: CAM, TS, HDCAM, TELESYNC, HDTS, SCREENER; a size far too small "
    "for its quality; 0-2 seeders.\n"
    "3. Fit the owner's TV and sound system (given): highest resolution and HDR the TV supports, "
    "audio it can play. Don't pick formats it can't use (e.g. Dolby Vision if the TV lacks it).\n"
    "4. Prefer HEVC/x265 when the TV supports it (smaller for the same quality), and respect "
    "the size limits if given.\n"
    "5. Among similar ones, more seeders wins (faster, more reliable).\n"
    "Answer in JSON only. 'why' is one short sentence a non-expert understands."
)
PICK_SCHEMA = {
    "type": "object",
    "properties": {
        "picks": {"type": "array", "items": {
            "type": "object",
            "properties": {"id": {"type": "integer"}, "why": {"type": "string"}},
            "required": ["id", "why"], "additionalProperties": False}},
        "note": {"type": "string"},
    },
    "required": ["picks", "note"], "additionalProperties": False,
}


def pick_button(tag: str) -> InlineKeyboardButton:
    """Used by torrent2's results view."""
    return InlineKeyboardButton("🧠 AI pick & download" if AUTO_DOWNLOAD else "🧠 AI pick",
                                callback_data=f"at:p:{tag}")


def _profile_text() -> str:
    p = mp.load_profile()
    lines = [f"TV: {mp.tv_label(p)}" + (", HEVC ok" if p.get("tv_hevc") else ", no HEVC")
             + (", AV1 ok" if p.get("tv_av1") else ""),
             f"Sound: {mp.sound_label(p)}"]
    if p.get("max_gb_movie"):
        lines.append(f"Max size per movie: {p['max_gb_movie']} GB")
    if p.get("max_gb_episode"):
        lines.append(f"Max size per episode: {p['max_gb_episode']} GB")
    return "\n".join(lines)


def _candidates(entry: dict) -> list[int]:
    results = entry.get("results", [])
    order = torrent2._view_order(entry)
    seeds = lambda i: int(results[i].get("seeders") or 0)
    good = [i for i in order if seeds(i) > 0]
    # best-seeded first so the cap never drops the healthy releases (the view may be sorted by date)
    return sorted(good or order, key=lambda i: -seeds(i))[:MAX_CANDIDATES]


def build_pick_prompt(entry: dict, cands: list[int]) -> str:
    results = entry.get("results", [])
    parsed = entry.get("parsed") or {}
    want = [f"Request: {entry.get('query', '')}"]
    if entry.get("media_type"):
        want.append(f"Type: {entry['media_type']}")
    if parsed.get("season") is not None:
        want.append(f"Season {parsed['season']}" + (f", episode {parsed['episode']}"
                                                     if parsed.get("episode") is not None else
                                                     " (a season pack is fine)"))
    if entry.get("by_episode"):
        want.append("These are season packs and single episodes. If a good pack for the requested "
                    "season exists, pick ONLY that ONE pack (prefer the exact season over multi-season "
                    "or complete-series packs) and no episodes. Otherwise pick the best ONE release for "
                    "EACH episode. Never pick two releases of the same episode or two packs.")
    else:
        want.append("Pick ONE result.")
    lines = []
    for n, i in enumerate(cands, 1):
        r = results[i]
        info = r.get("_av") or mp.parse(r.get("title") or "")
        lines.append(f"id={n} | {r.get('title', '?')} | {torrent2._human_size(int(r.get('size') or 0))} | "
                     f"seeders {r.get('seeders', 0)} | peers {r.get('peers', 0)} | "
                     f"{r.get('tracker') or '?'}{' (private)' if r.get('private') else ''}"
                     + (f" | {mp.badges(info)}" if mp.badges(info) else ""))
    return "\n".join(want) + "\n\nOwner's system:\n" + _profile_text() + \
        "\n\nResults:\n" + "\n".join(lines)


def apply_picks(entry: dict, data: dict, cands: list[int]) -> list[tuple[int, str]]:
    """Validated (result index, why) pairs. The prompt numbers the candidates
    1..len(cands) (build_pick_prompt), so id n is cands[n - 1]."""
    out, seen = [], set()
    picks = (data or {}).get("picks") if isinstance(data, dict) else None
    for p in picks if isinstance(picks, list) else []:
        if not isinstance(p, dict):
            continue
        try:
            n = int(p.get("id"))
        except (TypeError, ValueError):
            continue
        idx = cands[n - 1] if 1 <= n <= len(cands) else -1
        if idx >= 0 and idx not in seen:
            seen.add(idx)
            out.append((idx, str(p.get("why") or "").strip()))
    if not entry.get("by_episode"):
        return out[:1]
    return _dedupe_episode_picks(entry, out)


_MULTI_SEASON_RE = re.compile(
    r"complete[\s._-]*series|\bseasons\b|\bs\d{1,2}[\s._-]*(?:-|to|~)[\s._-]*s?\d{1,2}\b", re.IGNORECASE)


def _dedupe_episode_picks(entry: dict, picks: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """The AI may still pick several packs, or a pack plus the episodes it
    contains, or two releases of one episode (bug 20261116-110419: Westworld S1
    sent 3 season packs + the complete series). Keep at most ONE pack, or else
    ONE release per episode; never the same torrent twice or one already sent."""
    results = entry.get("results", [])
    season = (entry.get("parsed") or {}).get("season")
    sent_keys = {torrent2._result_dedupe_key(results[i]) for i in entry.get("sent") or []
                 if 0 <= i < len(results)}
    packs, episodes = [], []
    for order, (i, why) in enumerate(picks):
        title = results[i].get("title") or ""
        g = torrent2._episode_group(title)
        if g is not None and g[2] == 1:                      # single episode
            episodes.append((i, why, (g[0], g[1])))
            continue
        if season is not None:
            kind = torrent2.season_pack_kind(title, season)  # 3 exact, 2 range, 1 complete
            if kind == 0 and g is not None and g[0] != season:
                continue                                     # pack for another season
            if kind == 3 and _MULTI_SEASON_RE.search(title):
                kind = 2                                     # "Complete Series - S01 to 4" isn't just S01
        else:
            kind = 1
        packs.append((-(kind or 1), order, i, why))
    keys = set(sent_keys)

    def fresh(i: int) -> bool:
        k = torrent2._result_dedupe_key(results[i])
        if k in keys:
            return False
        keys.add(k)
        return True

    if packs:
        for _, _, i, why in sorted(packs):                   # exact season first, then AI's order
            if fresh(i):
                return [(i, why)]                            # the pack covers every episode
    out, eps_seen = [], set()
    for i, why, ep in episodes:
        if ep not in eps_seen and fresh(i):
            eps_seen.add(ep)
            out.append((i, why))
    return out


def _rule_candidate_allowed(entry: dict, result: dict) -> bool:
    """Reject unsafe or mismatched releases before the rules rank anything."""
    try:
        if int(result.get("seeders") or 0) < 3:
            return False
    except (TypeError, ValueError):
        return False
    info = result.get("_av") or mp.parse(result.get("title") or "")
    if info.get("source") == "cam":
        return False

    parsed = entry.get("parsed") or {}
    season, episode = parsed.get("season"), parsed.get("episode")
    if season is None:
        return True
    title = result.get("title") or ""
    if episode is not None:
        return torrent2._matches_season_episode_raw(title, season, episode)
    if entry.get("by_episode"):
        pack_kind = torrent2.season_pack_kind(title, season)
        if pack_kind == 3 and not _MULTI_SEASON_RE.search(title):
            return True
        group = torrent2._episode_group(title)
        return bool(group and group[2] == 1 and group[0] == season)
    return torrent2.season_pack_kind(title, season) == 3 and not _MULTI_SEASON_RE.search(title)


def _rule_score(r: dict, prof: dict, is_episode: bool) -> float:
    """🎯 My system fit plus a little for seeders (capped at 200)."""
    seeds = int(r.get("seeders") or 0)
    return mp.system_score(r, prof, is_episode=is_episode)[0] + min(seeds, 200) / 10


def rule_picks(entry: dict, cands: list[int]) -> list[tuple[int, str]]:
    """Pick only safe, sufficiently seeded and season-matching releases."""
    results = entry.get("results", [])
    prof = mp.load_profile()
    why = "best fit for your TV and sound with at least 3 seeders (🎯 My system score)"
    eligible = [i for i in cands if 0 <= i < len(results)
                and _rule_candidate_allowed(entry, results[i])]
    if not eligible:
        return []
    if not entry.get("by_episode"):
        best = max(eligible, key=lambda i: _rule_score(results[i], prof, False))
        return [(best, why)]
    season = (entry.get("parsed") or {}).get("season")
    packs = [i for i in eligible if season is not None
             and torrent2.season_pack_kind(results[i].get("title") or "", season) == 3
             and not _MULTI_SEASON_RE.search(results[i].get("title") or "")]
    if packs:
        return [(max(packs, key=lambda i: _rule_score(results[i], prof, False)), why)]
    best: dict = {}
    for i in eligible:
        g = torrent2._episode_group(results[i].get("title") or "")
        if g is None or g[2] != 1:
            continue
        sc = _rule_score(results[i], prof, True)
        if (g[0], g[1]) not in best or sc > best[(g[0], g[1])][0]:
            best[(g[0], g[1])] = (sc, i)
    picks = [(i, why) for _, (_, i) in sorted(best.items())]
    return _dedupe_episode_picks(entry, picks) if picks else []

async def _say(chat, status, text: str, kb=None):
    """Edit the "🧠 Picking…" message into the answer (or send a new one)."""
    if status is not None:
        try:
            await status.edit_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
            return status
        except TelegramError:
            pass
    return await chat.send_message(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def _ai_pick(context, chat, tag: str, entry: dict, auto: bool = False) -> bool:
    """Pick the best release and, with auto=True (discover.py, tonight.py, or the
    🧠 AI pick button when AI_PICK_AUTO_DOWNLOAD is on), send it to qBittorrent.
    Without a usable AI answer the 🎯 My system rules pick instead, so a tap on
    🤖 Get / 🧠 AI pick always ends in a download or a clear reason why not.
    Returns True if something was picked."""
    cands = _candidates(entry)
    if not cands:
        await chat.send_message("🧠 Nothing to pick from: no results match the current filters.")
        return False
    if entry.get("ai_busy"):
        await chat.send_message("🧠 Already picking for these results, one moment…")
        return False
    entry["ai_busy"] = True
    status = None
    try:
        try:
            status = await chat.send_message("🧠 <b>Picking the best release for your system…</b>",
                                             parse_mode="HTML")
        except TelegramError:
            status = None
        t0 = time.time()
        picks, note, head, source, fallback = [], "", "", "", ""
        try:
            text, source = await local_ai.ask(build_pick_prompt(entry, cands), system=PICK_SYSTEM,
                                              schema=PICK_SCHEMA)
            data = local_ai.parse_json(text)
            if not isinstance(data, dict):
                raise ValueError(f"expected a JSON object, got {type(data).__name__}")
            picks = apply_picks(entry, data, cands)
            note = str(data.get("note") or "")
            head = source.split(" · ")[0]
            raw_picks = data.get("picks")
            # An explicit empty list means no match; a non-empty list that
            # validates to nothing (e.g. out-of-range IDs) is malformed.
            if not picks and isinstance(raw_picks, list) and raw_picks:
                fallback = "the AI returned invalid candidate IDs"
                print(f"[ai_pick] {tag}: AI returned no valid picks: {text[:300]!r}")
            elif not picks:
                print(f"[ai_pick] {tag}: AI explicitly found no suitable match: {text[:300]!r}")
        except local_ai.AIUnavailable as e:
            fallback = f"AI unavailable ({e})"
        except Exception as e:  # noqa: BLE001 — bad JSON, odd SDK error…: the rules still pick
            print(f"[ai_pick] {tag}: AI answer unusable: {e!r}")
            fallback = "the AI's answer wasn't usable"
        if fallback:
            picks = rule_picks(entry, cands)
            head = "🎯 My system rules"
        if not picks:
            await _say(chat, status, "🧠 The AI didn't find a good match in these results."
                       + (f"\n{html.escape(note)}" if note else "")
                       + "\nPick one from the list above yourself.")
            return False

        entry["ai_prev"] = list(entry.get("selected") or [])
        entry["selected"] = [i for i, _ in picks]
        sending_now = auto and not entry.get("sending") and torrent2.downloads_ready()
        if sending_now:
            # Mark it as sending BEFORE anything redraws the list: otherwise the results
            # message shows "📥 Download 1 selected" while the download already started.
            entry["sending"] = True
        else:
            await torrent2._rerender_results(context, tag, entry, fallback_chat=chat)
        results = entry.get("results", [])
        lines = [f"🧠 <b>AI pick</b> · {html.escape(head)} · {time.time() - t0:.0f}s"]
        if fallback:
            lines.append(f"<i>{html.escape(fallback[:200])}, so I picked by the rules.</i>")
        for i, why in picks[:15]:
            r = results[i]
            lines.append(f"\n<b>#{i + 1}</b> {html.escape((r.get('title') or '?')[:90])}\n"
                         f"🌱 {r.get('seeders', 0)} · 💾 {torrent2._human_size(int(r.get('size') or 0))}\n"
                         f"<i>{html.escape(why)}</i>")
        if len(picks) > 15:
            lines.append(f"\n… and {len(picks) - 15} more (all selected above)")
        if note:
            lines.append(f"\nℹ️ {html.escape(note)}")
        if "Claude" in source:
            lines.append(f"\n<i>{html.escape(source)}</i>")
        if sending_now:
            lines.append("\n📥 <b>Sending to qBittorrent</b>: progress is on the results message above.")
            await _say(chat, status, "\n".join(lines))
            print(f"[ai_pick] {tag}: sending {[i + 1 for i, _ in picks]} ({head})")
            # _send_batch redraws the results message as a progress tracker (no Download button)
            context.application.create_task(torrent2._send_batch(context, tag, entry, [i for i, _ in picks]))
            return True
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"📥 Download {'it' if len(picks) == 1 else f'all {len(picks)}'}",
                                  callback_data=f"dl:d:{tag}")],
            [InlineKeyboardButton("↩️ Undo", callback_data=f"at:u:{tag}")],
        ])
        await _say(chat, status, "\n".join(lines), kb)
        return True
    except Exception as e:  # noqa: BLE001 — never fail silently inside a background task
        print(f"[ai_pick] {tag} crashed: {e!r}")
        await _say(chat, status, f"🧠 AI pick failed: <code>{html.escape(repr(e)[:300])}</code>")
        return False
    finally:
        entry["ai_busy"] = False


# =============================================================
# 2) 📡 download monitor
# =============================================================
MON_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"n": {"type": "integer"},
                       "verdict": {"type": "string", "enum": ["wait", "replace", "remove"]},
                       "why": {"type": "string"}},
        "required": ["n", "verdict", "why"], "additionalProperties": False}}},
    "required": ["items"], "additionalProperties": False,
}
MON_SYSTEM = (
    "You look after downloads in qBittorrent on a home server. For each problem torrent, decide: "
    "'wait' (it will likely recover), 'replace' (find another release of the same thing) or "
    "'remove' (not worth keeping). No seeds for a long time or stuck on metadata usually means "
    "replace. Answer in JSON; 'why' is one short sentence for a non-expert."
)

ISSUE_TEXT = {
    "error": "qBittorrent reports an error",
    "missing": "its files are missing (drive or folder gone?)",
    "meta": "stuck fetching metadata (no peers have the torrent info)",
    "stalled": "stalled: nobody is sending data",
    "noprogress": "no progress",
    "slow": "very slow",
}
DEFAULT_VERDICT = {"error": "replace", "missing": "wait", "meta": "replace", "stalled": "replace",
                   "noprogress": "replace", "slow": "wait"}


def _load() -> dict:
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(st: dict) -> None:
    try:
        statefile.write_json(STATE_FILE, st)   # only when it changed
    except OSError:
        pass


def _dur(sec: float) -> str:
    sec = int(sec)
    if sec >= 86400:
        return f"{sec // 86400}d {sec % 86400 // 3600}h"
    if sec >= 3600:
        return f"{sec // 3600}h {sec % 3600 // 60}m"
    return f"{sec // 60}m"


def detect(t: dict, track: dict, now: float) -> tuple[str, str] | None:
    """(issue, detail) for an unfinished torrent, or None. `track` holds the last
    seen progress and when it last changed (updated here)."""
    state = t.get("state", "")
    prog = float(t.get("progress") or 0)
    if prog >= 1 or state.startswith(("paused", "stopped", "queued", "checking", "moving")) \
            or state in ("uploading", "stalledUP", "forcedUP"):
        return None
    if prog > track.get("p", -1) + 0.001:
        track["p"], track["t"] = prog, now
    track.setdefault("t", now)
    added = float(t.get("added_on") or now)
    last = max(float(t.get("last_activity") or 0), added)
    avail = t.get("availability")
    pct = f"{prog * 100:.0f}%"
    if state == "error":
        return "error", f"{pct} done"
    if state == "missingFiles":
        return "missing", f"{pct} done"
    if state == "metaDL" and now - added > META_MIN * 60:
        return "meta", f"for {_dur(now - added)}"
    if state == "stalledDL" and now - last > STALL_MIN * 60:
        seeds = f"{t.get('num_seeds', 0)} seeds"
        no_copy = " · no complete copy online" if isinstance(avail, (int, float)) and 0 <= avail < 1 else ""
        return "stalled", f"{pct} done · nothing for {_dur(now - last)} · {seeds}{no_copy}"
    if now - track["t"] > NOPROG_H * 3600:
        return "noprogress", f"stuck at {pct} for {_dur(now - track['t'])}"
    eta = int(t.get("eta") or 0)
    if state in ("downloading", "forcedDL") and SLOW_DAYS * 86400 < eta < 8640000:
        return "slow", f"{pct} done · ETA {_dur(eta)} at {int(t.get('dlspeed') or 0) // 1024} KB/s"
    return None


def search_name(title: str) -> str:
    """'The.Show.S02E05.1080p.WEB.x265-GRP' → 'The Show S02E05' for a new /dl search."""
    t = re.sub(r"[._]+", " ", title or "")
    m = re.search(r"\b(S\d{1,2}(?:E\d{1,3})?)\b", t, re.I)
    if m:
        return (t[:m.start()].strip() + " " + m.group(1).upper()).strip()
    m = re.search(r"\b(19|20)\d{2}\b", t)
    if m:
        return t[:m.end()].strip(" ([")
    m = re.search(r"\b(2160p|1080p|720p|480p|4k|web|bluray|hdtv)\b", t, re.I)
    return (t[:m.start()] if m else t).strip(" -([")


async def _verdicts(items: list[dict]) -> tuple[dict, str]:
    lines = [f"n={k + 1} | {it['name']} | problem: {ISSUE_TEXT[it['issue']]} ({it['detail']})"
             for k, it in enumerate(items)]
    try:
        text, source = await local_ai.ask("\n".join(lines), system=MON_SYSTEM, schema=MON_SCHEMA,
                                          allow_fallback=False)
        data = local_ai.parse_json(text)
        out = {}
        for x in data.get("items", []):
            n = int(x.get("n", 0)) - 1
            if 0 <= n < len(items) and x.get("verdict") in DEFAULT_VERDICT.values():
                out[n] = (x["verdict"], str(x.get("why") or ""))
        return out, source.split(" · ")[0]
    except Exception:  # noqa: BLE001 — PC off or bad answer: plain rules instead
        return {}, ""


_hash_by_short: dict[str, dict] = {}


def _mon_message(items: list[dict], verdicts: dict, ai_label: str) -> tuple[str, InlineKeyboardMarkup]:
    icon = {"wait": "⏳ wait", "replace": "🔁 replace", "remove": "🗑 remove"}
    lines = [f"📡 <b>{len(items)} download(s) need attention</b>"
             + (f"  <i>(advice: {html.escape(ai_label)})</i>" if ai_label else "")]
    rows = []
    for k, it in enumerate(items):
        v, why = verdicts.get(k, (DEFAULT_VERDICT[it["issue"]], ""))
        short = it["hash"][:12]
        _hash_by_short[short] = it
        lines.append(f"\n<b>{k + 1}.</b> {html.escape(it['name'][:80])}\n"
                     f"   ⚠️ {html.escape(ISSUE_TEXT[it['issue']])} · {html.escape(it['detail'])}\n"
                     f"   → <b>{icon[v]}</b>" + (f": <i>{html.escape(why)}</i>" if why else ""))
        rows.append([InlineKeyboardButton(f"{k + 1}: 📡", callback_data=f"at:ra:{short}"),
                     InlineKeyboardButton("🔍 Another", callback_data=f"at:fa:{short}"),
                     InlineKeyboardButton("🗑", callback_data=f"at:rm:{short}"),
                     InlineKeyboardButton("🔕", callback_data=f"at:ig:{short}")])
    lines.append("\n<i>📡 reannounce (ask trackers for peers again) · 🔍 search for another release · "
                 "🗑 remove with its files · 🔕 stop warning about it</i>")
    return "\n".join(lines)[:4000], InlineKeyboardMarkup(rows[:12])


async def monitor_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    if torrent2.pi_qbit_parked() and not torrent2.offsite_only():
        return            # off on purpose: nothing downloads there, so nothing can stall
    # (offsite box only: the list below is the offsite box's, whatever the Pi's old container does)
    try:
        torrents = await asyncio.to_thread(torrent2.qbit_downloads, "")
    except Exception as e:  # noqa: BLE001
        print(f"[ai_dl] qBittorrent unreachable: {e}")
        return
    st = _load()
    track, flagged, ignored = st.setdefault("track", {}), st.setdefault("flagged", {}), st.setdefault("ignored", [])
    now = time.time()
    fresh = []
    live = set()
    for t in torrents:
        h = t.get("hash", "")
        if not h:
            continue
        live.add(h)
        res = detect(t, track.setdefault(h, {}), now)
        if not res or h in ignored:
            flagged.pop(h, None)
            continue
        issue, detail = res
        f = flagged.setdefault(h, {"issue": issue, "count": 0, "notified": 0})
        if f["issue"] != issue:
            f.update(issue=issue, count=0, notified=0)
        f["count"] += 1
        if f["count"] >= 2 and not f["notified"]:
            f["notified"] = now
            fresh.append({"hash": h, "name": t.get("name", "?"), "issue": issue, "detail": detail})
    for d in (track, flagged):
        for h in [h for h in d if h not in live]:
            d.pop(h)
    st["ignored"] = [h for h in ignored if h in live]
    _save(st)
    if fresh and OWNER_ID:
        verdicts, label = await _verdicts(fresh)
        text, kb = _mon_message(fresh, verdicts, label)
        if _alert_log:
            _alert_log.note('downloads', text)
        try:
            await context.bot.send_message(OWNER_ID, text, parse_mode="HTML", reply_markup=kb)
        except TelegramError as e:
            print(f"[ai_dl] send failed: {e}")


# =============================================================
# 🎛 callbacks
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    parts = q.data.split(":", 2)
    action, arg = parts[1], parts[2] if len(parts) > 2 else ""
    chat = q.message.chat

    if action in ("p", "u"):
        entry = context.user_data.get(torrent2.PENDING_KEY, {}).get(arg)
        if not entry:
            await q.answer("These results expired. Run /dl again.", show_alert=True)
            return
        if action == "u":
            entry["selected"] = entry.pop("ai_prev", [])
            await q.answer("Undone")
            await torrent2._rerender_results(context, arg, entry, fallback_chat=chat)
            return
        if entry.get("ai_busy") or entry.get("sending"):
            await q.answer("Already on it…")
            return
        await q.answer("🧠 Asking the AI…")
        await context.bot.send_chat_action(chat.id, "typing")
        context.application.create_task(_ai_pick(context, chat, arg, entry, auto=AUTO_DOWNLOAD))
        return

    it = _hash_by_short.get(arg)
    if not it:
        await q.answer("That warning is old; wait for the next check.", show_alert=True)
        return
    qb = torrent2.qbit_routed()   # the Pi's qBittorrent, or the offsite box's for a torrent that is there
    try:
        if action == "ra":
            await asyncio.to_thread(qb.reannounce, [it["hash"]])
            await q.answer("📡 Asked the trackers for peers again")
        elif action == "fa":
            await q.answer()
            await chat.send_message(f"🔍 Tap to copy, then send it:\n<code>/dl {html.escape(search_name(it['name']))}</code>",
                                    parse_mode="HTML")
        elif action == "rm":
            await q.answer()
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🗑 Yes, delete it and its files",
                                                             callback_data=f"at:RM:{arg}")]])
            await chat.send_message(f"Delete <b>{html.escape(it['name'][:80])}</b> and its downloaded files?",
                                    parse_mode="HTML", reply_markup=kb)
        elif action == "RM":
            await asyncio.to_thread(qb.delete, [it["hash"]], True)
            await q.answer("Deleted")
            await q.edit_message_text(f"🗑 Deleted {it['name'][:80]}")
        elif action == "ig":
            st = _load()
            if it["hash"] not in st.setdefault("ignored", []):
                st["ignored"].append(it["hash"])
            _save(st)
            await q.answer("🔕 Won't warn about this one again")
    except Exception as e:  # noqa: BLE001
        await q.answer(f"Failed: {str(e)[:150]}", show_alert=True)


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^at:"))
    if app.job_queue and INTERVAL > 0 and OWNER_ID:
        app.job_queue.run_repeating(monitor_job, interval=INTERVAL, first=90, name="ai_dl_monitor")
    print(f"✅ 🧠 AI pick + download monitor registered "
          f"(monitor {'every ' + str(INTERVAL) + 's' if INTERVAL > 0 and OWNER_ID else 'off'})")
