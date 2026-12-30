"""
alerts_view.py — the alerts screen  (/alerts, 🔔 in the menu)
=================================================================
One screen for every alert the bot can send, with what each one watches, whether it's
on, when it last fired and how often this week:

  📬 Your subscriptions   the alerts you switch on/off (disk, mounts, Plex, new videos,
                          services down / back up, Hermes, deploy news), grouped, with
                          thresholds / paths
  🛰 Automatic watchers   the checks that always message you (auto-diagnose, VPN guard,
                          streams, download monitor, Plex ↔ pools, followed shows,
                          auto-rename, bot errors): on/off, how often they check, the
                          command for details
  📜 History              the last alerts from all of them (alert_log.py), by source

Buttons: toggle each subscription, all on / off, history, snooze, refresh.
gsbot2 hands in its subscription functions at register() (it is __main__, so it can't be
imported from here without starting a second bot).

Callback prefix "al:"  ·  al:h (home) · al:t:<type> (toggle) · al:all:on|off · al:hist[:<source>]
"""
from __future__ import annotations

import html
import os
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, ContextTypes

import alert_log

API: dict = {}        # filled by register(): ensure_user, set_alert, is_snoozed, alert_types, …


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _every(seconds: int) -> str:
    if seconds <= 0:
        return "off"
    if seconds < 120:
        return f"every {seconds} s"
    if seconds < 7200:
        return f"every {seconds // 60} min"
    return f"every {seconds // 3600} h"


# =============================================================
# what each subscription alert watches
# =============================================================
GROUPS = [
    ("💾 Storage", ["disk_full", "mount_missing", "mount_readonly"]),
    ("🎬 Media", ["plex_down", "plex_up", "new_video"]),
    ("🤖 Hermes (investigates, then reports)", ["hermes_crash", "hermes_storage", "hermes_load",
                                                "hermes_stream", "hermes_media", "hermes_replace"]),
    ("🚦 Availability (down, then back up)", ["service_down", "pc_down"]),
    ("🚀 Updates", ["deploy_news"]),
]


GRAFANA_KEYS = {"disk_full", "mount_readonly", "hermes_load", "hermes_storage"}


def _by_grafana() -> bool:
    try:
        import grafana_alerts
        return grafana_alerts.cached()[0]
    except Exception:  # noqa: BLE001
        return False


def _desc(key: str) -> str:
    text = _desc_plain(key)
    if key in GRAFANA_KEYS and _by_grafana():
        part = "disk use, heat, RAM and load" if key.startswith("hermes_") else "this alert"
        text += f" · 📈 Grafana sends {part} now (ALERTS_VIA_GRAFANA)"
    return text


def _desc_plain(key: str) -> str:
    th = API.get("disk_thresholds") or []
    paths = API.get("video_paths") or []
    return {
        "disk_full": f"at {', '.join(f'{t}%' for t in th)}, emergency {API.get('disk_emergency', '?')}%",
        "mount_missing": "a drive or pool under /, /mnt, /storage goes away",
        "mount_readonly": "a drive switches to read-only (often a failing disk)",
        "plex_down": "Plex stays down, or crashes and restarts",
        "plex_up": "Plex is back, or was recreated by an update",
        "new_video": "a finished movie/season in " + ", ".join(paths)[:60],
        "hermes_crash": "a container crashes: Hermes looks into it first",
        "hermes_storage": "drive / pool problems: Hermes looks into it first",
        "hermes_load": "CPU, RAM or temperature too high",
        "hermes_stream": "streaming or VPN trouble",
        "hermes_media": "badly named or misplaced media",
        "hermes_replace": "Hermes's report replaces the plain alert",
        "deploy_news": "what changed after each update",
        "service_down": "Docker, the Pi's apps, the offsite box or the internet stop answering "
                        f"({_avail_every()}, {_avail_confirm()} failed checks in a row; a single stopped container comes from 🩺 auto-diagnose)",
        "pc_down": "Hermes, Ollama or the media PC stop answering (the PC may sleep at night)",
    }.get(key, "")


def _avail_every() -> str:
    try:
        import availability_alerts
        return "checked " + _every(availability_alerts.interval_s())
    except Exception:  # noqa: BLE001
        return "checked every 2 min"


def _avail_confirm() -> int:
    try:
        import availability_alerts
        return availability_alerts.confirm_n()
    except Exception:  # noqa: BLE001
        return 2


def _sub_stats(key: str) -> dict:
    if key.startswith("hermes_"):
        return alert_log.stats("hermes", key)
    if key == "deploy_news":
        return alert_log.stats("deploy")
    return alert_log.stats("sub", key)


# =============================================================
# the checks that always message you
# =============================================================
def _wa_every() -> int:
    try:
        import whatsapp_watch
        return 0 if whatsapp_watch.MODE == "off" else whatsapp_watch.INTERVAL
    except Exception:  # noqa: BLE001
        return 0


def watchers() -> list[dict]:
    try:      # the /rename toggle is saved in its settings file; RENAME_AUTO is only the default
        import renamer
        rename_on = bool(renamer.load_settings().get("auto"))
    except Exception:  # noqa: BLE001
        rename_on = _env("RENAME_AUTO", "on").lower() not in ("0", "off", "false", "no")
    try:      # offsite box only: nothing is renamed, the check doesn't run
        import torrent2
        rename_on = rename_on and not torrent2.offsite_only()
    except Exception:  # noqa: BLE001
        pass
    stream_alerts = _env("STREAM_ALERTS", "remote").lower()
    return [
        {"src": "diag", "name": "🩺 Auto-diagnose", "what": "missing drives, stopped containers",
         "every": int(_env("AUTODIAG_INTERVAL", "60") or 0), "cmd": "/diag"},
        {"src": "vpn", "name": "🛡 VPN guard", "what": "VPN down, home IP leak",
         "every": int(_env("VPN_GUARD_INTERVAL", "300") or 0), "cmd": "/vpn"},
        {"src": "dns", "name": "🧱 Pi-hole guard", "what": "Pi-hole running but not answering, blocking off, old lists",
         "every": int(_env("DNS_GUARD_INTERVAL", "300") or 0), "cmd": "/dns"},
        {"src": "stream", "name": "🎬 Streams", "what": f"watching from outside, upload full (alerts: {stream_alerts})",
         "every": int(_env("STREAM_CHECK_SECONDS", "30") or 0) if stream_alerts != "off" else 0, "cmd": "/stream"},
        {"src": "downloads", "name": "📡 Download monitor", "what": "stuck or dead downloads",
         "every": int(_env("AI_DL_MONITOR_INTERVAL", "900") or 0), "cmd": "/downloads"},
        {"src": "plexcheck", "name": "🧩 Media ↔ pools", "what": "Plex or Jellyfin can't see part of /storage",
         "every": int(_env("MEDIA_CHECK_INTERVAL", "600") or 0), "cmd": "/mediacheck"},
        {"src": "watch", "name": "🔭 Followed shows", "what": "new episodes grabbed, or given up",
         "every": max(5, int(_env("WATCH_POLL_MINUTES", "30") or 30)) * 60, "cmd": "/watchlist"},
        {"src": "rename", "name": "✏️ Auto-rename", "what": "files renamed after a download",
         "every": max(30, int(_env("RENAME_INTERVAL", "120") or 120)) if rename_on else 0, "cmd": "/rename"},
        {"src": "backup", "name": "🧯 Backup Hermes", "what": "the backup model on NpuLaptop fails its tool-call test",
         "every": 86400 if _env("HERMES_BACKUP_URL") else 0, "cmd": "/hermes status"},
        {"src": "wa", "name": "💬 WhatsApp bot", "what": "restarted, frozen (restarts it), stopped, needs linking",
         "every": _wa_every(), "cmd": "/whatsapp"},
        {"src": "keys", "name": "🔑 Key expiry", "what": "a key or token expires soon, expired, or stopped working",
         "every": 86400 if _env("KEYS_ALERT", "on").lower() not in ("off", "0", "no", "false") else 0, "cmd": "/keys check"},
        {"src": "updates", "name": "🛟 Safe updates", "what": "container updated, rolled back, still broken, download failed",
         "every": -1, "cmd": "/updates"},
        {"src": "errors", "name": "🐞 Bot errors", "what": "something failed inside the bot",
         "every": -1, "cmd": "/fix"},
    ]


# =============================================================
# screens
# =============================================================
def _line_stats(s: dict) -> str:
    if not s["last"]:
        return "never fired"
    return f"last {alert_log.ago(s['last'])} · {s['week']} this week"


def home_text(chat_id: int) -> str:
    prefs = API["ensure_user"](chat_id)
    types = API["alert_types"]
    snz = API["is_snoozed"](chat_id)
    all_stats = alert_log.stats()
    hist = alert_log.load()
    last = hist[-1] if hist else None

    lines = ["🔔 <b>Alerts</b>"]
    lines.append(f"⏸ <b>Snoozed</b> for {API['fmt_duration'](snz)}: nothing is sent until then" if snz
                 else "🔔 Not snoozed")
    lines.append(f"📈 last 24 h: <b>{all_stats['day']}</b> · 7 days: <b>{all_stats['week']}</b>"
                 + (f" · latest: {html.escape(_src_name(last['source']))}, {alert_log.ago(last['ts'])}" if last else ""))

    on = sum(1 for k in types if prefs.get(k))
    lines += ["", f"📬 <b>Your subscriptions</b> · {on} of {len(types)} on · checked "
              f"{_every(int(API.get('check_interval') or 60))}"]
    shown = set()
    for title, keys in GROUPS + [("🗂 Other", [k for k in types if not any(k in g for _, g in GROUPS)])]:
        keys = [k for k in keys if k in types]
        if not keys:
            continue
        lines.append(f"<b>{title}</b>")
        for k in keys:
            shown.add(k)
            mark = "✅" if prefs.get(k) else "⬜"
            desc = _desc(k)
            st = _sub_stats(k)
            lines.append(f"  {mark} {html.escape(types[k]['label'])}"
                         + (f" <i>— {html.escape(desc)}</i>" if desc else "")
                         + (f"\n      {_line_stats(st)}" if st["last"] else ""))

    # The watchers can't be switched here, so their list stays folded until you open it.
    ws = watchers()
    lines += ["", f"🛰 <b>Automatic watchers</b> · {sum(1 for w in ws if w['every'] != 0)} of {len(ws)} on "
                  "<i>(always to you; set in .env)</i>"]
    rows = []
    for w in ws:
        s = alert_log.stats(w["src"])
        state = "✅" if w["every"] != 0 else "⬜"
        freq = "when it happens" if w["every"] < 0 else _every(w["every"])
        rows.append(f"{state} {w['name']} — {html.escape(w['what'])}\n"
                    f"    {freq} · {_line_stats(s)} · {w['cmd']}")
    lines.append("<blockquote expandable>" + "\n".join(rows) + "</blockquote>")
    return "\n".join(lines)


def home_kb(chat_id: int) -> InlineKeyboardMarkup:
    prefs = API["ensure_user"](chat_id)
    types = API["alert_types"]
    rows, row = [], []
    for k, meta in types.items():
        label = meta["label"]
        short = label if len(label) <= 24 else label[:23] + "…"
        row.append(InlineKeyboardButton(("✅ " if prefs.get(k) else "⬜ ") + short, callback_data=f"al:t:{k}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("🔔 All on", callback_data="al:all:on"),
                 InlineKeyboardButton("🔕 All off", callback_data="al:all:off")])
    rows.append([InlineKeyboardButton("📜 History", callback_data="al:hist"),
                 InlineKeyboardButton("⏸ Snooze", callback_data="action:snooze")])
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data="al:h"),
                 InlineKeyboardButton("🏠 Menu", callback_data="nav:home")])
    return InlineKeyboardMarkup(rows)


SRC_NAMES = {"sub": "📬 Subscriptions", "diag": "🩺 Auto-diagnose", "vpn": "🛡 VPN", "dns": "🧱 Pi-hole", "stream": "🎬 Streams",
             "downloads": "📡 Downloads", "plexcheck": "🧩 Media ↔ pools", "watch": "🔭 Followed shows",
             "rename": "✏️ Rename", "errors": "🐞 Errors", "deploy": "🚀 Deploy", "hermes": "🤖 Hermes",
             "updates": "🛟 Updates", "backup": "🧯 Backup Hermes",
             "wa": "💬 WhatsApp bot", "keys": "🔑 Keys"}


def _src_name(src: str) -> str:
    return SRC_NAMES.get(src, src)


HIST_BUDGET = 3500     # visible characters per page (Telegram's limit is 4096, header/footer included)
HIST_PER_PAGE = 20


def _visible_len(s: str) -> int:
    """Length Telegram counts: after the HTML is parsed (tags gone, entities decoded), in UTF-16 units."""
    return len(alert_log._plain_keep_lines(s).encode("utf-16-le")) // 2


def _history_pages(source: str | None) -> list[list[str]]:
    """Newest first, split so no page holds more than HIST_PER_PAGE rows or HIST_BUDGET characters."""
    types = API.get("alert_types") or {}
    pages: list[list[str]] = [[]]
    used = 0
    for i in reversed([i for i in alert_log.load() if source is None or i.get("source") == source]):
        when = time.strftime("%a %d.%m %H:%M", time.localtime(i["ts"]))
        name = types.get(i.get("kind"), {}).get("label") if i.get("source") == "sub" else _src_name(i["source"])
        row = f"<code>{when}</code> {html.escape(name or i['source'])}\n   {html.escape(i['text'][:160])}"
        n = _visible_len(row) + 1
        if pages[-1] and (len(pages[-1]) >= HIST_PER_PAGE or used + n > HIST_BUDGET):
            pages.append([])
            used = 0
        pages[-1].append(row)
        used += n
    return pages if pages[0] else []


def history_text(source: str | None = None, page: int = 0) -> str:
    title = "📜 <b>Alert history</b>" + (f" · {html.escape(_src_name(source))}" if source else " · all")
    pages = _history_pages(source)
    if not pages:
        return title + "\n\n<i>Nothing yet. Alerts show up here from now on (kept 14 days).</i>"
    page = max(0, min(page, len(pages) - 1))
    lines = [title, ""] + pages[page]
    if len(pages) > 1:
        lines.append(f"\n<i>Page {page + 1} of {len(pages)} · last 14 days</i>")
    return "\n".join(lines)


def history_kb(source: str | None = None, page: int = 0) -> InlineKeyboardMarkup:
    n_pages = len(_history_pages(source))
    page = max(0, min(page, n_pages - 1))
    present = []
    for i in reversed(alert_log.load()):
        if i["source"] not in present:
            present.append(i["source"])
    btns = [InlineKeyboardButton(("• " if s == source else "") + _src_name(s), callback_data=f"al:hist:{s}")
            for s in present[:8]]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    if n_pages > 1:
        nav, s = [], source or "*"
        if page > 0:
            nav.append(InlineKeyboardButton("◀️ Newer", callback_data=f"al:hist:{s}:{page - 1}"))
        if page < n_pages - 1:
            nav.append(InlineKeyboardButton("Older ▶️", callback_data=f"al:hist:{s}:{page + 1}"))
        rows.insert(0, nav)
    if source:
        rows.append([InlineKeyboardButton("All sources", callback_data="al:hist")])
    rows.append([InlineKeyboardButton("⬅️ Alerts", callback_data="al:h"),
                 InlineKeyboardButton("🏠 Menu", callback_data="nav:home")])
    return InlineKeyboardMarkup(rows)


# =============================================================
# entry points
# =============================================================
async def show(target, chat_id: int, query=None) -> None:
    """Used by gsbot2's /alerts and the menu."""
    text, kb = home_text(chat_id), home_kb(chat_id)
    if query is not None:
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
    await target.reply_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    owner = API.get("owner_id") or 0
    if owner and (not update.effective_user or update.effective_user.id != owner):
        await q.answer("Owner only", show_alert=True)
        return
    chat_id = q.message.chat.id
    parts = q.data.split(":", 2)
    action = parts[1] if len(parts) > 1 else "h"
    if action == "t" and len(parts) == 3 and parts[2] in API["alert_types"]:
        key = parts[2]
        now_on = not API["ensure_user"](chat_id).get(key, False)
        API["set_alert"](chat_id, key, now_on)
        await q.answer(("On: " if now_on else "Off: ") + API["alert_types"][key]["label"])
        await show(q.message, chat_id, query=q)
    elif action == "all" and len(parts) == 3:
        for key in API["alert_types"]:
            API["set_alert"](chat_id, key, parts[2] == "on")
        await q.answer("All on" if parts[2] == "on" else "All off")
        await show(q.message, chat_id, query=q)
    elif action == "hist":
        src, page = (parts[2] if len(parts) == 3 else "*"), 0
        if ":" in src:
            src, p = src.rsplit(":", 1)
            page = int(p) if p.isdigit() else 0
        src = None if src in ("", "*") else src
        await q.answer()
        text, kb = history_text(src, page), history_kb(src, page)
        try:
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        except BadRequest as e:
            err = str(e).lower()
            if "not modified" in err:
                return
            if "too long" in err:       # shouldn't happen (pages are budgeted); never resend the same text
                print(f"[alerts] history page too long: {e}")
                return
            # e.g. the message is too old to edit → send the page as a new message
            await q.message.reply_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    else:
        await q.answer()
        await show(q.message, chat_id, query=q)


def register(app, **api) -> None:
    """api: ensure_user, set_alert, is_snoozed, fmt_duration, alert_types, disk_thresholds,
    disk_emergency, video_paths, check_interval, owner_id."""
    API.update(api)
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^al:"))
    print("✅ Alerts screen registered (al:)")
