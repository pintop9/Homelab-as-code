"""
⬇️ Downloads views for gsbot2
=================================================================
Two views over the torrents of the sources picked under 🔀 Sources
(default: the bot's own, Sonarr's and Radarr's; 👤 Other can be added):

  • 🟢 Running (default) — incomplete torrents with live progress. While the
    view is open the message is re-edited every DOWNLOADS_LIVE_INTERVAL
    seconds ("streaming" the progress) until nothing is downloading, the
    user navigates away, or DOWNLOADS_LIVE_MAX_MINUTES elapses.
  • 📚 Past — completed torrents, newest first, paginated.
  • 🌱 Seeding / 🔎 Filter / ⚡ Force start — every torrent in qBittorrent,
    filtered by status, source (tg-bot or other) and tag: downloads_filter.py.

Callback data prefix: "dv:" (kept distinct from torrent2's "^dl:" pattern).
  dv:run          open Running view (and go live)
  dv:past:<page>  open Past view at page
  dv:live         resume live updates on the Running view
  dv:stop         stop live updates
  dv:del:<page>   🗑 pick a download to delete
  dv:delc:<h16>   confirm (remove only / delete + files)
  dv:DEL:<h16>:k|f  do it (k = keep files, f = delete files)
  dv:vs:m:<r|p>          🔀 Sources chooser (r = back to Running, p = Past)
  dv:vs:t:<src>:<r|p>    add / remove a source (bot · sonarr · radarr · other)
  dv:vs:o:<src>:<r|p>    show only that source
  dv:vs:d:<r|p>          back to the default sources
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import time
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, RetryAfter, TelegramError

import downloads_filter as dfilter
import torrent2 as torrent


def _env(name: str, default: str) -> str:
    return (os.environ.get(name, default) or "").strip()


LIVE_INTERVAL = max(3, int(_env("DOWNLOADS_LIVE_INTERVAL", "5")))
LIVE_MAX_SECONDS = max(1, int(_env("DOWNLOADS_LIVE_MAX_MINUTES", "15"))) * 60
PAST_PAGE_SIZE = max(3, int(_env("DOWNLOADS_PAST_PAGE_SIZE", "8")))
RUNNING_MAX = 12
# Unset → the 🔀 Sources choice (bot, Sonarr, Radarr by default).
# Set → that one qBit category only, no source picker; empty string → every torrent.
_CATEGORY = os.environ.get("DOWNLOADS_CATEGORY")


def _fixed_category() -> str | None:
    return None if _CATEGORY is None else _CATEGORY.strip()


# qBittorrent states that mean "actively moving data / about to".
_ACTIVE_STATES = {"downloading", "forcedDL", "metaDL", "forcedMetaDL",
                  "allocating", "checkingDL", "checkingResumeData", "moving"}
_WAITING_STATES = {"stalledDL", "queuedDL"}
_PAUSED_STATES = {"pausedDL", "stoppedDL"}


# =============================================================
# helpers
# =============================================================
def _hb(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} PB"


def _dur(seconds: int) -> str:
    if seconds < 0 or seconds >= 8640000:
        return "∞"
    if seconds < 60:
        return f"{seconds}s"
    m, s = divmod(seconds, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h {m:02d}m"
    d, h = divmod(h, 24)
    return f"{d}d {h}h"


def _bar(pct: float, width: int = 14) -> str:
    pct = max(0.0, min(100.0, pct))
    filled = int(round(width * pct / 100))
    return "█" * filled + "░" * (width - filled)


def _shown(name: str) -> str:
    """Name as shown: site tags like "www.UIndex.com - " dropped (the real name stays as it is)."""
    try:
        import renamer
        return renamer.shown_name(name)
    except Exception:  # noqa: BLE001
        return name


def _state_icon(state: str) -> str:
    if state in _ACTIVE_STATES:
        return "⬇️"
    if state in _WAITING_STATES:
        return "🟡"
    if state in _PAUSED_STATES:
        return "⏸"
    if state in ("error", "missingFiles"):
        return "🔴"
    return "📥"


def _state_label(state: str) -> str:
    return {
        "downloading": "downloading", "forcedDL": "forced", "metaDL": "fetching metadata",
        "forcedMetaDL": "fetching metadata", "allocating": "allocating space",
        "checkingDL": "checking", "checkingResumeData": "checking", "moving": "moving",
        "stalledDL": "stalled (no peers)", "queuedDL": "queued",
        "pausedDL": "paused", "stoppedDL": "stopped",
        "error": "error", "missingFiles": "missing files",
    }.get(state, state or "unknown")


def _is_complete(t: dict) -> bool:
    return float(t.get("progress") or 0) >= 1.0


def fetch_torrents(sources=None) -> list[dict]:
    fixed = _fixed_category()
    if fixed is not None:
        return torrent.qbit_downloads(category=fixed)
    return dfilter.filter_sources(torrent.qbit_downloads_all(), sources)


def _sources(context, chat_id: int | None) -> list[str] | None:
    """The chat's source choice, or None when DOWNLOADS_CATEGORY fixes the view."""
    if _fixed_category() is not None:
        return None
    return dfilter.view_sources(context, chat_id)


def split_torrents(items: list[dict]) -> tuple[list[dict], list[dict]]:
    running = [t for t in items if not _is_complete(t)]
    past = [t for t in items if _is_complete(t)]
    # Oldest added first, so the newest download sits at the bottom.
    running.sort(key=lambda t: int(t.get("added_on") or 0))
    past.sort(key=lambda t: int(t.get("completion_on") or 0), reverse=True)
    return running, past


def visible_running(running: list[dict]) -> list[dict]:
    """What the Running view shows: still downloading, failed ones left out
    (they live under 🧹 Failed). Offsite box ones always show: 🧹 Failed doesn't cover the offsite box."""
    return [t for t in running if t.get("_where") == "offsite" or not failure_reason(t)]


def _count_active(running: list[dict]) -> int:
    return sum(1 for t in visible_running(running)
               if (t.get("state") or "") in _ACTIVE_STATES | _WAITING_STATES)


# =============================================================
# rendering
# =============================================================
def _sources_text(sources) -> str:
    names = dict(dfilter.VIEW_SOURCES)
    return " · ".join(names[k] for k in dfilter.clean_sources(sources))


def _header(view: str, running: list[dict], past: list[dict], sources=None) -> str:
    cat = _fixed_category()
    if cat is None:
        cat_txt = _sources_text(sources)
    else:
        cat_txt = f"<code>{html.escape(cat)}</code>" if cat else "<i>all categories</i>"
    n_run = len(visible_running(running))
    tab_run = f"<b>[🟢 Running {n_run}]</b>" if view == "run" else f"🟢 Running {n_run}"
    tab_past = f"<b>[📚 Past {len(past)}]</b>" if view == "past" else f"📚 Past {len(past)}"
    head = f"⬇️ <b>Downloads</b> · {cat_txt}\n{tab_run}   {tab_past}"
    if cat is None and torrent.pi_qbit_down():
        head += f"\n<i>⏸ {html.escape(torrent.pi_qbit_note(), quote=False)}</i>"
    return head


def render_running(running: list[dict], past: list[dict], *, live: bool,
                   just_finished: list[str] | None = None, live_note: str = "",
                   sources=None) -> str:
    lines = [_header("run", running, past, sources)]
    now = datetime.now().strftime("%H:%M:%S")
    if live:
        lines.append(f"🔴 <b>LIVE</b> · updated {now} · every {LIVE_INTERVAL}s")
    else:
        lines.append(f"<i>Updated {now}</i>" + (f" · {html.escape(live_note)}" if live_note else ""))

    for name in just_finished or []:
        lines.append(f"✅ <b>Finished:</b> {html.escape(_shown(name)[:70])}")

    n_failed = len(running) - len(visible_running(running))
    running = visible_running(running)
    if n_failed:
        lines.append(f"<i>🧹 {n_failed} failed download(s) hidden — tap 🧹 Failed</i>")

    if not running:
        lines.append("")
        lines.append("😴 <i>Nothing downloading right now.</i>")
        if past:
            lines.append(f"<i>{len(past)} completed download(s) — tap 📚 Past.</i>")
        return "\n".join(lines)

    total_dl = sum(int(t.get("dlspeed") or 0) for t in running)
    total_ul = sum(int(t.get("upspeed") or 0) for t in running)
    lines.append(f"Σ ⬇️ <b>{_hb(total_dl)}/s</b> · ⬆️ {_hb(total_ul)}/s · "
                 f"{_count_active(running)} active / {len(running)} downloading · oldest first")
    if len(running) > RUNNING_MAX:
        lines.append(f"<i>… {len(running) - RUNNING_MAX} older one(s) not shown</i>")

    for t in running[-RUNNING_MAX:]:
        state = t.get("state") or ""
        pct = float(t.get("progress") or 0) * 100
        size = int(t.get("size") or t.get("total_size") or 0)
        done = int(t.get("completed") or t.get("downloaded") or 0)
        dl = int(t.get("dlspeed") or 0)
        eta = int(t.get("eta") if t.get("eta") is not None else -1)
        seeds, peers = t.get("num_seeds", 0), t.get("num_leechs", 0)
        name = html.escape(_shown(t.get("name") or "Unknown")[:70])
        lines.append("")
        lines.append(f"{_state_icon(state)} <b>{name}</b>")
        lines.append(f"    {dfilter.status_badge(t)}")
        badges = dfilter._badges(t)
        if badges:
            lines.append(f"    {badges}")
        lines.append(f"<code>{_bar(pct)}</code> <b>{pct:.1f}%</b>"
                     + (" · ⚡ <i>forced</i>" if state in ("forcedDL", "forcedMetaDL") else ""))
        detail = f"💾 {_hb(done)} / {_hb(size)}"
        if state in ("metaDL", "forcedMetaDL"):
            added = int(t.get("added_on") or 0)
            waited = int(time.time() - added) if added else -1
            detail = f"🧲 fetching metadata" + (f" for {_dur(waited)}" if waited >= 0 else "")
            if waited >= 180:
                detail += " · <i>no peers have it — likely dead, remove &amp; pick another</i>"
        elif state in _ACTIVE_STATES:
            detail += f" · ⬇️ {_hb(dl)}/s · ⏳ {_dur(eta)}"
        else:
            detail += f" · <i>{html.escape(_state_label(state))}</i>"
        lines.append(detail)
        added = int(t.get("added_on") or 0)
        when = datetime.fromtimestamp(added).strftime("%d/%m %H:%M") if added > 0 else "?"
        lines.append(f"🌱 {seeds} seeds · 👥 {peers} peers · 📅 added {when}")
    return "\n".join(lines)


def render_past(running: list[dict], past: list[dict], page: int,
                sources=None) -> tuple[str, int, int]:
    total_pages = max(1, (len(past) + PAST_PAGE_SIZE - 1) // PAST_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    lines = [_header("past", running, past, sources)]
    if not past:
        lines.append("\n<i>No completed downloads yet.</i>")
        return "\n".join(lines), page, total_pages
    total_size = sum(int(t.get("size") or t.get("total_size") or 0) for t in past)
    lines.append(f"<i>{len(past)} completed · {_hb(total_size)} total · newest first"
                 + (f" · page {page + 1}/{total_pages}" if total_pages > 1 else "") + "</i>")
    for t in past[page * PAST_PAGE_SIZE:(page + 1) * PAST_PAGE_SIZE]:
        name = html.escape(_shown(t.get("name") or "Unknown")[:75])
        size = int(t.get("size") or t.get("total_size") or 0)
        comp = int(t.get("completion_on") or 0)
        when = datetime.fromtimestamp(comp).strftime("%Y-%m-%d %H:%M") if comp > 0 else "?"
        ratio = float(t.get("ratio") or 0)
        state = t.get("state") or ""
        seeding = "🌱 seeding" if state in ("uploading", "stalledUP", "forcedUP", "queuedUP") else "✔️ done"
        path = t.get("content_path") or t.get("save_path") or ""
        lines.append("")
        lines.append(f"✅ <b>{name}</b>")
        lines.append(f"    {dfilter.status_badge(t)}")
        lines.append(f"💾 {_hb(size)} · 📅 {when} · ⚖️ {ratio:.2f} · {seeding}")
        badges = dfilter._badges(t)
        if badges:
            lines.append(badges)
        if path:
            lines.append(f"📁 <code>{html.escape(path[:90])}</code>")
    return "\n".join(lines), page, total_pages


def _nav_row() -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton("⬅️ Back", callback_data="nav:back"),
            InlineKeyboardButton("🏠 Menu", callback_data="nav:home")]


def _sources_button(sources, view: str) -> list[InlineKeyboardButton]:
    """One row with the 🔀 Sources picker; empty when DOWNLOADS_CATEGORY fixes the view."""
    if sources is None:
        return []
    sel = dfilter.clean_sources(sources)
    px = (InlineKeyboardButton("↺ All sources", callback_data=f"dv:pxv:d:{view}") if sel == ["px"]
          else InlineKeyboardButton("🔐 PrivIndex only", callback_data=f"dv:pxv:o:{view}"))
    return [InlineKeyboardButton(f"🔀 Sources: {dfilter.sources_label(sources)} ▾",
                                 callback_data=f"dv:vs:m:{view}"), px]


def _speed_row() -> list[list[InlineKeyboardButton]]:
    """⚡ Speed control limits a qBittorrent on the Pi (a share of the VPN's speed): no row without one."""
    return [] if torrent.offsite_only() else [[InlineKeyboardButton("⚡ Speed control", callback_data="dv:speed")]]


def running_keyboard(live: bool, n_failed: int = 0, sources=None) -> InlineKeyboardMarkup:
    row2 = [InlineKeyboardButton("📄 Episodes %", callback_data="dv:files:0"),
            InlineKeyboardButton("📂 Move", callback_data="dv:mv"),
            InlineKeyboardButton("🗑 Delete", callback_data="dv:del:0")]
    if torrent.offsite_only():   # the offsite box's category decides where a download lands: nothing to move
        del row2[1]
    row3 = [InlineKeyboardButton(f"🧹 Failed ({n_failed})", callback_data="dv:fail")] if n_failed else []
    tools = [InlineKeyboardButton("⚡ Force start", callback_data="dv:fq"),
             InlineKeyboardButton("🔁 Replace slow", callback_data="dv:rpl:0"),
             InlineKeyboardButton("🏷 Filter & tags", callback_data="dv:br:0")]
    src_row = _sources_button(sources, "r")
    return InlineKeyboardMarkup([
        dfilter._tabs("run")] + ([src_row] if src_row else []) + [
        tools, row2] + ([row3] if row3 else []) + _speed_row() + [
        [InlineKeyboardButton("⏸ Stop live", callback_data="dv:stop") if live
         else InlineKeyboardButton("▶️ Go live", callback_data="dv:live"),
         InlineKeyboardButton("🔄 Refresh", callback_data="dv:run")],
        _nav_row(),
    ])


def past_keyboard(page: int, total_pages: int, sources=None) -> InlineKeyboardMarkup:
    src_row = _sources_button(sources, "p")
    rows = [dfilter._tabs("past")] + ([src_row] if src_row else []) + _speed_row() + [
            [InlineKeyboardButton("🏷 Filter & tags", callback_data="dv:br:0"),
             InlineKeyboardButton("🗑 Delete", callback_data="dv:del:0")]]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Newer", callback_data=f"dv:past:{page - 1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("▶️ Older", callback_data=f"dv:past:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append(_nav_row())
    return InlineKeyboardMarkup(rows)


# =============================================================
# ⚡ qBittorrent download speed control
# =============================================================
SPEED_STATE_FILE = _env("DOWNLOADS_SPEED_STATE_FILE", os.path.join(
    os.path.expanduser("~/.local/state/gsbot"), "downloads-speed.json"))
SPEED_PRESETS = (10, 25, 50, 75, 100)


def _speed_state() -> dict:
    try:
        with open(SPEED_STATE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_speed_state(data: dict) -> None:
    directory = os.path.dirname(SPEED_STATE_FILE)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    tmp = SPEED_STATE_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, SPEED_STATE_FILE)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _speed_baseline() -> float | None:
    """Last measured VPN download speed in Mbit/s, i.e. qBittorrent's route."""
    try:
        import speedtest
        with open(speedtest.STATE_FILE, encoding="utf-8") as fh:
            result = json.load(fh)
        value = (result.get("vpn") or {}).get("down")
        value = float(value)
        return value if value > 0 else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _speed_limit_bytes(percent: int, baseline_mbps: float) -> int:
    # Mbit/s -> bytes/s; qBittorrent Web API limits are bytes per second.
    return max(1, int(baseline_mbps * 1_000_000 / 8 * percent / 100))


def _speed_text() -> tuple[str, InlineKeyboardMarkup]:
    state = _speed_state()
    percent = int(state.get("percent", 50))
    baseline = _speed_baseline()
    try:
        qb = torrent.qbit_routed()
        _status, body = qb._call("/api/v2/transfer/limit")
        current = json.loads(body.decode("utf-8", errors="replace"))
        current_limit = int(current.get("dl_limit", 0))
    except Exception as exc:
        current_limit = -1
        error = str(exc)[:150]
    else:
        error = ""
    if baseline:
        target = _speed_limit_bytes(percent, baseline)
        target_mbps = target * 8 / 1_000_000
        bar = "▰" * round(percent / 10) + "▱" * (10 - round(percent / 10))
        lines = [f"⚡ <b>qBittorrent download speed</b>",
                 f"<code>{bar}</code> <b>{percent}%</b>",
                 f"📶 VPN speed-test baseline: <b>{baseline:.1f} Mbit/s</b>",
                 f"🎯 Selected limit: <b>{target_mbps:.1f} Mbit/s</b> · <b>{_hb(target)}/s</b>",
                 f"🔧 qBittorrent: {'Unlimited' if current_limit == 0 else (_hb(current_limit) + '/s' if current_limit > 0 else 'unavailable')}"]
    else:
        lines = ["⚡ <b>qBittorrent download speed</b>",
                 "📶 No VPN speed-test result saved yet.",
                 "Run a test to measure the actual download route before applying a percentage.",
                 f"🔧 qBittorrent: {'Unlimited' if current_limit == 0 else (_hb(current_limit) + '/s' if current_limit > 0 else 'unavailable')}"]
    if error:
        lines.append(f"⚠️ {html.escape(error)}")
    rows = [[InlineKeyboardButton(("● " if percent == p else "") + f"{p}%", callback_data=f"dv:spct:{p}")
             for p in SPEED_PRESETS]]
    rows.append([InlineKeyboardButton("➖ 5%", callback_data="dv:sadj:-5"),
                 InlineKeyboardButton("➕ 5%", callback_data="dv:sadj:5")])
    rows.append([InlineKeyboardButton("🧪 Measure VPN speed", callback_data="dv:sp test".replace(" ", "")),
                 InlineKeyboardButton("♾ Unlimited", callback_data="dv:sunlim")])
    rows.append([InlineKeyboardButton("⬅️ Downloads", callback_data="dv:run")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def show_speed(query, context) -> None:
    text, keyboard = _speed_text()
    await _edit(context.bot, query.message.chat_id, query.message.message_id, text, keyboard)


async def _run_speed_test(query, context) -> None:
    await _edit(context.bot, query.message.chat_id, query.message.message_id,
                "🧪 Measuring download speed through the VPN… this may take about 10–20 seconds.")
    try:
        import speedtest
        result = await asyncio.to_thread(speedtest.test_vpn)
        if result.get("down") is None:
            raise RuntimeError(result.get("error") or "Speed test returned no download result.")
        try:
            with open(speedtest.STATE_FILE, encoding="utf-8") as fh:
                entry = json.load(fh)
            if not isinstance(entry, dict):
                entry = {}
        except (OSError, ValueError):
            entry = {}
        entry.update({"time": time.time(), "vpn": result})
        speedtest._save(entry)
        text, keyboard = _speed_text()
        await _edit(context.bot, query.message.chat_id, query.message.message_id,
                    "✅ VPN speed test complete.\n\n" + text, keyboard)
    except Exception as exc:
        text, keyboard = _speed_text()
        await _edit(context.bot, query.message.chat_id, query.message.message_id,
                    text + f"\n\n⚠️ Speed test failed: {html.escape(str(exc)[:180])}", keyboard)


async def _apply_speed_limit(query, context, percent: int) -> None:
    baseline = _speed_baseline()
    if not baseline:
        await query.answer("Run the VPN speed test first.", show_alert=True)
        return
    percent = max(5, min(100, int(percent)))
    limit = _speed_limit_bytes(percent, baseline)
    try:
        await asyncio.to_thread(torrent.qbit_routed()._call,
                                "/api/v2/transfer/setDownloadLimit", {"limit": str(limit)})
        _save_speed_state({"percent": percent, "applied_limit": limit, "baseline_mbps": baseline,
                           "updated_at": time.time()})
        await query.answer(f"Download limit set to {percent}%")
    except Exception as exc:
        await query.answer(f"Couldn't update qBittorrent: {str(exc)[:160]}", show_alert=True)
        return
    text, keyboard = _speed_text()
    await _edit(context.bot, query.message.chat_id, query.message.message_id, text, keyboard)


# =============================================================
# 📄 per-file (episode) progress
# =============================================================
_MEDIA_EXT = (".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov", ".wmv")
FILES_PER_PAGE = 3          # torrents per page
FILES_MAX_LINES = 25        # files shown per torrent


def _file_label(name: str) -> str:
    base = name.rsplit("/", 1)[-1]
    m = torrent._EP_TAG_RE.search(base)
    tag = f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}" if m else ""
    short = base if len(base) <= 48 else base[:45] + "…"
    return f"<code>{tag}</code> {html.escape(short)}" if tag else html.escape(short)


def _files_sort_key(f: dict) -> tuple:
    return torrent._episode_sort_key(f.get("name", "").rsplit("/", 1)[-1])


def fetch_files(items: list[dict]) -> dict[str, list[dict]]:
    qb = torrent.qbit_routed()
    out = {}
    for t in items:
        try:
            out[t["hash"]] = qb.files(t["hash"])
        except Exception as e:
            print(f"[downloads] files() failed for {t.get('name')}: {e}")
            out[t["hash"]] = []
    return out


def render_files(running: list[dict], files: dict[str, list[dict]], page: int) -> tuple[str, int, int]:
    lines = ["📄 <b>Episodes — per-file progress</b>",
             f"<i>Updated {datetime.now().strftime('%H:%M:%S')}</i>"]
    if not running:
        lines.append("\n😴 <i>Nothing downloading right now.</i>")
        return "\n".join(lines), 0, 1
    total_pages = max(1, (len(running) + FILES_PER_PAGE - 1) // FILES_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    for t in running[page * FILES_PER_PAGE:(page + 1) * FILES_PER_PAGE]:
        pct = float(t.get("progress") or 0) * 100
        lines.append("")
        lines.append(f"{_state_icon(t.get('state') or '')} <b>{html.escape(_shown(t.get('name') or '?')[:60])}</b> "
                     f"· {pct:.1f}%")
        fl = [f for f in files.get(t["hash"], []) if f.get("priority", 1) != 0]
        media = [f for f in fl if f.get("name", "").lower().endswith(_MEDIA_EXT)] or fl
        if not media:
            lines.append("   <i>no file list yet (waiting for metadata)</i>")
            continue
        media.sort(key=_files_sort_key)
        done = sum(1 for f in media if float(f.get("progress") or 0) >= 1)
        lines.append(f"   <i>{done}/{len(media)} file(s) complete</i>")
        for f in media[:FILES_MAX_LINES]:
            fp = float(f.get("progress") or 0) * 100
            mark = "✅" if fp >= 100 else ("⬇️" if fp > 0 else "▫️")
            lines.append(f"   {mark} <code>{_bar(fp, 8)}</code> {fp:5.1f}%  {_file_label(f.get('name', ''))}")
        if len(media) > FILES_MAX_LINES:
            lines.append(f"   <i>… and {len(media) - FILES_MAX_LINES} more</i>")
    if total_pages > 1:
        lines.append(f"\n<i>page {page + 1}/{total_pages}</i>")
    text = "\n".join(lines)
    return (text[:4000] + "\n…") if len(text) > 4000 else text, page, total_pages


def files_keyboard(page: int, total_pages: int) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton("🟢 Running", callback_data="dv:run"),
             InlineKeyboardButton("🔄 Refresh", callback_data=f"dv:files:{page}")]]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"dv:files:{page - 1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("▶️ Next", callback_data=f"dv:files:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append(_nav_row())
    return InlineKeyboardMarkup(rows)


async def show_files(query, context, page: int = 0) -> None:
    msg = query.message
    stop_live(context, msg.chat_id)
    try:
        running, _ = await _load(context, msg.chat_id)
        files = await asyncio.to_thread(fetch_files, running[page * FILES_PER_PAGE:(page + 1) * FILES_PER_PAGE]
                                        if running else [])
    except Exception as e:
        await _edit(context.bot, msg.chat_id, msg.message_id, _error_text(e), files_keyboard(0, 1))
        return
    text, page, total = render_files(running, files, page)
    await _edit(context.bot, msg.chat_id, msg.message_id, text, files_keyboard(page, total))


# =============================================================
# 🧹 failed downloads — remove from qBittorrent AND delete partial files
# =============================================================
FAILED_META_MINUTES = int(_env("DOWNLOADS_FAILED_META_MINUTES", "10"))
FAILED_STALL_HOURS = float(_env("DOWNLOADS_FAILED_STALL_HOURS", "6"))


def failure_reason(t: dict) -> str:
    """Why a torrent counts as failed, or "" if it doesn't."""
    st = t.get("state") or ""
    now = time.time()
    if float(t.get("progress") or 0) >= 1:
        return ""
    if st == "error":
        return "qBittorrent error"
    if st == "missingFiles":
        return "files missing on disk"
    added = int(t.get("added_on") or now)
    if st in ("metaDL", "forcedMetaDL") and now - added >= FAILED_META_MINUTES * 60:
        return f"no metadata after {_dur(int(now - added))}"
    if st in ("stalledDL",) and int(t.get("num_complete") or 0) == 0:
        last = int(t.get("last_activity") or 0) or added
        if now - last >= FAILED_STALL_HOURS * 3600:
            return f"no seeders, nothing received for {_dur(int(now - last))}"
    return ""


def find_failed(running: list[dict]) -> list[dict]:
    out = []
    for t in running:
        if t.get("_where") == "offsite":   # the bot doesn't delete on the offsite box
            continue
        why = failure_reason(t)
        if why:
            out.append(dict(t, _why=why))
    return out


def render_failed(failed: list[dict]) -> str:
    if not failed:
        return ("🧹 <b>Failed downloads</b>\n\n✅ Nothing failed right now.\n\n"
                f"<i>Counts as failed: qBittorrent error / missing files, no metadata after "
                f"{FAILED_META_MINUTES} min, or no seeders and nothing received for "
                f"{FAILED_STALL_HOURS:g} h.</i>")
    on_disk = sum(int(t.get("downloaded") or t.get("completed") or 0) for t in failed)
    lines = [f"🧹 <b>Failed downloads ({len(failed)})</b>",
             f"<i>Deleting removes them from qBittorrent <b>and</b> deletes any partly "
             f"downloaded files from disk ({_hb(on_disk)} total).</i>", ""]
    for i, t in enumerate(failed, 1):
        got = int(t.get("downloaded") or t.get("completed") or 0)
        pct = float(t.get("progress") or 0) * 100
        lines.append(f"<b>{i}.</b> 🔴 <b>{html.escape(_shown(t.get('name') or '?')[:70])}</b>")
        lines.append(f"   {html.escape(t['_why'])} · {pct:.1f}% · 💾 {_hb(got)} on disk")
    return "\n".join(lines)


def failed_keyboard(failed: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    if failed:
        rows.append([InlineKeyboardButton(f"🗑 Delete all {len(failed)} + files", callback_data="dv:fdel:all")])
        row = []
        for i, t in enumerate(failed[:12], 1):
            row.append(InlineKeyboardButton(f"🗑 #{i}", callback_data=f"dv:fdel:{t['hash'][:16]}"))
            if len(row) == 4:
                rows.append(row); row = []
        if row:
            rows.append(row)
    rows.append([InlineKeyboardButton("🟢 Running", callback_data="dv:run"),
                 InlineKeyboardButton("🔄 Refresh", callback_data="dv:fail")])
    rows.append(_nav_row())
    return InlineKeyboardMarkup(rows)


# qBittorrent paths are paths INSIDE its container (/shows_downloads/...).
# The bot runs on the host, so leftovers are cleaned through the container's
# bind mounts (docker inspect) — e.g. /shows_downloads → /storage/shows.
QBIT_CONTAINER = _env("QBIT_CONTAINER", "qbittorrent")
_MAP_CACHE: dict = {"ts": 0.0, "mounts": []}


def _qbit_mounts() -> list[tuple[str, str]]:
    if time.time() - _MAP_CACHE["ts"] < 300:
        return _MAP_CACHE["mounts"]
    pairs: list[tuple[str, str]] = []
    try:
        import mediamounts
        running, mounts, _err = mediamounts.inspect(QBIT_CONTAINER)
        pairs = [((m.get("Destination") or "").rstrip("/"), (m.get("Source") or "").rstrip("/"))
                 for m in mounts if m.get("Destination") and m.get("Source")]
    except Exception as e:
        print(f"[downloads] can't read {QBIT_CONTAINER} mounts: {e!r}")
    _MAP_CACHE.update(ts=time.time(), mounts=pairs)
    return pairs


def host_path(qbit_path: str) -> str | None:
    """Host path for a path as qBittorrent reports it (None = not reachable)."""
    p = (qbit_path or "").rstrip("/")
    if not p:
        return None
    best = None
    for dest, src in _qbit_mounts():
        if p == dest or p.startswith(dest + "/"):
            if best is None or len(dest) > len(best[0]):
                best = (dest, src)
    if best:
        return best[1] + p[len(best[0]):]
    return p if os.path.isabs(p) and os.path.lexists(os.path.dirname(p) or "/") else None


def _top_entries(t: dict, files: list[dict]) -> set[str]:
    """Top-level entries (qBit paths) that belong to a torrent: its own folder,
    or each file/folder it put directly into the save path (after /rename)."""
    sp = (t.get("save_path") or "").rstrip("/")
    out = set()
    for f in files:
        first = (f.get("name") or "").split("/")[0]
        if first and sp:
            out.add(f"{sp}/{first}")
    return out


def _all_files(path: str) -> list[str]:
    if os.path.isfile(path) or os.path.islink(path):
        return [path]
    out = []
    for root, _dirs, names in os.walk(path):
        out += [os.path.join(root, n) for n in names]
    return out


def delete_completely(hashes: list[str]) -> dict:
    """Delete torrents + their data and make sure NOTHING is left behind.

    qBittorrent only deletes the files that are part of the torrent, so
    anything else in the torrent's folder (.nfo/.srt added later, Plex/macOS
    junk, .!qB parts, empty Season folders) used to stay on disk. After qBit
    is done, the bot removes what's left of each torrent's own folder —
    except files that another torrent still uses (e.g. two seasons renamed
    into the same "Ted Lasso" folder), and never the save path itself.

    Returns {"left": hashes still in qBit, "cleaned": [host paths removed],
             "kept": [(path, why)], "trash": bool}."""
    qb = torrent.qbit_routed()
    info = {t["hash"]: t for t in qb.info(hashes)}
    targets: dict[str, set[str]] = {}
    for h, t in info.items():
        try:
            files = qb.files(h)
        except Exception:
            files = []
        tops = _top_entries(t, files)
        cp = (t.get("content_path") or "").rstrip("/")
        if cp and cp != (t.get("save_path") or "").rstrip("/"):
            tops.add(cp)
        targets[h] = tops
    trash = False
    try:
        _st, body = qb._call("/api/v2/app/preferences")
        trash = "trash" in str(__import__("json").loads(body).get("torrent_content_remove_option", "")).lower()
    except Exception:
        pass

    qb.delete(hashes, True)
    left = list(hashes)
    for _ in range(20):
        time.sleep(0.5)
        left = [t["hash"] for t in qb.info(hashes)]
        if not left:
            break
    report = {"left": left, "cleaned": [], "kept": [], "trash": trash}
    if left:
        return report
    import media_host
    if media_host.on_media(QBIT_CONTAINER):
        # qBittorrent's files are on the media PC: qBittorrent deleted them itself; the bot
        # doesn't delete files on another machine over SSH (too easy to hit the wrong path)
        report["kept"].append(("(media PC)", "leftover clean-up only runs where the bot runs"))
        return report

    # what other torrents still use (never touch those files)
    others = [t for t in qb.downloads(category="") if t["hash"] not in hashes]
    used: list[str] = []
    for t in others:
        sp = (t.get("save_path") or "").rstrip("/")
        cp = (t.get("content_path") or "").rstrip("/")
        # Use the exact file list: after /rename two seasons share "Show/", and
        # qBit reports that whole folder as each one's content_path.
        try:
            names = [f.get("name") for f in qb.files(t["hash"]) if f.get("name")]
        except Exception:
            names = []
        if names:
            used += [f"{sp}/{n}" for n in names]
        elif cp:
            used.append(cp)
    used_host = [hp for hp in (host_path(u) for u in used) if hp]
    save_roots = {host_path((t.get("save_path") or "").rstrip("/")) for t in list(info.values()) + others}
    save_roots |= {host_path(p) for p in (torrent.QBIT_SHOWS_PATH, torrent.QBIT_MOVIES_PATH,
                                          torrent.QBIT_SAVE_PATH, getattr(torrent, "QBIT_AUDIOBOOKS_PATH", ""))}
    save_roots.discard(None)

    time.sleep(1)  # qBit removes files right after the torrent — let it finish
    for h, tops in targets.items():
        for top in sorted(tops, key=len):
            hp = host_path(top)
            if not hp or not os.path.lexists(hp):
                continue
            if hp in save_roots or hp == "/" or hp.count("/") < 2:
                report["kept"].append((hp, "is a download root"))
                continue
            shared = [u for u in used_host if u == hp or u.startswith(hp + "/")]
            removed = 0
            for f in _all_files(hp):
                # an unfinished file of another torrent is on disk as name.!qB
                if any(f in (u, u + ".!qB") or f.startswith(u.rstrip("/") + "/") for u in shared):
                    continue
                try:
                    os.remove(f)
                    removed += 1
                except OSError as e:
                    report["kept"].append((f, e.strerror or str(e)))
            # empty folders bottom-up (shared ones stay as long as they hold something)
            if os.path.isdir(hp) and not os.path.islink(hp):
                for root, dirs, _names in os.walk(hp, topdown=False):
                    for d in dirs:
                        try:
                            os.rmdir(os.path.join(root, d))
                        except OSError:
                            pass
                try:
                    os.rmdir(hp)
                except OSError:
                    pass
            if removed or not os.path.lexists(hp):
                report["cleaned"].append(hp)
            if shared:
                report["kept"].append((hp, f"still used by another torrent ({len(shared)} item(s))"))
    if report["cleaned"]:
        print(f"[downloads] removed leftovers qBittorrent didn't delete: {report['cleaned']}")
    return report


def delete_with_files(hashes: list[str]) -> list[str]:
    """Back-compat wrapper: returns the hashes still present (should be empty)."""
    return delete_completely(hashes)["left"]


# =============================================================
# 🗑 an offsite box torrent's copy on the Pi (🗑 Offsite box + Pi)
# =============================================================
def _offsite_dest_roots() -> set[str]:
    """The Pi folders the offsite box sync copies into: OFFSITE_DEST (+ OFFSITE_DEFAULT_DEST) from
    offsite.env, read by the sync's own Config so the bot and the sync agree."""
    try:
        import offsite_view
        cfg = offsite_view._sync_module().Config(offsite_view.OFFSITE_ENV)
    except Exception as e:  # noqa: BLE001 — no roots known: nothing on the Pi gets deleted
        print(f"[downloads] offsite box destinations unknown: {e!r}")
        return set()
    roots = list((getattr(cfg, "dest", None) or {}).values()) + [getattr(cfg, "default_dest", "") or ""]
    return {os.path.realpath(r.rstrip("/")) for r in roots if r and os.path.isabs(r) and r.rstrip("/")}


def pi_copy_check(t: dict) -> tuple[str, str]:
    """(path, "") when the copy the offsite box sync made of this torrent on the Pi may be deleted,
    else ("", why not). Only the sync's own copy, straight inside one of its destination folders,
    and never one another torrent's copy also points at. Sonarr/Radarr's imported file in the
    library is theirs and stays."""
    path = (t.get("_local_path") or "").rstrip("/")
    if not path or not os.path.isabs(path) or not os.path.lexists(path):
        return "", "nothing of it is on the Pi"
    if os.path.islink(path):
        return "", "it's a link, left alone"
    real = os.path.realpath(path)
    roots = _offsite_dest_roots()
    if os.path.dirname(real) not in roots or real in roots:
        return "", "it isn't in one of the offsite box sync's folders (OFFSITE_DEST)"
    me = (t.get("hash") or "").lower()
    for h, rec in torrent._synced().items():
        p = (rec.get("path") or "").rstrip("/")
        if h != me and p and not rec.get("deleted_on_offsite") and os.path.realpath(p) == real:
            return "", "another offsite box torrent's copy is the same folder"
    return path, ""


def delete_pi_copy(t: dict) -> tuple[bool, str]:
    """Delete the offsite box sync's copy of this torrent on the Pi. (deleted, path or why not)."""
    path, why = pi_copy_check(t)
    if not path:
        return False, why
    try:
        if os.path.isdir(path):
            import shutil
            shutil.rmtree(path)
        else:
            os.remove(path)
    except OSError as e:
        return False, f"{path}: {e.strerror or e}"
    print(f"[downloads] deleted the offsite box copy on the Pi: {path}")
    # in the library itself (px-movies → /storage/movies): Plex / Jellyfin drop it now, not at their
    # next scheduled scan. A hidden folder (.offsite-tv-sonarr) isn't in their libraries.
    if not any(part.startswith(".") for part in path.split("/")):
        try:
            import brokenfiles
            brokenfiles.rescan([path])
        except Exception as e:  # noqa: BLE001
            print(f"[downloads] library rescan after delete failed: {e!r}")
    return True, path


def _cleanup_note(rep: dict) -> str:
    bits = []
    stuck = [(p, why) for p, why in rep.get("kept", []) if "another torrent" not in why and "root" not in why]
    if stuck:
        bits.append(f"⚠️ {len(stuck)} leftover file(s) couldn't be removed: "
                    f"<code>{html.escape(stuck[0][0][-80:])}</code> ({html.escape(stuck[0][1])})")
    if rep.get("trash"):
        bits.append("ℹ️ qBittorrent is set to <b>move removed files to the trash</b> — they still use "
                    "space until the trash is emptied (qBittorrent → Options → Downloads → "
                    "\"When torrent content is removed\").")
    return ("\n" + "\n".join(bits)) if bits else ""


async def show_failed(query, context, note: str = "") -> None:
    msg = query.message
    stop_live(context, msg.chat_id)
    try:
        running, _ = await _load(context, msg.chat_id)
    except Exception as e:
        await _edit(context.bot, msg.chat_id, msg.message_id, _error_text(e), failed_keyboard([]))
        return
    failed = find_failed(running)
    context.chat_data["dv_failed"] = {t["hash"][:16]: t for t in failed}
    text = render_failed(failed) + (f"\n\n{note}" if note else "")
    await _edit(context.bot, msg.chat_id, msg.message_id, text, failed_keyboard(failed))


async def confirm_delete(query, context, which: str) -> None:
    known = context.chat_data.get("dv_failed") or {}
    targets = list(known.values()) if which == "all" else ([known[which]] if which in known else [])
    if not targets:
        await show_failed(query, context, note="⚠️ That list was out of date — refreshed.")
        return
    size = sum(int(t.get("downloaded") or t.get("completed") or 0) for t in targets)
    names = "\n".join(f"• {html.escape(_shown(t.get('name') or '?')[:70])}" for t in targets[:10])
    more = f"\n… +{len(targets) - 10} more" if len(targets) > 10 else ""
    text = (f"🗑 <b>Delete {len(targets)} failed download(s)?</b>\n\n{names}{more}\n\n"
            f"This removes them from qBittorrent and <b>deletes their partly downloaded "
            f"files from disk</b> (~{_hb(size)}). This can't be undone.")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Yes, delete + files", callback_data=f"dv:fDEL:{which}"),
                                InlineKeyboardButton("↩️ No", callback_data="dv:fail")]])
    await _edit(context.bot, query.message.chat_id, query.message.message_id, text, kb)


async def delete_failed(query, context, which: str) -> None:
    known = context.chat_data.get("dv_failed") or {}
    if which == "all":
        targets = list(known.values())
    else:
        targets = [known[which]] if which in known else []
    if not targets:
        await show_failed(query, context, note="⚠️ That list was out of date — refreshed.")
        return
    # re-check right before deleting: never delete something that recovered
    try:
        fresh = {t["hash"]: t for t in await asyncio.to_thread(
            torrent.qbit_routed().info, [t["hash"] for t in targets])}
    except Exception as e:
        await show_failed(query, context, note=f"❌ qBittorrent: {html.escape(str(e))}")
        return
    doomed = [fresh[t["hash"]] for t in targets if t["hash"] in fresh and failure_reason(fresh[t["hash"]])]
    skipped = len(targets) - len(doomed)
    if not doomed:
        await show_failed(query, context, note="ℹ️ Nothing deleted — it started working again.")
        return
    freed = sum(int(t.get("downloaded") or t.get("completed") or 0) for t in doomed)
    try:
        rep = await asyncio.to_thread(delete_completely, [t["hash"] for t in doomed])
        left = rep["left"]
    except Exception as e:
        await show_failed(query, context, note=f"❌ Delete failed: {html.escape(str(e))}")
        return
    done = len(doomed) - len(left)
    note = f"🗑 Deleted <b>{done}</b> failed download(s) + files · freed ~{_hb(freed)}"
    if skipped:
        note += f"\nℹ️ {skipped} kept — they started working again."
    if left:
        note += f"\n⚠️ {len(left)} still in qBittorrent — try again."
    note += _cleanup_note(rep)
    print(f"[downloads] deleted {done} failed torrent(s) with files: "
          + ", ".join((t.get("name") or "?")[:40] for t in doomed))
    await show_failed(query, context, note=note)


# =============================================================
# 🔁 replace a slow download with a better release of the same thing
# =============================================================
# Pick a running download → a normal /dl search for the same title (and season/episode)
# opens, without that same torrent in the list. Once you send a new one from those
# results, the slow one is deleted with its partial files (torrent2.ON_BATCH_SENT).
REPLACE_PAGE_SIZE = 8


def _slowness(t: dict) -> tuple:
    """Sort key: slowest first — stalled/no-speed, then longest ETA."""
    dl = int(t.get("dlspeed") or 0)
    eta = int(t.get("eta") if t.get("eta") is not None else -1)
    eta = eta if 0 <= eta < 8640000 else 10 ** 9        # qBit uses 8640000 for "∞"
    return (dl > 0, -eta, dl)


def replace_query(name: str) -> tuple[str, str]:
    """('The Show S02E05' | 'Movie 2010', 'show' | 'movie') for a new search."""
    import ai_torrents
    try:
        import renamer
        name = renamer.strip_foreign(name)                # drop www.UIndex.org -, 【…】, non-Latin
    except Exception:  # noqa: BLE001
        pass
    q = ai_torrents.search_name(name)
    kind = "show" if re.search(r"(?i)\bS\d{1,2}(E\d{1,3})?\b", q) else "movie"
    return q, kind


def render_replace(items: list[dict], page: int) -> tuple[str, list[dict], int, int]:
    total_pages = max(1, (len(items) + REPLACE_PAGE_SIZE - 1) // REPLACE_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = items[page * REPLACE_PAGE_SIZE:(page + 1) * REPLACE_PAGE_SIZE]
    lines = ["🔁 <b>Replace a slow download</b>",
             "<i>Slowest first. Pick one: I search for a better copy of the same thing, and once you "
             "send the new one, the slow one is deleted with its partial files.</i>"
             + (f"\n<i>Page {page + 1}/{total_pages}</i>" if total_pages > 1 else "")]
    if not items:
        lines.append("\n<i>Nothing is downloading.</i>")
    for n, t in enumerate(chunk, page * REPLACE_PAGE_SIZE + 1):
        pct = float(t.get("progress") or 0) * 100
        dl = int(t.get("dlspeed") or 0)
        eta = int(t.get("eta") if t.get("eta") is not None else -1)
        seeds = t.get("num_seeds", 0)
        speed = f"⬇️ {_hb(dl)}/s · ⏳ {_dur(eta)}" if dl > 0 else "⛔ not moving"
        where = " · ☁️ offsite box" if t.get("_where") == "offsite" else ""
        lines.append(f"\n<b>{n}.</b> {html.escape(_shown(t.get('name') or '?')[:65])}\n"
                     f"     {pct:.0f}% · {speed} · 🌱 {seeds}{where}")
    return "\n".join(lines), chunk, page, total_pages


def replace_keyboard(chunk: list[dict], page: int, total_pages: int) -> InlineKeyboardMarkup:
    rows, row = [], []
    for n, t in enumerate(chunk, page * REPLACE_PAGE_SIZE + 1):
        row.append(InlineKeyboardButton(f"🔁 #{n}", callback_data=f"dv:rplc:{t['hash'][:16]}"))
        if len(row) == 4:
            rows.append(row); row = []
    if row:
        rows.append(row)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"dv:rpl:{page - 1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("▶️ Next", callback_data=f"dv:rpl:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("🟢 Running", callback_data="dv:run"),
                 InlineKeyboardButton("🔄 Refresh", callback_data=f"dv:rpl:{page}")])
    rows.append(_nav_row())
    return InlineKeyboardMarkup(rows)


async def show_replace(query, context, page: int = 0, note: str = "") -> None:
    msg = query.message
    stop_live(context, msg.chat_id)
    try:
        running, _ = await _load(context, msg.chat_id)
    except Exception as e:
        await _edit(context.bot, msg.chat_id, msg.message_id, _error_text(e),
                    InlineKeyboardMarkup([_nav_row()]))
        return
    items = sorted([t for t in running if float(t.get("progress") or 0) < 1], key=_slowness)
    context.chat_data["dv_rpl"] = {t["hash"][:16]: t for t in items}
    context.chat_data["dv_rpl_page"] = page
    text, chunk, page, total_pages = render_replace(items, page)
    if note:
        text += f"\n\n{note}"
    await _edit(context.bot, msg.chat_id, msg.message_id, text, replace_keyboard(chunk, page, total_pages))


async def confirm_replace(query, context, h16: str) -> None:
    t = (context.chat_data.get("dv_rpl") or {}).get(h16)
    page = context.chat_data.get("dv_rpl_page", 0)
    if not t:
        await show_replace(query, context, page, note="⚠️ That list was out of date — refreshed.")
        return
    q, kind = replace_query(t.get("name") or "")
    pct = float(t.get("progress") or 0) * 100
    text = (f"🔁 <b>Replace this download?</b>\n\n<b>{html.escape(_shown(t.get('name') or '?')[:90])}</b>\n"
            f"{pct:.0f}% done\n\n"
            f"I'll search for: <code>{html.escape(q)}</code> ({'TV' if kind == 'show' else 'movie'})\n"
            "Pick the new one as usual (🧠 AI pick works too). When it's sent, this one is "
            "<b>deleted with its partial files</b>"
            + (" on the offsite box" if t.get("_where") == "offsite" else "")
            + ". If you don't send anything, nothing changes.")
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔍 Search for a better one", callback_data=f"dv:RPL:{h16}")],
        [InlineKeyboardButton("↩️ Cancel", callback_data=f"dv:rpl:{page}")]])
    await _edit(context.bot, query.message.chat_id, query.message.message_id, text, kb)


async def start_replace(query, context, h16: str) -> None:
    t = (context.chat_data.get("dv_rpl") or {}).get(h16)
    if not t:
        await show_replace(query, context, context.chat_data.get("dv_rpl_page", 0),
                           note="⚠️ That list was out of date — refreshed.")
        return
    q, kind = replace_query(t.get("name") or "")
    old = {"hash": t["hash"], "name": t.get("name") or "?", "where": t.get("_where") or ""}

    async def on_results(ctx, msg, tag, entry):
        entry["replace"] = old
        # don't offer the very same torrent again
        same = [i for i, r in enumerate(entry.get("results") or [])
                if torrent._magnet_btih(r.get("magnet") or "") == old["hash"].lower()]
        if same:
            entry["results"] = [r for i, r in enumerate(entry["results"]) if i not in same]
            entry["selected"] = []
            await torrent._rerender_results(ctx, tag, entry, fallback_chat=msg.chat)

    flow = {"query": q, "quality": "any", "media_type": kind, "detected": "🔁 replacing a slow download",
            "on_results": on_results}
    flows = context.user_data.setdefault(torrent.DL_FLOW_KEY, {})
    flow_id = torrent._new_flow_id()
    flows[flow_id] = flow
    await _edit(context.bot, query.message.chat_id, query.message.message_id,
                f"🔁 Replacing <b>{html.escape(_shown(old['name'])[:70])}</b>\n<i>Results come in a new message below.</i>",
                InlineKeyboardMarkup([[InlineKeyboardButton("🟢 Running", callback_data="dv:run")]]))
    msg = await query.message.chat.send_message(f"🔍 <b>{html.escape(q)}</b>\n<i>Searching…</i>", parse_mode="HTML")
    await torrent._advance_flow(msg, context, flow_id, flow)


async def _after_replace_sent(context, entry: dict, trk: dict) -> None:
    """torrent2.ON_BATCH_SENT hook: the new copy is in qBittorrent → delete the slow one."""
    old = entry.pop("replace", None)
    if not old:
        return
    new = [it for it in trk["items"] if it["status"] == "ok"]
    if any((it.get("hash") or "").lower() == old["hash"].lower() for it in new):
        return                                            # same torrent re-added: keep it
    try:
        if old.get("where") == "offsite":   # the offsite box deletes its own files; nothing on the Pi yet
            qb = torrent.qbit_routed()
            await asyncio.to_thread(qb.delete, [old["hash"]], True)
            await asyncio.sleep(1)
            left = [x["hash"] for x in await asyncio.to_thread(qb.info, [old["hash"]])]
            rep = {"left": left}
        else:
            rep = await asyncio.to_thread(delete_completely, [old["hash"]])
        ok = not rep.get("left")
    except Exception as e:  # noqa: BLE001
        ok, rep = False, {"error": str(e)}
    text = (f"🔁 <b>Replaced.</b> Deleted the slow one with its partial files:\n<i>{html.escape(_shown(old['name'])[:90])}</i>"
            if ok else
            f"⚠️ The new one is downloading, but I couldn't delete the slow one "
            f"(<i>{html.escape(_shown(old['name'])[:70])}</i>): {html.escape(str(rep.get('error') or rep.get('left'))[:120])}. "
            "Delete it from 🗑 Delete.")
    try:
        await context.bot.send_message(trk["chat_id"], text, parse_mode="HTML")
    except TelegramError as e:
        print(f"[downloads] replace notice failed: {e}")


torrent.ON_BATCH_SENT.append(_after_replace_sent)


# =============================================================
# 🗑 delete any download (keep files or delete them too)
# =============================================================
DELETE_PAGE_SIZE = 8


def _delete_items(running: list[dict], past: list[dict]) -> list[dict]:
    """Downloading first (same order as Running, failed included), then
    completed ones newest first."""
    return list(running) + list(past)


def render_delete(items: list[dict], page: int, n_running: int) -> tuple[str, list[dict], int, int]:
    total_pages = max(1, (len(items) + DELETE_PAGE_SIZE - 1) // DELETE_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = items[page * DELETE_PAGE_SIZE:(page + 1) * DELETE_PAGE_SIZE]
    lines = ["🗑 <b>Delete a download</b>",
             "<i>Pick one — next you choose whether to keep its files or delete them too.</i>"
             + (f"\n<i>Page {page + 1}/{total_pages}</i>" if total_pages > 1 else "")]
    if not items:
        lines.append("\n<i>No downloads.</i>")
    section = None
    for n, t in enumerate(chunk, page * DELETE_PAGE_SIZE + 1):
        sec = "⬇️ Downloading" if n <= n_running else "✅ Completed"
        if sec != section:
            lines += ["", f"<b>{sec}</b>"]
            section = sec
        pct = float(t.get("progress") or 0) * 100
        size = int(t.get("size") or t.get("total_size") or 0)
        icon = "🔴" if failure_reason(t) else ("✅" if pct >= 100 else "⬇️")
        lines.append(f"<b>{n}.</b> {icon} {html.escape(_shown(t.get('name') or '?')[:65])}\n"
                     f"     {pct:.0f}% · 💾 {_hb(size) if size > 0 else 'size unknown'}")
    return "\n".join(lines), chunk, page, total_pages


def delete_keyboard(chunk: list[dict], page: int, total_pages: int) -> InlineKeyboardMarkup:
    rows, row = [], []
    for n, t in enumerate(chunk, page * DELETE_PAGE_SIZE + 1):
        row.append(InlineKeyboardButton(f"🗑 #{n}", callback_data=f"dv:delc:{t['hash'][:16]}"))
        if len(row) == 4:
            rows.append(row); row = []
    if row:
        rows.append(row)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"dv:del:{page - 1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("▶️ Next", callback_data=f"dv:del:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("🟢 Running", callback_data="dv:run"),
                 InlineKeyboardButton("🔄 Refresh", callback_data=f"dv:del:{page}")])
    rows.append(_nav_row())
    return InlineKeyboardMarkup(rows)


async def show_delete(query, context, page: int = 0, note: str = "") -> None:
    msg = query.message
    stop_live(context, msg.chat_id)
    try:
        running, past = await _load(context, msg.chat_id)
    except Exception as e:
        await _edit(context.bot, msg.chat_id, msg.message_id, _error_text(e),
                    InlineKeyboardMarkup([_nav_row()]))
        return
    items = _delete_items(running, past)
    context.chat_data["dv_del"] = {t["hash"][:16]: t for t in items}
    context.chat_data["dv_del_page"] = page
    text, chunk, page, total_pages = render_delete(
        items, page, len(running))
    if note:
        text += f"\n\n{note}"
    await _edit(context.bot, msg.chat_id, msg.message_id, text, delete_keyboard(chunk, page, total_pages))


def _private_indexer(t: dict) -> str:
    """"PrivIndex" / "BookIndex" for a torrent from those trackers, else ""."""
    if torrent.is_privindex(t):
        return "PrivIndex"
    tr = ((t.get("tracker") or "") + " " + (t.get("magnet_uri") or "") + " "
          + (t.get("category") or "")).lower()
    return "BookIndex" if ("bookindex" in tr or "bkx" in tr.split()) else ""


def _is_seeding(t: dict) -> bool:
    return (t.get("state") or "") in ("uploading", "stalledUP", "forcedUP", "queuedUP")


async def confirm_delete_one(query, context, h16: str) -> None:
    t = (context.chat_data.get("dv_del") or {}).get(h16)
    page = context.chat_data.get("dv_del_page", 0)
    if not t:
        await show_delete(query, context, page, note="⚠️ That list was out of date — refreshed.")
        return
    pct = float(t.get("progress") or 0) * 100
    size = int(t.get("completed") or t.get("downloaded") or 0) if pct < 100 else \
        int(t.get("size") or t.get("total_size") or 0)
    path = t.get("content_path") or t.get("save_path") or ""
    text = (f"🗑 <b>Delete this download?</b>\n\n<b>{html.escape(_shown(t.get('name') or '?')[:90])}</b>\n"
            f"{pct:.0f}% · 💾 {_hb(size)} on disk"
            + (f"\n📁 <code>{html.escape(path[:90])}</code>" if path else ""))
    offsite = t.get("_where") == "offsite"
    both = False
    if offsite:
        local = t.get("_local_path") or ""
        pi_path, why = (await asyncio.to_thread(pi_copy_check, t)) if local else ("", "")
        both = bool(pi_path)
        text += "\n☁️ <b>On the offsite box</b>\n\n• <b>Remove only</b> — gone from the offsite box's qBittorrent, files stay on the offsite box"
        if both:
            text += ("\n• <b>Offsite box only</b> — the offsite box's files are deleted, the copy on the Pi stays"
                     "\n• <b>Offsite box + Pi</b> — the offsite box's files and the copy on the Pi are deleted "
                     "(asks once more)"
                     f"\n\n📂 On the Pi: <code>{html.escape(pi_path[:90])}</code>")
            if _imported_by_arr(t, pi_path):
                text += ("\n<i>Sonarr/Radarr's imported file in your library isn't touched: delete that "
                         "in Sonarr/Radarr.</i>")
        else:
            text += ("\n• <b>Delete + files</b> — the offsite box's files are deleted too (can't be undone)"
                     + (f"\n\n📂 The copy on the Pi stays either way: <code>{html.escape(local[:90])}</code>"
                        + (f"\n<i>({html.escape(why)})</i>" if why and why != "nothing of it is on the Pi" else "")
                        if local else "\n\n<i>Nothing of it is on the Pi yet.</i>"))
        tracker = _private_indexer(t)
        if tracker and _is_seeding(t):
            text += (f"\n\n⚠️ <b>{tracker}</b> counts a torrent removed before its seeding time as a "
                     "hit-and-run.")
    else:
        text += ("\n\n• <b>Remove only</b> — gone from qBittorrent, files stay on disk"
                 "\n• <b>Delete + files</b> — files are deleted from disk too (can't be undone)")
    if both:
        rows = [[InlineKeyboardButton("➖ Remove only", callback_data=f"dv:DEL:{h16}:k")],
                [InlineKeyboardButton("☁️ Offsite box only", callback_data=f"dv:DEL:{h16}:f"),
                 InlineKeyboardButton("🗑 Offsite box + Pi", callback_data=f"dv:DELB:{h16}")]]
    else:
        rows = [[InlineKeyboardButton("➖ Remove only", callback_data=f"dv:DEL:{h16}:k"),
                 InlineKeyboardButton("🗑 Delete + files", callback_data=f"dv:DEL:{h16}:f")]]
    rows.append([InlineKeyboardButton("↩️ Cancel", callback_data=f"dv:del:{page}")])
    await _edit(context.bot, query.message.chat_id, query.message.message_id, text, InlineKeyboardMarkup(rows))


def _imported_by_arr(t: dict, pi_path: str) -> bool:
    """A Sonarr/Radarr grab: the sync's copy sits in a hidden folder they import from, and the
    library file is their own (a hardlink or a copy)."""
    cat = (t.get("category") or "").lower()
    return "sonarr" in cat or "radarr" in cat or any(p.startswith(".") for p in pi_path.split("/"))


async def confirm_delete_both(query, context, h16: str) -> None:
    """🗑 Offsite box + Pi asks once more: the Pi's copy can't be brought back without copying it again."""
    t = (context.chat_data.get("dv_del") or {}).get(h16)
    page = context.chat_data.get("dv_del_page", 0)
    if not t or t.get("_where") != "offsite":
        await show_delete(query, context, page, note="⚠️ That list was out of date — refreshed.")
        return
    pi_path, why = await asyncio.to_thread(pi_copy_check, t)
    if not pi_path:
        await confirm_delete_one(query, context, h16)
        return
    text = (f"🗑 <b>Delete from the offsite box AND the Pi?</b>\n\n"
            f"<b>{html.escape(_shown(t.get('name') or '?')[:90])}</b>\n"
            f"☁️ the offsite box's torrent and files\n📂 <code>{html.escape(pi_path[:90])}</code>\n\n"
            "<b>This can't be undone.</b>")
    if _imported_by_arr(t, pi_path):
        text += "\n<i>Sonarr/Radarr's imported file in your library stays.</i>"
    tracker = _private_indexer(t)
    if tracker and _is_seeding(t):
        text += f"\n\n⚠️ <b>{tracker}</b> counts a torrent removed before its seeding time as a hit-and-run."
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🗑 Yes, delete both", callback_data=f"dv:DEL:{h16}:b")],
        [InlineKeyboardButton("↩️ Back", callback_data=f"dv:delc:{h16}")]])
    await _edit(context.bot, query.message.chat_id, query.message.message_id, text, kb)


async def delete_one(query, context, h16: str, mode: str) -> None:
    t = (context.chat_data.get("dv_del") or {}).get(h16)
    page = context.chat_data.get("dv_del_page", 0)
    offsite = bool(t) and t.get("_where") == "offsite"
    if not t or mode not in ("k", "f", "b") or (mode == "b" and not offsite):
        await show_delete(query, context, page, note="⚠️ That list was out of date — refreshed.")
        return
    files = mode in ("f", "b")
    name = (t.get("name") or "?")[:70]
    try:
        rep = {}
        if files and not offsite:   # leftover clean-up is for the Pi's own disk only
            rep = await asyncio.to_thread(delete_completely, [t["hash"]])
            left = rep["left"]
        else:
            qb = torrent.qbit_routed()
            await asyncio.to_thread(qb.delete, [t["hash"]], files)
            await asyncio.sleep(1)
            # a row marked _sb_offline is the bot's memory of it (the offsite box didn't answer the check),
            # not the offsite box saying it's still there: its delete call already went through
            left = [x["hash"] for x in await asyncio.to_thread(qb.info, [t["hash"]]) if not x.get("_sb_offline")]
    except Exception as e:
        await show_delete(query, context, page, note=f"❌ Delete failed: <code>{html.escape(str(e)[:150])}</code>")
        return
    context.chat_data.get("dv_del", {}).pop(h16, None)
    if left:
        note = f"⚠️ <b>{html.escape(name)}</b> is still in qBittorrent — try again."
    else:
        where = "the offsite box" if offsite else "qBittorrent"
        note = (f"🗑 Deleted <b>{html.escape(name)}</b> + its files"
                + (" from the offsite box." if offsite else ".") if files
                else f"➖ Removed <b>{html.escape(name)}</b> from {where} (files kept).")
        if files and not offsite:
            extra = len(rep.get("cleaned") or [])
            if extra:
                note += " Leftovers qBittorrent skipped were removed too."
            note += _cleanup_note(rep)
        if mode == "b":   # the offsite box's copy is gone: now the Pi's (never before, so nothing is lost twice)
            ok, what = await asyncio.to_thread(delete_pi_copy, t)
            note = (f"🗑 Deleted <b>{html.escape(name)}</b> from the offsite box and the Pi "
                    f"(<code>{html.escape(what[:90])}</code>)." if ok else
                    note + f"\n⚠️ The copy on the Pi stayed: {html.escape(what)}.")
    print(f"[downloads] {'deleted+files' if files else 'removed'}{' +pi' if mode == 'b' else ''}: {name!r}")
    await show_delete(query, context, page, note=note)


# =============================================================
# 📂 move a torrent between the Movies and Shows folders
# =============================================================
def _kind_of(t: dict) -> str:
    sp = (t.get("save_path") or "").rstrip("/")
    if sp == torrent.QBIT_SHOWS_PATH.rstrip("/") or sp.startswith(torrent.QBIT_SHOWS_PATH.rstrip("/") + "/"):
        return "show"
    if sp == torrent.QBIT_MOVIES_PATH.rstrip("/") or sp.startswith(torrent.QBIT_MOVIES_PATH.rstrip("/") + "/"):
        return "movie"
    return ""


def _looks_like(t: dict) -> str:
    name = t.get("name") or ""
    return "show" if torrent._EP_TAG_RE.search(name) or re.search(r"\bs\d{1,2}(?!\d)|season[ ._-]*\d", name, re.I) \
        else "movie"


async def show_move(query, context, note: str = "") -> None:
    msg = query.message
    stop_live(context, msg.chat_id)
    try:
        running, past = await _load(context, msg.chat_id)
    except Exception as e:
        await _edit(context.bot, msg.chat_id, msg.message_id, _error_text(e),
                    InlineKeyboardMarkup([_nav_row()]))
        return
    # Sonarr and Radarr place and import their own downloads: moving one would break that.
    items = [t for t in running + past if dfilter.source_of(t) not in ("sonarr", "radarr")
             and t.get("_where") != "offsite"]   # the offsite box's category decides where it lands
    items = sorted(items, key=lambda t: -int(t.get("added_on") or 0))[:12]
    context.chat_data["dv_move"] = {t["hash"][:16]: t for t in items}
    lines = ["📂 <b>Move between Movies and Shows</b>",
             f"<i>🎬 <code>{html.escape(torrent.QBIT_MOVIES_PATH)}</code> · "
             f"📺 <code>{html.escape(torrent.QBIT_SHOWS_PATH)}</code> — files move too.</i>", ""]
    rows = []
    for i, t in enumerate(items, 1):
        kind = _kind_of(t)
        guess = _looks_like(t)
        warn = " ⚠️ looks like a " + ("show" if guess == "show" else "movie") if kind and kind != guess else ""
        icon = {"show": "📺", "movie": "🎬"}.get(kind, "📁")
        lines.append(f"<b>{i}.</b> {icon} {html.escape(_shown(t.get('name') or '?')[:60])}{warn}")
        target = "movie" if kind == "show" else "show"
        rows.append([InlineKeyboardButton(
            f"#{i} → {'🎬 Movies' if target == 'movie' else '📺 Shows'}" + (" ⚠️" if warn else ""),
            callback_data=f"dv:mvt:{t['hash'][:16]}:{target}")])
    if not items:
        lines.append("<i>Nothing to move. Sonarr and Radarr downloads aren't listed: they place their own.</i>")
    if note:
        lines += ["", note]
    rows.append([InlineKeyboardButton("🟢 Running", callback_data="dv:run"),
                 InlineKeyboardButton("🔄 Refresh", callback_data="dv:mv")])
    rows.append(_nav_row())
    await _edit(context.bot, msg.chat_id, msg.message_id, "\n".join(lines), InlineKeyboardMarkup(rows))


async def move_one(query, context, h16: str, target: str) -> None:
    t = (context.chat_data.get("dv_move") or {}).get(h16)
    if not t or target not in ("movie", "show"):
        await show_move(query, context, note="⚠️ List was out of date — refreshed.")
        return
    path = torrent.QBIT_MOVIES_PATH if target == "movie" else torrent.QBIT_SHOWS_PATH
    try:
        await asyncio.to_thread(torrent.qbit_routed().set_location, [t["hash"]], path)
    except Exception as e:
        await show_move(query, context, note=f"❌ Move failed: <code>{html.escape(str(e)[:150])}</code>")
        return
    print(f"[downloads] moved {t.get('name')!r} → {path}")
    await asyncio.sleep(1.5)
    await show_move(query, context, note=f"📂 Moved <b>{html.escape(_shown(t.get('name') or '?')[:60])}</b> → "
                                         f"<code>{html.escape(path)}</code>")


def _error_text(e: Exception) -> str:
    return ("⬇️ <b>Downloads</b>\n\n"
            f"<i>Could not query qBittorrent:</i> <code>{html.escape(str(e))}</code>")


def _not_configured() -> str:
    return "⬇️ <b>Downloads</b>\n\n<i>qBittorrent is not configured.</i>"


# =============================================================
# live streaming
# =============================================================
# bot_data["dv_live"][chat_id] = {"task": Task, "message_id": int}
def _live_map(context) -> dict:
    return context.application.bot_data.setdefault("dv_live", {})


def stop_live(context, chat_id: int, message_id: int | None = None) -> bool:
    """Stop the live updater for a chat (optionally only if it's bound to
    `message_id`). Returns True if something was stopped."""
    live = _live_map(context).get(chat_id)
    if not live:
        return False
    if message_id is not None and live.get("message_id") != message_id:
        return False
    _live_map(context).pop(chat_id, None)
    task = live.get("task")
    if task and not task.done() and task is not asyncio.current_task():
        task.cancel()
    return True


async def _edit(bot, chat_id: int, message_id: int, text: str, kb) -> bool:
    """Edit a message; returns False if the message is gone/uneditable."""
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id,
                                    parse_mode="HTML", reply_markup=kb,
                                    disable_web_page_preview=True)
        return True
    except RetryAfter as e:
        await asyncio.sleep(float(getattr(e, "retry_after", 5)) + 1)
        return True
    except BadRequest as e:
        msg = str(e).lower()
        if "not modified" in msg:
            return True
        print(f"[downloads] live edit failed, stopping: {e}")
        return False
    except TelegramError as e:
        print(f"[downloads] live edit TelegramError (will retry): {e}")
        return True


async def _live_loop(context, chat_id: int, message_id: int, seen_running: set[str]) -> None:
    bot = context.bot
    started = time.monotonic()
    names: dict[str, str] = {}
    note = ""
    try:
        while True:
            await asyncio.sleep(LIVE_INTERVAL)
            try:
                sources = _sources(context, chat_id)
                items = await asyncio.to_thread(fetch_torrents, sources)
            except Exception as e:
                print(f"[downloads] live fetch failed: {e!r}")
                continue  # transient — keep the last frame on screen
            running, past = split_torrents(items)
            now_running = {t.get("hash", t.get("name")) for t in running}
            for t in items:
                names[t.get("hash", t.get("name"))] = t.get("name") or "?"
            finished = [names.get(h, "?") for h in seen_running - now_running
                        if any(p.get("hash", p.get("name")) == h for p in past)]
            seen_running = now_running

            expired = time.monotonic() - started >= LIVE_MAX_SECONDS
            idle = _count_active(running) == 0   # empty, or only paused/errored
            live = not (expired or idle)
            if expired:
                note = f"live paused after {LIVE_MAX_SECONDS // 60} min — tap ▶️ Go live"
            elif idle:
                note = "live stopped — nothing actively downloading"
            text = render_running(running, past, live=live, just_finished=finished, live_note=note,
                                  sources=sources)
            ok = await _edit(bot, chat_id, message_id, text,
                             running_keyboard(live, len(find_failed(running)), sources))
            if not ok or not live:
                break
    except asyncio.CancelledError:
        raise
    finally:
        cur = _live_map(context).get(chat_id)
        if cur and cur.get("message_id") == message_id and cur.get("task") is asyncio.current_task():
            _live_map(context).pop(chat_id, None)


def _start_live(context, chat_id: int, message_id: int, running: list[dict]) -> None:
    stop_live(context, chat_id)
    seen = {t.get("hash", t.get("name")) for t in running}
    task = context.application.create_task(_live_loop(context, chat_id, message_id, seen))
    _live_map(context)[chat_id] = {"task": task, "message_id": message_id}


# =============================================================
# entry points used by gsbot2
# =============================================================
async def _load(context=None, chat_id: int | None = None) -> tuple[list[dict], list[dict]]:
    sources = _sources(context, chat_id) if context is not None else None
    items = await asyncio.to_thread(fetch_torrents, sources)
    return split_torrents(items)


async def send_downloads(message, context) -> None:
    """/downloads command / text shortcut: send a new Running view and go live."""
    chat_id = message.chat_id
    if not torrent.downloads_ready():
        await message.reply_text(_not_configured(), parse_mode="HTML")
        return
    sources = _sources(context, chat_id)
    try:
        running, past = await _load(context, chat_id)
    except Exception as e:
        await message.reply_text(_error_text(e), parse_mode="HTML")
        return
    live = _count_active(running) > 0
    sent = await message.reply_text(render_running(running, past, live=live, sources=sources),
                                    parse_mode="HTML",
                                    reply_markup=running_keyboard(live, len(find_failed(running)), sources),
                                    disable_web_page_preview=True)
    if live:
        _start_live(context, chat_id, sent.message_id, running)
    else:
        stop_live(context, chat_id)


async def show_running(query, context, *, go_live: bool = True) -> None:
    """Render the Running view in-place on a callback's message."""
    msg = query.message
    chat_id, message_id = msg.chat_id, msg.message_id
    sources = _sources(context, chat_id)
    if not torrent.downloads_ready():
        stop_live(context, chat_id)
        await _edit(context.bot, chat_id, message_id, _not_configured(), running_keyboard(False))
        return
    try:
        running, past = await _load(context, chat_id)
    except Exception as e:
        await _edit(context.bot, chat_id, message_id, _error_text(e), running_keyboard(False, 0, sources))
        return
    live = go_live and _count_active(running) > 0
    note = "" if live or not go_live else "nothing actively downloading"
    await _edit(context.bot, chat_id, message_id,
                render_running(running, past, live=live, live_note=note, sources=sources),
                running_keyboard(live, len(find_failed(running)), sources))
    if live:
        _start_live(context, chat_id, message_id, running)
    else:
        stop_live(context, chat_id)


async def show_past(query, context, page: int = 0) -> None:
    msg = query.message
    chat_id, message_id = msg.chat_id, msg.message_id
    stop_live(context, chat_id)
    if not torrent.downloads_ready():
        await _edit(context.bot, chat_id, message_id, _not_configured(), past_keyboard(0, 1))
        return
    sources = _sources(context, chat_id)
    try:
        running, past = await _load(context, chat_id)
    except Exception as e:
        await _edit(context.bot, chat_id, message_id, _error_text(e), past_keyboard(0, 1, sources))
        return
    text, page, total_pages = render_past(running, past, page, sources)
    await _edit(context.bot, chat_id, message_id, text, past_keyboard(page, total_pages, sources))


# =============================================================
# 🔀 Sources for Running / Past
# =============================================================
def render_sources(items: list[dict], sources, back: str, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    """Chooser text + keyboard. `items` = every torrent in qBittorrent (for counts)."""
    sel = dfilter.clean_sources(sources)
    counts = dfilter.source_counts(items)
    lines = ["🔀 <b>Sources for ⬇️ Downloads</b>",
             f"Showing: <b>{html.escape(_sources_text(sel))}</b>",
             "<i>Tap a source to add or remove it, or 1️⃣ Only to see just that one.</i>"]
    if note:
        lines += ["", note]
    rows = []
    for key, label in dfilter.VIEW_SOURCES:
        on = key in sel
        rows.append([InlineKeyboardButton(f"{'✅' if on else '⬜'} {label} ({counts[key]})",
                                          callback_data=f"dv:vs:t:{key}:{back}"),
                     InlineKeyboardButton("1️⃣ Only", callback_data=f"dv:vs:o:{key}:{back}")])
    if sel != dfilter.DEFAULT_VIEW_SOURCES:
        rows.append([InlineKeyboardButton("↺ Bot + Sonarr + Radarr", callback_data=f"dv:vs:d:{back}")])
    rows.append([InlineKeyboardButton("↩️ Show downloads",
                                      callback_data="dv:run" if back == "r" else "dv:past:0")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def toggle_source(sources, key: str) -> list[str] | None:
    """The new selection after tapping `key`; None if that would leave nothing selected."""
    sel = dfilter.clean_sources(sources)
    if key not in dfilter.VIEW_SOURCE_KEYS:
        return sel
    new = [k for k in sel if k != key] if key in sel else sel + [key]
    return dfilter.clean_sources(new) if new else None


async def show_sources(query, context, parts: list[str]) -> None:
    msg = query.message
    chat_id = msg.chat_id
    op = parts[2] if len(parts) > 2 else "m"
    back = parts[-1] if parts[-1] in ("r", "p") else "r"
    if _fixed_category() is not None:   # DOWNLOADS_CATEGORY pins the view (button isn't shown then)
        await show_running(query, context, go_live=True)
        return
    stop_live(context, chat_id)
    sources = dfilter.view_sources(context, chat_id)
    key = parts[3] if len(parts) > 4 else ""
    note = ""
    if op == "t":
        new = toggle_source(sources, key)
        if new is None:
            note = "⚠️ <i>Keep at least one source on.</i>"
        else:
            sources = dfilter.set_view_sources(context, chat_id, new)
    elif op == "o" and key in dfilter.VIEW_SOURCE_KEYS:
        sources = dfilter.set_view_sources(context, chat_id, [key])
    elif op == "d":
        sources = dfilter.set_view_sources(context, chat_id, dfilter.DEFAULT_VIEW_SOURCES)
    try:
        items = await asyncio.to_thread(torrent.qbit_downloads_all)
    except Exception as e:
        await _edit(context.bot, chat_id, msg.message_id, _error_text(e), InlineKeyboardMarkup([_nav_row()]))
        return
    text, kb = render_sources(items, sources, back, note)
    await _edit(context.bot, chat_id, msg.message_id, text, kb)


async def handle_callback(query, context, data: str) -> None:
    """Dispatch a "dv:*" callback."""
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else "run"
    if await dfilter.handle(query, context, parts):   # 🔎 filter / 🌱 seeding / ⚡ force start
        return
    if action == "vs":
        await show_sources(query, context, parts)
    elif action == "tlv":   # one tap: only PrivIndex downloads / back to the default sources
        if _fixed_category() is None:
            dfilter.set_view_sources(context, query.message.chat_id,
                                     ["px"] if parts[2:3] == ["o"] else dfilter.DEFAULT_VIEW_SOURCES)
        if parts[-1] == "p":
            await show_past(query, context, 0)
        else:
            await show_running(query, context, go_live=True)
    elif action in ("run", "live"):
        await show_running(query, context, go_live=True)
    elif action == "stop":
        stop_live(context, query.message.chat_id)
        await show_running(query, context, go_live=False)
    elif action == "del":
        try:
            page = int(parts[2]) if len(parts) > 2 else 0
        except ValueError:
            page = 0
        await show_delete(query, context, page)
    elif action == "delc" and len(parts) > 2:
        await confirm_delete_one(query, context, parts[2])
    elif action == "rpl":
        try:
            page = int(parts[2]) if len(parts) > 2 else 0
        except ValueError:
            page = 0
        await show_replace(query, context, page)
    elif action == "rplc" and len(parts) > 2:
        await confirm_replace(query, context, parts[2])
    elif action == "RPL" and len(parts) > 2:
        await start_replace(query, context, parts[2])
    elif action == "DELB" and len(parts) > 2:
        await confirm_delete_both(query, context, parts[2])
    elif action == "DEL" and len(parts) > 3:
        await delete_one(query, context, parts[2], parts[3])
    elif action == "mv":
        await show_move(query, context)
    elif action == "mvt" and len(parts) > 3:
        await move_one(query, context, parts[2], parts[3])
    elif action == "fail":
        await show_failed(query, context)
    elif action == "fdel" and len(parts) > 2:
        await confirm_delete(query, context, parts[2])
    elif action == "fDEL" and len(parts) > 2:
        await delete_failed(query, context, parts[2])
    elif action == "files":
        try:
            page = int(parts[2]) if len(parts) > 2 else 0
        except ValueError:
            page = 0
        await show_files(query, context, page)
    elif action == "past":
        try:
            page = int(parts[2]) if len(parts) > 2 else 0
        except ValueError:
            page = 0
        await show_past(query, context, page)
    elif action in ("speed", "spct", "sadj", "stest", "sunlim") and torrent.offsite_only():
        # a button on an older message: these limits were never the offsite box's
        await query.answer("Speed control isn't for the offsite box: it downloads at its own speed.", show_alert=True)
    elif action == "speed":
        await show_speed(query, context)
    elif action == "spct" and len(parts) > 2:
        await _apply_speed_limit(query, context, int(parts[2]))
    elif action == "sadj" and len(parts) > 2:
        current = int(_speed_state().get("percent", 50))
        await _apply_speed_limit(query, context, current + int(parts[2]))
    elif action == "stest":
        await _run_speed_test(query, context)
    elif action == "sunlim":
        try:
            await asyncio.to_thread(torrent.qbit_routed()._call,
                                    "/api/v2/transfer/setDownloadLimit", {"limit": "0"})
            _save_speed_state({"percent": int(_speed_state().get("percent", 50)), "applied_limit": 0,
                               "updated_at": time.time()})
            await query.answer("Download speed is unlimited")
        except Exception as exc:
            await query.answer(f"Couldn't update qBittorrent: {str(exc)[:160]}", show_alert=True)
            return
        text, keyboard = _speed_text()
        await _edit(context.bot, query.message.chat_id, query.message.message_id, text, keyboard)


def render_static() -> str:
    """Plain (non-live) Running view text, for contexts that just need a string."""
    if not torrent.downloads_ready():
        return _not_configured()
    try:
        running, past = split_torrents(fetch_torrents())
    except Exception as e:
        return _error_text(e)
    return render_running(running, past, live=False)
