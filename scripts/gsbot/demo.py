"""
🎭 demo.py — show the bot to other people with made-up data  (/demo)
=====================================================================
/demo turns demo mode on for this chat; /demo again (or ❌ Exit demo) turns it off.

While demo mode is on, every screen shows mock data for the Pi: the containers,
qBittorrent, Sonarr / Radarr / Bazarr / Jackett, Plex and Jellyfin, the VPN.
Buttons work (pause a torrent, restart a container, search and "download"), but
they only change the demo's own in-memory state.

Demo mode never touches real services:
  • a gate runs before every other handler (group -10). In a demo chat it answers
    every command, button and message itself and stops the update, so no real
    handler runs. Only the /menu buttons (mn:) pass, and they just re-send a
    command, which comes back through the gate.
  • alerts and other messages the bot sends on its own (jobs: disk full, new
    episode, someone streaming…) are held back while the demo is on, so no real
    data pops up in the middle of it. They are delivered when the demo ends.
    Edits that background jobs make to older messages are dropped.
  • nothing here opens a socket, runs a command or reads a file.
Demo mode is in memory only: a bot restart turns it off.

Callback prefix "dm:"
"""
from __future__ import annotations

import contextvars
import html
import os
import random
import time
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop, ContextTypes, ExtBot, TypeHandler

OWNER_ID = int((os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "0").strip() or "0")
HELD_MAX = 50            # notifications kept while the demo runs (older ones are dropped)

_ACTIVE: dict[int, "DemoState"] = {}                  # chat id → demo state
_HELD: dict[int, list] = {}                          # chat id → sends held back
# Set by the gate while it handles an update from a demo chat. Sends made without
# it (background jobs) are held back.
_IN_DEMO = contextvars.ContextVar("gsbot_in_demo", default=False)


def is_on(chat_id) -> bool:
    try:
        return int(chat_id) in _ACTIVE
    except (TypeError, ValueError):
        return False


# =============================================================
# 📬 holding back the bot's own messages while a demo runs
# =============================================================
class DemoAwareBot(ExtBot):
    """ExtBot that holds back messages to a demo chat that the demo did not send."""

    def _hold(self, kind: str, chat_id, args, kwargs) -> bool:
        if _IN_DEMO.get() or not is_on(chat_id):
            return False
        if kind == "send":
            q = _HELD.setdefault(int(chat_id), [])
            q.append((args, kwargs))
            del q[:-HELD_MAX]
        return True

    async def send_message(self, chat_id, *args, **kwargs):
        if self._hold("send", chat_id, args, kwargs):
            return None
        return await super().send_message(chat_id, *args, **kwargs)

    async def send_photo(self, chat_id, *args, **kwargs):
        if self._hold("drop", chat_id, args, kwargs):
            return None
        return await super().send_photo(chat_id, *args, **kwargs)

    async def send_document(self, chat_id, *args, **kwargs):
        if self._hold("drop", chat_id, args, kwargs):
            return None
        return await super().send_document(chat_id, *args, **kwargs)

    async def edit_message_text(self, *args, **kwargs):
        chat_id = kwargs.get("chat_id")
        if chat_id is not None and self._hold("drop", chat_id, args, kwargs):
            return None
        return await super().edit_message_text(*args, **kwargs)


async def _flush_held(bot, chat_id: int) -> None:
    held = _HELD.get(chat_id) or []
    if not held:
        _HELD.pop(chat_id, None)
        return
    try:
        await bot.send_message(chat_id, f"📬 <b>{len(held)} notification(s) held during the demo:</b>",
                               parse_mode="HTML")
    except TelegramError as e:
        print(f"[demo] held-messages header not delivered: {e}")
    while held:
        args, kwargs = held[0]
        try:
            await bot.send_message(chat_id, *args, **kwargs)
        except TelegramError as e:
            print(f"[demo] held message not delivered: {e}")
        held.pop(0)
    _HELD.pop(chat_id, None)


# =============================================================
# 🎲 mock data
# =============================================================
GB = 1024 ** 3
MB = 1024 ** 2

CONTAINERS = [
    # name, image, up since (hours ago), cpu %, mem MB, ports / note
    ("gluetun",      "qmcgaw/gluetun:latest",                   171, 0.4, 38,   "VPN tunnel (WireGuard)"),
    ("qbittorrent",  "lscr.io/linuxserver/qbittorrent:latest",  171, 6.8, 412,  "8080 (via gluetun)"),
    ("jackett",      "lscr.io/linuxserver/jackett:latest",      171, 0.3, 156,  "9117 (via gluetun)"),
    ("flaresolverr", "ghcr.io/flaresolverr/flaresolverr:latest", 171, 0.1, 210, "8191 (via gluetun)"),
    ("sonarr",       "lscr.io/linuxserver/sonarr:latest",       171, 1.2, 298,  "8989"),
    ("radarr",       "lscr.io/linuxserver/radarr:latest",       171, 0.9, 276,  "7878"),
    ("bazarr",       "lscr.io/linuxserver/bazarr:latest",       171, 0.4, 181,  "6767"),
    ("plex",         "linuxserver/plex:latest",                 52,  14.5, 1180, "32400"),
    ("jellyfin",     "lscr.io/linuxserver/jellyfin:latest",     52,  3.1, 640,  "8096"),
    ("kometa",       "lscr.io/linuxserver/kometa:latest",       0,   0.0, 0,    "runs nightly at 03:00"),
    ("pihole",       "pihole/pihole:2026.11.0",                 171, 0.6, 92,   "53 · 8053"),
    ("cloudflared",  "cloudflare/cloudflared:latest",           171, 0.2, 24,   "Jellyfin from anywhere"),
]

MOVIES = [
    ("The Long Orbit", 2024), ("Harbor of Glass", 2023), ("Midnight Cartographers", 2025),
    ("Paper Lanterns", 2022), ("The Quiet Engine", 2024), ("Saltwater Kings", 2021),
    ("A Map of Small Hours", 2025), ("Northern Static", 2023),
]
SHOWS = [
    # title, seasons, episodes, airs (weekday, HH:MM) or None if ended
    ("Station Eleven Bravo", 3, 28, (0, "21:00")),
    ("The Copper Line", 2, 18, (2, "22:00")),
    ("Low Tide", 4, 40, (3, "20:00")),
    ("Signal & Noise", 1, 8, (4, "21:30")),
    ("Backyard Astronomers", 5, 52, None),
    ("Kitchen Republic", 6, 71, (6, "19:00")),
]

TORRENTS = [
    # name, size GB, progress, state, dl MB/s, up MB/s, seeds, peers, category
    ("The.Long.Orbit.2024.2160p.WEB-DL.DDP5.1.HDR.H.265", 18.4, 0.62, "downloading", 7.8, 0.4, 143, 21, "radarr"),
    ("Station.Eleven.Bravo.S03E07.1080p.WEB.h264", 2.1, 0.88, "downloading", 4.2, 0.2, 512, 64, "sonarr"),
    ("Low.Tide.S04.COMPLETE.1080p.BluRay.x265", 31.7, 0.23, "downloading", 6.1, 0.3, 58, 12, "sonarr"),
    ("Midnight.Cartographers.2025.1080p.BluRay.x264", 9.8, 0.05, "stalledDL", 0.0, 0.0, 0, 3, "radarr"),
    ("Signal.and.Noise.S01E08.720p.WEB.h264", 0.9, 0.0, "metaDL", 0.0, 0.0, 0, 0, "sonarr"),
    ("Kitchen.Republic.S06E12.1080p.WEB.h264", 1.6, 0.41, "pausedDL", 0.0, 0.0, 88, 9, "sonarr"),
    ("Harbor.of.Glass.2023.2160p.UHD.BluRay.REMUX.HDR", 58.2, 1.0, "uploading", 0.0, 1.9, 74, 6, "radarr"),
    ("The.Copper.Line.S02.1080p.WEB-DL", 22.5, 1.0, "uploading", 0.0, 0.7, 210, 3, "sonarr"),
    ("Paper.Lanterns.2022.1080p.BluRay.x265", 6.3, 1.0, "stalledUP", 0.0, 0.0, 41, 0, "radarr"),
    ("Backyard.Astronomers.S05.1080p.WEB", 14.9, 1.0, "pausedUP", 0.0, 0.0, 19, 0, "sonarr"),
]

STREAMS = [
    # server, user, title, device, where, quality, decision, Mbit/s, progress
    ("Plex", "dad", "The Quiet Engine (2024)", "Living room TV", "home", "4K HDR", "Direct Play", 38.2, 0.47),
    ("Plex", "noa", "Low Tide · S04E03", "iPhone", "outside", "1080p → 720p", "Transcode (HW)", 4.1, 0.18),
    ("Jellyfin", "guest", "Saltwater Kings (2021)", "Firefox", "outside", "1080p", "Direct Stream", 8.6, 0.73),
]

VPN_COUNTRIES = ["Netherlands", "Switzerland", "Germany", "United Kingdom", "Sweden", "Canada"]


class DemoState:
    """One demo's mutable state. Everything a button changes lives here."""

    def __init__(self) -> None:
        self.started = time.time()
        self.torrents = [
            {"id": i, "name": n, "size": int(s * GB), "p0": p, "t0": self.started, "state": st,
             "dl": int(d * MB), "up": int(u * MB), "seeds": se, "peers": pe, "cat": c,
             "added": self.started - (i + 1) * 3600 * (3 if p >= 1 else 1)}
            for i, (n, s, p, st, d, u, se, pe, c) in enumerate(TORRENTS)
        ]
        self.next_id = len(self.torrents)
        self.restarted: dict[str, float] = {}       # container → when demo-restarted
        self.vpn_country = "Netherlands"
        self.vpn_since = self.started - 171 * 3600
        self.following = [s[0] for s in SHOWS if s[3]][:4]
        self.search: list[dict] = []
        self.search_q = ""
        self.search_id = 0          # in the result buttons, so an older result message can't grab from a newer search


def _st(chat_id: int) -> DemoState:
    return _ACTIVE[chat_id]


# ----- torrent helpers ---------------------------------------------------------
_ACTIVE_DL = {"downloading", "forcedDL"}
_DL_STATES = {"downloading", "forcedDL", "stalledDL", "metaDL", "pausedDL", "queuedDL"}


def _progress(t: dict) -> float:
    if t["state"] in _ACTIVE_DL and t["dl"] > 0:
        p = t["p0"] + t["dl"] * (time.time() - t["t0"]) / max(t["size"], 1)
        if p >= 1.0:        # finished while the demo ran: it seeds now
            t.update(p0=1.0, state="uploading", dl=0, up=int(0.8 * MB), t0=time.time())
            return 1.0
        return p
    return t["p0"]


def _freeze(t: dict) -> None:
    """Store the current progress before a state change."""
    t["p0"] = _progress(t)
    t["t0"] = time.time()


def _hb(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit not in ("B", "KB") else f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _dur(sec: float) -> str:
    sec = int(sec)
    if sec < 0:
        return "∞"
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        return f"{sec // 3600}h {sec % 3600 // 60}m"
    return f"{sec // 86400}d {sec % 86400 // 3600}h"


def _bar(pct: float, width: int = 14) -> str:
    pct = max(0.0, min(100.0, pct))
    filled = int(round(width * pct / 100))
    return "█" * filled + "░" * (width - filled)


def _icon(state: str) -> str:
    return {"downloading": "⬇️", "forcedDL": "⬇️", "stalledDL": "🟡", "metaDL": "🧲",
            "queuedDL": "🟡", "pausedDL": "⏸", "uploading": "🌱", "stalledUP": "🌱",
            "pausedUP": "✅"}.get(state, "📥")


def _label(state: str) -> str:
    return {"downloading": "downloading", "forcedDL": "⚡ forced", "stalledDL": "stalled (no peers)",
            "metaDL": "fetching metadata", "queuedDL": "queued", "pausedDL": "paused",
            "uploading": "seeding", "stalledUP": "seeding (no one asking)",
            "pausedUP": "done"}.get(state, state)


BANNER = "🎭 <i>DEMO · made-up data</i>"


def _kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=f"dm:{d}") for t, d in row]
                                 for row in rows])


def _back(extra=None) -> InlineKeyboardMarkup:
    rows = list(extra or [])
    rows.append([("🎭 Demo home", "h")])
    return _kb(rows)


# =============================================================
# 🖼 screens  (each returns (text, keyboard))
# =============================================================
def scr_home(s: DemoState):
    text = (
        "🎭 <b>Demo mode</b>\n"
        "<i>Everything you see is made up. Buttons work, but nothing touches the real Pi.</i>\n\n"
        "This bot runs a Raspberry Pi media server: downloads (qBittorrent + Jackett), "
        "Sonarr / Radarr / Bazarr, Plex and Jellyfin, a VPN for downloads, alerts, "
        "and an AI IT agent that fixes things after you approve.\n\n"
        "Tap around, or type the usual commands (/status, /downloads, /dl dune…).\n"
        "<i>/demo again ends the demo.</i>"
    )
    kb = _kb([
        [("📡 Status", "sts"), ("🚦 Containers", "svc")],
        [("📥 Downloads", "dls:all"), ("🔍 Search & download", "srch")],
        [("📺 Sonarr", "son"), ("🎬 Radarr", "rad")],
        [("💬 Bazarr", "baz"), ("🧪 Jackett", "jak")],
        [("🍿 Who's watching", "str"), ("📚 Plex & Jellyfin", "lib")],
        [("🛡 VPN", "vpn"), ("🔭 Followed shows", "wl")],
        [("🔔 Alerts", "al"), ("🩺 Diagnose", "diag")],
        [("🛠 Hermes IT agent", "hm")],
        [("❌ Exit demo", "x")],
    ])
    return text, kb


def _containers(s: DemoState) -> list[dict]:
    out = []
    now = time.time()
    for name, image, hours, cpu, mem, note in CONTAINERS:
        since = s.restarted.get(name, s.started - hours * 3600)
        up = hours > 0 or name in s.restarted
        status = (f"Up {_dur(now - since)}" + (" (healthy)" if name == "gluetun" else "")) if up \
            else "Exited (0) 6 hours ago"
        out.append({"name": name, "image": image, "up": up, "status": status,
                    "cpu": cpu if up else 0.0, "mem": mem if up else 0, "note": note})
    return out


def scr_status(s: DemoState):
    cs = _containers(s)
    up = sum(c["up"] for c in cs)
    down = [c["name"] for c in cs if not c["up"]]
    jitter = random.uniform(-0.15, 0.15)
    lines = [
        f"📡 <b>SYSTEM SNAPSHOT</b>  <i>{datetime.now():%Y-%m-%d %H:%M:%S}</i>  {BANNER}",
        f"⏱ <b>Uptime</b> up 1 week, 4 hours  ·  📊 load <code>{0.82 + jitter:.2f}, 0.91, 0.87</code>",
        "🧠 <b>Memory</b>  🟢 46%  <i>3.6 GB / 7.8 GB</i>",
        "💾 <b>Storage</b>\n"
        "💿 <b>/</b> 🟢 31%  <i>36G/117G</i>  <code>ext4</code>\n"
        "🧩 <b>/storage/movies</b> 🟡 78%  <i>9.4T/12T</i>  <code>fuse.mergerfs</code>\n"
        "🧩 <b>/storage/shows</b> 🟠 86%  <i>6.9T/8.0T</i>  <code>fuse.mergerfs</code>\n"
        "🗄 <b>/mnt/HDD</b> 🟢 52%  <i>2.0T/3.6T</i>  <code>ext4</code>",
        f"🚦 <b>Services</b>  🟢 {up} up · 🔴 {len(down)} down"
        + "".join(f"\n   🔴 <code>{n}</code>" for n in down),
        f"🌡 <b>Temps</b> 🟢 cpu-thermal <code>{52 + jitter * 10:.0f}°C</code> · 🟢 nvme <code>41°C</code>",
    ]
    return "\n\n".join(lines), _back([[("🔄 Refresh", "sts"), ("🚦 Containers", "svc")]])


def scr_services(s: DemoState):
    cs = _containers(s)
    up = [c for c in cs if c["up"]]
    down = [c for c in cs if not c["up"]]
    parts = [f"🚦 <b>Service Health</b>  {BANNER}\n<i>{len(up)} running · {len(down)} stopped · "
             f"tap one for details</i>"]
    for c in up:
        parts.append(f"🟢 <b>{c['name']}</b> · {c['status']} · CPU {c['cpu']:.1f}% · {c['mem']} MB")
    if down:
        parts.append("<b>──── Stopped ────</b>")
        for c in down:
            parts.append(f"🔴 <b>{c['name']}</b> · {c['status']}  <i>({html.escape(c['note'])})</i>")
    btns = [(("🟢 " if c["up"] else "🔴 ") + c["name"], f"c:{c['name']}") for c in cs]
    rows = [btns[i:i + 3] for i in range(0, len(btns), 3)]
    return "\n".join(parts), _back(rows)


def scr_container(s: DemoState, name: str, note: str = ""):
    c = next((c for c in _containers(s) if c["name"] == name), None)
    if c is None:
        return scr_services(s)
    text = (f"{'🟢' if c['up'] else '🔴'} <b>{name}</b>  {BANNER}\n\n"
            f"Status: <b>{c['status']}</b>\n"
            f"Image: <code>{c['image']}</code>\n"
            f"CPU {c['cpu']:.1f}% · RAM {c['mem']} MB\n"
            f"Ports / role: {html.escape(c['note'])}")
    if note:
        text += f"\n\n{note}"
    return text, _back([[("🔁 Restart" if c["up"] else "▶️ Start", f"cr:{name}"),
                         ("📜 Logs", f"cl:{name}")],
                        [("⬅️ Containers", "svc")]])


_LOGS = {
    "qbittorrent": ["Torrent added: Station.Eleven.Bravo.S03E07.1080p.WEB.h264",
                    "Saving to /storage/shows/.incoming", "Tracker announce OK (64 peers)",
                    "Speed limit set by streamguard: 2.0 MB/s up (someone is streaming)"],
    "sonarr": ["RSS Sync: 3 reports, 1 grabbed", "Grabbed Station Eleven Bravo S03E07 from Jackett",
               "Import complete: The Copper Line S02 (8 files)", "Refreshing series: Low Tide"],
    "radarr": ["RSS Sync: 0 grabs", "Searching for missing: Midnight Cartographers (2025)",
               "Import complete: Harbor of Glass (2023) 2160p REMUX"],
    "plex": ["Library scan: Movies (1 new)", "Transcoder: HW (V4L2) 1080p → 720p for iPhone",
             "Butler: optimize database done"],
    "jellyfin": ["Library scan finished in 41 s", "Playback start: Saltwater Kings (Direct Stream)"],
    "gluetun": ["[wireguard] connected to Netherlands (Amsterdam)", "[port forwarding] port 51413 open",
                "[healthcheck] healthy"],
}


def scr_logs(s: DemoState, name: str):
    now = datetime.now()
    lines = _LOGS.get(name, ["Started", "Ready"])
    out = [f"{(now - timedelta(minutes=7 * (len(lines) - i))):%H:%M:%S} {l}" for i, l in enumerate(lines)]
    return (f"📜 <b>{name} · last log lines</b>  {BANNER}\n<pre>{html.escape(chr(10).join(out))}</pre>",
            _back([[("⬅️ " + name, f"c:{name}")]]))


def _dl_filter(t: dict, f: str) -> bool:
    p = _progress(t)
    if f == "run":
        return p < 1.0
    if f == "seed":
        return p >= 1.0 and t["state"] in ("uploading", "stalledUP")
    if f == "done":
        return p >= 1.0
    return True


def scr_downloads(s: DemoState, f: str = "all"):
    ts = [t for t in s.torrents if _dl_filter(t, f)]
    for t in s.torrents:
        _progress(t)        # roll finished ones over to seeding
    running = [t for t in s.torrents if _progress(t) < 1.0]
    dl = sum(t["dl"] for t in running if t["state"] in _ACTIVE_DL)
    ul = sum(t["up"] for t in s.torrents if t["state"] in ("uploading",) or t["state"] in _ACTIVE_DL)
    names = {"all": "All", "run": "Downloading", "seed": "Seeding", "done": "Done"}
    lines = [f"📥 <b>qBittorrent · {names.get(f, 'All')}</b>  {BANNER}",
             f"<i>Updated {datetime.now():%H:%M:%S}</i>",
             f"Σ ⬇️ <b>{_hb(dl)}/s</b> · ⬆️ {_hb(ul)}/s · {len(running)} downloading · "
             f"{len(s.torrents) - len(running)} complete"]
    for t in ts:
        p = _progress(t) * 100
        lines.append("")
        lines.append(f"{_icon(t['state'])} <b>{html.escape(t['name'][:60])}</b>  <i>[{t['cat']}]</i>")
        if p < 100:
            lines.append(f"<code>{_bar(p)}</code> <b>{p:.1f}%</b>")
            detail = f"💾 {_hb(t['size'] * p / 100)} / {_hb(t['size'])}"
            if t["state"] in _ACTIVE_DL:
                eta = t["size"] * (1 - p / 100) / max(t["dl"], 1)
                detail += f" · ⬇️ {_hb(t['dl'])}/s · ⏳ {_dur(eta)}"
            elif t["state"] == "metaDL":
                detail = "🧲 fetching metadata for 4m · <i>no peers have it yet</i>"
            else:
                detail += f" · <i>{_label(t['state'])}</i>"
            lines.append(detail)
        else:
            ratio = 0.4 + (t["id"] * 0.37) % 2.1
            lines.append(f"💾 {_hb(t['size'])} · {_label(t['state'])} · ratio {ratio:.2f}"
                         f" · 📤 {_hb(int(t['size'] * ratio))} sent")
    if not ts:
        lines.append("\n😴 <i>Nothing here.</i>")
    tabs = [(("• " if f == k else "") + v, f"dls:{k}") for k, v in
            (("all", "All"), ("run", "⬇️ Running"), ("seed", "🌱 Seeding"), ("done", "✅ Done"))]
    pick = [(f"{_icon(t['state'])} {t['name'][:22]}", f"t:{t['id']}") for t in ts[:8]]
    rows = [tabs[:2], tabs[2:]] + [pick[i:i + 2] for i in range(0, len(pick), 2)]
    rows.append([("🔄 Refresh", f"dls:{f}"), ("🔍 Search & download", "srch")])
    return "\n".join(lines), _back(rows)


def scr_torrent(s: DemoState, tid: int, note: str = ""):
    t = next((t for t in s.torrents if t["id"] == tid), None)
    if t is None:
        return scr_downloads(s)
    p = _progress(t) * 100
    lines = [f"{_icon(t['state'])} <b>{html.escape(t['name'])}</b>  {BANNER}", "",
             f"<code>{_bar(p)}</code> <b>{p:.1f}%</b> · {_label(t['state'])}",
             f"💾 {_hb(t['size'] * p / 100)} / {_hb(t['size'])} · category <b>{t['cat']}</b>",
             f"🌱 {t['seeds']} seeds · 👥 {t['peers']} peers · 📅 added "
             f"{datetime.fromtimestamp(t['added']):%d/%m %H:%M}",
             ("🌱 offsite box only, never copied to the Pi" if t["cat"] in ("seed", "px-hunt") else
              f"📁 <code>/storage/{'movies/.radarr' if t['cat'] == 'radarr' else 'shows/.tv-sonarr'}</code>")]
    if note:
        lines += ["", note]
    if p < 100:
        acts = [("▶️ Resume", f"ta:r:{tid}") if t["state"] == "pausedDL" else ("⏸ Pause", f"ta:p:{tid}"),
                ("⚡ Force start", f"ta:f:{tid}")]
    else:
        acts = [("⏸ Stop seeding", f"ta:p:{tid}") if t["state"] != "pausedUP" else ("▶️ Seed", f"ta:r:{tid}")]
    return "\n".join(lines), _back([acts, [("🗑 Remove", f"ta:d:{tid}"), ("⬅️ Downloads", "dls:all")]])


def torrent_action(s: DemoState, act: str, tid: int) -> tuple[str, int | None]:
    t = next((t for t in s.torrents if t["id"] == tid), None)
    if t is None:
        return "Already gone", None
    _freeze(t)
    done = t["p0"] >= 1.0
    if act == "p":
        t.update(state="pausedUP" if done else "pausedDL", dl=0, up=0)
        return "⏸ Paused (demo)", tid
    if act == "r":
        if done:
            t.update(state="uploading", up=int(0.6 * MB))
        else:
            t.update(state="downloading", dl=int(random.uniform(3, 9) * MB), up=int(0.2 * MB),
                     seeds=max(t["seeds"], 37))
        return "▶️ Resumed (demo)", tid
    if act == "f":
        t.update(state="forcedDL", dl=int(random.uniform(8, 14) * MB), up=int(0.3 * MB),
                 seeds=max(t["seeds"], 24), peers=max(t["peers"], 6))
        return "⚡ Forced (demo)", tid
    if act == "d":
        s.torrents.remove(t)
        return "🗑 Removed (demo, no files touched)", None
    return "?", tid


def make_search(s: DemoState, query: str) -> None:
    q = " ".join(query.split()).strip() or "dune"
    base = ".".join(w.capitalize() for w in q.split())
    rnd = random.Random(q.lower())
    rows = [
        ("2160p.WEB-DL.DDP5.1.Atmos.DV.HDR.H.265", 21.3, "PrivIndex"),
        ("1080p.BluRay.x265.10bit.DDP5.1", 7.9, "1337x"),
        ("2160p.UHD.BluRay.REMUX.HDR.TrueHD.Atmos", 61.0, "PrivIndex"),
        ("1080p.WEB-DL.DDP5.1.H.264", 5.6, "TheRARBG"),
        ("720p.WEB.h264", 1.9, "EZTV"),
        ("1080p.WEBRip.x264.AAC", 2.8, "YTS"),
    ]
    s.search_q = q
    s.search_id += 1
    s.search = []
    for i, (tag, gb, site) in enumerate(rows):
        seeds = int(rnd.uniform(15, 900) / (1 + i * 0.4))
        s.search.append({"i": i, "name": f"{base}.{tag}", "size": int(gb * GB * rnd.uniform(0.9, 1.1)),
                         "seeds": seeds, "site": site})
    s.search.sort(key=lambda r: -r["seeds"])
    for i, r in enumerate(s.search):
        r["i"] = i


def make_freeleech(s: DemoState) -> None:
    """Demo /freeleech: a few PrivIndex freeleech releases, grabbed like any search result."""
    rows = [("Severance.S02E09.1080p.ATVP.WEB-DL.DDP5.1.H.264", 3.1, 310),
            ("The.Brutalist.2024.2160p.UHD.BluRay.REMUX.HDR.TrueHD.Atmos", 71.0, 120),
            ("Andor.S02E12.2160p.DSNP.WEB-DL.DDP5.1.Atmos.DV.HDR.H.265", 9.4, 260),
            ("Conclave.2024.1080p.BluRay.x265.10bit.DDP5.1", 8.2, 95)]
    s.search_q = "🆓 PrivIndex freeleech"
    s.search_id += 1
    s.search = [{"i": i, "name": name, "size": int(gb * GB), "seeds": seeds,
                 "site": "PrivIndex · 🆓"} for i, (name, gb, seeds) in enumerate(rows)]


def make_hunt(s: DemoState) -> None:
    """Demo /hunt: popular PrivIndex freeleech, most seeders first, for seeding on the offsite box."""
    rows = [("Mufasa.The.Lion.King.2024.1080p.WEB-DL.DDP5.1.Atmos.H.264", 6.8, 410, 380),
            ("The.Day.of.the.Jackal.S01E10.1080p.PCOK.WEB-DL.DDP5.1.H.264", 2.4, 290, 220),
            ("Nosferatu.2024.2160p.WEB-DL.DDP5.1.Atmos.DV.HDR.H.265", 18.5, 180, 150)]
    s.search_q = "🏹 Freeleech hunt"
    s.search_id += 1
    s.search = [{"i": i, "name": name, "size": int(gb * GB), "seeds": seeds,
                 "site": f"PrivIndex · 🆓 · 📥 {leech} leeching"}
                for i, (name, gb, seeds, leech) in enumerate(rows)]


def scr_search(s: DemoState):
    if not s.search:
        return (f"🔍 <b>Search &amp; download</b>  {BANNER}\n\n"
                "Type <code>/dl &lt;movie or show&gt;</code>, e.g. <code>/dl dune part two</code>.\n"
                "The bot searches every Jackett indexer at once, the 🧠 AI picks the best release for "
                "your TV + sound system, and one tap sends it to qBittorrent.",
                _back([[("🎲 Try: dune part two", "s:dune part two"), ("🎲 Try: the bear", "s:the bear")]]))
    best = max(s.search, key=lambda r: (("1080p" in r["name"]) * 2 + ("x265" in r["name"]) + r["seeds"] / 1000))
    lines = [f"🔍 <b>{html.escape(s.search_q)}</b> · {len(s.search)} results from 5 sites  {BANNER}", ""]
    for r in s.search:
        star = "🧠 " if r is best else ""
        lines.append(f"{r['i'] + 1}. {star}<b>{html.escape(r['name'][:70])}</b>\n"
                     f"   💾 {_hb(r['size'])} · 🌱 {r['seeds']} · {r['site']}")
    lines.append(f"\n🧠 <b>AI pick:</b> #{best['i'] + 1}: 1080p x265 plays direct on your TV, "
                 "small file, lots of seeds.")
    btns = [(f"{'🧠 ' if r is best else ''}#{r['i'] + 1} ⬇️", f"g:{s.search_id}:{r['i']}") for r in s.search]
    return "\n".join(lines), _back([btns[:3], btns[3:], [("📥 Downloads", "dls:run")]])


def scr_copy_question(s: DemoState, idx: int, kind: str = ""):
    """Demo of the offsite box question after 📥: copy to the Pi, or only seed (🏹 Hunt: seed first)."""
    r = next((r for r in s.search if r["i"] == idx), None)
    if r is None:
        return scr_search(s)
    why = " <i>(you switched it)</i>" if kind else ""
    kind = kind or ("show" if " S0" in r["name"].replace(".", " ") else "movie")
    other = ("movie", "🎬 Movie") if kind == "show" else ("show", "📺 Show")
    lines = [f"📥 <b>Copy it to the Pi?</b>  {BANNER}", "",
             f"  • <b>#{idx + 1}</b> {html.escape(r['name'][:70])}",
             f"📂 Goes to: <b>{'📺 Shows' if kind == 'show' else '🎬 Movies'}</b>{why}", "",
             "📥 <b>Copy to the Pi</b>: the offsite box downloads it, seeds it, and a copy comes home "
             "for Plex and Jellyfin.",
             "🌱 <b>Seed only</b>: it stays on the offsite box just to seed (upload ratio) and is never "
             "copied to the Pi. It leaves the offsite box by the usual clean-up rules."]
    copy = ("📥 Copy to the Pi", f"gk:{s.search_id}:{idx}:pi")
    seed = ("🌱 Seed only", f"gk:{s.search_id}:{idx}:seed")
    first = [seed, copy] if s.search_q.startswith("🏹") else [copy, seed]
    return "\n".join(lines), _back([
        first, [(f"🔄 Wrong, it's a {other[1]}", f"gk:{s.search_id}:{idx}:{other[0]}")],
        [("↩️ Back to the list", "srch")]])


def grab(s: DemoState, idx: int, seed_only: bool = False) -> int | str:
    r = next((r for r in s.search if r["i"] == idx), None)
    if r is None:
        return "Search again"
    tid = s.next_id
    s.next_id += 1
    s.torrents.insert(0, {"id": tid, "name": r["name"], "size": r["size"], "p0": 0.0, "t0": time.time(),
                          "state": "downloading", "dl": int(random.uniform(5, 11) * MB), "up": int(0.1 * MB),
                          "seeds": r["seeds"], "peers": max(3, r["seeds"] // 8),
                          "cat": ("px-hunt" if s.search_q.startswith("🏹") else "seed") if seed_only
                          else "sonarr" if " S0" in r["name"].replace(".", " ") else "radarr",
                          "added": time.time()})
    return tid


def _next_air(weekday: int, hhmm: str) -> datetime:
    now = datetime.now()
    h, m = map(int, hhmm.split(":"))
    d = now.replace(hour=h, minute=m, second=0, microsecond=0)
    d += timedelta(days=(weekday - now.weekday()) % 7)
    return d if d > now else d + timedelta(days=7)


def scr_sonarr(s: DemoState):
    up = sorted(((_next_air(*a), t, ss, ep) for t, ss, ep, a in SHOWS if a), key=lambda x: x[0])
    lines = [f"📺 <b>Sonarr</b>  {BANNER}",
             f"<i>{len(SHOWS) + 132} series · 9,412 episodes on disk · 6.9 TB</i>", "",
             "📅 <b>Next 7 days</b>"]
    for when, title, ss, ep in up:
        lines.append(f"   {when:%a %d/%m %H:%M} · <b>{html.escape(title)}</b> S{ss:02d}E{(ep % 10) + 1:02d}")
    q = [t for t in s.torrents if t["cat"] == "sonarr" and _progress(t) < 1]
    lines += ["", f"⬇️ <b>Queue</b> ({len(q)})"]
    for t in q:
        lines.append(f"   {_icon(t['state'])} {html.escape(t['name'][:48])} · {_progress(t) * 100:.0f}%")
    lines += ["", "🔎 <b>Missing</b> (3)",
              "   Backyard Astronomers S02E04 · searched 2h ago",
              "   Kitchen Republic S01E01–E03 · no release yet",
              "", "✅ Last RSS sync 4 min ago · Jackett OK · disk OK"]
    return "\n".join(lines), _back([[("🔄 Search missing", "son:s"), ("🔭 Followed shows", "wl")],
                                    [("📥 Downloads", "dls:run")]])


def scr_radarr(s: DemoState):
    lines = [f"🎬 <b>Radarr</b>  {BANNER}",
             "<i>1,248 movies · 1,231 on disk · 9.4 TB</i>", "",
             "📅 <b>Coming out</b>",
             "   Fri · <b>The Long Orbit</b> (2024) digital release",
             "   12/12 · <b>Northern Static</b> (2023) Blu-ray"]
    q = [t for t in s.torrents if t["cat"] == "radarr" and _progress(t) < 1]
    lines += ["", f"⬇️ <b>Queue</b> ({len(q)})"]
    for t in q:
        lines.append(f"   {_icon(t['state'])} {html.escape(t['name'][:48])} · {_progress(t) * 100:.0f}%")
    lines += ["", "🔎 <b>Wanted</b> (17)",
              "   Midnight Cartographers (2025) · stalled, will retry another release",
              "   A Map of Small Hours (2025) · not released yet",
              "", "✅ Last RSS sync 11 min ago · 2 grabs today"]
    return "\n".join(lines), _back([[("🔄 Search wanted", "rad:s"), ("📥 Downloads", "dls:run")]])


def scr_bazarr(s: DemoState):
    return (f"💬 <b>Bazarr · subtitles</b>  {BANNER}\n\n"
            "Languages: German, English\n"
            "✅ 98.2% of episodes · ✅ 99.1% of movies have subtitles\n\n"
            "🔎 <b>Missing</b> (4)\n"
            "   Low Tide S04E03 · German\n"
            "   Station Eleven Bravo S03E06 · German\n"
            "   The Quiet Engine (2024) · German\n"
            "   Signal &amp; Noise S01E07 · German, English\n\n"
            "Providers: OpenSubtitles ✅ · Ktuvit ✅ · Wizdom ✅",
            _back([[("🔄 Search missing", "baz:s")]]))


def scr_jackett(s: DemoState):
    rows = [("PrivIndex", "🔐 private", 412), ("1337x", "public · FlareSolverr", 1290),
            ("TheRARBG", "public", 640), ("EZTV", "public", 380), ("YTS", "public", 520),
            ("BookIndex", "🔐 private · audiobooks", 700)]
    lines = [f"🧪 <b>Jackett · indexers</b>  {BANNER}", "<i>reached through the VPN (gluetun)</i>", ""]
    for name, kind, ms in rows:
        lines.append(f"✅ <b>{name}</b> · {kind} · {ms} ms")
    lines += ["", "🧪 Test search \"ubuntu\": 6/6 indexers answered, 214 results",
              "✅ qBittorrent reachable · ✅ offsite box sync OK"]
    return "\n".join(lines), _back([[("🔍 Search & download", "srch")]])


def scr_stream(s: DemoState):
    total = sum(x[7] for x in STREAMS if x[4] == "outside")
    lines = [f"🍿 <b>Who's watching</b>  {BANNER}", ""]
    for srv, user, title, dev, where, qual, dec, mbit, prog in STREAMS:
        lines.append(f"{'🟠' if srv == 'Plex' else '🟣'} <b>{srv}</b> · {user} · "
                     f"{'🏠 home' if where == 'home' else '🌍 outside'}\n"
                     f"   🎞 <b>{title}</b> · {dev}\n"
                     f"   {qual} · {dec} · {mbit:.1f} Mbit/s\n"
                     f"   <code>{_bar(prog * 100, 12)}</code> {prog * 100:.0f}%")
    lines += ["", f"⬆️ Upload used by outside streams: <b>{total:.1f} / 40 Mbit/s</b>",
              "🐢 qBittorrent upload slowed to 2 MB/s while people watch (streamguard)",
              "🔔 You got an alert when <b>guest</b> started watching from outside."]
    return "\n".join(lines), _back([[("🔄 Refresh", "str"), ("📚 Libraries", "lib")]])


def scr_libraries(s: DemoState):
    lines = [f"📚 <b>Plex &amp; Jellyfin</b>  {BANNER}", "",
             "🟠 <b>Plex</b> · v1.41 · ✅ remote access",
             "   🎬 Movies 1,231 · 📺 Shows 138 (9,412 episodes) · 🎧 Audiobooks 64",
             "🟣 <b>Jellyfin</b> · v10.10 · 🌍 via Cloudflare Tunnel",
             "   🎬 Movies 1,231 · 📺 Shows 138 · 👥 4 users", "",
             "🆕 <b>Recently added</b>"]
    for t in sorted(s.torrents, key=lambda t: -t["added"]):
        if _progress(t) >= 1:
            lines.append(f"   {html.escape(t['name'].replace('.', ' ')[:55])}")
    lines += ["", "🧩 Plex ↔ pools check: Plex and qBittorrent see all 3 mergerfs pools ✅",
              "🏷 Kometa collections refreshed last night (IMDb Top 250, Trending, Studio Ghibli…)"]
    return "\n".join(lines), _back([[("🍿 Who's watching", "str"), ("🔄 Rescan libraries", "lib:s")]])


def _vpn_country(text: str) -> str | None:
    """'uk' / 'germany' / 'swe' → a country name, with the same short names as the real /vpn."""
    t = " ".join(text.split()).strip().lower()
    if not t:
        return None
    try:
        import vpn          # only its name tables; nothing here talks to the VPN
        aliases = dict(vpn.ALIASES)
        names = [n for _, n in vpn.COUNTRIES]
    except Exception:
        aliases, names = {}, []
    if t in aliases:
        return aliases[t]
    return next((c for c in VPN_COUNTRIES + names if c.lower().startswith(t)), None)


def scr_vpn(s: DemoState):
    ip = f"203.0.113.{10 + sum(map(ord, s.vpn_country)) % 240}"
    text = (f"🛡 <b>VPN for downloads</b>  {BANNER}\n\n"
            f"🟢 <b>Connected</b> · {s.vpn_country} · WireGuard\n"
            f"🌐 Public IP <code>{ip}</code> (not your home IP ✅)\n"
            f"🔌 Port forwarded: <code>51413</code> → qBittorrent\n"
            f"⏱ Up {_dur(time.time() - s.vpn_since)}\n"
            "🧱 Leak guard: qBittorrent and Jackett only reach the internet through the VPN ✅\n\n"
            "<i>Pick a country to move the tunnel:</i>")
    btns = [(("• " if c == s.vpn_country else "") + c, f"v:{c}") for c in VPN_COUNTRIES]
    return text, _back([btns[:3], btns[3:], [("🔁 Reconnect", f"v:{s.vpn_country}")]])


def scr_dns(s: DemoState):
    text = (f"🧱 <b>Pi-hole: working</b>  {BANNER}\n\n"
            "🔎 Answers (via 127.0.0.1:53)\n"
            "   pi.hole: ✅ 192.168.1.10\n"
            "   cloudflare.com: ✅ 104.16.132.229, 104.16.133.229\n"
            "🛡 Blocking: ✅ on\n"
            "📋 Blocklists: ✅ updated 3 days ago · 186,402 domains")
    return text, _back([[("🔁 Refresh", "dns")]])


def scr_watchsync(s: DemoState):
    text = (f"✅ <b>Watch sync done</b> · 48s  {BANNER}\n"
            "2 changes between Plex and Jellyfin:\n"
            "• Plex: Dune: Part Two as watched for you in Movies\n"
            "• Jellyfin: Slow Horses S04E03 as partially watched for 31 minutes for you in Shows\n"
            "<i>Next automatic pass in 30 min.</i>")
    return text, _back([[("🔁 Sync again", "ws")]])


def scr_watchlist(s: DemoState):
    lines = [f"🔭 <b>Followed shows</b>  {BANNER}",
             "<i>New episodes download on their own, in your quality.</i>", ""]
    airs = {t: a for t, _, _, a in SHOWS}
    for t in s.following:
        a = airs.get(t)
        nxt = f"next {_next_air(*a):%a %d/%m %H:%M}" if a else "ended"
        lines.append(f"📺 <b>{html.escape(t)}</b> · 1080p · {nxt}")
    lines += ["", "<i>/follow &lt;show&gt; adds one · /unfollow &lt;show&gt; removes one</i>"]
    rows = [[("➖ " + t[:24], f"uf:{i}")] for i, t in enumerate(s.following)]
    rows.append([("🔄 Check for new episodes", "wl:c")])
    return "\n".join(lines), _back(rows)


def scr_alerts(s: DemoState):
    now = datetime.now()
    ev = [(12, "🍿", "guest started watching Saltwater Kings from outside (Jellyfin, 8.6 Mbit/s)"),
          (95, "✅", "Downloaded: The Copper Line S02 (8 episodes), Plex and Jellyfin updated"),
          (190, "🟡", "Midnight Cartographers stalled for 2h (0 seeds); 🧠 suggests another release"),
          (420, "💾", "/storage/shows passed 85%"),
          (1310, "🔁", "Safe update: sonarr, radarr updated (new images)"),
          (2900, "🛡", "VPN reconnected (Netherlands) after a 40 s drop; downloads paused meanwhile")]
    lines = [f"🔔 <b>Recent alerts</b>  {BANNER}", ""]
    for mins, ic, msg in ev:
        lines.append(f"{ic} <i>{(now - timedelta(minutes=mins)):%d/%m %H:%M}</i> {msg}")
    lines += ["", "<b>Watching for:</b> disk full · drive missing · read-only drive · Plex down · "
              "new videos · stuck downloads · stopped containers · outside streams · VPN drops"]
    return "\n".join(lines), _back([[("⏸ Snooze 1h", "al:z"), ("🩺 Diagnose", "diag")]])


def scr_uploads(s: DemoState):
    """/uploads: offsite_view.render on a made-up copy that moves on every 🔄 Refresh."""
    import random
    import offsite_view
    g = 2 ** 30
    s.upl = min(1.0, getattr(s, "upl", 0.35) + random.uniform(0.04, 0.09))
    eps = [("Lioness.S01E01.Sacrificial.Soldiers.2160p.NF.WEB-DL.mkv", 7.3), ("Lioness.S01E02.The.Beating.2160p.NF.WEB-DL.mkv", 7.7),
           ("Lioness.S01E03.Bruise.Like.a.Fist.2160p.NF.WEB-DL.mkv", 7.6), ("Lioness.S01E04.The.Choice.of.Failure.2160p.NF.WEB-DL.mkv", 7.0),
           ("Lioness.S01E05.Truth.is.the.Shrewdest.Lie.2160p.NF.WEB-DL.mkv", 7.4), ("Lioness.S01E06.The.Lie.is.the.Truth.2160p.NF.WEB-DL.mkv", 7.3)]
    total = sum(sz for _, sz in eps) * g
    left = s.upl * total
    files = []
    for name, sz in eps:
        done = max(0.0, min(sz * g, left))
        left -= done
        files.append({"name": name, "done": done, "total": sz * g, "rate": 6.5 * 2**20 if 0 < done < sz * g else None})
    tr = {"name": "Lioness.S01.2160p.NF.WEB-DL.DDP5.1.H.265-DEMO", "files": files,
          "done": sum(f["done"] for f in files), "total": total, "rate": 13.2 * 2**20}
    snap = {"at": time.time(), "transfers": [tr], "error": "",
            "waiting": [{"name": "Severance.S03.1080p.ATVP.WEB-DL", "size": int(18.4 * g)}],
            "downloading": [{"name": "The.Bear.S05.1080p.WEB", "progress": 0.62, "dlspeed": 0, "eta": 1500}]}
    text, _ = offsite_view.render(snap)
    return text.replace("📤 <b>Offsite box → Pi</b>", f"📤 <b>Offsite box → Pi</b>  {BANNER}", 1), _back([[("🔄 Refresh", "upl")]])


def scr_uplink(s: DemoState):
    """/uplink: uplink.render on a made-up healthy line with one past incident."""
    import uplink
    now = time.time()
    st = {"state": "ok", "since": now - 7560, "fresh": True,
          "router": {"host": "192.168.1.1", "ok": True, "seconds": 0.0014},
          "targets": [{"target": "1.1.1.1:443", "ok": True, "seconds": 0.0046},
                      {"target": "8.8.8.8:443", "ok": True, "seconds": 0.0056},
                      {"target": "9.9.9.9:443", "ok": True, "seconds": 0.0055}],
          "dns": {"ok": True, "seconds": 0.065}, "tunnel": 4,
          "public": {"ok": True, "seconds": 0.27, "status": 200}, "retrans_ratio": 0.0001, "success_ratio": 1.0}
    mem = {"open": None, "incidents": [
        {"start": now - 11640, "end": now - 7560, "worst": "internet", "max_loss": 0.39, "tunnel_down": 720,
         "states": {"degraded": 2880, "tunnel": 720, "internet": 480}}]}
    text, _ = uplink.render(st, mem, now)
    return text.replace("🌐 <b>Uplink</b>", f"🌐 <b>Uplink</b>  {BANNER}", 1), _back([[("🔄 Refresh", "upk")]])


def scr_ratio(s: DemoState):
    """/ratio: ratio.render on made-up numbers."""
    import ratio
    g = 2 ** 30
    now = time.time()
    snap = {"at": now, "trackers": ["privindex", "bookindex"], "offsite_on": True, "offsite_offline": False,
            "accounts": {"privindex": {"up": int(812.4 * g), "down": int(571.9 * g), "ratio": 1.42, "at": now - 240},
                         "bookindex": {"up": int(2.1 * 1024 * g), "down": int(96.3 * g), "ratio": 22.33,
                                          "class": "Power User", "bonus": 48210, "at": now - 240}},
            "offsite": {"privindex": {"up": int(214.7 * g), "down": int(88.2 * g), "counted": int(51.6 * g),
                                         "free": int(36.6 * g), "unknown": 3, "n": 37},
                        "bookindex": {"up": int(41.0 * g), "down": int(3.4 * g), "counted": int(3.4 * g),
                                         "free": 0, "unknown": 0, "n": 12}}}
    text, _ = ratio.render(snap)
    return text.replace("📊 <b>Private indexer ratio</b>", f"📊 <b>Private indexer ratio</b>  {BANNER}", 1), \
        _back([[("🔄 Refresh", "rto")]])


def scr_top(s: DemoState):
    """/top: the real live layout (top_view.render) on made-up numbers."""
    import top_view
    apps = {"🎬 Jellyfin": {"cpu": 31.0, "ram": 612 * 2**20}, "⬇️ qBittorrent (downloads)": {"cpu": 9.0, "ram": 420 * 2**20},
            "🎬 Plex": {"cpu": 4.0, "ram": 380 * 2**20}, "🗄 Drive pool (mergerfs)": {"cpu": 3.0, "ram": 40 * 2**20},
            "🤖 Telegram bot": {"cpu": 1.0, "ram": 95 * 2**20}, "📺 Sonarr (TV)": {"cpu": 0.2, "ram": 160 * 2**20}}
    import random
    for a in apps.values():                      # live numbers move a little on every 🔄 Refresh
        a["cpu"] = max(0.0, a["cpu"] + random.uniform(-3, 3))
    data = {"cpu": 52.0 + random.uniform(-6, 6), "apps": apps, "ram_total": int(3.7 * 2**30), "ram_avail": int(1.4 * 2**30),
            "swap_used": 300 * 2**20, "temp": 61.0, "load": 2.1, "sample": 2.0}
    text = top_view.render(data).replace("📈 <b>What's using the Pi right now</b>",
                                        f"📈 <b>What's using the Pi right now</b>  {BANNER}", 1)
    return text, _back([[("🔄 Refresh", "top")]])


def scr_diag(s: DemoState):
    stopped = [c["name"] for c in _containers(s) if not c["up"]]
    lines = [f"🩺 <b>Diagnose</b>  {BANNER}", "",
             "✅ All 4 drives mounted · mergerfs pools OK · nothing read-only",
             "✅ VPN up · qBittorrent reachable through it",
             "✅ Plex and Jellyfin answer"]
    if stopped:
        lines.append(f"🔴 Stopped: <b>{', '.join(stopped)}</b>")
        lines.append("   🤖 <i>Why: kometa exits after its nightly run (exit code 0). "
                     "This is normal; it starts again at 03:00.</i>")
    else:
        lines.append("✅ Every container is running")
    return "\n".join(lines), _back([[("🚦 Containers", "svc"), ("🛠 Ask Hermes", "hm")]])


_HERMES = [
    ("🛠 <b>Hermes · IT agent</b>  {b}\n\n"
     "<b>You:</b> Plex doesn't show the new Low Tide episodes\n\n"
     "🔎 Checking… <code>docker ps</code> · <code>findmnt /storage</code> · Plex library sections",
     [("▶️ Next", "hm:1")]),
    ("🛠 <b>Hermes · IT agent</b>  {b}\n\n"
     "🔎 Found it:\n"
     "• The files are in <code>/storage/shows/Low Tide/Season 4/</code> ✅\n"
     "• Plex's last scan of TV Shows was 3 days ago\n"
     "• Three files are named <code>low.tide.s04e0X.mkv</code>, Plex wants "
     "<code>Low Tide - S04E0X.mkv</code>\n\n"
     "💡 <b>Fix:</b> rename the 3 files, then rescan Plex and Jellyfin.\n"
     "Run it?",
     [("✅ Yes, fix it", "hm:2"), ("❌ No", "hm:n")]),
    ("🛠 <b>Hermes · IT agent</b>  {b}\n\n"
     "✅ Renamed 3 files\n✅ Plex: TV Shows rescanning\n✅ Jellyfin: rescanning\n\n"
     "Low Tide S04E01–E03 show up in Plex now. "
     "<i>(Demo: nothing was renamed or rescanned.)</i>",
     [("🔁 Again", "hm:0")]),
]


def scr_hermes(s: DemoState, step: int):
    text, btns = _HERMES[max(0, min(step, len(_HERMES) - 1))]
    return text.format(b=BANNER), _back([btns])


# =============================================================
# 🎛 dispatch
# =============================================================
# commands that have a demo screen; everything else is "not in the demo"
def _cmd_screen(s: DemoState, cmd: str, args: str):
    a = args.strip()
    if cmd in ("demo", "start", "menu", "help"):
        return scr_home(s)
    if cmd == "status":
        return scr_status(s)
    if cmd in ("services", "docker"):
        return scr_services(s)
    if cmd == "downloads":
        return scr_downloads(s, "all")
    if cmd in ("dl", "ab"):
        if a:
            make_search(s, a)
        return scr_search(s)
    if cmd in ("freeleech", "fl"):
        make_freeleech(s)
        return scr_search(s)
    if cmd in ("hunt", "flhunt"):
        make_hunt(s)
        return scr_search(s)
    if cmd == "stream":
        return scr_stream(s)
    if cmd in ("mediacheck", "plexcheck"):
        return scr_libraries(s)
    if cmd == "watchsync":
        return scr_watchsync(s)
    if cmd == "vpn":
        hit = _vpn_country(a)
        if hit:
            s.vpn_country, s.vpn_since = hit, time.time()
        return scr_vpn(s)
    if cmd == "dns":
        return scr_dns(s)
    if cmd in ("watchlist", "checknow"):
        return scr_watchlist(s)
    if cmd == "follow" and a:
        if a.title() not in s.following:
            s.following.append(a.title())
        return scr_watchlist(s)
    if cmd == "unfollow" and a:
        s.following = [t for t in s.following if t.lower() != a.lower()]
        return scr_watchlist(s)
    if cmd in ("alerts", "recent", "snooze"):
        return scr_alerts(s)
    if cmd in ("uploads", "offsitecopy"):
        return scr_uploads(s)
    if cmd == "uplink":
        return scr_uplink(s)
    if cmd in ("ratio", "trackerratio"):
        return scr_ratio(s)
    if cmd == "top":
        return scr_top(s)
    if cmd in ("diag", "temps", "mounts"):
        return scr_diag(s) if cmd == "diag" else scr_status(s)
    if cmd in ("trtest", "trackers"):
        return scr_jackett(s)
    if cmd in ("hermes", "fix"):
        return scr_hermes(s, 0)
    if cmd in ("sonarr",):
        return scr_sonarr(s)
    if cmd in ("radarr",):
        return scr_radarr(s)
    return None


def _cb_screen(s: DemoState, data: str):
    """Returns (toast, (text, kb)) for a dm: button."""
    parts = data.split(":")
    k = parts[0]
    arg = ":".join(parts[1:])
    if k == "h":
        return None, scr_home(s)
    if k == "sts":
        return None, scr_status(s)
    if k == "upl":
        return None, scr_uploads(s)
    if k == "upk":
        return None, scr_uplink(s)
    if k == "rto":
        return None, scr_ratio(s)
    if k == "top":
        return None, scr_top(s)
    if k == "svc":
        return None, scr_services(s)
    if k == "c":
        return None, scr_container(s, arg)
    if k == "cr":
        s.restarted[arg] = time.time()
        return "🔁 Restarted (demo)", scr_container(s, arg, "🔁 <i>Restarted. (Demo: the real container "
                                                             "was not touched.)</i>")
    if k == "cl":
        return None, scr_logs(s, arg)
    if k == "dls":
        return None, scr_downloads(s, arg or "all")
    if k == "t":
        return None, scr_torrent(s, int(arg))
    if k == "ta":
        act, tid = arg.split(":")
        toast, left = torrent_action(s, act, int(tid))
        return toast, (scr_torrent(s, left) if left is not None else scr_downloads(s))
    if k == "srch":
        return None, scr_search(s)
    if k == "s":
        make_search(s, arg)
        return None, scr_search(s)
    if k == "g":
        sid, _, idx = arg.partition(":")
        if int(sid) != s.search_id:
            return "That's an older search. Use the newest results.", scr_search(s)
        return None, scr_copy_question(s, int(idx))
    if k == "gk":
        sid, idx, where = (arg.split(":") + ["", "", ""])[:3]
        if int(sid) != s.search_id:
            return "That's an older search. Use the newest results.", scr_search(s)
        if where in ("movie", "show"):
            return None, scr_copy_question(s, int(idx), where)
        tid = grab(s, int(idx), seed_only=where == "seed")
        if isinstance(tid, str):
            return tid, scr_search(s)
        if where == "seed":
            return "🌱 Sent to the offsite box to seed (demo)", scr_torrent(
                s, tid, "🌱 <b>Seed only:</b> it stays on the offsite box for upload and is never copied "
                        "to the Pi.")
        return "✅ Sent to qBittorrent (demo)", scr_torrent(
            s, tid, "✅ <b>Sent to qBittorrent.</b> You get a message when it's done; "
                    "Plex and Jellyfin pick it up on their own.")
    if k == "son":
        return ("🔄 Searching 3 missing episodes (demo)" if arg == "s" else None), scr_sonarr(s)
    if k == "rad":
        return ("🔄 Searching 17 wanted movies (demo)" if arg == "s" else None), scr_radarr(s)
    if k == "baz":
        return ("🔄 Found 2 of 4 subtitles (demo)" if arg == "s" else None), scr_bazarr(s)
    if k == "jak":
        return None, scr_jackett(s)
    if k == "str":
        return None, scr_stream(s)
    if k == "lib":
        return ("🔄 Plex + Jellyfin rescanning (demo)" if arg == "s" else None), scr_libraries(s)
    if k == "vpn":
        return None, scr_vpn(s)
    if k == "v":
        s.vpn_country, s.vpn_since = arg, time.time()
        return f"🛡 Now in {arg} (demo)", scr_vpn(s)
    if k == "dns":
        return "✅ Checked just now (demo)", scr_dns(s)
    if k == "ws":
        return "🔁 Synced (demo)", scr_watchsync(s)
    if k == "wl":
        return ("🔄 No new episodes yet (demo)" if arg == "c" else None), scr_watchlist(s)
    if k == "uf":
        i = int(arg)
        if 0 <= i < len(s.following):
            s.following.pop(i)
        return "➖ Unfollowed (demo)", scr_watchlist(s)
    if k == "al":
        return ("⏸ Alerts snoozed 1h (demo)" if arg == "z" else None), scr_alerts(s)
    if k == "diag":
        return None, scr_diag(s)
    if k == "hm":
        if arg == "n":
            return "❌ Nothing changed", scr_hermes(s, 0)
        return None, scr_hermes(s, int(arg or 0))
    return "Unknown button", scr_home(s)


def _not_in_demo(what: str):
    return (f"🎭 <b>{html.escape(what)}</b> isn't part of the demo, so it didn't run.\n"
            "<i>Demo mode never touches the real Pi. /demo ends it.</i>",
            _kb([[("🎭 Demo home", "h"), ("❌ Exit demo", "x")]]))


async def _send(msg, screen) -> None:
    text, kb = screen
    await msg.reply_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def _edit(q, screen) -> None:
    text, kb = screen
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except TelegramError as e:
        if "not modified" not in str(e).lower():
            await q.message.reply_text(text, parse_mode="HTML", reply_markup=kb)


# =============================================================
# 🚧 the gate
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return not OWNER_ID or (u is not None and u.id == OWNER_ID)


def _parse_command(text: str) -> tuple[str, str] | None:
    if not text.startswith("/"):
        return None
    head, _, args = text[1:].partition(" ")
    return head.split("@", 1)[0].lower(), args


async def _start_demo(msg, chat_id: int) -> None:
    state = DemoState()
    _HELD.pop(chat_id, None)
    await _send(msg, scr_home(state))      # sent before the chat is marked, so it isn't held back
    _ACTIVE[chat_id] = state


async def _end_demo(bot, chat_id: int, reply) -> None:
    _ACTIVE.pop(chat_id, None)
    await reply("🎭 <b>Demo ended.</b> You're back on the real Pi.")
    await _flush_held(bot, chat_id)


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat is None:
        return
    chat_id = chat.id
    msg = update.message
    q = update.callback_query
    cmd = _parse_command(msg.text) if msg is not None and msg.text else None

    if not is_on(chat_id):
        # demo off: only /demo and old demo buttons are ours
        if cmd and cmd[0] == "demo" and _is_owner(update):
            if not isinstance(context.bot, DemoAwareBot):
                # without it real alerts could pop up mid-demo: refuse rather than half-work
                await msg.reply_text("🎭 Demo mode is unavailable: the bot started without the part that "
                                     "holds back alerts during a demo. Check the bot log.")
            else:
                await _start_demo(msg, chat_id)
            raise ApplicationHandlerStop
        if q is not None and (q.data or "").startswith("dm:"):
            await q.answer("The demo has ended. Send /demo to start it again.", show_alert=True)
            raise ApplicationHandlerStop
        return

    # ---- demo on: nothing reaches a real handler ----
    token = _IN_DEMO.set(True)      # sends made while handling this update are the demo's own
    try:
        await _demo_update(update, context, chat_id, msg, q, cmd)
    finally:
        _IN_DEMO.reset(token)
    raise ApplicationHandlerStop


async def _demo_update(update, context, chat_id, msg, q, cmd) -> None:
    import menu
    s = _st(chat_id)

    if q is not None:
        data = q.data or ""
        if data == "dm:x":
            await q.answer("Demo ended")
            await _end_demo(context.bot, chat_id, lambda t: q.message.reply_text(t, parse_mode="HTML"))
        elif data.startswith("dm:"):
            try:
                toast, screen = _cb_screen(s, data[3:])
            except (ValueError, IndexError):
                toast, screen = "Unknown button", scr_home(s)
            await q.answer(toast or None)
            await _edit(q, screen)
        elif data.startswith("mn:") and data != "mn:old":
            # the menu only redraws itself or re-sends a command, which comes back through the gate
            await menu.on_callback(update, context)
        else:
            await q.answer("🎭 Not available in demo mode")
        return

    if msg is None:
        return          # edits, reactions…: ignored during the demo

    if cmd:
        context.user_data.pop("mn_wait", None)
        name, args = cmd
        if name == "demo" and args.strip().lower() in ("", "off", "stop", "end", "exit"):
            await _end_demo(context.bot, chat_id, lambda t: msg.reply_text(t, parse_mode="HTML"))
        else:
            await _send(msg, _cmd_screen(s, name, args) or _not_in_demo("/" + name))
        return

    text = (msg.text or "").strip()
    if text:
        wait = context.user_data.pop("mn_wait", None)
        if wait and wait.get("until", 0) > time.time():
            item = menu.ITEMS.get(wait.get("id", ""))
            if item:
                await _send(msg, _cmd_screen(s, item[2] or "", (item[3] + " " + text).strip())
                            or _not_in_demo(item[1]))
                return
        key = text.lower()
        if key in menu.BOTTOM_ACTIONS:
            iid = menu.BOTTOM_ACTIONS[key]
            if iid is None:
                await menu.send_home(msg, context)
            elif menu.ITEMS[iid][4]:        # needs text: ask, like the real menu
                context.user_data["mn_wait"] = {"id": iid, "until": time.time() + menu.WAIT_SECONDS}
                await msg.reply_text(f"✍️ <b>{menu.ITEMS[iid][1]}</b>\n{menu.ITEMS[iid][4]}",
                                     parse_mode="HTML")
            else:
                it = menu.ITEMS[iid]
                await _send(msg, _cmd_screen(s, it[2], it[3]) or _not_in_demo(it[1]))
            return
    await msg.reply_text("🎭 Demo mode: use the buttons or a command like /status, /downloads, /dl dune.",
                         reply_markup=_kb([[("🎭 Demo home", "h")]]))


def register(app) -> None:
    # group -10: before every other handler (the earliest elsewhere is -5)
    app.add_handler(TypeHandler(Update, gate), group=-10)
    if isinstance(app.bot, DemoAwareBot):
        print("✅ Demo mode: /demo (mock data, never touches real services)")
    else:
        print("⚠️ Demo mode unavailable: the bot is not a DemoAwareBot, so alerts couldn't be held back")
