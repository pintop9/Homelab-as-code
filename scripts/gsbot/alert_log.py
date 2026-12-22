"""
alert_log.py — one history of every alert the bot sends (for /alerts → 📜 History)
=================================================================
Every alert source calls note(source, text) where it detects or sends something:
the subscription alerts (gsbot2 broadcast), auto-diagnose, the VPN guard, streams,
the download monitor, Plex ↔ pools, renaming, followed shows, bot errors, deploy news
and Hermes. Kept 14 days (at most 2000 entries) in alert_history.json (bot state,
git-ignored). Never raises: a full disk must not stop an alert from being sent.
"""
from __future__ import annotations

import html
import json
import os
import re
import threading
import time

BOT_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY = os.path.join(BOT_DIR, "alert_history.json")
KEEP_DAYS = 14
MAX_ITEMS = 2000
_LOCK = threading.Lock()


def _plain(text: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", str(text or ""))).split())


def _plain_keep_lines(text: str) -> str:
    """Tags removed and entities decoded, line breaks kept (what Telegram shows for parse_mode=HTML)."""
    return html.unescape(re.sub(r"<[^>]+>", "", str(text or "")))


def load() -> list[dict]:
    try:
        with open(HISTORY, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, list) else []
    except (OSError, ValueError):
        return []


def note(source: str, text: str, kind: str = "") -> None:
    """Record one alert. source: short id (vpn, diag, stream, …); kind: optional sub-type."""
    try:
        with _LOCK:
            items = load()
            items.append({"ts": time.time(), "source": source, "kind": kind, "text": _plain(text)[:300]})
            cutoff = time.time() - KEEP_DAYS * 86400
            items = [i for i in items if i.get("ts", 0) >= cutoff][-MAX_ITEMS:]
            tmp = HISTORY + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(items, fh)
            os.replace(tmp, HISTORY)
    except Exception as e:  # noqa: BLE001
        print(f"[alert_log] can't record: {e}")


def stats(source: str | None = None, kind: str | None = None) -> dict:
    """{'last': ts or None, 'day': n in 24 h, 'week': n in 7 days} for a source/kind."""
    now = time.time()
    with _LOCK:      # same lock as note(), so a reader never sees a half-finished update
        items = load()
    rows = [i for i in items
            if (source is None or i.get("source") == source) and (kind is None or i.get("kind") == kind)]
    return {"last": max((i["ts"] for i in rows), default=None),
            "day": sum(1 for i in rows if now - i["ts"] < 86400),
            "week": sum(1 for i in rows if now - i["ts"] < 7 * 86400)}


def ago(ts: float | None) -> str:
    if not ts:
        return "never"
    s = int(time.time() - ts)
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400:
        return f"{s // 3600} h ago"
    return f"{s // 86400} d ago"
