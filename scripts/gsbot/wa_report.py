"""
📲 wa_report.py — Pi checks for the WhatsApp bot  (whatsapp-bot/pi.js runs it)
=================================================================
Prints one message, already in WhatsApp's formatting, to stdout:

  python wa_report.py status      📡 Status: uptime, memory, drives, services, temperatures
  python wa_report.py downloads   📥 Downloads: what the Pi (and the offsite box) is downloading now

It reuses gsbot's own code (gsbot2._status_blocks, downloads_view), so both bots show the
same numbers. Read-only: it never starts, stops or deletes anything, and never prints a
setting, a key or a password. Anything the modules print while loading goes to stderr,
so stdout holds the message only.
"""
from __future__ import annotations

import html
import re
import sys

USAGE = "usage: wa_report.py status|downloads"
RUNNING_MAX = 8          # downloads listed; WhatsApp has no "more" button
FINISHED_MAX = 3         # recently finished names shown under them
NAME_MAX = 60

_TAGS = [
    (re.compile(r"<b>(.*?)</b>", re.S), "*"),
    (re.compile(r"<i>(.*?)</i>", re.S), "_"),
    (re.compile(r"<code>(.*?)</code>", re.S), "`"),
]


def to_whatsapp(text: str) -> str:
    """Telegram HTML (what gsbot writes) as WhatsApp text: *bold*, _italic_, `code`, ```pre```.
    A marker around empty or space-padded text breaks WhatsApp's formatting, so it is kept tight."""
    text = re.sub(r"<pre>(.*?)</pre>", lambda m: "```" + m.group(1) + "```", text, flags=re.S)
    for rx, mark in _TAGS:
        def wrap(m, mark=mark):
            inner = m.group(1)
            core = inner.strip()
            if not core:
                return inner
            lead = inner[:len(inner) - len(inner.lstrip())]
            trail = inner[len(inner.rstrip()):]
            return f"{lead}{mark}{core}{mark}{trail}"
        text = rx.sub(wrap, text)
    text = re.sub(r"<a [^>]*>(.*?)</a>", r"\1", text, flags=re.S)
    text = re.sub(r"</?[a-zA-Z][^>]*>", "", text)
    return html.unescape(text).strip()


# =============================================================
# 📡 status
# =============================================================
def status_text(g) -> str:
    """g: the gsbot2 module. The same snapshot as Telegram's 📡 Status, without its buttons."""
    blocks, temps = g._status_blocks()
    if temps:
        blocks.append(temps)
    return to_whatsapp("\n\n".join(b for b in blocks if b))


# =============================================================
# 📥 downloads
# =============================================================
def downloads_text(dv, items: list[dict]) -> str:
    """dv: downloads_view. items: the torrents fetch_torrents() returned."""
    running, past = dv.split_torrents(items)
    shown = dv.visible_running(running)
    failed = len(running) - len(shown)
    lines = ["⬇️ *Downloads*"]
    if not shown:
        lines.append("😴 Nothing downloading right now.")
    else:
        down = sum(int(t.get("dlspeed") or 0) for t in shown)
        lines.append(f"{len(shown)} downloading · ⬇️ {dv._hb(down)}/s")
        if len(shown) > RUNNING_MAX:
            lines.append(f"_{len(shown) - RUNNING_MAX} older one(s) not shown_")
        for t in shown[-RUNNING_MAX:]:
            state = t.get("state") or ""
            pct = float(t.get("progress") or 0) * 100
            eta = int(t.get("eta") if t.get("eta") is not None else -1)
            name = dv._shown(t.get("name") or "Unknown")[:NAME_MAX]
            where = " (offsite box)" if t.get("_where") == "offsite" else ""
            detail = f"{pct:.0f}%"
            if state in dv._ACTIVE_STATES:
                detail += f" · {dv._hb(int(t.get('dlspeed') or 0))}/s · {dv._dur(eta)} left"
            else:
                detail += f" · {dv._state_label(state)}"
            lines.append("")
            lines.append(f"{dv._state_icon(state)} *{name}*{where}")
            lines.append(f"   {detail}")
    if failed:
        lines.append("")
        lines.append(f"🧹 {failed} failed download(s): see 📥 Downloads in Telegram.")
    if past:
        lines.append("")
        lines.append("✅ *Finished lately*")
        for t in past[:FINISHED_MAX]:
            lines.append(f"• {dv._shown(t.get('name') or 'Unknown')[:NAME_MAX]}")
    return "\n".join(lines)


def downloads_report(dv, torrent) -> str:
    if not torrent.downloads_ready():
        return "⬇️ *Downloads*\n\n_qBittorrent isn't set up in the Telegram bot._"
    try:
        items = dv.fetch_torrents()
    except Exception as e:  # noqa: BLE001 — say why, like Telegram does
        return f"⬇️ *Downloads*\n\n_Couldn't reach qBittorrent:_ {str(e)[:160]}"
    return downloads_text(dv, items)


def main(argv: list[str]) -> int:
    what = argv[1] if len(argv) > 1 else ""
    if what not in ("status", "downloads"):
        print(USAGE, file=sys.stderr)
        return 2
    out = sys.stdout
    sys.stdout = sys.stderr          # whatever the modules print while loading stays out of the message
    try:
        if what == "status":
            import gsbot2
            text = status_text(gsbot2)
        else:
            import gsbot2  # noqa: F401 — reads .env and the 🎛 Features switches first, as the bot does
            import downloads_view
            import torrent2
            text = downloads_report(downloads_view, torrent2)
    finally:
        sys.stdout = out
    out.write(text + "\n")
    out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
